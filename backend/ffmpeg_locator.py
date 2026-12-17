"""Locate ffmpeg and ffprobe executables, falling back to static-ffmpeg."""

from __future__ import annotations

import os
import shutil
from functools import lru_cache
from pathlib import Path


def _add_bundled_static_ffmpeg_dir() -> bool:
    """Add pre-extracted static_ffmpeg bin directory to PATH without locking."""
    try:
        import static_ffmpeg
    except ImportError:
        return False

    bin_root = Path(static_ffmpeg.__file__).resolve().parent / "bin"
    if not bin_root.is_dir():
        return False

    for candidate in sorted(bin_root.rglob("ffmpeg*")):
        if candidate.is_file() and candidate.stem.lower() == "ffmpeg":
            ffprobe_cand = candidate.with_name(
                "ffprobe" + candidate.suffix
            )
            if ffprobe_cand.is_file():
                os.environ["PATH"] = (
                    str(candidate.parent)
                    + os.pathsep
                    + os.environ.get("PATH", "")
                )
                return True
    return False


@lru_cache(maxsize=1)
def ensure_ffmpeg_paths() -> tuple[str, str]:
    """Return paths to (ffmpeg, ffprobe), initializing static-ffmpeg if needed."""
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")

    if not ffmpeg_path or not ffprobe_path:
        _add_bundled_static_ffmpeg_dir()
        ffmpeg_path = shutil.which("ffmpeg")
        ffprobe_path = shutil.which("ffprobe")

    if not ffmpeg_path or not ffprobe_path:
        try:
            import static_ffmpeg

            static_ffmpeg.add_paths()
        except Exception as exc:
            raise RuntimeError(
                "ffmpeg / ffprobe が見つからず、static-ffmpeg の初期化にも失敗しました。"
            ) from exc

        ffmpeg_path = shutil.which("ffmpeg")
        ffprobe_path = shutil.which("ffprobe")

    if not ffmpeg_path or not ffprobe_path:
        raise RuntimeError(
            "ffmpeg または ffprobe の実行ファイルが見つかりません。"
        )

    return ffmpeg_path, ffprobe_path
