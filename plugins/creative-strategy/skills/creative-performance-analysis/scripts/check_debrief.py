#!/usr/bin/env python3
"""Audit a creative-performance debrief for readability defects and internal leaks.

Checks the debrief above `## Evidence` (or the whole file when absent) for:
- fat paragraphs or list items (>70 words)
- run-on sentences (>45 words)
- metric-dense blocks (>5 metric figures in one block)
- parenthetical clutter (any aside >6 words, or >4 multi-word asides total)
- unbroken prose walls (>3 consecutive prose paragraphs totaling >=200 words)
- raw platform/ad IDs above `## Evidence`
- internal form labels, script/flag/enum leaks, math jargon, and raw JSON fences
- debrief length warning (>750 words above `## Evidence`)

Stdlib only; read-only. Exits 0 when clean (warnings alone still exit 0), 1 on flags.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

EVIDENCE_HEADING_RE = re.compile(
    r"(?m)^(?:#{1,3}\s+(?:"
    r"(?:(?:Supporting\s+)?Evidence|Appendix)(?:\s*$|\s*[:—–&|(]|\s+(?:and|pack|tables?|notes?|sources?|details?|log)\b)"
    r"|Part\s+2(?:\s*$|\s*[:—–(-])"
    r"|Inspectable\s+Proof(?:\s*$|\s*[:—–(-])"
    r")|#{1,2}\s+Sources\s*$)",
    re.I,
)
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
JSON_FENCE_RE = re.compile(r"^(?:```|~~~)\s*jsonl?\b", re.I)
MARKDOWN_LINK_RE = re.compile(r"!?\[([^\]]+)\]\([^)]+\)")
BARE_URL_RE = re.compile(r"https?://\S+", re.I)
METRIC_TOKEN_RE = re.compile(
    r"(?:[£$€]\d[\d,.]*[kKmM]?\+?(?:\s*[–—-]\s*[£$€]?\d[\d,.]*[kKmM]?\+?)?"
    r"|(?<![A-Za-z0-9])\d[\d,.]*(?:\s*[–—-]\s*\d[\d,.]*)?%"
    r"|(?<![A-Za-z0-9])\d+(?:\.\d+)?[x×](?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])[+−–-]\d+\.\d+(?![\d%])"
    r"|(?<![A-Za-z0-9])\d+\.\d+(?=\s*(?i:Meta|ROAS|ncROAS|MER)\b))"
)
MACHINE_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:act_\d{6,}|\d{10,})(?![A-Za-z0-9])")
SCRIPT_LEAK_PATTERN = r"(?:\b[\w-]+\.(?:py|mjs)\b)"
INTERNAL_JARGON_RE = re.compile(r"(?i)\b(?:LMDI|Kitagawa|MAD[\s-]+z)\b")
FORBIDDEN_FORM_LABEL_RE = re.compile(
    r"(?im)^[ \t>]*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+)?[*_]{0,2}\s*"
    r"(The call|Pass or miss|Decision it could change|Why it beats the alternative)\s*[*_]{0,2}\s*:"
)
FORBIDDEN_TOOL_LEAK_RE = re.compile(
    rf"(?i)(?:{SCRIPT_LEAK_PATTERN}|--mode\s+(?:detailed|quick)\b"
    r"|\b(?:talking_head_or_founder_demo|novel_or_hybrid)\b)"
)
ABBREV_DOT_RE = re.compile(
    r"\b(?:(?:vs|e\.g|i\.e|etc|approx|fig|dr|mr|mrs|ms|st|jan|feb|mar|apr|aug|sept|oct|nov|dec)\.|no\.(?=\s*\d))",
    re.I,
)

# Hard gate sits ~5–10 words above writer targets (~60w block, ~40w sentence).
MAX_DEBRIEF_BLOCK_WORDS = 70
MAX_DEBRIEF_SENTENCE_WORDS = 45
MAX_BLOCK_METRIC_TOKENS = 5
MAX_PAREN_WORDS = 6
MAX_DEBRIEF_PARENS = 4
MAX_CONSECUTIVE_PROSE_BLOCKS = 3
MIN_PROSE_WALL_WORDS = 200
DEBRIEF_WORD_WARN_LIMIT = 750


def _split_sentences(block_text: str) -> list[str]:
    """Split a cleaned block into sentences while protecting abbreviations, decimals, and ellipses."""
    protected = block_text.replace("...", "<ELLIPSIS>")
    protected = ABBREV_DOT_RE.sub(lambda m: m.group(0)[:-1] + "<DOT>", protected)
    protected = re.sub(r"(?<=\d)\.(?=\d)", "<DOT>", protected)
    raw_parts = re.split(r"(?<=[.!?])(?:[\"”'’)\*_]*)(?:\s+|$)", protected)
    sentences: list[str] = []
    for part in raw_parts:
        restored = part.replace("<ELLIPSIS>", "...").replace("<DOT>", ".").strip()
        if restored:
            sentences.append(restored)
    return sentences


def _iter_top_level_parens(text: str) -> list[str]:
    """Return inner contents of top-level balanced (...) spans."""
    spans: list[str] = []
    depth = 0
    start = -1
    for idx, ch in enumerate(text):
        if ch == "(":
            if depth == 0:
                start = idx + 1
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                spans.append(text[start:idx])
                start = -1
    return spans


def _extract_debrief_text(text: str) -> str:
    """Return the debrief section above `## Evidence` (or the full text when absent)."""
    match = EVIDENCE_HEADING_RE.search(text)
    return text[: match.start()] if match else text


def _parse_debrief_blocks(debrief_text: str) -> list[dict[str, Any]]:
    """Parse debrief markdown into ordered structural elements with 1-based line numbers."""
    elements: list[dict[str, Any]] = []
    in_fence = False
    fence_line = 0
    fence_flagged = False
    cur_kind: str | None = None
    cur_line = 0
    cur_parts: list[str] = []

    def flush() -> None:
        nonlocal cur_kind, cur_line, cur_parts
        if cur_kind and cur_parts:
            elements.append({"kind": cur_kind, "line": cur_line, "text": " ".join(cur_parts).strip()})
        cur_kind = None
        cur_line = 0
        cur_parts = []

    for lineno, raw_line in enumerate(debrief_text.splitlines(), start=1):
        unquoted = re.sub(r"^>\s?", "", raw_line)
        s = unquoted.strip()
        if s.startswith("```") or s.startswith("~~~"):
            flush()
            if not in_fence:
                in_fence = True
                fence_line = lineno
                fence_flagged = bool(JSON_FENCE_RE.match(s))
                if fence_flagged:
                    elements.append({"kind": "json_fence", "line": lineno, "text": s})
                else:
                    elements.append({"kind": "break", "line": lineno, "text": ""})
            else:
                in_fence = False
                fence_line = 0
                fence_flagged = False
                elements.append({"kind": "break", "line": lineno, "text": ""})
            continue
        if in_fence:
            if not fence_flagged and s.startswith("{") and '"id"' in s:
                fence_flagged = True
                elements.append({"kind": "json_fence", "line": fence_line, "text": s})
            continue
        if not s:
            flush()
            continue
        if HR_RE.match(s) or s.startswith("#") or s.startswith("|"):
            flush()
            elements.append({"kind": "break", "line": lineno, "text": s})
            continue
        if LIST_ITEM_RE.match(unquoted):
            flush()
            cur_kind = "list"
            cur_line = lineno
            cur_parts = [LIST_ITEM_RE.sub("", unquoted, count=1).strip()]
            continue
        if cur_kind == "list":
            cur_parts.append(s)
            continue
        if cur_kind != "prose":
            flush()
            cur_kind = "prose"
            cur_line = lineno
        cur_parts.append(s)
    flush()
    return elements


def _snippet(text: str, limit: int = 72) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def check_leaks_text(text: str) -> tuple[list[dict[str, str]], list[str]]:
    """Audit debrief text above `## Evidence` for form labels, tool/ID leaks, and length warnings."""
    findings: list[dict[str, str]] = []
    warnings: list[str] = []

    narrative = re.sub(r"\n---\s*$", "", _extract_debrief_text(text).rstrip())

    for match in FORBIDDEN_FORM_LABEL_RE.finditer(narrative):
        label = match.group(1).strip()
        findings.append(
            {
                "kind": "form-label-leak",
                "match": label,
                "reason": f"contains forbidden internal form label ({label}:)",
            }
        )
    for match in FORBIDDEN_TOOL_LEAK_RE.finditer(BARE_URL_RE.sub("", narrative)):
        token = match.group(0).strip()
        findings.append(
            {
                "kind": "tool-leak",
                "match": token,
                "reason": f"leaks internal tool, flag, or enum key ({token}); keep method names in ## Evidence",
            }
        )
    for match in MACHINE_ID_RE.finditer(BARE_URL_RE.sub("", narrative)):
        raw_id = match.group(0)
        findings.append(
            {
                "kind": "raw-id-leak",
                "match": raw_id,
                "reason": f"contains raw numeric ad/asset ID ({raw_id}) above Evidence boundary",
            }
        )

    word_count = len(re.findall(r"\S+", narrative))
    if word_count > DEBRIEF_WORD_WARN_LIMIT:
        warnings.append(
            f"debrief above Evidence is {word_count} words "
            f"(target ~350-450 words for smaller accounts, up to ~700 for larger ones; "
            f"cut repeats and moved evidence before keeping over {DEBRIEF_WORD_WARN_LIMIT})"
        )

    return findings, warnings


def check_readability_text(text: str) -> list[dict[str, Any]]:
    """Audit debrief markdown above `## Evidence` for readability and wall-of-text defects."""
    debrief = _extract_debrief_text(text)
    elements = _parse_debrief_blocks(debrief)
    findings: list[dict[str, Any]] = []
    multi_word_parens: list[tuple[int, str]] = []

    prose_run_start = 0
    prose_run_count = 0
    prose_run_words = 0

    def flush_prose_run() -> None:
        nonlocal prose_run_start, prose_run_count, prose_run_words
        if prose_run_count > MAX_CONSECUTIVE_PROSE_BLOCKS and prose_run_words >= MIN_PROSE_WALL_WORDS:
            findings.append(
                {
                    "rule": "unbroken-prose-wall",
                    "line": prose_run_start,
                    "measured": prose_run_count,
                    "limit": MAX_CONSECUTIVE_PROSE_BLOCKS,
                    "snippet": f"{prose_run_count} consecutive prose paragraphs ({prose_run_words} words)",
                    "reason": (
                        f"unbroken run of {prose_run_count} prose paragraphs ({prose_run_words} words); "
                        "break up with short headings or one-insight-per-bullet lists"
                    ),
                }
            )
        prose_run_start = 0
        prose_run_count = 0
        prose_run_words = 0

    for el in elements:
        kind = el["kind"]
        if kind == "json_fence":
            flush_prose_run()
            findings.append(
                {
                    "rule": "raw-json-in-debrief",
                    "line": int(el["line"]),
                    "measured": 1,
                    "limit": 0,
                    "snippet": _snippet(str(el["text"])),
                    "reason": "raw JSON block belongs in ## Evidence, not inside the analysis",
                }
            )
            continue
        if kind == "break":
            flush_prose_run()
            continue

        line = int(el["line"])
        raw_block = str(el["text"])
        no_links = MARKDOWN_LINK_RE.sub(r"\1", raw_block)
        commentary = no_links.replace("`", "")
        wc = len(re.findall(r"\S+", commentary))

        if kind == "prose":
            if prose_run_count == 0:
                prose_run_start = line
            prose_run_count += 1
            prose_run_words += wc
        else:
            flush_prose_run()

        if wc > MAX_DEBRIEF_BLOCK_WORDS:
            label = "list item" if kind == "list" else "paragraph"
            findings.append(
                {
                    "rule": "block-too-long",
                    "line": line,
                    "measured": wc,
                    "limit": MAX_DEBRIEF_BLOCK_WORDS,
                    "snippet": _snippet(commentary),
                    "reason": (
                        f"{label} is {wc} words (limit {MAX_DEBRIEF_BLOCK_WORDS}); "
                        "split into separate insight bullets or move secondary details to ## Evidence"
                    ),
                }
            )

        for sent in _split_sentences(commentary):
            swc = len(re.findall(r"\S+", sent))
            if swc > MAX_DEBRIEF_SENTENCE_WORDS:
                findings.append(
                    {
                        "rule": "sentence-too-long",
                        "line": line,
                        "measured": swc,
                        "limit": MAX_DEBRIEF_SENTENCE_WORDS,
                        "snippet": _snippet(sent),
                        "reason": (
                            f"sentence is {swc} words (limit {MAX_DEBRIEF_SENTENCE_WORDS}); "
                            "break into two short sentences"
                        ),
                    }
                )

        metric_tokens = METRIC_TOKEN_RE.findall(commentary)
        if len(metric_tokens) > MAX_BLOCK_METRIC_TOKENS:
            findings.append(
                {
                    "rule": "metric-dense-block",
                    "line": line,
                    "measured": len(metric_tokens),
                    "limit": MAX_BLOCK_METRIC_TOKENS,
                    "snippet": _snippet(commentary),
                    "reason": (
                        f"block packs {len(metric_tokens)} metric figures (limit {MAX_BLOCK_METRIC_TOKENS}); "
                        "keep only the deciding figures here and move the rest to ## Evidence"
                    ),
                }
            )

        jargon_hits = INTERNAL_JARGON_RE.findall(BARE_URL_RE.sub("", commentary))
        if jargon_hits:
            findings.append(
                {
                    "rule": "internal-jargon-in-debrief",
                    "line": line,
                    "measured": len(jargon_hits),
                    "limit": 0,
                    "snippet": ", ".join(jargon_hits[:3]),
                    "reason": (
                        f"translate internal math jargon ({', '.join(jargon_hits[:3])}) "
                        "into plain English here and keep method names in ## Evidence"
                    ),
                }
            )

        no_code_parens = re.sub(
            r"`[^`]*`",
            lambda m: m.group(0).strip("`").replace("(", "").replace(")", ""),
            no_links,
        )
        for raw_inner in _iter_top_level_parens(no_code_parens):
            inner = raw_inner.strip()
            if not inner:
                continue
            unwrapped = inner.strip("*_").strip()
            if (unwrapped.startswith('"') and unwrapped.endswith('"')) or (
                unwrapped.startswith("“") and unwrapped.endswith("”")
            ):
                continue
            pwc = len(re.findall(r"\S+", inner))
            if pwc > MAX_PAREN_WORDS:
                findings.append(
                    {
                        "rule": "long-parenthetical",
                        "line": line,
                        "measured": pwc,
                        "limit": MAX_PAREN_WORDS,
                        "snippet": _snippet(f"({inner})"),
                        "reason": (
                            f"parenthetical aside is {pwc} words (limit {MAX_PAREN_WORDS}); "
                            "state decision-flipping limits in plain words outside brackets, "
                            "or move secondary detail to ## Evidence"
                        ),
                    }
                )
            if pwc >= 2:
                multi_word_parens.append((line, inner))

    flush_prose_run()

    if len(multi_word_parens) > MAX_DEBRIEF_PARENS:
        first_line = multi_word_parens[0][0]
        findings.append(
            {
                "rule": "parenthetical-clutter",
                "line": first_line,
                "measured": len(multi_word_parens),
                "limit": MAX_DEBRIEF_PARENS,
                "snippet": f"{len(multi_word_parens)} multi-word parentheticals across analysis",
                "reason": (
                    f"analysis uses {len(multi_word_parens)} multi-word parenthetical asides "
                    f"(limit {MAX_DEBRIEF_PARENS}); use plain spoken clauses for decision-flipping limits "
                    "and move secondary caveats to ## Evidence"
                ),
            }
        )

    return findings


def check_file(report_path: Path) -> dict[str, Any]:
    if not report_path.is_file():
        raise FileNotFoundError(f"report file not found: {report_path}")
    text = report_path.read_text(encoding="utf-8", errors="ignore")
    leaks, warnings = check_leaks_text(text)
    readability = check_readability_text(text)
    return {"findings": leaks, "readability_findings": readability, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="Path to the saved Markdown analysis file")
    parser.add_argument("--json", action="store_true", help="Print structured JSON instead of text")
    args = parser.parse_args(argv)

    try:
        result = check_file(args.report)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    leaks = result["findings"]
    readability = result["readability_findings"]
    warnings = result["warnings"]

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        for item in leaks:
            print(f"FLAG: {item['kind']} ({item['match']}): {item['reason']}")
        for item in readability:
            print(
                f"READABILITY FLAG [L{item['line']} {item['rule']}]: "
                f"{item['reason']} — {item['snippet']!r}"
            )
        for warn in warnings:
            print(f"WARN: {warn}")
        if not leaks and not readability:
            print("OK: analysis passed leak and debrief readability checks.")

    return 1 if (leaks or readability) else 0


if __name__ == "__main__":
    raise SystemExit(main())
