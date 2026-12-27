"""Video probing, timestamp calculation, and frame-accurate clip exporting."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Callable

from backend.ffmpeg_locator import ensure_ffmpeg_paths

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ILLEGAL_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 datetime string (Z, +HH:MM, +HHMM, fractional seconds)."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    # Normalize space separator or trailing Z
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"

    # Normalize +HHMM / -HHMM to +HH:MM / -HH:MM for Python 3.11+ fromisoformat safety
    tz_match = re.search(r"([+-]\d{2})(\d{2})$", text)
    if tz_match:
        text = text[: tz_match.start()] + f"{tz_match.group(1)}:{tz_match.group(2)}"

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                dt = None
        if dt is None:
            return None

    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def format_iso_local_ms(dt: datetime) -> str:
    """Format datetime preserving its timezone with millisecond precision."""
    if dt.tzinfo is None:
        dt = dt.astimezone()
    ms = dt.microsecond // 1000
    offset = dt.utcoffset()
    if offset == timedelta(0):
        tz_str = "+00:00"
    else:
        total_minutes = int(offset.total_seconds() // 60)
        sign = "+" if total_minutes >= 0 else "-"
        total_minutes = abs(total_minutes)
        tz_str = f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"
    return f"{dt:%Y-%m-%dT%H:%M:%S}.{ms:03d}{tz_str}"


def compute_shifted_timestamp(
    base_iso: str, offset_seconds: float
) -> tuple[str, str]:
    """Return (utc_iso_us, local_iso_ms) shifted forward by offset_seconds."""
    base_dt = parse_iso_datetime(base_iso)
    if base_dt is None:
        base_dt = datetime.now().astimezone()

    shifted_local = base_dt + timedelta(seconds=offset_seconds)
    shifted_utc = shifted_local.astimezone(timezone.utc)
    utc_str = shifted_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    local_str = format_iso_local_ms(shifted_local)
    return utc_str, local_str


def _get_tag_ci(tags: dict | None, key: str) -> str | None:
    if not tags:
        return None
    target = key.lower()
    for k, v in tags.items():
        if str(k).lower() == target and v:
            return str(v)
    return None


def _parse_fps(rate_str: str | None) -> tuple[float, str]:
    if not rate_str or rate_str == "0/0":
        return 30.0, "30"
    try:
        frac = Fraction(rate_str)
        if frac <= 0:
            return 30.0, "30"
        return float(frac), f"{frac.numerator}/{frac.denominator}"
    except (ValueError, ZeroDivisionError):
        return 30.0, "30"


def probe_video(file_path: str) -> dict:
    """Inspect video metadata, frame rate, frame count, and original start time."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"動画ファイルが見つかりません: {file_path}")

    _, ffprobe_path = ensure_ffmpeg_paths()
    cmd = [
        ffprobe_path,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_CREATION_FLAGS,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe での動画解析に失敗しました: {proc.stderr.strip()}")

    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_stream = next(
        (s for s in streams if s.get("codec_type") == "video"), None
    )
    if video_stream is None:
        raise ValueError("動画ストリームが見つかりません。")

    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    raw_rate = video_stream.get("r_frame_rate")
    if not raw_rate or raw_rate == "0/0":
        raw_rate = video_stream.get("avg_frame_rate")
    fps, fps_str = _parse_fps(raw_rate)

    duration = 0.0
    for cand in (video_stream.get("duration"), fmt.get("duration")):
        if cand is not None:
            try:
                val = float(cand)
                if val > 0:
                    duration = val
                    break
            except (TypeError, ValueError):
                pass

    total_frames = 0
    nb_frames = video_stream.get("nb_frames")
    if nb_frames is not None:
        try:
            total_frames = int(nb_frames)
        except (TypeError, ValueError):
            total_frames = 0

    if total_frames <= 0 and duration > 0:
        total_frames = max(1, round(duration * fps))
    elif duration <= 0 and total_frames > 0:
        duration = total_frames / fps

    fmt_tags = fmt.get("tags") or {}
    vid_tags = video_stream.get("tags") or {}

    raw_start = (
        _get_tag_ci(fmt_tags, "com.apple.quicktime.creationdate")
        or _get_tag_ci(fmt_tags, "creation_time")
        or _get_tag_ci(vid_tags, "creation_time")
    )
    start_dt = parse_iso_datetime(raw_start)
    if start_dt is not None:
        start_time_source = "metadata"
        # If tag was UTC (Z), convert to local timezone for intuitive display
        # while preserving the exact instant in time.
        if raw_start and raw_start.strip().upper().endswith("Z"):
            start_dt = start_dt.astimezone()
    else:
        mtime = os.path.getmtime(path)
        start_dt = datetime.fromtimestamp(mtime).astimezone()
        start_time_source = "mtime"

    pix_fmt = str(video_stream.get("pix_fmt") or "")
    color_range = str(video_stream.get("color_range") or "")
    if not color_range and pix_fmt.startswith("yuvj"):
        color_range = "pc"

    return {
        "file_path": str(path.resolve()),
        "file_name": path.name,
        "file_size": path.stat().st_size,
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": fps,
        "fps_str": fps_str,
        "duration": duration,
        "total_frames": total_frames,
        "has_audio": has_audio,
        "codec_name": str(video_stream.get("codec_name") or ""),
        "pix_fmt": pix_fmt,
        "color_range": color_range,
        "color_space": str(video_stream.get("color_space") or ""),
        "color_primaries": str(video_stream.get("color_primaries") or ""),
        "color_transfer": str(video_stream.get("color_transfer") or ""),
        "start_time_iso": format_iso_local_ms(start_dt),
        "start_time_source": start_time_source,
    }


def resolve_unique_output_path(
    output_dir: str, clip_name: str, reserved: set[str] | None = None
) -> str:
    """Sanitize clip_name and return a non-colliding .mp4 path in output_dir."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = _ILLEGAL_WIN_CHARS.sub("_", (clip_name or "").strip())
    if stem.lower().endswith(".mp4"):
        stem = stem[:-4]
    stem = stem.strip(" .")
    if not stem:
        stem = "clip"

    candidate = out_dir / f"{stem}.mp4"
    key = str(candidate).lower()
    if not candidate.exists() and (reserved is None or key not in reserved):
        if reserved is not None:
            reserved.add(key)
        return str(candidate)

    suffix = 1
    while True:
        candidate = out_dir / f"{stem}_{suffix}.mp4"
        key = str(candidate).lower()
        if not candidate.exists() and (reserved is None or key not in reserved):
            if reserved is not None:
                reserved.add(key)
            return str(candidate)
        suffix += 1


def export_clip(
    input_path: str,
    output_dir: str,
    clip_name: str,
    start_frame: int,
    end_frame: int,
    fps: float,
    base_start_iso: str,
    has_audio: bool,
    fps_str: str | None = None,
    color_info: dict[str, str] | None = None,
    threads: int | None = None,
    output_path: str | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> dict:
    """Export an exact frame range [start_frame, end_frame] with lab-grade precision."""
    if start_frame < 0 or end_frame < start_frame:
        raise ValueError(
            f"無効なフレーム範囲です: start_frame={start_frame}, end_frame={end_frame}"
        )
    if fps <= 0:
        raise ValueError(f"無効なFPSです: {fps}")

    ffmpeg_path, _ = ensure_ffmpeg_paths()
    final_output_path = output_path or resolve_unique_output_path(output_dir, clip_name)

    frame_count = end_frame - start_frame + 1
    rate_frac = Fraction(fps_str) if fps_str else Fraction(fps).limit_denominator(1_000_000)
    if rate_frac <= 0:
        rate_frac = Fraction(fps).limit_denominator(1_000_000)
    rate_arg = f"{rate_frac.numerator}/{rate_frac.denominator}"

    start_frac = Fraction(start_frame, 1) / rate_frac
    dur_frac = Fraction(frame_count, 1) / rate_frac
    start_sec = float(start_frac)
    duration_sec = float(dur_frac)

    utc_creation_time, local_creation_date = compute_shifted_timestamp(
        base_start_iso, start_sec
    )

    # 2-stage hybrid seek: fast coarse seek 2s before target, then exact decoded trim
    cmd = [ffmpeg_path, "-y"]
    if start_sec > 2.5:
        coarse_sec = start_sec - 2.0
        fine_sec = 2.0
        cmd.extend(["-ss", f"{coarse_sec:.6f}", "-i", input_path, "-ss", f"{fine_sec:.6f}"])
    else:
        cmd.extend(["-i", input_path])
        if start_frame > 0:
            cmd.extend(["-ss", f"{start_sec:.6f}"])

    cmd.extend(["-map", "0:v:0"])
    if has_audio:
        cmd.extend(["-map", "0:a:0?"])

    c_info = color_info or {}
    c_pix = str(c_info.get("pix_fmt") or "")
    c_range = str(c_info.get("color_range") or "")
    c_space = str(c_info.get("color_space") or "")
    c_prim = str(c_info.get("color_primaries") or "")
    c_trc = str(c_info.get("color_transfer") or "")

    is_full_range = c_range == "pc" or c_pix.startswith("yuvj")
    if is_full_range:
        cmd.extend(["-vf", "scale=in_range=full:out_range=full"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-crf",
            "15",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "cfr",
            "-r",
            rate_arg,
            "-frames:v",
            str(frame_count),
        ]
    )
    if threads is not None and threads > 0:
        cmd.extend(["-threads", str(int(threads))])

    if is_full_range:
        cmd.extend(["-color_range", "pc"])
    elif c_range == "tv":
        cmd.extend(["-color_range", "tv"])
    if c_space and c_space != "unknown":
        cmd.extend(["-colorspace", c_space])
    if c_prim and c_prim != "unknown":
        cmd.extend(["-color_primaries", c_prim])
    if c_trc and c_trc != "unknown":
        cmd.extend(["-color_trc", c_trc])

    if has_audio:
        cmd.extend(
            [
                "-c:a",
                "flac",
                "-af",
                "asetpts=PTS-STARTPTS",
                "-t",
                f"{duration_sec:.6f}",
            ]
        )

    cmd.extend(
        [
            "-map_metadata",
            "0",
            "-movflags",
            "+faststart+use_metadata_tags",
            "-metadata",
            f"creation_time={utc_creation_time}",
            "-metadata",
            f"com.apple.quicktime.creationdate={local_creation_date}",
            "-metadata:s:v:0",
            f"creation_time={utc_creation_time}",
        ]
    )
    if has_audio:
        cmd.extend(["-metadata:s:a:0", f"creation_time={utc_creation_time}"])

    cmd.extend(["-progress", "pipe:1", "-nostats", "-loglevel", "error", final_output_path])

    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_CREATION_FLAGS,
    ) as proc:
        total_us = max(1, int(duration_sec * 1_000_000))
        if proc.stdout is not None:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_us="):
                    try:
                        out_us = int(line.split("=", 1)[1])
                        if on_progress is not None:
                            on_progress(min(0.99, max(0.0, out_us / total_us)))
                    except ValueError:
                        pass
                elif line == "progress=end" and on_progress is not None:
                    on_progress(1.0)

        stderr_text = proc.stderr.read() if proc.stderr is not None else ""
        returncode = proc.wait()
        if returncode != 0:
            raise RuntimeError(
                f"ffmpeg 出力エラー (code={returncode}): {stderr_text.strip()}"
            )

    if on_progress is not None:
        on_progress(1.0)

    return {
        "ok": True,
        "output_path": final_output_path,
        "output_name": Path(final_output_path).name,
        "frame_count": frame_count,
        "creation_time": utc_creation_time,
        "creation_date_local": local_creation_date,
        "duration_sec": duration_sec,
    }
