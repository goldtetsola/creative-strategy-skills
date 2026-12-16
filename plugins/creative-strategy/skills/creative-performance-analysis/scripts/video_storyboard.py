#!/usr/bin/env python3
"""Zero-dependency timecoded storyboard sheet and frame-zoom helpers (stdlib + ffmpeg)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

_FLOAT_RE = r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
_EOF_WINDOWS = ("-0.25", "-1.5", "-5.0")

# Compact 5x7 uppercase/numeric bitmap font for pixel-crisp headers without Pillow/freetype.
_FONT_5X7: dict[str, tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "_": ("00000", "00000", "00000", "00000", "00000", "00000", "11111"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "[": ("01110", "01000", "01000", "01000", "01000", "01000", "01110"),
    "]": ("01110", "00010", "00010", "00010", "00010", "00010", "01110"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "|": ("00100", "00100", "00100", "00100", "00100", "00100", "00100"),
    "=": ("00000", "00000", "11111", "00000", "11111", "00000", "00000"),
    "%": ("11001", "11010", "00010", "00100", "01000", "01011", "10011"),
    "#": ("01010", "11111", "01010", "01010", "11111", "01010", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    ",": ("00000", "00000", "00000", "00000", "00100", "00100", "01000"),
    "?": ("01110", "10001", "00001", "00110", "00100", "00000", "00100"),
}


def storyboard_path_for(capture_output: Path) -> Path:
    """Return the companion storyboard path for a capture markdown path."""
    stem = capture_output.stem if capture_output.suffix else capture_output.name
    return capture_output.with_name(f"{stem}.storyboard.jpg")


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS.t (or HH:MM:SS.t for >= 1 hour)."""
    clamped = max(0.0, float(seconds))
    total_tenths = int(round(clamped * 10))
    tenths = total_tenths % 10
    total_sec = total_tenths // 10
    mins, sec = divmod(total_sec, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{sec:02d}.{tenths}"
    return f"{mins:02d}:{sec:02d}.{tenths}"


def format_timestamp_slug(seconds: float) -> str:
    """Format seconds into a filename-safe slug (MMmSS.ts or HHhMMmSS.ts)."""
    formatted = format_timestamp(seconds)
    parts = formatted.split(":")
    if len(parts) == 3:
        return f"{parts[0]}h{parts[1]}m{parts[2]}s"
    return f"{parts[0]}m{parts[1]}s"


def parse_timestamp_token(token: str, duration_s: float) -> tuple[float, bool]:
    """Parse a timestamp string ('end', seconds, MM:SS.t, or HH:MM:SS.t).

    Returns (seconds, is_end).
    """
    raw = token.strip()
    if not raw:
        raise ValueError("Empty timestamp.")
    if raw.lower() in ("end", "last", "final"):
        return (max(0.0, duration_s), True)
    parts = raw.split(":")
    try:
        if len(parts) == 1:
            sec = float(parts[0])
            if not math.isfinite(sec) or sec < 0:
                raise ValueError
        elif len(parts) == 2:
            if parts[0].strip().startswith("-") or parts[1].strip().startswith("-"):
                raise ValueError
            mins = int(parts[0])
            secs = float(parts[1])
            if mins < 0 or not math.isfinite(secs) or secs < 0 or secs >= 60:
                raise ValueError
            sec = mins * 60 + secs
        elif len(parts) == 3:
            if any(p.strip().startswith("-") for p in parts):
                raise ValueError
            hours = int(parts[0])
            mins = int(parts[1])
            secs = float(parts[2])
            if hours < 0 or mins < 0 or mins >= 60 or not math.isfinite(secs) or secs < 0 or secs >= 60:
                raise ValueError
            sec = hours * 3600 + mins * 60 + secs
        else:
            raise ValueError
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp: {raw!r}") from exc
    if duration_s > 0 and sec > duration_s + 0.25:
        raise ValueError(
            f"Timestamp {raw!r} ({sec:.2f}s) exceeds video duration ({duration_s:.2f}s)."
        )
    return (min(sec, max(0.0, duration_s)), False)


def _extract_rotation_degrees(vstream: dict) -> int:
    for item in vstream.get("side_data_list") or []:
        if isinstance(item, dict) and item.get("rotation") is not None:
            try:
                return int(round(float(item["rotation"])))
            except (ValueError, TypeError):
                continue
    tags = vstream.get("tags") or {}
    if isinstance(tags, dict) and tags.get("rotate") is not None:
        try:
            return int(round(float(tags["rotate"])))
        except (ValueError, TypeError):
            pass
    return 0


def probe_video_geometry(video_path: Path) -> dict:
    """Read authoritative duration and display-rotated width/height via ffprobe."""
    if shutil.which("ffprobe") is None:
        raise RuntimeError("ffprobe is not installed.")
    resolved = str(video_path.resolve())
    try:
        proc = subprocess.run(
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
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"ffprobe failed: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError("ffprobe returned a non-zero status.")
    try:
        info = json.loads(proc.stdout)
        duration = float((info.get("format") or {})["duration"])
        streams = info.get("streams") or []
        vstream = next(
            s for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        )
        width, height = int(vstream["width"]), int(vstream["height"])
    except (ValueError, KeyError, StopIteration, TypeError) as exc:
        raise RuntimeError("ffprobe returned unreadable video metadata.") from exc
    if not math.isfinite(duration) or duration <= 0 or width <= 0 or height <= 0:
        raise RuntimeError("Invalid video duration or dimensions from ffprobe.")
    if abs(_extract_rotation_degrees(vstream)) % 180 == 90:
        width, height = height, width
    divisor = math.gcd(width, height) or 1
    return {
        "duration_s": max(0.01, round(duration, 2)),
        "width": width,
        "height": height,
        "aspect_ratio": f"{width // divisor}:{height // divisor}",
    }


def detect_scene_changes(video_path: Path, threshold: float = 0.22) -> list[tuple[float, float]]:
    """Detect native-FPS scene-change timestamps and scores via ffmpeg."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed.")
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path.resolve()),
        "-map",
        "0:V:0",
        "-an",
        "-vf",
        f"select='gt(scene,{threshold})',metadata=print:file=-",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"ffmpeg scene detection failed: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg scene detection returned a non-zero status.")
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    events: list[tuple[float, float]] = []
    cur_pts: float | None = None
    pts_re = re.compile(rf"pts_time:({_FLOAT_RE})")
    score_re = re.compile(rf"lavfi\.scene_score=({_FLOAT_RE})")
    for line in combined.splitlines():
        if m_pts := pts_re.search(line):
            cur_pts = float(m_pts.group(1))
        if (m_score := score_re.search(line)) and cur_pts is not None:
            events.append((max(0.0, cur_pts), float(m_score.group(1))))
            cur_pts = None
    return events


def select_storyboard_timestamps(
    duration_s: float,
    scene_events: list[tuple[float, float]],
    max_tiles: int = 20,
) -> list[tuple[float, str]]:
    """Deterministic hybrid frame selection:
    1. Opening frame (0.0s) and exact true final frame (END)
    2. Dense 0-3s hook zone (hook scene cuts + fixed anchors)
    3. Top native-FPS scene-change peaks in the body (+0.08s to avoid cut blur)
    4. Largest-gap midpoint fill so static talking heads/pans stay covered
    """
    if duration_s <= 0 or max_tiles < 1:
        return []
    if max_tiles == 1:
        return [(0.0, "OPEN")]

    selected: list[tuple[float, str]] = [(0.0, "OPEN")]

    def too_close(ts: float, min_gap: float) -> bool:
        return any(abs(ts - existing_ts) < min_gap for existing_ts, _ in selected)

    end_ts = max(0.0, duration_s - 0.05)
    if duration_s > 0.35:
        selected.append((end_ts, "END"))

    # Dense 0-3s hook zone
    hook_scenes = sorted(
        (ev for ev in scene_events if 0.2 <= ev[0] <= 3.0),
        key=lambda ev: -ev[1],
    )
    for ts, _score in hook_scenes[:3]:
        if len(selected) >= max_tiles:
            break
        candidate = min(end_ts, ts + 0.06)
        if not too_close(candidate, 0.35):
            selected.append((candidate, "HOOK-CUT"))

    for anchor in (0.5, 1.0, 1.8, 2.8):
        if len(selected) >= max_tiles:
            break
        if anchor < duration_s - 0.3 and not too_close(anchor, 0.42):
            selected.append((anchor, "HOOK"))

    # Top body scene-change peaks, reserving 2 slots for gap fills on longer videos
    reserve = 2 if max_tiles - len(selected) > 4 else 0
    scene_slots = max(0, max_tiles - len(selected) - reserve)
    body_scenes = sorted(
        (ev for ev in scene_events if 3.0 < ev[0] < end_ts - 0.3),
        key=lambda ev: -ev[1],
    )
    min_scene_gap = max(0.55, (duration_s / max_tiles) * 0.45)
    added = 0
    for ts, _score in body_scenes:
        if added >= scene_slots:
            break
        candidate = min(end_ts - 0.1, ts + 0.08)
        if not too_close(candidate, min_scene_gap):
            selected.append((candidate, "CUT"))
            added += 1

    # Largest-gap midpoint fill
    min_fill_gap = max(1.6, (duration_s / max_tiles) * 0.85)
    while len(selected) < max_tiles:
        selected.sort(key=lambda item: item[0])
        largest_gap = 0.0
        best_mid: float | None = None
        for idx in range(len(selected) - 1):
            gap = selected[idx + 1][0] - selected[idx][0]
            if gap > largest_gap:
                largest_gap = gap
                best_mid = (selected[idx][0] + selected[idx + 1][0]) / 2.0
        if best_mid is None or largest_gap < min_fill_gap:
            break
        selected.append((best_mid, "BEAT"))

    selected.sort(key=lambda item: item[0])
    return selected[:max_tiles]


def _run_rgb_ffmpeg(cmd: list[str], expected_len: int, take_last: bool) -> bytes | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    raw = proc.stdout or b""
    if proc.returncode != 0 or len(raw) < expected_len:
        return None
    if take_last:
        frame_count = len(raw) // expected_len
        start = (frame_count - 1) * expected_len
        return raw[start:start + expected_len]
    return raw[:expected_len]


def _extract_rgb_frame(
    video_path: Path,
    ts: float,
    tile_w: int,
    tile_h: int,
    is_end: bool = False,
    duration_s: float = 0.0,
) -> bytes | None:
    """Decode one display-oriented RGB24 tile via ffmpeg without temporary files."""
    resolved = str(video_path.resolve())
    expected_len = tile_w * tile_h * 3
    scale_filter = f"scale={tile_w}:{tile_h}:flags=lanczos"

    def try_eof_ladder() -> bytes | None:
        # Escalate EOF seek window so 1-FPS slideshows, held VFR cards, and trailing-audio MP4s
        # all reliably yield the true last decodable video frame.
        for window in _EOF_WINDOWS:
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-sseof", window, "-i", resolved,
                "-map", "0:V:0", "-an", "-vf", scale_filter,
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            ]
            rgb = _run_rgb_ffmpeg(cmd, expected_len, take_last=True)
            if rgb is not None:
                return rgb
        # Final fallback: decode first frame for ultra-short/single-frame streams.
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-ss", "0.000", "-i", resolved,
            "-map", "0:V:0", "-an", "-frames:v", "1", "-vf", scale_filter,
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ]
        return _run_rgb_ffmpeg(cmd, expected_len, take_last=False)

    if is_end:
        return try_eof_ladder()

    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", f"{ts:.3f}", "-i", resolved,
        "-map", "0:V:0", "-an", "-frames:v", "1", "-vf", scale_filter,
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    rgb = _run_rgb_ffmpeg(cmd, expected_len, take_last=False)
    if rgb is None and duration_s > 0 and ts >= max(0.0, duration_s - 0.5):
        return try_eof_ladder()
    return rgb


class _RGBCanvas:
    """Minimal pure-stdlib RGB24 image buffer for storyboard rendering."""

    def __init__(self, width: int, height: int, bg: tuple[int, int, int] = (18, 18, 22)):
        self.width = width
        self.height = height
        self.data = bytearray(bytes(bg) * (width * height))

    def fill_rect(self, x: int, y: int, w: int, h: int, color: tuple[int, int, int]) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        row_bytes = bytes(color) * (x1 - x0)
        stride = self.width * 3
        for row in range(y0, y1):
            off = row * stride + x0 * 3
            self.data[off:off + len(row_bytes)] = row_bytes

    def blit_rgb(self, x: int, y: int, w: int, h: int, rgb: bytes) -> None:
        if len(rgb) != w * h * 3:
            raise ValueError("RGB buffer size mismatch.")
        stride = self.width * 3
        src_stride = w * 3
        for row in range(h):
            dy = y + row
            if dy < 0 or dy >= self.height:
                continue
            dst_off = dy * stride + x * 3
            src_off = row * src_stride
            self.data[dst_off:dst_off + src_stride] = rgb[src_off:src_off + src_stride]

    def blend_pixel(self, x: int, y: int, color: tuple[int, int, int], alpha: float) -> None:
        if x < 0 or x >= self.width or y < 0 or y >= self.height:
            return
        off = (y * self.width + x) * 3
        inv = 1.0 - alpha
        self.data[off] = int(self.data[off] * inv + color[0] * alpha)
        self.data[off + 1] = int(self.data[off + 1] * inv + color[1] * alpha)
        self.data[off + 2] = int(self.data[off + 2] * inv + color[2] * alpha)

    def draw_dashed_hline(
        self, x0: int, x1: int, y: int, color: tuple[int, int, int], alpha: float = 0.45, dash: int = 6, gap: int = 6
    ) -> None:
        period = dash + gap
        for x in range(x0, x1):
            if ((x - x0) % period) < dash:
                self.blend_pixel(x, y, color, alpha)

    def draw_dashed_vline(
        self, x: int, y0: int, y1: int, color: tuple[int, int, int], alpha: float = 0.45, dash: int = 6, gap: int = 6
    ) -> None:
        period = dash + gap
        for y in range(y0, y1):
            if ((y - y0) % period) < dash:
                self.blend_pixel(x, y, color, alpha)

    def draw_text(
        self, x: int, y: int, text: str, color: tuple[int, int, int], scale: int = 2
    ) -> None:
        cursor_x = x
        for ch in text.upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7["?"])
            for gy, bits in enumerate(glyph):
                for gx, bit in enumerate(bits):
                    if bit == "1":
                        self.fill_rect(
                            cursor_x + gx * scale,
                            y + gy * scale,
                            scale,
                            scale,
                            color,
                        )
            cursor_x += 6 * scale

    def to_ppm_bytes(self) -> bytes:
        header = f"P6\n{self.width} {self.height}\n255\n".encode("ascii")
        return header + bytes(self.data)


def encode_canvas_to_jpeg(canvas: _RGBCanvas, output_path: Path) -> None:
    """Encode an RGB canvas to JPEG via ffmpeg atomically."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            dir=output_path.parent, prefix=".storyboard-", suffix=".jpg"
        )
        os.close(fd)
        tmp_path = Path(raw_tmp)
        proc = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "image2pipe", "-vcodec", "ppm", "-i", "pipe:0",
                "-q:v", "4", str(tmp_path),
            ],
            input=canvas.to_ppm_bytes(),
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise RuntimeError("ffmpeg failed to encode storyboard JPEG.")
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def build_storyboard(
    video_path: Path,
    output_path: Path,
    facts: dict | None = None,
    max_tiles: int = 20,
) -> dict:
    """Build a deterministic timecoded storyboard JPEG for a video.

    Fails fast on scene-detection or frame-extraction failure rather than writing
    blank tiles or mismatched counts. Writes atomically to output_path.
    """
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed.")
    geom = (
        facts
        if (facts and all(k in facts for k in ("duration_s", "width", "height", "aspect_ratio")))
        else probe_video_geometry(video_path)
    )
    duration_s = float(geom["duration_s"])
    vid_w, vid_h = int(geom["width"]), int(geom["height"])
    aspect = vid_w / vid_h
    is_vertical_9_16 = aspect < 0.65

    scene_events = detect_scene_changes(video_path, threshold=0.22)
    picks = select_storyboard_timestamps(duration_s, scene_events, max_tiles=max_tiles)
    if not picks:
        raise RuntimeError("Could not select storyboard timestamps for video.")

    cols = min(len(picks), 5 if len(picks) > 16 else 4)
    rows = math.ceil(len(picks) / cols)
    tile_w = 320 if cols == 5 else 360
    tile_h = max(80, min(800, int(round(tile_w / aspect))))
    # Keep even dimensions for clean scaling/encoding.
    tile_w = tile_w - (tile_w % 2)
    tile_h = tile_h - (tile_h % 2)

    # Extract all frames upfront so any decode failure fails fast with zero blank holes.
    decoded_frames: list[tuple[float, str, bytes]] = []
    for ts, tag in picks:
        rgb = _extract_rgb_frame(
            video_path, ts, tile_w, tile_h, is_end=(tag == "END"), duration_s=duration_s
        )
        if rgb is None:
            raise RuntimeError(
                f"ffmpeg failed to extract storyboard frame at {format_timestamp(ts)} [{tag}]."
            )
        decoded_frames.append((ts, tag, rgb))

    header_h = 26
    pad = 8
    banner_h = 36

    sheet_w = pad + cols * (tile_w + pad)
    sheet_h = banner_h + pad + rows * (tile_h + header_h + pad)
    canvas = _RGBCanvas(sheet_w, sheet_h, bg=(18, 18, 22))

    safe_note = " | DASHED=9:16 REELS SAFE ZONE" if is_vertical_9_16 else ""
    banner_txt = (
        f"STORYBOARD | {video_path.name} | {duration_s:.1f}S | "
        f"{vid_w}X{vid_h} ({geom['aspect_ratio']}) | "
        f"{len(decoded_frames)} FRAMES ({len(scene_events)} CUTS){safe_note}"
    )
    max_banner_chars = max(10, (sheet_w - 2 * pad) // 12)
    canvas.draw_text(pad, 11, banner_txt[:max_banner_chars], (235, 235, 240), scale=2)

    for idx, (ts, tag, rgb) in enumerate(decoded_frames):
        row_idx = idx // cols
        col_idx = idx % cols
        x0 = pad + col_idx * (tile_w + pad)
        y0 = banner_h + pad + row_idx * (tile_h + header_h + pad)

        if tag == "OPEN" or tag.startswith("HOOK"):
            label_color = (255, 195, 70)
        elif tag == "END":
            label_color = (110, 225, 175)
        else:
            label_color = (180, 200, 230)

        canvas.fill_rect(x0, y0, tile_w, header_h, (32, 34, 42))
        label = f"F{idx + 1:02d} {format_timestamp(ts)} [{tag}]"
        max_label_chars = max(1, (tile_w - 12) // 12)
        canvas.draw_text(x0 + 6, y0 + 6, label[:max_label_chars], label_color, scale=2)
        canvas.blit_rgb(x0, y0 + header_h, tile_w, tile_h, rgb)

        if is_vertical_9_16:
            fy = y0 + header_h
            top_y = fy + int(tile_h * 0.14)
            bot_y = fy + int(tile_h * 0.75)
            right_x = x0 + int(tile_w * 0.85)
            guide = (0, 220, 255)
            canvas.draw_dashed_hline(x0, x0 + tile_w, top_y, guide)
            canvas.draw_dashed_hline(x0, x0 + tile_w, bot_y, guide)
            canvas.draw_dashed_vline(right_x, top_y, bot_y, guide)

    encode_canvas_to_jpeg(canvas, output_path)
    digest = hashlib.sha256(output_path.read_bytes()).hexdigest()
    return {
        "path": output_path,
        "frames": len(decoded_frames),
        "scene_peaks": len(scene_events),
        "width": sheet_w,
        "height": sheet_h,
        "sha256": digest,
        "safe_zone_guides": is_vertical_9_16,
    }


def _extract_png_eof(resolved_video: str, tmp_path: Path) -> bool:
    """Extract the true final decodable frame to PNG across escalating EOF windows."""
    for window in _EOF_WINDOWS:
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-sseof", window, "-i", resolved_video,
            "-map", "0:V:0", "-an", "-update", "1", str(tmp_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
        if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
            return True
    fallback = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", "0.000", "-i", resolved_video,
        "-map", "0:V:0", "-an", "-frames:v", "1", str(tmp_path),
    ]
    proc = subprocess.run(fallback, capture_output=True, timeout=30)
    return proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0


def extract_zoom_frames(
    video_path: Path,
    timestamp_tokens: list[str],
    output_dir: Path,
    facts: dict | None = None,
) -> list[Path]:
    """Extract full native-resolution PNG frames for exact on-demand visual checks."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed.")
    if not timestamp_tokens:
        raise ValueError("Provide at least one timestamp for --extract-frames.")
    geom = facts if (facts and "duration_s" in facts) else probe_video_geometry(video_path)
    duration_s = float(geom["duration_s"])
    parsed = [parse_timestamp_token(tok, duration_s) for tok in timestamp_tokens]

    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_video = video_path.resolve()
    written: list[Path] = []

    for idx, (sec, is_end) in enumerate(parsed, start=1):
        ts_slug = "end" if is_end else format_timestamp_slug(sec)
        dest = output_dir / f"{video_path.name}.frame-{idx:02d}-{ts_slug}.png"
        if dest.resolve() == resolved_video or (dest.exists() and dest.samefile(resolved_video)):
            raise ValueError("Extracted frame path cannot overwrite source video.")
        tmp_path: Path | None = None
        try:
            fd, raw_tmp = tempfile.mkstemp(dir=output_dir, prefix=".zoom-frame-", suffix=".png")
            os.close(fd)
            tmp_path = Path(raw_tmp)
            ok = False
            if is_end:
                ok = _extract_png_eof(str(resolved_video), tmp_path)
            else:
                cmd = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", f"{sec:.3f}", "-i", str(resolved_video),
                    "-map", "0:V:0", "-an", "-frames:v", "1", str(tmp_path),
                ]
                proc = subprocess.run(cmd, capture_output=True, timeout=30)
                ok = proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0
                if not ok and duration_s > 0 and sec >= max(0.0, duration_s - 0.5):
                    # Handle rounded/near-EOF timestamps (e.g. printed storyboard [END] labels).
                    ok = _extract_png_eof(str(resolved_video), tmp_path)
            if not ok:
                label = "end frame" if is_end else f"frame at {format_timestamp(sec)}"
                raise RuntimeError(f"Could not extract {label} from {video_path.name}.")
            os.replace(tmp_path, dest)
            tmp_path = None
            written.append(dest)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    return written
