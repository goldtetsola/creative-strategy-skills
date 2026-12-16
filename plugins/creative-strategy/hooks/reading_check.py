#!/usr/bin/env python3
"""Tell the agent which required references it has not yet read in full.

A PostToolUse and compaction hook for Claude Code and Codex. It stays silent
until the creative-performance-analysis skill is loaded from the top in the
session (while silently crediting any required references read beforehand so
pre-skill and parallel-batch reads are never lost). From then on, after each
read or shell call, it credits every non-blank line of a required reference
that the call's output actually contained, emits missing-reference notices only
on skill load, progress, or incomplete reads of a missing file (staying quiet
on unrelated reads), lists conditional references, announces once when complete,
and resets cleanly on context compaction.

It never blocks anything. On any error it prints nothing and exits 0. The
session ledger, in the system temp folder, keeps the skill's reference paths and
hashes of their delivered lines, never file, prompt or client text. It is a
best-effort notice, not proof that the agent understood or applied what it read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

SKILL_NAME = "creative-performance-analysis"
SKILL_DIR = Path(__file__).resolve().parents[1] / "skills" / SKILL_NAME
READ_TOOLS = {"Read", "read", "read_file", "view"}
SHELL_TOOLS = {"Bash", "bash", "shell", "exec", "exec_command", "local_shell", "run_command"}
SKILL_TOOLS = {"Skill", "skill"}
COMPACTION_EVENTS = frozenset({"PostCompaction", "PostCompact", "session_compact", "SessionCompact"})
READERS = {"cat", "nl", "sed", "head", "tail", "bat", "less", "more", "awk", "type", "Get-Content", "gc"}
LINE_NUMBER = re.compile(r"^\s*\d+[\t\u2192:|]\s?")
SED_MIDFILE_PRINT = re.compile(r"^\s*(\d+)\s*(?:,\s*(?:\d+|\$)\s*)?[pP]\s*$")
HAS_WORD_CHAR = re.compile(r"\w")
MAX_INPUT = 8_000_000


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def load_spec(skill_dir: Path = SKILL_DIR) -> dict:
    return json.loads((skill_dir / "required-reading.json").read_text(encoding="utf-8"))


def required_units(skill_dir: Path = SKILL_DIR, spec: dict | None = None) -> list[dict]:
    """Each required unit: its label (with line range when sliced), file and non-blank line hashes."""
    spec = spec if spec is not None else load_spec(skill_dir)
    units = []
    for entry in spec.get("required", []):
        path = (skill_dir / entry["path"]).resolve()
        lines = path.read_text(encoding="utf-8").splitlines()
        label = entry["path"]
        if "from" in entry:
            start = next(i for i, line in enumerate(lines) if line.strip() == entry["from"])
            end = next(i for i, line in enumerate(lines) if i > start and line.strip() == entry["to"])
            lines = lines[start:end]
            label = (
                f'{entry["path"]}:L{start + 1}-L{end} '
                f'("{entry["from"].lstrip("# ")}" up to "{entry["to"].lstrip("# ")}")'
            )
        units.append({"label": label, "file": str(path),
                      "lines": sorted({digest(s) for line in lines
                                       if (s := line.strip()) and HAS_WORD_CHAR.search(s)
                                       and not s.startswith(("```", "~~~"))})})
    return units


def format_conditional_notice(spec: dict) -> str:
    conds = spec.get("conditional") or []
    if not conds:
        return ""
    items = "; ".join(f"{c['path']} (when: {c['when']})" for c in conds)
    return (
        f"{SKILL_NAME}: conditional references "
        f"(open each one whose condition matches this job, before the step that uses it): {items}."
    )


def format_missing_notice(missing: list[str]) -> str:
    return (
        f"{SKILL_NAME}: these required references are not yet read in full. "
        "Read each one completely before the step that uses it, and before writing the analysis: "
        + "; ".join(missing)
        + "."
    )


def ledger_path(session: str) -> Path:
    """One folder per session. Each hook call adds its own small file, so parallel tool calls never overwrite each other."""
    folder = Path(tempfile.gettempdir()) / "cpa-reading-check" / digest(session)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def load(folder: Path) -> dict:
    delivered = {}
    for part in folder.glob("delivered-*.json"):
        try:
            for key, lines in json.loads(part.read_text(encoding="utf-8")).items():
                delivered.setdefault(key, set()).update(lines)
        except (OSError, ValueError, AttributeError):
            continue
    return {
        "active": (folder / "active").exists(),
        "need_reload": (folder / "need-reload").exists(),
        "delivered": delivered,
    }


def write_text_atomic(folder: Path, name: str, content: str) -> None:
    temporary = folder / f".{name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, folder / name)


def write_part(folder: Path, name: str, data) -> None:
    write_text_atomic(folder, name, json.dumps(data))


def announce_once(folder: Path) -> bool:
    """True for exactly one caller after each skill load, even when calls run in parallel."""
    try:
        os.close(os.open(folder / "announced", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        return True
    except FileExistsError:
        return False


def is_compaction_event(payload: dict, event_name: str) -> bool:
    if event_name in COMPACTION_EVENTS:
        return True
    return event_name == "SessionStart" and str(payload.get("source") or "").strip().lower() == "compact"


def handle_compaction(folder: Path, skill_dir: Path) -> str:
    """Clear delivered reads and completion markers while keeping active state so post-compaction re-reads are required."""
    was_active = (folder / "active").exists()
    for fp in folder.glob("delivered-*.json"):
        fp.unlink(missing_ok=True)
    for name in ("announced", "last-notice.txt", "need-reload"):
        (folder / name).unlink(missing_ok=True)
    if not was_active:
        return ""
    spec = load_spec(skill_dir)
    units = required_units(skill_dir, spec)
    labels = ["SKILL.md", *(unit["label"] for unit in units)]
    write_text_atomic(folder, "need-reload", "1")
    write_text_atomic(folder, "last-notice.txt", digest(format_missing_notice(labels)))
    return (
        f"{SKILL_NAME}: context compaction cleared prior reads. "
        f"Re-read these required references before writing the analysis: {'; '.join(labels)}."
    )


def text_of(response) -> str:
    """The text a tool returned, from the response shapes Claude Code and Codex use."""
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        if isinstance(response.get("file"), dict):
            return str(response["file"].get("content", ""))
        for key in ("stdout", "output", "aggregated_output", "content", "text"):
            if key in response:
                text = text_of(response[key])
                if text:
                    return text
        return ""
    if isinstance(response, list):
        return "\n".join(text for item in response if (text := text_of(item)))
    return ""


def failed(response, payload: dict | None = None) -> bool:
    if payload and payload.get("error"):
        return True
    if isinstance(response, dict):
        if response.get("success") is False or response.get("error"):
            return True
        if response.get("is_error") or response.get("isError"):
            return True
        if response.get("exit_code", 0) not in (0, None):
            return True
    return False


def _sed_starts_midfile(args: list[str]) -> bool:
    quiet = False
    scripts: list[str] = []
    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg in ("-n", "--quiet", "--silent"):
            quiet = True
            i += 1
            continue
        if arg in ("-e", "--expression") and i + 1 < len(args):
            scripts.append(args[i + 1])
            i += 2
            continue
        if arg in ("-f", "--file") and i + 1 < len(args):
            i += 2
            continue
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
            flags = arg[1:]
            if "n" in flags:
                quiet = True
            if flags.endswith("e") and i + 1 < len(args):
                scripts.append(args[i + 1])
                i += 2
                continue
            if flags.endswith("f") and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue
        if arg.startswith("-"):
            i += 1
            continue
        if not scripts and not arg.endswith(".md"):
            scripts.append(arg)
        i += 1
    if not quiet or not scripts:
        return False
    starts = []
    for script in scripts:
        for part in script.split(";"):
            part = part.strip()
            if not part:
                continue
            match = SED_MIDFILE_PRINT.match(part)
            if not match:
                return False
            starts.append(int(match.group(1)))
    return bool(starts) and min(starts) > 1


def _segment_starts_midfile(args: list[str]) -> bool:
    if not args:
        return False
    if args[0] == "rtk" and len(args) > 1:
        args = args[1:]
    cmd = Path(args[0]).name
    if cmd == "tail":
        return True
    if cmd == "sed":
        return _sed_starts_midfile(args)
    return False


def _split_shell_pipelines(command: str) -> list[list[list[str]]]:
    """Split a shell command into pipelines (separated by ;, &&, ||, newline), each a list of `|` stages."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    pipelines: list[list[list[str]]] = []
    pipeline: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok == "|":
            if current:
                pipeline.append(current)
                current = []
        elif tok and set(tok) <= {";", "|", "&", "\n"}:
            if current:
                pipeline.append(current)
                current = []
            if pipeline:
                pipelines.append(pipeline)
                pipeline = []
        else:
            current.append(tok)
    if current:
        pipeline.append(current)
    if pipeline:
        pipelines.append(pipeline)
    return pipelines


def read_path_entries(command: str, cwd: Path) -> list[tuple[Path, bool]]:
    """Files a shell command reads with mid-file slice flag, following `cd` segments and pipes."""
    found: list[tuple[Path, bool]] = []
    here = cwd
    for pipeline in _split_shell_pipelines(command):
        downstream_midfile = any(_segment_starts_midfile(stage) for stage in pipeline[1:])
        for stage_idx, args in enumerate(pipeline):
            if not args:
                continue
            if args[0] == "cd" and len(args) > 1:
                here = (here / os.path.expanduser(args[1])).resolve()
                continue
            if args[0] == "rtk" and len(args) > 1:
                args = args[1:]
            if Path(args[0]).name not in READERS:
                continue
            midfile = _segment_starts_midfile(args) or (
                stage_idx < len(pipeline) - 1 and downstream_midfile
            )
            for arg in args[1:]:
                if not arg.startswith("-") and arg.endswith(".md"):
                    found.append(((here / os.path.expanduser(arg)).resolve(), midfile))
    return found


def read_paths(command: str, cwd: Path) -> list[Path]:
    return [path for path, _ in read_path_entries(command, cwd)]


def _is_midfile_read_input(given: dict) -> bool:
    for key in ("offset", "StartLine", "start_line"):
        val = given.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 1:
            return True
    byte_offset = given.get("ByteOffset")
    if isinstance(byte_offset, int) and not isinstance(byte_offset, bool) and byte_offset > 0:
        return True
    return False


def is_skill_load(
    tool: str,
    given: dict,
    paths: list[Path],
    output: str,
    skill_dir: Path = SKILL_DIR,
    midfile_paths: set[Path] | None = None,
) -> bool:
    if tool in SKILL_TOOLS and str(given.get("skill") or given.get("name") or "").split(":")[-1].strip() == SKILL_NAME:
        return True
    skill_file = (skill_dir / "SKILL.md").resolve()
    read_midfile = tool in READ_TOOLS and _is_midfile_read_input(given)
    for path in paths:
        if path == skill_file or (path.name == "SKILL.md" and path.parent.name == SKILL_NAME):
            if read_midfile or (midfile_paths and path in midfile_paths):
                continue
            return True
    if not paths and output:
        head = "\n".join(LINE_NUMBER.sub("", line, count=1).strip() for line in output.splitlines()[:15])
        if f"name: {SKILL_NAME}" in head and "## Required reading" in output:
            return True
    return False


def respond(payload: dict, skill_dir: Path = SKILL_DIR) -> str:
    if not isinstance(payload, dict):
        return ""
    session = str(payload.get("session_id") or "")
    if not session:
        return ""
    event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "PostToolUse")
    folder = ledger_path(session)

    if is_compaction_event(payload, event_name):
        return handle_compaction(folder, skill_dir)

    tool = str(payload.get("tool_name") or "")
    given = payload.get("tool_input") or {}
    if isinstance(given, str):
        try:
            given = json.loads(given)
        except ValueError:
            given = {"command": given}
    response = payload.get("tool_response")
    if failed(response, payload) or not isinstance(given, dict):
        return ""
    output = text_of(response)
    cwd = Path(os.path.expanduser(str(payload.get("cwd") or given.get("workdir") or given.get("cwd") or os.getcwd())))
    midfile_paths: set[Path] = set()
    if tool in READ_TOOLS:
        raw_path = str(given.get("file_path") or given.get("path") or "")
        paths = [(cwd / os.path.expanduser(raw_path)).resolve()] if raw_path else []
    elif tool in SHELL_TOOLS:
        command = given.get("command") or given.get("cmd")
        command = " ".join(command) if isinstance(command, list) else str(command or "")
        entries = read_path_entries(command, cwd)
        paths = [p for p, _ in entries]
        midfile_paths = {p for p, is_mid in entries if is_mid} - {p for p, is_mid in entries if not is_mid}
    else:
        paths = []

    state = load(folder)
    spec = load_spec(skill_dir)
    units = required_units(skill_dir, spec)
    loading = is_skill_load(tool, given, paths, output, skill_dir, midfile_paths=midfile_paths)

    if loading:
        (folder / "active").touch()
        (folder / "announced").unlink(missing_ok=True)
        (folder / "last-notice.txt").unlink(missing_ok=True)
        (folder / "need-reload").unlink(missing_ok=True)
        state["active"] = True
        state["need_reload"] = False

    # Credit required reference lines whenever Read/Bash/Grep returns them, including
    # before SKILL.md is loaded so pre-skill and parallel-batch reads are never lost.
    newly_credited: dict[str, set[str]] = {}
    if tool in READ_TOOLS or tool in SHELL_TOOLS or tool in ("Grep", "grep"):
        got: set[str] = set()
        for line in output.splitlines():
            raw_stripped = line.strip()
            if raw_stripped:
                got.add(digest(raw_stripped))
                unnumbered = LINE_NUMBER.sub("", line, count=1).strip()
                if unnumbered and unnumbered != raw_stripped:
                    got.add(digest(unnumbered))
        for unit in units:
            seen = got.intersection(unit["lines"]) - state["delivered"].get(unit["file"], set())
            if seen:
                newly_credited.setdefault(unit["file"], set()).update(seen)
        if newly_credited:
            write_part(folder, f"delivered-{os.getpid()}-{os.urandom(4).hex()}.json",
                       {key: sorted(lines) for key, lines in newly_credited.items()})
            for key, lines in newly_credited.items():
                state["delivered"].setdefault(key, set()).update(lines)

    if not state["active"]:
        return ""

    missing_units = [unit for unit in units
                     if not set(unit["lines"]) <= state["delivered"].get(unit["file"], set())]
    missing_labels = (["SKILL.md"] if state["need_reload"] else []) + [unit["label"] for unit in missing_units]

    notices: list[str] = []
    completed_now = False
    if missing_labels:
        notice = format_missing_notice(missing_labels)
        notice_hash = digest(notice)
        last_fp = folder / "last-notice.txt"
        try:
            prev_hash = last_fp.read_text(encoding="utf-8").strip()
        except OSError:
            prev_hash = ""
        path_strs = {str(p) for p in paths}
        missing_files = {u["file"] for u in missing_units}
        touched_missing = bool(missing_files & (path_strs | set(newly_credited)))
        if loading or notice_hash != prev_hash or touched_missing:
            write_text_atomic(folder, last_fp.name, notice_hash)
            notices.append(notice)
    elif announce_once(folder):
        (folder / "last-notice.txt").unlink(missing_ok=True)
        notices.append(f"{SKILL_NAME}: every required reference has been read in full.")
        completed_now = True

    if loading or completed_now:
        cond = format_conditional_notice(spec)
        if cond:
            notices.append(cond)

    return "\n".join(notices)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read(MAX_INPUT).decode("utf-8"))
        text = respond(payload)
        event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "PostToolUse")
    except Exception:  # a broken check must never stop the agent's work
        return 0
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
