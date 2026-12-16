#!/usr/bin/env python3
"""
Capture a video via Gemini in quick or detailed mode.

Quick captures visual events, speech and readable text. Detailed uses the
7-section forensic capture prompt with adaptive frame sampling, high media
resolution, and (when ffmpeg/ffprobe are installed) authoritative metadata
pre-scan and a timecoded storyboard contact sheet. Prompts live beside this skill.

Usage:
    analyze_video.py <video-path> [output-path] [--mode quick|detailed]

If output-path is omitted, defaults to:
    <video-dir>/Analyses/<video-filename>.<mode>.md

Needs only the Python standard library (and optional ffmpeg/ffprobe for pre-scan,
storyboards, and frame zoom). The Gemini key comes from GEMINI_API_KEY or
~/.config/creative-strategy/.env; when neither has one, the script creates that
file, opens it in a text editor and says where to get a key. No credentials are printed.
"""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_PROMPT_PATH = SCRIPT_DIR / "prompts" / "full.md"
QUICK_PROMPT_PATH = SCRIPT_DIR / "prompts" / "quick.md"
DEFAULT_MODEL = "gemini-flash-latest"
DETAILED_PIPELINE_VERSION = "forensic-v3"
MEDIA_RESOLUTION_CHOICES = ("low", "medium", "high", "default")
MEDIA_RESOLUTION_MAP = {
    "low": "MEDIA_RESOLUTION_LOW",
    "medium": "MEDIA_RESOLUTION_MEDIUM",
    "high": "MEDIA_RESOLUTION_HIGH",
}
DETAILED_USER_MSG_TEMPLATE = (
    "The attached video file includes BOTH its visual frames "
    "(sampled at {fps_label}) and its complete native audio stream. "
    "Listen directly to the native audio stream for Section 3 and inspect "
    "the video frames for visual and text sections.\n\n"
    "{metadata_block}"
    "Analyze the attached video and return the complete 7-section forensic capture."
)
sys.path.insert(0, str(SCRIPT_DIR))
import media_capture
import video_storyboard
sys.path.pop(0)

_FLOAT_RE = video_storyboard._FLOAT_RE
_extract_rotation_degrees = video_storyboard._extract_rotation_degrees

KEY_URL = "https://aistudio.google.com/apikey"
ENV_FILE = Path.home() / ".config" / "creative-strategy" / ".env"
ENV_TEMPLATE = (
    "# Your Gemini API key, used only for video analysis.\n"
    f"# Get a free key at {KEY_URL}, paste it after the = sign below, then save this file.\n"
    "GEMINI_API_KEY=\n"
)
API = "https://generativelanguage.googleapis.com"


def read_env_file(path: Path, name: str) -> str:
    """Return one KEY=value entry from a .env file, or an empty string."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if sep and key.strip() == name:
            return value.strip().strip("'\"").strip()
    return ""


def open_in_editor(path: Path) -> bool:
    """Open a file in the user's text editor without waiting; report whether a launcher ran."""
    if sys.platform == "darwin":
        command = ["open", "-t", str(path)]
    elif sys.platform.startswith("win"):
        command = ["notepad", str(path)]
    else:
        command = ["xdg-open", str(path)]
    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def resolve_gemini_api_key() -> str:
    """Return the user's key, or create the key file, open it and stop with instructions."""
    if key := os.environ.get("GEMINI_API_KEY", "").strip():
        return key
    if key := read_env_file(ENV_FILE, "GEMINI_API_KEY"):
        return key
    if not ENV_FILE.exists():
        ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        ENV_FILE.write_text(ENV_TEMPLATE, encoding="utf-8")
        try:
            ENV_FILE.chmod(0o600)
        except OSError:
            pass
    opened = open_in_editor(ENV_FILE)
    where = f"I opened {ENV_FILE} in your text editor." if opened else f"Open {ENV_FILE} in a text editor."
    raise SystemExit(f"NEEDS_GEMINI_KEY: {where} Get a free key at {KEY_URL}, paste it after "
                     "GEMINI_API_KEY=, save the file, then run this again.")


def gemini_error(error: Exception) -> SystemExit:
    """Turn a failed Gemini call into a plain message that never contains the key."""
    if isinstance(error, urllib.error.HTTPError):
        try:
            detail = json.loads(error.read().decode("utf-8")).get("error", {})
        except (OSError, ValueError, AttributeError):
            detail = {}
        message = str(detail.get("message", ""))
        if error.code in (400, 401, 403) and ("API key" in message or "API_KEY" in json.dumps(detail)):
            return SystemExit(f"GEMINI_KEY_REJECTED: Gemini rejected your API key. Paste a fresh key from {KEY_URL} "
                              f"into {ENV_FILE}, save the file, then run this again.")
        if error.code == 503:
            return SystemExit("GEMINI_BUSY: Gemini is busy right now. Try again in a few minutes.")
        return SystemExit(f"Gemini request failed ({error.code}): {message or error.reason}")
    reason = getattr(error, "reason", error)
    if "CERTIFICATE_VERIFY_FAILED" in str(reason):
        return SystemExit("This Python cannot verify secure connections. On macOS with Python from python.org, "
                          "run 'Install Certificates.command' in the Python folder under Applications, then try again.")
    return SystemExit(f"Could not reach Gemini: {reason}")


def normalize_fps(value: float) -> float:
    """Validate and round an explicit FPS value."""
    fps_val = float(value)
    if not math.isfinite(fps_val):
        raise ValueError("--fps must be a finite positive number (>= 0.001).")
    rounded = round(fps_val, 3)
    if rounded <= 0:
        raise ValueError("--fps must be a finite positive number (>= 0.001).")
    return rounded


def choose_detailed_fps(duration_s: float | None, explicit_fps: float | None = None) -> float:
    """Select adaptive video sampling FPS for detailed captures unless explicitly set."""
    if explicit_fps is not None:
        return normalize_fps(explicit_fps)
    if duration_s is None or duration_s <= 45.0:
        return 3.0
    if duration_s <= 120.0:
        return 2.0
    return 1.5


def _parse_silence_gaps(stderr_text: str) -> list[str]:
    """Parse ffmpeg silencedetect lines into formatted gap descriptions."""
    gaps: list[str] = []
    pending_start: float | None = None
    start_re = re.compile(rf"silence_start:\s*({_FLOAT_RE})")
    dur_re = re.compile(rf"silence_duration:\s*({_FLOAT_RE})")
    for line in stderr_text.splitlines():
        if m_start := start_re.search(line):
            if pending_start is not None:
                gaps.append(f"{pending_start:.1f}s (unclosed)")
            pending_start = max(0.0, float(m_start.group(1)))
        elif m_dur := dur_re.search(line):
            dur_val = float(m_dur.group(1))
            if pending_start is not None:
                gaps.append(f"{pending_start:.1f}s ({dur_val:.1f}s)")
                pending_start = None
    if pending_start is not None:
        gaps.append(f"{pending_start:.1f}s (to EOF)")
    return gaps


def probe_video_facts(video_path: Path) -> dict | None:
    """Extract authoritative ffprobe container facts and ffmpeg audio/silence profile.

    Returns None when ffprobe/ffmpeg is unavailable, times out, or fails to produce
    complete authoritative measurements.
    """
    if shutil.which("ffprobe") is None:
        return None
    resolved = str(video_path.resolve())
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_format", "-show_streams",
                "-of", "json", resolved,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if probe.returncode != 0:
        return None
    try:
        info = json.loads(probe.stdout)
        raw_dur = float((info.get("format") or {})["duration"])
        streams = info.get("streams") or []
        vstream = next(
            s for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        )
        astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        width, height = int(vstream["width"]), int(vstream["height"])
    except (ValueError, KeyError, StopIteration, TypeError):
        return None
    if not math.isfinite(raw_dur) or raw_dur <= 0 or width <= 0 or height <= 0:
        return None
    dur = round(raw_dur, 2)
    if abs(_extract_rotation_degrees(vstream)) % 180 == 90:
        width, height = height, width
    divisor = math.gcd(width, height) or 1
    aspect_ratio = f"{width // divisor}:{height // divisor}"

    audio_status = "no_audio_stream"
    silence_note = "no audio stream"
    if astream is not None:
        if shutil.which("ffmpeg") is None:
            return None
        try:
            aud = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-v", "info", "-i", resolved, "-vn",
                    "-af", "volumedetect,silencedetect=noise=-40dB:d=0.4",
                    "-f", "null", "-",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if aud.returncode != 0:
            return None
        m_max = re.search(rf"max_volume:\s*({_FLOAT_RE})\s*dB", aud.stderr)
        m_mean = re.search(rf"mean_volume:\s*({_FLOAT_RE})\s*dB", aud.stderr)
        if not m_max or not m_mean:
            return None
        max_db = float(m_max.group(1))
        mean_db = float(m_mean.group(1))
        if not (math.isfinite(max_db) and math.isfinite(mean_db)):
            return None
        if max_db <= -60.0:
            audio_status = f"effectively_silent (max_volume={max_db} dB, mean_volume={mean_db} dB)"
            silence_note = "track is effectively silent throughout"
        else:
            audio_status = f"audio_present (max_volume={max_db} dB, mean_volume={mean_db} dB)"
            gaps = _parse_silence_gaps(aud.stderr)
            if gaps:
                sample = ", ".join(gaps[:5])
                silence_note = (
                    f"{len(gaps)} true-silence gap(s) <-40 dB detected (e.g., {sample}) "
                    "— continuous music bed is absent across these gaps"
                )
            else:
                silence_note = "no >0.4s silence gaps <-40 dB detected"

    return {
        "duration_s": dur,
        "width": width,
        "height": height,
        "aspect_ratio": aspect_ratio,
        "native_fps": vstream.get("r_frame_rate", "unknown"),
        "audio_status": audio_status,
        "silence_note": silence_note,
    }


def format_detailed_user_msg(
    facts: dict | None, applied_fps: float | None, prescan_reason: str = "disabled"
) -> str:
    """Build the detailed user message with authoritative ffprobe facts when present."""
    fps_label = f"{applied_fps} FPS" if applied_fps is not None else "model default FPS"
    if facts is not None:
        metadata_block = (
            "Authoritative measured file metadata (from ffprobe/ffmpeg — treat as ground truth):\n"
            f"- Exact duration: {facts['duration_s']:.2f} seconds\n"
            f"- Exact resolution: {facts['width']}x{facts['height']} "
            f"(exact aspect ratio: {facts['aspect_ratio']})\n"
            f"- Native frame rate: {facts['native_fps']}\n"
            f"- Audio track: {facts['audio_status']}\n"
            f"- Measured silence profile: {facts['silence_note']}\n\n"
        )
    elif prescan_reason == "no_ffmpeg":
        metadata_block = (
            "Measured ffprobe/ffmpeg metadata was unavailable (ffmpeg/ffprobe not installed); "
            "label any observed duration or aspect ratio as approximate.\n\n"
        )
    else:
        metadata_block = (
            "Measured ffprobe/ffmpeg metadata was disabled (--no-prescan) for this run; "
            "label any observed duration or aspect ratio as approximate.\n\n"
        )
    return DETAILED_USER_MSG_TEMPLATE.format(fps_label=fps_label, metadata_block=metadata_block)


def has_ffmpeg_tools() -> bool:
    return shutil.which("ffprobe") is not None and shutil.which("ffmpeg") is not None


class Client:
    """The few Gemini calls this script makes, over HTTPS with the standard library."""

    def __init__(self, api_key: str):
        self.files = SimpleNamespace(upload=self._upload, get=self._get, delete=self._delete)
        self.models = SimpleNamespace(generate_content=self._generate)
        self._key = api_key

    def _call(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None):
        request = urllib.request.Request(url, data=body, method=method,
                                         headers={"x-goog-api-key": self._key, **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                text = response.read().decode("utf-8")
                return response.headers, (json.loads(text) if text.strip() else {})
        except (urllib.error.URLError, OSError) as error:
            raise gemini_error(error) from None

    @staticmethod
    def _file(data: dict) -> SimpleNamespace:
        data = data.get("file", data)
        return SimpleNamespace(name=data["name"], uri=data.get("uri"),
                               mime_type=data.get("mimeType"), state=data.get("state", ""))

    def _upload(self, file: str) -> SimpleNamespace:
        path = Path(file)
        mime = mimetypes.guess_type(path.name)[0] or "video/mp4"
        content = path.read_bytes()
        headers, _ = self._call("POST", f"{API}/upload/v1beta/files",
                                json.dumps({"file": {"display_name": path.name}}).encode("utf-8"),
                                {"X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                                 "X-Goog-Upload-Header-Content-Length": str(len(content)),
                                 "X-Goog-Upload-Header-Content-Type": mime, "Content-Type": "application/json"})
        upload_url = headers.get("X-Goog-Upload-URL")
        if not upload_url:
            raise SystemExit("Gemini did not return an upload address.")
        _, data = self._call("POST", upload_url, content,
                             {"X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize",
                              "Content-Length": str(len(content))})
        return self._file(data)

    def _get(self, name: str) -> SimpleNamespace:
        return self._file(self._call("GET", f"{API}/v1beta/{name}")[1])

    def check(self) -> None:
        """Make the cheapest authenticated call, so a bad key fails here."""
        self._call("GET", f"{API}/v1beta/models?pageSize=1")

    def _delete(self, name: str) -> None:
        self._call("DELETE", f"{API}/v1beta/{name}")

    def _generate(self, model: str, contents: list, config: dict) -> SimpleNamespace:
        text_part, upload = contents
        file_part: dict = {"file_data": {"mime_type": upload.mime_type or "video/mp4", "file_uri": upload.uri}}
        if config.get("fps") is not None:
            file_part["video_metadata"] = {"fps": config["fps"]}
        body: dict = {
            "system_instruction": {"parts": [{"text": config["system_instruction"]}]},
            "contents": [{"role": "user", "parts": [{"text": text_part}, file_part]}],
        }
        resolution = config.get("media_resolution")
        if resolution and resolution in MEDIA_RESOLUTION_MAP:
            body["generation_config"] = {"media_resolution": MEDIA_RESOLUTION_MAP[resolution]}
        _, data = self._call("POST", f"{API}/v1beta/models/{model}:generateContent",
                             json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
        candidates = data.get("candidates") or []
        parts = (candidates[0].get("content") or {}).get("parts", []) if candidates else []
        return SimpleNamespace(text="".join(part.get("text", "") for part in parts),
                               candidates=[SimpleNamespace(finish_reason=c.get("finishReason")) for c in candidates])


def wait_for_active(client, upload, timeout_s: int = 240):
    """Poll an uploaded file until it's ACTIVE or FAILED."""
    started = time.monotonic()
    while True:
        if time.monotonic() - started > timeout_s:
            raise SystemExit(f"Gemini upload timeout (>{timeout_s}s)")
        current = client.files.get(name=upload.name)
        state = str(getattr(current, "state", "")).upper()
        if "ACTIVE" in state:
            return current
        if "FAILED" in state:
            raise SystemExit("Gemini upload state = FAILED")
        time.sleep(2)


def analyze(
    video_path: Path,
    output_path: Path,
    prompt_path: Path,
    model: str,
    plain_prompt: bool = False,
    mode: str = "quick",
    refresh: bool = False,
    reuse_root: Path | None = None,
    accept_review: str | None = None,
    register_capture: bool = False,
    fps: float | None = None,
    media_resolution: str | None = None,
    no_prescan: bool = False,
    no_storyboard: bool = False,
    ad_ids: list[str] | tuple[str, ...] | None = None,
) -> Path:
    if not video_path.is_file():
        raise SystemExit(f"Video not found: {video_path}")
    if not prompt_path.is_file():
        raise SystemExit(f"Prompt file not found: {prompt_path}")
    try:
        media_capture.protect(video_path, output_path, (prompt_path,))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    if mode not in ("quick", "detailed"):
        raise SystemExit(f"Unknown capture mode: {mode}")
    normalized_fps = normalize_fps(fps) if fps is not None else None
    video_prompt = prompt_path.read_text(encoding="utf-8")
    if not video_prompt.strip():
        raise SystemExit("Prompt is empty.")
    initial_media_hash = media_capture.sha(video_path)

    is_detailed = (not plain_prompt) and mode == "detailed"
    effective_resolution = (
        media_resolution
        if media_resolution is not None
        else ("high" if is_detailed else "default")
    )
    if effective_resolution not in MEDIA_RESOLUTION_CHOICES:
        raise ValueError(f"Unknown media resolution: {effective_resolution}")

    ffmpeg_available = has_ffmpeg_tools()
    prescan_requested = is_detailed and not no_prescan
    storyboard_requested = is_detailed and not no_storyboard
    prescan_enabled = prescan_requested and ffmpeg_available
    storyboard_enabled = storyboard_requested and ffmpeg_available

    storyboard_output = video_storyboard.storyboard_path_for(output_path) if storyboard_enabled else None
    if storyboard_output is not None:
        if storyboard_output.exists() and storyboard_output.is_dir():
            raise SystemExit(f"Storyboard output path is a directory: {storyboard_output}")
        protected_targets = (video_path, prompt_path, output_path, media_capture.metadata_path(output_path))
        if any(media_capture.same_file(storyboard_output, target) for target in protected_targets):
            raise SystemExit(
                "Storyboard output path must be separate from source video, prompt, capture, and review record."
            )

    system_instruction = video_prompt
    capture_mode = "custom" if plain_prompt else mode

    # Build static canonical contract instructions so offline --register-capture,
    # --accept-review, and lookup remain deterministic.
    if not is_detailed and normalized_fps is None and effective_resolution == "default":
        static_user_msg = "Analyze the attached video and return exactly the requested output."
        contract_instructions = json.dumps([system_instruction, static_user_msg], ensure_ascii=False)
    else:
        fps_setting = f"fixed:{normalized_fps}" if normalized_fps is not None else ("adaptive_v1" if is_detailed else "default")
        prescan_setting = (
            "ffprobe_silence_v1" if prescan_enabled
            else ("no_ffmpeg" if prescan_requested else "disabled")
        )
        storyboard_setting = (
            "storyboard_v1" if storyboard_enabled
            else ("no_ffmpeg" if storyboard_requested else "disabled")
        )
        contract_instructions = json.dumps(
            {
                "pipeline": DETAILED_PIPELINE_VERSION if is_detailed else "standard",
                "system_instruction": system_instruction,
                "user_msg_template": DETAILED_USER_MSG_TEMPLATE if is_detailed else "Analyze the attached video and return exactly the requested output.",
                "fps": fps_setting,
                "media_resolution": effective_resolution,
                "prescan": prescan_setting,
                "storyboard": storyboard_setting,
            },
            sort_keys=True,
            ensure_ascii=False,
        )

    capture_contract = media_capture.contract("video", capture_mode, model, contract_instructions)
    if register_capture:
        if accept_review is not None:
            raise ValueError("Register a pending capture before accepting its review.")
        try:
            existing = json.loads(media_capture.metadata_path(output_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and (existing.get("contract") != capture_contract
                                           or existing.get("media_sha256") != initial_media_hash):
            raise ValueError("This capture's record names a different video or capture settings "
                             "(mode, model, prompt, fps, media_resolution, prescan or storyboard); "
                             "register it only with those, or capture again.")
        media_capture.register(video_path, output_path, capture_contract, (prompt_path,), ad_ids=ad_ids)
        print(f"Pending review: {output_path}", flush=True)
        return output_path
    if accept_review is not None:
        media_capture.accept(video_path, output_path, capture_contract, accept_review, (prompt_path,), ad_ids=ad_ids)
        print(f"Reviewed for reuse: {output_path}", flush=True)
        return output_path
    if not refresh:
        match = media_capture.lookup(video_path, output_path, capture_contract, reuse_root, (prompt_path,))
        if match is not None:
            path, record = match
            canonical = media_capture.materialize(video_path, output_path, match, (prompt_path,))
            if ad_ids:
                media_capture.link_ad_ids(canonical, ad_ids)
                if path.resolve() != canonical.resolve():
                    media_capture.link_ad_ids(path, ad_ids)
            print(f"[{video_path.name}] REUSED — {canonical}; requested output: {output_path}; reviewed source: {record['source']} (record at {path})", flush=True)
            return canonical

    facts = None
    if (prescan_requested or storyboard_requested) and not ffmpeg_available:
        print(
            f"[{video_path.name}] ffmpeg/ffprobe not installed; continuing without metadata pre-scan or storyboard.",
            flush=True,
        )
    elif prescan_enabled:
        facts = probe_video_facts(video_path)
        if facts is None:
            raise SystemExit(
                "Detailed pre-scan failed (ffprobe/ffmpeg timed out or unreadable media). "
                "Check the video file, or pass --no-prescan explicitly."
            )

    applied_fps = (
        choose_detailed_fps(facts["duration_s"] if facts else None, normalized_fps)
        if (is_detailed or normalized_fps is not None)
        else None
    )

    storyboard_info = None
    staged_storyboard_dir: tempfile.TemporaryDirectory | None = None
    staged_storyboard_path: Path | None = None
    try:
        if storyboard_enabled and storyboard_output is not None:
            staged_storyboard_dir = tempfile.TemporaryDirectory(prefix="video_storyboard_")
            staged_storyboard_path = Path(staged_storyboard_dir.name) / storyboard_output.name
            try:
                storyboard_info = video_storyboard.build_storyboard(
                    video_path, staged_storyboard_path, facts=facts
                )
            except Exception as exc:
                raise SystemExit(
                    f"Detailed storyboard generation failed ({exc}). "
                    "Check ffmpeg/ffprobe or pass --no-storyboard explicitly."
                ) from exc

        if is_detailed:
            prescan_reason = "no_ffmpeg" if (prescan_requested and not ffmpeg_available) else "disabled"
            user_msg = format_detailed_user_msg(facts, applied_fps, prescan_reason=prescan_reason)
        else:
            user_msg = "Analyze the attached video and return exactly the requested output."

        client = Client(resolve_gemini_api_key())
        upload = None
        try:
            print(f"[{video_path.name}] Uploading to Gemini...", flush=True)
            upload = client.files.upload(file=str(video_path))
            upload = wait_for_active(client, upload)

            config: dict = {"system_instruction": system_instruction}
            if applied_fps is not None:
                config["fps"] = applied_fps
            if effective_resolution != "default":
                config["media_resolution"] = effective_resolution

            print(f"[{video_path.name}] Generating analysis (model={model})...", flush=True)
            response = client.models.generate_content(
                model=model,
                contents=[user_msg, upload],
                config=config,
            )
            text = getattr(response, "text", "") or ""
            if not text.strip():
                raise SystemExit("Gemini returned no capture text; previous output was preserved.")
            for candidate in getattr(response, "candidates", None) or []:
                reason = getattr(candidate, "finish_reason", None)
                if reason and str(getattr(reason, "name", reason)).split(".")[-1] != "STOP":
                    raise SystemExit(
                        "Gemini did not finish normally; previous output was preserved."
                    )

            output_path.parent.mkdir(parents=True, exist_ok=True)
            if media_capture.sha(video_path) != initial_media_hash:
                raise SystemExit("Source video changed during capture; previous output was preserved. Run again with the settled source.")
            settings_note = ""
            if is_detailed or applied_fps is not None or effective_resolution != "default":
                prescan_state = (
                    "applied" if facts is not None
                    else ("unavailable (no ffmpeg)" if (prescan_requested and not ffmpeg_available) else "disabled")
                )
                fps_text = f"{applied_fps} fps" if applied_fps is not None else "default fps"
                if storyboard_info is not None and storyboard_output is not None:
                    sb_note = (
                        f"; storyboard: {storyboard_output.name} "
                        f"({storyboard_info['frames']} frames, sha256: {storyboard_info['sha256']})"
                    )
                elif storyboard_requested and not ffmpeg_available:
                    sb_note = "; storyboard: unavailable (no ffmpeg)"
                elif is_detailed:
                    sb_note = "; storyboard: disabled"
                else:
                    sb_note = ""
                settings_note = (
                    f"; sampling: {fps_text}; media_resolution: {effective_resolution}; "
                    f"prescan: {prescan_state}{sb_note}"
                )
            content = (
                f"# Analysis: {video_path.name}\n\n"
                f"Capture mode: {capture_mode}; model: {model}{settings_note}. "
                f"Model output; not independently verified.\n\n{text}\n"
            )
            temporary_output = None
            temporary_storyboard = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", dir=output_path.parent,
                    prefix=".capture-", suffix=".tmp", delete=False,
                ) as handle:
                    temporary_output = Path(handle.name)
                    handle.write(content)
                if staged_storyboard_path is not None and storyboard_output is not None:
                    with tempfile.NamedTemporaryFile(
                        mode="wb", dir=storyboard_output.parent,
                        prefix=".storyboard-", suffix=".tmp", delete=False,
                    ) as sb_handle:
                        temporary_storyboard = Path(sb_handle.name)
                        sb_handle.write(staged_storyboard_path.read_bytes())
                # Invalidate an earlier approval before replacement, even if the text is identical.
                media_capture.register(video_path, output_path, capture_contract, (prompt_path,), content.encode("utf-8"),
                                       origin="generated", ad_ids=ad_ids)
                os.replace(temporary_output, output_path)
                temporary_output = None
                if temporary_storyboard is not None and storyboard_output is not None:
                    os.replace(temporary_storyboard, storyboard_output)
                    temporary_storyboard = None
            finally:
                if temporary_output is not None:
                    temporary_output.unlink(missing_ok=True)
                if temporary_storyboard is not None:
                    temporary_storyboard.unlink(missing_ok=True)
            sb_log = f" + storyboard {storyboard_output.name}" if (storyboard_info is not None and storyboard_output is not None) else ""
            print(
                f"[{video_path.name}] DONE — {len(text):,} chars written to {output_path}{sb_log}",
                flush=True,
            )
            return output_path
        finally:
            if upload is not None:
                try:
                    client.files.delete(name=upload.name)
                except (Exception, SystemExit):
                    pass
    finally:
        if staged_storyboard_dir is not None:
            staged_storyboard_dir.cleanup()


def setup() -> None:
    """Check everything video work needs, creating and opening the key file when the key is missing."""
    if sys.version_info < (3, 11):
        raise SystemExit(f"Python 3.11 or later is needed; this is {sys.version.split()[0]}.")
    Client(resolve_gemini_api_key()).check()
    print("Gemini key works.")
    if has_ffmpeg_tools():
        print("ffmpeg and ffprobe found.")
    else:
        print("ffmpeg not found. Video capture works without it; install ffmpeg "
              "('brew install ffmpeg' on macOS or 'winget install ffmpeg' on Windows) to unlock "
              "exact metadata pre-scan, storyboard sheets, frame zoom, and footage overlap checks.")
    print("Video analysis is ready.")


def default_output_path(video_path: Path, mode: str = "quick") -> Path:
    """Keep input extension and mode so distinct captures cannot collide."""
    return video_path.parent / "Analyses" / f"{video_path.name}.{mode}.md"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, nargs="?", help="Path to the video file")
    parser.add_argument("--setup", action="store_true",
                        help="Check the Gemini key (opening the key file if it's missing) and ffmpeg; no upload")
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Output md path (default: <video-dir>/Analyses/<filename>.<mode>.md)",
    )
    parser.add_argument(
        "--prompt",
        type=Path,
        help="Override the selected mode's prompt file",
    )
    parser.add_argument("--mode", choices=("quick", "detailed"), default="quick")
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Gemini model id (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--plain-prompt",
        action="store_true",
        help="Use the supplied prompt directly as the system instruction without detailed defaults",
    )
    parser.add_argument(
        "--fps",
        type=float,
        help="Override video sampling FPS (detailed defaults to adaptive 3.0/2.0/1.5 FPS by duration)",
    )
    parser.add_argument(
        "--media-resolution",
        choices=MEDIA_RESOLUTION_CHOICES,
        help="Override Gemini media_resolution (detailed defaults to high; quick defaults to default)",
    )
    parser.add_argument(
        "--no-prescan",
        action="store_true",
        help="Skip ffprobe/ffmpeg metadata and silence pre-scan in detailed mode",
    )
    parser.add_argument(
        "--no-storyboard",
        action="store_true",
        help="Skip deterministic timecoded storyboard JPEG generation in detailed mode",
    )
    parser.add_argument("--refresh", action="store_true", help="Recapture despite a reviewed match when source inspection shows a limitation")
    parser.add_argument("--reuse-root", type=Path, help="Also search this folder, which must contain the video, for reviewed captures of identical bytes")
    parser.add_argument("--ad-id", action="append", default=[], help="Platform ad ID(s) linked to this capture (repeatable or comma-separated); saved in .capture.json")
    offline_actions = parser.add_mutually_exclusive_group()
    offline_actions.add_argument("--register-capture", action="store_true", help="Bind an existing or corrected full capture to its known source and capture settings as pending; no API call")
    offline_actions.add_argument("--accept-review", metavar="NOTE", help="After source/coverage checks, accept the existing pending capture for reuse; no API call")
    offline_actions.add_argument(
        "--storyboard-only",
        action="store_true",
        help="Build only the deterministic timecoded storyboard JPEG locally via ffmpeg; no API call",
    )
    offline_actions.add_argument(
        "--extract-frames",
        metavar="TS1,TS2,...",
        help="Extract native-resolution PNG frames at comma-separated timestamps (e.g. 00:00.5,00:06.5,end) locally via ffmpeg into [output] directory (default: <video-dir>/Analyses/frames/); no API call",
    )
    args = parser.parse_args()
    if args.setup:
        setup()
        return
    if args.video is None:
        parser.error("give a video path, or --setup")

    video = args.video.expanduser().resolve()

    if args.storyboard_only:
        if not video.is_file():
            parser.exit(1, f"Cannot build storyboard: Video not found: {video}\n")
        protected_targets = [video]
        if args.output is not None:
            raw_out = args.output.expanduser().resolve()
            if raw_out.suffix.lower() in (".jpg", ".jpeg"):
                sb_out = raw_out
            else:
                sb_out = video_storyboard.storyboard_path_for(raw_out)
                protected_targets.extend([raw_out, media_capture.metadata_path(raw_out)])
        else:
            sb_out = video_storyboard.storyboard_path_for(default_output_path(video, "detailed")).resolve()
        if sb_out.exists() and sb_out.is_dir():
            parser.exit(1, f"Cannot build storyboard: output path is a directory: {sb_out}\n")
        if any(media_capture.same_file(sb_out, target) for target in protected_targets):
            parser.exit(1, "Cannot build storyboard: output path cannot overwrite source video, capture, or review record.\n")
        try:
            info = video_storyboard.build_storyboard(video, sb_out)
        except (OSError, ValueError, RuntimeError) as error:
            parser.exit(1, f"Cannot build storyboard: {error}\n")
        print(
            f"[{video.name}] STORYBOARD — {info['frames']} frames ({info['width']}x{info['height']}, "
            f"sha256: {info['sha256']}) written to {sb_out}",
            flush=True,
        )
        return

    if args.extract_frames is not None:
        if not video.is_file():
            parser.exit(1, f"Cannot extract frames: Video not found: {video}\n")
        tokens = [tok.strip() for tok in args.extract_frames.split(",") if tok.strip()]
        out_dir = (
            args.output.expanduser().resolve()
            if args.output is not None
            else (video.parent / "Analyses" / "frames").resolve()
        )
        try:
            written = video_storyboard.extract_zoom_frames(video, tokens, out_dir)
        except (OSError, ValueError, RuntimeError) as error:
            parser.exit(1, f"Cannot extract frames: {error}\n")
        for path in written:
            print(f"[{video.name}] FRAME — {path}", flush=True)
        return

    output = (
        args.output or default_output_path(video, "custom" if args.plain_prompt else args.mode)
    ).expanduser().resolve()
    prompt = (
        args.prompt or (QUICK_PROMPT_PATH if args.mode == "quick" else DEFAULT_PROMPT_PATH)
    ).expanduser().resolve()

    try:
        analyze(video, output, prompt, args.model, args.plain_prompt, args.mode,
                refresh=args.refresh, reuse_root=args.reuse_root, accept_review=args.accept_review,
                register_capture=args.register_capture, fps=args.fps,
                media_resolution=args.media_resolution, no_prescan=args.no_prescan,
                no_storyboard=args.no_storyboard, ad_ids=args.ad_id)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Cannot capture video: {error}\n")


if __name__ == "__main__":
    main()
