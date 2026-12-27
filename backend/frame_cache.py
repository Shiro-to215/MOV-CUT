"""Two-lane RAM frame cache optimized for zero-lag 320px color scrubbing.

Architecture:
- Lane 1 (movcut-gpu-scrub): Single continuous GPU (CUVID) stream extracting
  every `scrub_step` frame (10f at >=100fps, 5f at >=50fps, 1f at <50fps) into
  RAM as 320px color JPEGs. Falls back cleanly to CPU if CUVID is unavailable.
- Lane 2A (movcut-drag-map): Single low-priority CPU thread using persistent
  PyAV (or ffmpeg fallback) to populate a global timeline I-frame map for
  instant long-distance drag preview.
- Lane 2B (movcut-fine-gop): Single CPU thread triggered on stop / 1f step
  that decodes a small ±1f window around the playhead using persistent PyAV
  (or CPU ffmpeg fallback) without ever touching the GPU.
- Live Push Pub/Sub: Every decoded frame is pushed immediately to connected
  /stream subscribers so the frontend receives frames one-by-one with zero
  polling latency.
"""

from __future__ import annotations

import bisect
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from backend.ffmpeg_locator import ensure_ffmpeg_paths

try:
    import av  # type: ignore[import-not-found]
except ImportError:
    av = None

try:
    import cv2  # type: ignore[import-not-found]
except ImportError:
    cv2 = None

KIND_SCRUB = 0
KIND_FINE = 1
KIND_DRAG_MAP = 2

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
_BG_CREATION_FLAGS = _CREATION_FLAGS | _BELOW_NORMAL

_CUVID_DECODERS = {
    "hevc": "hevc_cuvid",
    "h265": "hevc_cuvid",
    "av1": "av1_cuvid",
    "h264": "h264_cuvid",
}


def _compute_window(center: int, total: int, size: int) -> tuple[int, int]:
    """Return clamped [lo, hi] frame bounds of width min(total, size) around center."""
    if total <= 0 or size <= 0:
        return 0, 0
    width = min(total, size)
    half = width // 2
    lo = center - half
    hi = lo + width - 1
    if lo < 0:
        lo = 0
        hi = width - 1
    elif hi >= total:
        hi = total - 1
        lo = max(0, total - width)
    return lo, hi


def _compute_scaled_size(
    width: int, height: int, max_dim: int
) -> tuple[int, int] | None:
    if max_dim <= 0 or width <= 0 or height <= 0:
        return None
    longest = max(width, height)
    if longest <= max_dim:
        return max(2, width & ~1), max(2, height & ~1)
    scale = max_dim / float(longest)
    out_w = max(2, int(round(width * scale)) & ~1)
    out_h = max(2, int(round(height * scale)) & ~1)
    return out_w, out_h


def _compute_scrub_step(fps: float) -> int:
    if fps >= 100.0:
        return 10
    if fps >= 50.0:
        return 5
    return 1


def _build_sparse_indices(total_frames: int) -> list[int]:
    """Return binary-subdivision frame indices covering [0, total_frames - 1]."""
    if total_frames <= 0:
        return []
    if total_frames == 1:
        return [0]

    target = min(160, max(24, total_frames // 240))
    target = min(target, total_frames)

    indices: list[int] = [0, total_frames - 1]
    seen: set[int] = {0, total_frames - 1}
    queue_ranges: list[tuple[int, int]] = [(0, total_frames - 1)]
    while queue_ranges and len(indices) < target:
        lo, hi = queue_ranges.pop(0)
        if hi - lo <= 1:
            continue
        mid = (lo + hi) // 2
        if mid not in seen:
            seen.add(mid)
            indices.append(mid)
            if len(indices) >= target:
                break
        queue_ranges.append((lo, mid))
        queue_ranges.append((mid, hi))
    return indices


def _set_av_auto_threads(stream: object) -> None:
    cctx = getattr(stream, "cctx", None)
    if cctx is not None:
        cctx.thread_type = "AUTO"
    else:
        stream.thread_type = "AUTO"  # type: ignore[attr-defined]


def _encode_av_frame_jpeg(
    frame: object,
    out_w: int,
    out_h: int,
    quality: int = 62,
) -> bytes | None:
    if cv2 is None:
        return None
    try:
        bgr = frame.reformat(width=out_w, height=out_h, format="bgr24").to_ndarray()  # type: ignore[attr-defined]
        ok_enc, buf = cv2.imencode(
            ".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality]
        )
        if ok_enc:
            return buf.tobytes()
    except Exception:
        return None
    return None


def _encode_cv_frame_jpeg(
    frame: object,
    max_dim: int = 320,
    quality: int = 62,
) -> bytes | None:
    if cv2 is None:
        return None
    img = frame
    h, w = img.shape[:2]  # type: ignore[attr-defined]
    scaled = _compute_scaled_size(w, h, max_dim)
    if scaled is not None and (scaled[0] != w or scaled[1] != h):
        img = cv2.resize(img, scaled, interpolation=cv2.INTER_LINEAR)
    ok_enc, buf = cv2.imencode(
        ".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality]
    )
    if not ok_enc:
        return None
    return buf.tobytes()


class FrameCache:
    """Thread-safe 320px color RAM cache with GPU scrub stream and PyAV CPU lanes."""

    def __init__(
        self,
        max_dim: int = 320,
        jpeg_qscale: int = 11,
        max_ram_bytes: int = 1_200 * 1024 * 1024,
        auto_start: bool = True,
    ) -> None:
        cores = os.cpu_count() or 4
        self._max_dim = max(64, int(max_dim))
        self._jpeg_qscale = max(2, min(31, int(jpeg_qscale)))
        self._cv_quality = max(35, min(85, int(round(100 - self._jpeg_qscale * 3.4))))
        self._max_ram_bytes = max(64 * 1024 * 1024, int(max_ram_bytes))
        self._auto_start = auto_start
        self._cpu_threads = min(8, max(2, cores // 4))

        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._sub_lock = threading.Lock()

        self._stop_event = threading.Event()
        self._scrub_wake = threading.Event()
        self._fine_wake = threading.Event()

        self._file_path: Path | None = None
        self._total_frames: int = 0
        self._fps: float = 30.0
        self._fps_str: str = "30"
        self._width: int = 0
        self._height: int = 0
        self._codec_name: str = ""
        self._hw_mode: str = "cpu"
        self._scrub_step: int = 1
        self._scrub_total: int = 0

        self._generation: int = 0
        self._stop_flag: bool = False
        self._paused: bool = False

        # Motion state
        self._target_center: int = 0
        self._direction: int = 1
        self._stride: int = 1
        self._last_motion_at: float = 0.0

        # RAM caches
        self._scrub_frames: dict[int, bytes] = {}
        self._scrub_ranges: list[list[int]] = []
        self._scrub_bytes: int = 0
        self._fine_frames: dict[int, bytes] = {}
        self._fine_cap: int = 2400
        self._drag_frames: dict[int, bytes] = {}
        self._drag_cap: int = 400

        # Lane 1 (GPU/CPU continuous scrub stream) state
        self._scrub_thread: threading.Thread | None = None
        self._scrub_epoch: int = 0
        self._scrub_proc: subprocess.Popen[bytes] | None = None
        self._stream_dir: int = 0
        self._stream_start: int = -1
        self._stream_cursor: int = -1
        self._stream_started_at: float = 0.0

        # Lane 2A (drag map) state
        self._drag_thread: threading.Thread | None = None

        # Lane 2B (fine 1f GOP decode) state
        self._fine_thread: threading.Thread | None = None
        self._fine_epoch: int = 0
        self._fine_target: int | None = None
        self._fine_dir: int = 1
        self._fine_active_range: tuple[int, int] | None = None
        self._fine_active_dir: int = 0
        self._fine_stream_cursor: int = -1
        self._fine_proc: subprocess.Popen[bytes] | None = None

        self._killed_pids: set[int] = set()

        # Live push subscribers: queues receive (frame_idx, jpg_bytes, kind) or None on close
        self._subscribers: list[queue.Queue[tuple[int, bytes, int] | None]] = []

    @property
    def scrub_step(self) -> int:
        with self._lock:
            return self._scrub_step

    @property
    def hw_mode(self) -> str:
        with self._lock:
            return self._hw_mode

    def _select_hw_mode(
        self, width: int, height: int, codec_name: str
    ) -> str:
        c = (codec_name or "").strip().lower()
        if c in ("hevc", "h265", "av1"):
            return "cuvid"
        if c == "h264" and width * height >= 1_500_000:
            return "cuvid"
        return "cpu"

    def _scaled_dims_locked(self) -> tuple[int, int]:
        scaled = _compute_scaled_size(self._width, self._height, self._max_dim)
        if scaled is not None:
            return scaled
        return self._max_dim, max(2, int(round(self._max_dim * 9 / 16)) & ~1)

    def _scrub_total_for(self, total_frames: int, step: int) -> int:
        if total_frames <= 0:
            return 0
        return ((total_frames - 1) // max(1, step)) + 1

    def open(
        self,
        file_path: Path,
        total_frames: int,
        fps: float = 30.0,
        fps_str: str | None = None,
        width: int = 0,
        height: int = 0,
        codec_name: str = "",
    ) -> None:
        """Reset cache for a new video and immediately launch both lanes."""
        self.close()
        total = max(1, int(total_frames))
        eff_fps = float(fps) if fps > 0 else 30.0
        step = _compute_scrub_step(eff_fps)

        with self._lock:
            self._file_path = file_path
            self._total_frames = total
            self._fps = eff_fps
            self._fps_str = fps_str or f"{eff_fps:.6f}"
            self._width = max(0, int(width))
            self._height = max(0, int(height))
            self._codec_name = (codec_name or "").strip().lower()
            self._hw_mode = self._select_hw_mode(
                self._width, self._height, self._codec_name
            )
            self._scrub_step = step
            self._scrub_total = self._scrub_total_for(total, step)

            self._generation += 1
            self._stop_flag = False
            self._paused = False
            self._target_center = 0
            self._direction = 1
            self._stride = 1
            self._last_motion_at = 0.0

            self._scrub_frames.clear()
            self._scrub_ranges.clear()
            self._scrub_bytes = 0
            self._fine_frames.clear()
            self._drag_frames.clear()

            self._scrub_epoch = 0
            self._stream_dir = 0
            self._stream_start = -1
            self._stream_cursor = -1
            self._stream_started_at = 0.0
            self._fine_epoch = 0
            self._fine_target = None
            self._fine_dir = 1
            self._fine_active_range = None
            self._fine_active_dir = 0
            self._fine_stream_cursor = -1

            with self._proc_lock:
                self._killed_pids.clear()
            self._stop_event.clear()

        if self._auto_start:
            self._ensure_scrub_thread()
            self._ensure_drag_thread()
            self._ensure_fine_thread()

    def _ensure_scrub_thread(self) -> None:
        with self._lock:
            if self._stop_flag or self._file_path is None:
                return
            if self._scrub_thread is not None and self._scrub_thread.is_alive():
                return
            self._scrub_thread = threading.Thread(
                target=self._scrub_loop,
                daemon=True,
                name="movcut-gpu-scrub",
            )
            self._scrub_thread.start()
        self._scrub_wake.set()

    def _ensure_drag_thread(self) -> None:
        with self._lock:
            if self._stop_flag or self._file_path is None:
                return
            if self._drag_thread is not None and self._drag_thread.is_alive():
                return
            self._drag_thread = threading.Thread(
                target=self._drag_map_loop,
                daemon=True,
                name="movcut-drag-map",
            )
            self._drag_thread.start()

    def _ensure_fine_thread(self) -> None:
        with self._lock:
            if self._stop_flag or self._file_path is None:
                return
            if self._fine_thread is not None and self._fine_thread.is_alive():
                return
            self._fine_thread = threading.Thread(
                target=self._fine_loop,
                daemon=True,
                name="movcut-fine-gop",
            )
            self._fine_thread.start()

    def _kill_proc_ref(self, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        with self._proc_lock:
            if proc.pid is not None:
                self._killed_pids.add(proc.pid)
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass

    def _kill_scrub_proc(self) -> None:
        with self._proc_lock:
            proc = self._scrub_proc
        self._kill_proc_ref(proc)

    def _kill_fine_proc(self) -> None:
        with self._proc_lock:
            proc = self._fine_proc
        self._kill_proc_ref(proc)

    def pause(self) -> None:
        """Temporarily pause background decoders without dropping cached RAM frames."""
        with self._lock:
            self._paused = True
            self._scrub_epoch += 1
            self._fine_epoch += 1
        self._kill_scrub_proc()
        self._kill_fine_proc()

    def resume(self) -> None:
        """Resume background decoders after pause()."""
        with self._lock:
            if not self._paused:
                return
            self._paused = False
        self._scrub_wake.set()
        self._fine_wake.set()

    def close(self) -> None:
        """Stop all lanes, terminate ffmpeg processes, close subscribers, clear RAM."""
        with self._lock:
            self._stop_flag = True
            self._generation += 1
            self._scrub_epoch += 1
            self._fine_epoch += 1
            self._fine_target = None
            self._fine_active_range = None
            self._fine_active_dir = 0
            self._fine_stream_cursor = -1
            scrub_t = self._scrub_thread
            self._scrub_thread = None
            drag_t = self._drag_thread
            self._drag_thread = None
            fine_t = self._fine_thread
            self._fine_thread = None

        self._stop_event.set()
        self._scrub_wake.set()
        self._fine_wake.set()
        self._kill_scrub_proc()
        self._kill_fine_proc()

        # Notify stream subscribers to terminate cleanly
        with self._sub_lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

        for th in (scrub_t, drag_t, fine_t):
            if th is not None and th.is_alive():
                th.join(timeout=2.0)

        with self._lock:
            self._scrub_frames.clear()
            self._scrub_ranges.clear()
            self._scrub_bytes = 0
            self._fine_frames.clear()
            self._drag_frames.clear()
            self._file_path = None

    # --- Pub / Sub ---

    def subscribe(self) -> queue.Queue[tuple[int, bytes, int] | None]:
        q: queue.Queue[tuple[int, bytes, int] | None] = queue.Queue(maxsize=4096)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(
        self, q: queue.Queue[tuple[int, bytes, int] | None]
    ) -> None:
        with self._sub_lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def _publish(self, frame_idx: int, data: bytes, kind: int) -> None:
        item = (frame_idx, data, kind)
        with self._sub_lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(item)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(item)
                except queue.Full:
                    pass

    def get_initial_burst(
        self, max_items: int = 120
    ) -> list[tuple[int, bytes, int]]:
        """Return already-cached drag map and nearby scrub frames for stream attach."""
        out: list[tuple[int, bytes, int]] = []
        with self._lock:
            center = self._target_center
            drag_items = sorted(self._drag_frames.items(), key=lambda kv: kv[0])
            for idx, data in drag_items:
                out.append((idx, data, KIND_DRAG_MAP))
                if len(out) >= max_items // 2:
                    break
            step = self._scrub_step
            start = max(0, (center // step) * step)
            rem = max_items - len(out)
            if rem > 0:
                ahead = sorted(
                    (f for f in self._scrub_frames if f >= start),
                )
                for idx in ahead[:rem]:
                    out.append((idx, self._scrub_frames[idx], KIND_SCRUB))
                rem = max_items - len(out)
            if rem > 0:
                behind = sorted(
                    (f for f in self._scrub_frames if f < start),
                    reverse=True,
                )
                for idx in behind[:rem]:
                    out.append((idx, self._scrub_frames[idx], KIND_SCRUB))
        return out

    # --- Storage helpers ---

    def _add_scrub_range_locked(self, frame_idx: int) -> None:
        ranges = self._scrub_ranges
        step = self._scrub_step
        if not ranges:
            ranges.append([frame_idx, frame_idx])
            return
        # O(1) fast path for sequential forward streaming
        last = ranges[-1]
        if last[1] + step == frame_idx:
            last[1] = frame_idx
            return
        if last[0] <= frame_idx <= last[1]:
            return
        pos = bisect.bisect_left(ranges, [frame_idx, frame_idx])
        if pos > 0 and ranges[pos - 1][0] <= frame_idx <= ranges[pos - 1][1]:
            return
        if pos < len(ranges) and ranges[pos][0] <= frame_idx <= ranges[pos][1]:
            return
        merge_left = pos > 0 and ranges[pos - 1][1] + step >= frame_idx
        merge_right = pos < len(ranges) and frame_idx + step >= ranges[pos][0]
        if merge_left and merge_right:
            ranges[pos - 1][1] = ranges[pos][1]
            del ranges[pos]
        elif merge_left:
            ranges[pos - 1][1] = max(ranges[pos - 1][1], frame_idx)
        elif merge_right:
            ranges[pos][0] = min(ranges[pos][0], frame_idx)
        else:
            ranges.insert(pos, [frame_idx, frame_idx])

    def _rebuild_scrub_ranges_locked(self) -> None:
        keys = sorted(self._scrub_frames.keys())
        if not keys:
            self._scrub_ranges = []
            return
        step = self._scrub_step
        out: list[list[int]] = [[keys[0], keys[0]]]
        for k in keys[1:]:
            if out[-1][1] + step >= k:
                out[-1][1] = k
            else:
                out.append([k, k])
        self._scrub_ranges = out

    def _store_scrub_frame(self, frame_idx: int, data: bytes, gen: int) -> bool:
        """Store a scrub-grid frame. Returns True if newly added."""
        should_publish = False
        with self._lock:
            if self._stop_flag or self._generation != gen:
                return False
            if frame_idx in self._scrub_frames:
                return False
            self._scrub_frames[frame_idx] = data
            self._scrub_bytes += len(data)
            self._add_scrub_range_locked(frame_idx)
            should_publish = True
            if self._scrub_bytes > self._max_ram_bytes:
                center = self._target_center
                target_bytes = int(self._max_ram_bytes * 0.85)
                farthest = sorted(
                    self._scrub_frames.keys(),
                    key=lambda f: abs(f - center),
                    reverse=True,
                )
                for k in farthest:
                    if self._scrub_bytes <= target_bytes:
                        break
                    removed = self._scrub_frames.pop(k, None)
                    if removed is not None:
                        self._scrub_bytes = max(0, self._scrub_bytes - len(removed))
                self._rebuild_scrub_ranges_locked()
        if should_publish:
            self._publish(frame_idx, data, KIND_SCRUB)
        return should_publish

    def _store_fine_frame(self, frame_idx: int, data: bytes, gen: int) -> bool:
        should_publish = False
        with self._lock:
            if self._stop_flag or self._generation != gen:
                return False
            if frame_idx in self._fine_frames:
                return False
            self._fine_frames[frame_idx] = data
            should_publish = True
            if len(self._fine_frames) > self._fine_cap:
                center = self._target_center
                excess = len(self._fine_frames) - int(self._fine_cap * 0.85)
                farthest = sorted(
                    self._fine_frames.keys(),
                    key=lambda f: abs(f - center),
                    reverse=True,
                )[:excess]
                for k in farthest:
                    self._fine_frames.pop(k, None)
        if should_publish:
            self._publish(frame_idx, data, KIND_FINE)
        return should_publish

    def _store_drag_frame(self, frame_idx: int, data: bytes, gen: int) -> bool:
        should_publish = False
        with self._lock:
            if self._stop_flag or self._generation != gen:
                return False
            if frame_idx in self._drag_frames:
                return False
            if len(self._drag_frames) >= self._drag_cap:
                return False
            self._drag_frames[frame_idx] = data
            should_publish = True
        if should_publish:
            self._publish(frame_idx, data, KIND_DRAG_MAP)
        return should_publish

    # --- Motion / Control API ---

    def request_motion(
        self,
        center_frame: int,
        direction: int = 1,
        stride: int = 1,
        is_dragging: bool = False,
    ) -> dict[str, int | str | bool]:
        """Update playhead focus, direction, and stride without killing active ahead stream."""
        abort_scrub = False
        abort_fine = False
        with self._lock:
            total = max(1, self._total_frames)
            clamped = max(0, min(total - 1, int(center_frame)))
            dir_norm = 1 if direction >= 0 else -1
            stride_norm = max(1, min(120, abs(int(stride)) if stride else 1))
            step = self._scrub_step

            self._target_center = clamped
            self._direction = dir_norm
            self._stride = stride_norm
            self._last_motion_at = time.monotonic()

            # Keep Lane 1 100% uncontested while dragging or fast-stepping
            if is_dragging or stride_norm >= 8:
                self._fine_epoch += 1
                self._fine_target = None
                abort_fine = True

            # Check if upcoming scrub frames are already cached
            aligned = (clamped // step) * step
            probe_ok = all(
                (aligned + dir_norm * step * k) in self._scrub_frames
                for k in range(4)
                if 0 <= (aligned + dir_norm * step * k) < total
            )

            # Determine if the currently running Lane 1 stream already covers us
            s_dir = self._stream_dir
            s_start = self._stream_start
            s_cur = self._stream_cursor
            s_age = time.monotonic() - self._stream_started_at

            if s_dir > 0 and dir_norm > 0 and s_start >= 0:
                # Forward stream: never self-kill if playhead is within or close ahead
                covered = (
                    s_start - 200 <= clamped <= max(s_start, s_cur) + 12000
                ) or (s_age < 1.5 and s_start - 200 <= clamped <= s_start + 6000)
                if not covered and not probe_ok:
                    self._scrub_epoch += 1
                    abort_scrub = True
            elif s_dir < 0 and dir_norm < 0 and s_start >= 0:
                covered = (s_start - 2400 <= clamped <= s_start + 400)
                if not covered and not probe_ok:
                    self._scrub_epoch += 1
                    abort_scrub = True
            elif s_dir != 0 and s_dir != dir_norm and not probe_ok:
                # Flipped direction into uncached territory
                self._scrub_epoch += 1
                abort_scrub = True

        if abort_fine:
            self._kill_fine_proc()
        if abort_scrub:
            self._kill_scrub_proc()

        self._ensure_scrub_thread()
        self._scrub_wake.set()
        return self.get_stats()

    def request_fine(self, frame_idx: int, direction: int = 1) -> None:
        """Schedule directional CPU 1f-precision decode without self-canceling active stream."""
        abort_fine = False
        with self._lock:
            if self._stop_flag or self._file_path is None:
                return
            total = self._total_frames
            clamped = max(0, min(total - 1, int(frame_idx)))
            dir_norm = -1 if direction < 0 else 1
            prev_fine_dir = self._fine_dir
            self._target_center = clamped
            self._fine_dir = dir_norm

            if self._scrub_step == 1:
                lo_s = max(0, clamped - 12)
                hi_s = min(total - 1, clamped + 80)
                if all(f in self._scrub_frames for f in range(lo_s, hi_s + 1)):
                    return

            # Early lookahead check: only skip if full 80f ahead is already cached
            if dir_norm > 0:
                lo_check = clamped
                hi_check = min(total - 1, clamped + 80)
            else:
                lo_check = max(0, clamped - 80)
                hi_check = clamped
            all_ready = all(
                (f in self._fine_frames or f in self._scrub_frames)
                for f in range(lo_check, hi_check + 1)
            )
            if all_ready:
                return

            # Zero self-cancel guard: keep active fine decode running if target stays in coverage
            active_rng = self._fine_active_range
            if active_rng is not None and self._fine_active_dir == dir_norm:
                a_lo, a_hi = active_rng
                if dir_norm > 0 and (
                    a_lo - 24 <= clamped <= max(a_hi, self._fine_stream_cursor) + 240
                ):
                    self._fine_target = clamped
                    return
                if dir_norm < 0 and (a_lo - 240 <= clamped <= a_hi + 24):
                    self._fine_target = clamped
                    return

            if self._fine_target is not None and prev_fine_dir == dir_norm:
                if abs(self._fine_target - clamped) <= 24:
                    return

            self._fine_target = clamped
            self._fine_epoch += 1
            abort_fine = True

        if abort_fine:
            self._kill_fine_proc()
        self._ensure_fine_thread()
        self._fine_wake.set()

    # --- Public query API ---

    def get_frame(self, frame_idx: int) -> bytes | None:
        """Return cached JPEG or decode one frame synchronously on CPU."""
        with self._lock:
            if self._file_path is None:
                return None
            idx = max(0, min(self._total_frames - 1, int(frame_idx)))
            hit = self._fine_frames.get(idx) or self._scrub_frames.get(idx)
            if hit is not None:
                return hit
            file_path = self._file_path
            fps = self._fps
            out_w, out_h = self._scaled_dims_locked()
            gen = self._generation

        data = self._decode_single_cpu(file_path, idx, fps, out_w, out_h)
        if data is not None:
            self._store_fine_frame(idx, data, gen)
        return data

    def get_cached_batch(
        self, start_frame: int, count: int
    ) -> list[tuple[int, bytes]]:
        with self._lock:
            if self._file_path is None or count <= 0:
                return []
            start = max(0, int(start_frame))
            end = min(self._total_frames, start + int(count))
            out: list[tuple[int, bytes]] = []
            for idx in range(start, end):
                data = self._fine_frames.get(idx) or self._scrub_frames.get(idx)
                if data is not None:
                    out.append((idx, data))
            return out

    def get_cached_stride(
        self, start_frame: int, step: int, count: int
    ) -> list[tuple[int, bytes]]:
        with self._lock:
            if self._file_path is None or count <= 0 or step == 0:
                return []
            out: list[tuple[int, bytes]] = []
            idx = int(start_frame)
            max_idx = self._total_frames - 1
            for _ in range(int(count)):
                if idx < 0 or idx > max_idx:
                    break
                data = self._fine_frames.get(idx) or self._scrub_frames.get(idx)
                if data is not None:
                    out.append((idx, data))
                idx += step
            return out

    def get_drag_map(self) -> list[tuple[int, bytes]]:
        with self._lock:
            return sorted(self._drag_frames.items(), key=lambda kv: kv[0])

    def get_stats(self) -> dict[str, int | str | bool]:
        with self._lock:
            ram_bytes = self._scrub_bytes
            for v in self._fine_frames.values():
                ram_bytes += len(v)
            for v in self._drag_frames.values():
                ram_bytes += len(v)
            return {
                "scrub_count": len(self._scrub_frames),
                "scrub_total": self._scrub_total,
                "scrub_step": self._scrub_step,
                "fine_count": len(self._fine_frames),
                "drag_count": len(self._drag_frames),
                "total_frames": self._total_frames,
                "hw_accel": self._hw_mode,
                "ram_bytes": ram_bytes,
                "cached_ranges": [
                    [lo, min(self._total_frames - 1, hi + self._scrub_step - 1)]
                    for lo, hi in self._scrub_ranges
                ],
            }

    # --- Lane 1: Single continuous GPU (CUVID) scrub stream ---

    def _find_next_forward_start_locked(self, center: int) -> int | None:
        step = self._scrub_step
        total = self._total_frames
        start = (max(0, center) // step) * step
        cur = start
        while cur < total:
            if cur not in self._scrub_frames:
                return cur
            cur += step
        # Ahead fully cached; wrap to backfill from frame 0
        cur = 0
        while cur < start:
            if cur not in self._scrub_frames:
                return cur
            cur += step
        return None

    def _find_reverse_chunk_locked(self, center: int) -> tuple[int, int] | None:
        step = self._scrub_step
        total = self._total_frames
        end_aligned = (max(0, min(total - 1, center)) // step) * step
        # Walk back to find nearest missing scrub slot at or before center
        target_end = end_aligned
        while target_end >= 0 and target_end in self._scrub_frames:
            target_end -= step
        if target_end < 0:
            return None
        chunk_frames = max(step * 60, min(2400, int(round(self._fps * 10.0))))
        chunk_frames = (chunk_frames // step) * step
        start = max(0, target_end - chunk_frames + step)
        start = (start // step) * step
        count = ((target_end - start) // step) + 1
        return start, max(1, count)

    def _build_scrub_cmd(
        self,
        ffmpeg_path: str,
        file_path: Path,
        start_frame: int,
        hw_mode: str,
        max_output_frames: int | None,
    ) -> list[str]:
        with self._lock:
            fps = self._fps
            fps_str = self._fps_str
            step = self._scrub_step
            codec = self._codec_name
            out_w, out_h = self._scaled_dims_locked()
            qscale = self._jpeg_qscale

        start_sec = max(0.001, start_frame / fps)
        cmd = [ffmpeg_path, "-nostdin", "-loglevel", "error"]
        use_cuvid = hw_mode == "cuvid" and codec in _CUVID_DECODERS
        if use_cuvid:
            cmd.extend(["-c:v", _CUVID_DECODERS[codec], "-resize", f"{out_w}x{out_h}"])
        else:
            cmd.extend(["-threads", str(self._cpu_threads)])

        cmd.extend(["-ss", f"{start_sec:.6f}", "-i", str(file_path)])
        if max_output_frames is not None:
            dur_sec = max(0.2, (max_output_frames * step) / fps)
            cmd.extend(["-t", f"{dur_sec:.6f}"])

        cmd.extend(["-an", "-sn", "-dn"])
        vf_parts: list[str] = []
        if not use_cuvid:
            vf_parts.append(f"scale={out_w}:{out_h}:flags=fast_bilinear")
        if step > 1:
            vf_parts.append(f"select=not(mod(n\\,{step}))")
            cmd.extend(["-vf", ",".join(vf_parts), "-fps_mode", "vfr"])
        else:
            if vf_parts:
                cmd.extend(["-vf", ",".join(vf_parts)])
            cmd.extend(["-fps_mode", "cfr", "-r", fps_str])

        cmd.extend(
            [
                "-c:v",
                "mjpeg",
                "-q:v",
                str(qscale),
                "-f",
                "image2pipe",
                "pipe:1",
            ]
        )
        return cmd

    def _run_scrub_stream(
        self,
        cmd: list[str],
        start_frame: int,
        gen: int,
        my_epoch: int,
        stream_dir: int,
        max_output_frames: int | None,
    ) -> tuple[bool, bool, int, int]:
        """Run one continuous scrub ffmpeg pipe. Returns (ok, aborted, emitted, rc)."""
        emitted = 0
        consecutive_dup = 0
        aborted = False
        buf = bytearray()

        with self._lock:
            step = self._scrub_step
            total = self._total_frames
            self._stream_dir = stream_dir
            self._stream_start = start_frame
            self._stream_cursor = start_frame
            self._stream_started_at = time.monotonic()

        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_BG_CREATION_FLAGS,
        ) as proc:
            with self._proc_lock:
                self._scrub_proc = proc
            try:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                while True:
                    with self._lock:
                        if (
                            self._stop_flag
                            or self._paused
                            or self._generation != gen
                            or self._scrub_epoch != my_epoch
                        ):
                            aborted = True
                            break

                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    buf.extend(chunk)

                    while True:
                        s_idx = buf.find(b"\xff\xd8")
                        if s_idx == -1:
                            if len(buf) > 1:
                                del buf[:-1]
                            break
                        if s_idx > 0:
                            del buf[:s_idx]
                        e_idx = buf.find(b"\xff\xd9", 2)
                        if e_idx == -1:
                            break
                        jpg = bytes(buf[: e_idx + 2])
                        del buf[: e_idx + 2]

                        frame_idx = start_frame + emitted * step
                        if frame_idx >= total:
                            aborted = False
                            break

                        added = self._store_scrub_frame(frame_idx, jpg, gen)
                        with self._lock:
                            self._stream_cursor = frame_idx
                        emitted += 1

                        if added:
                            consecutive_dup = 0
                        else:
                            consecutive_dup += 1
                            if consecutive_dup >= 12:
                                # Caught up to an already-cached region; jump to next gap
                                aborted = True
                                break

                        if max_output_frames is not None and emitted >= max_output_frames:
                            break

                        with self._lock:
                            if (
                                self._stop_flag
                                or self._generation != gen
                                or self._scrub_epoch != my_epoch
                            ):
                                aborted = True
                                break

                    if (
                        aborted
                        or (start_frame + emitted * step >= total)
                        or (max_output_frames is not None and emitted >= max_output_frames)
                    ):
                        break

                with self._proc_lock:
                    if proc.pid is not None and proc.pid in self._killed_pids:
                        aborted = True
                with self._lock:
                    if self._stop_flag or self._generation != gen:
                        aborted = True

                if aborted and proc.poll() is None:
                    proc.kill()
                rc = proc.wait()
            finally:
                with self._proc_lock:
                    if proc.pid is not None:
                        self._killed_pids.discard(proc.pid)
                    if self._scrub_proc is proc:
                        self._scrub_proc = None
                with self._lock:
                    self._stream_dir = 0
                    self._stream_start = -1
                    self._stream_cursor = -1

        return (not aborted and rc == 0 and emitted > 0), aborted, emitted, rc

    def _scrub_loop(self) -> None:
        while True:
            with self._lock:
                if self._stop_flag or self._file_path is None:
                    return
                if self._paused:
                    paused = True
                else:
                    paused = False
                    gen = self._generation
                    my_epoch = self._scrub_epoch
                    center = self._target_center
                    direction = self._direction
                    file_path = self._file_path
                    hw_mode = self._hw_mode

                    if direction >= 0:
                        start = self._find_next_forward_start_locked(center)
                        max_out: int | None = None
                        stream_dir = 1
                    else:
                        rev = self._find_reverse_chunk_locked(center)
                        if rev is not None:
                            start, max_out = rev
                            stream_dir = -1
                        else:
                            start = self._find_next_forward_start_locked(center)
                            max_out = None
                            stream_dir = 1

            if paused or start is None:
                self._scrub_wake.wait(timeout=0.3)
                self._scrub_wake.clear()
                continue

            try:
                ffmpeg_path, _ = ensure_ffmpeg_paths()
                cmd = self._build_scrub_cmd(
                    ffmpeg_path, file_path, start, hw_mode, max_out
                )
                ok, aborted, emitted, rc = self._run_scrub_stream(
                    cmd, start, gen, my_epoch, stream_dir, max_out
                )
                if not ok and not aborted and emitted == 0 and rc != 0 and hw_mode == "cuvid":
                    with self._lock:
                        if self._hw_mode == "cuvid":
                            self._hw_mode = "cpu"
                    cmd_cpu = self._build_scrub_cmd(
                        ffmpeg_path, file_path, start, "cpu", max_out
                    )
                    self._run_scrub_stream(
                        cmd_cpu, start, gen, my_epoch, stream_dir, max_out
                    )
            except Exception:
                self._stop_event.wait(0.1)

    # --- Lane 2A: Global drag map (CPU PyAV persistent container) ---

    def _decode_single_cpu(
        self,
        file_path: Path,
        frame_idx: int,
        fps: float,
        out_w: int,
        out_h: int,
    ) -> bytes | None:
        if av is not None and cv2 is not None:
            container = None
            try:
                container = av.open(str(file_path))
                stream = container.streams.video[0]
                _set_av_auto_threads(stream)
                target_sec = max(0.0, frame_idx / fps)
                ts = int(target_sec / float(stream.time_base))
                container.seek(ts, stream=stream, backward=True, any_frame=False)
                last_frame = None
                for frame in container.decode(stream):
                    last_frame = frame
                    if frame.time is None:
                        break
                    cur_idx = int(round(frame.time * fps))
                    if cur_idx >= frame_idx:
                        break
                if last_frame is not None:
                    return _encode_av_frame_jpeg(
                        last_frame, out_w, out_h, quality=self._cv_quality
                    )
            except Exception:
                pass
            finally:
                if container is not None:
                    try:
                        container.close()
                    except Exception:
                        pass

        # Fallback: single ffmpeg CPU call
        try:
            ffmpeg_path, _ = ensure_ffmpeg_paths()
            sec = max(0.0, frame_idx / fps)
            cmd = [
                ffmpeg_path,
                "-nostdin",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-ss",
                f"{sec:.6f}",
                "-i",
                str(file_path),
                "-an",
                "-sn",
                "-dn",
                "-frames:v",
                "1",
                "-vf",
                f"scale={out_w}:{out_h}:flags=fast_bilinear",
                "-c:v",
                "mjpeg",
                "-q:v",
                str(self._jpeg_qscale),
                "-f",
                "image2pipe",
                "pipe:1",
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                creationflags=_BG_CREATION_FLAGS,
                timeout=6.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                s_idx = proc.stdout.find(b"\xff\xd8")
                if s_idx != -1:
                    e_idx = proc.stdout.find(b"\xff\xd9", s_idx + 2)
                    if e_idx != -1:
                        return proc.stdout[s_idx : e_idx + 2]
        except Exception:
            return None
        return None

    def _drag_map_loop(self) -> None:
        # Let Lane 1 get a clean head start on open
        if self._stop_event.wait(1.2):
            return

        with self._lock:
            if self._stop_flag or self._file_path is None:
                return
            file_path = self._file_path
            total = self._total_frames
            fps = self._fps
            gen = self._generation
            out_w, out_h = self._scaled_dims_locked()

        indices = _build_sparse_indices(total)

        if av is not None and cv2 is not None:
            container = None
            try:
                container = av.open(str(file_path))
                stream = container.streams.video[0]
                _set_av_auto_threads(stream)
                tb = float(stream.time_base)
                for idx in indices:
                    with self._lock:
                        if self._stop_flag or self._generation != gen:
                            return
                        paused = self._paused
                        recent_motion = (time.monotonic() - self._last_motion_at) < 0.5
                    while paused:
                        if self._stop_event.wait(0.2):
                            return
                        with self._lock:
                            if self._stop_flag or self._generation != gen:
                                return
                            paused = self._paused
                    if recent_motion:
                        if self._stop_event.wait(0.04):
                            return
                    try:
                        ts = int(max(0.0, idx / fps) / tb)
                        container.seek(ts, stream=stream, backward=True, any_frame=False)
                        for frame in container.decode(stream):
                            if frame.time is not None:
                                kf_idx = max(
                                    0, min(total - 1, int(round(frame.time * fps)))
                                )
                            else:
                                kf_idx = idx
                            jpg = _encode_av_frame_jpeg(
                                frame, out_w, out_h, quality=self._cv_quality
                            )
                            if jpg is not None:
                                self._store_drag_frame(kf_idx, jpg, gen)
                                if kf_idx != idx:
                                    self._store_drag_frame(idx, jpg, gen)
                            break
                    except Exception:
                        continue
                return
            except Exception:
                pass
            finally:
                if container is not None:
                    try:
                        container.close()
                    except Exception:
                        pass

        # Fallback: single-threaded low-priority ffmpeg
        for idx in indices:
            with self._lock:
                if self._stop_flag or self._generation != gen:
                    return
                recent_motion = (time.monotonic() - self._last_motion_at) < 0.5
            if recent_motion:
                if self._stop_event.wait(0.04):
                    return
            jpg = self._decode_single_cpu(file_path, idx, fps, out_w, out_h)
            if jpg is not None:
                self._store_drag_frame(idx, jpg, gen)

    # --- Lane 2B: On-stop / 1f-step fine window (CPU only, never touches GPU) ---

    def _decode_fine_range_av(
        self,
        container: object,
        stream: object,
        lo: int,
        hi: int,
        fps: float,
        total: int,
        out_w: int,
        out_h: int,
        gen: int,
        my_epoch: int,
        continuous_forward: bool = False,
    ) -> bool:
        tb = float(stream.time_base)  # type: ignore[attr-defined]
        ts = int(max(0.0, lo / fps) / tb)
        container.seek(ts, stream=stream, backward=True, any_frame=False)  # type: ignore[attr-defined]
        dynamic_hi = min(total - 1, hi)
        with self._lock:
            self._fine_active_range = (lo, dynamic_hi)
            self._fine_stream_cursor = lo

        for frame in container.decode(stream):  # type: ignore[attr-defined]
            with self._lock:
                if (
                    self._stop_flag
                    or self._generation != gen
                    or self._fine_epoch != my_epoch
                ):
                    return False
                if continuous_forward:
                    dynamic_hi = min(
                        total - 1, max(dynamic_hi, self._target_center + 240)
                    )
                    self._fine_active_range = (lo, dynamic_hi)

            if frame.time is None:
                continue
            cur_idx = int(round(frame.time * fps))
            if cur_idx < lo:
                continue
            cur_idx = max(0, min(total - 1, cur_idx))
            with self._lock:
                self._fine_stream_cursor = cur_idx
                already = cur_idx in self._fine_frames or cur_idx in self._scrub_frames
            if not already:
                jpg = _encode_av_frame_jpeg(
                    frame, out_w, out_h, quality=self._cv_quality
                )
                if jpg is not None:
                    self._store_fine_frame(cur_idx, jpg, gen)

            if cur_idx >= dynamic_hi:
                if not continuous_forward or cur_idx >= total - 1:
                    break
                # Brief idle-wait to chain seamlessly with zero re-seek if holding Right
                waited = 0.0
                extend = False
                while waited < 0.25:
                    if self._stop_event.wait(0.03):
                        return False
                    waited += 0.03
                    with self._lock:
                        if (
                            self._stop_flag
                            or self._generation != gen
                            or self._fine_epoch != my_epoch
                        ):
                            return False
                        new_hi = min(total - 1, self._target_center + 240)
                        if new_hi > cur_idx:
                            dynamic_hi = new_hi
                            self._fine_active_range = (lo, dynamic_hi)
                            extend = True
                            break
                if not extend:
                    break
        return True

    def _decode_fine_range_ffmpeg(
        self,
        file_path: Path,
        lo: int,
        hi: int,
        fps: float,
        fps_str: str,
        total: int,
        out_w: int,
        out_h: int,
        gen: int,
        my_epoch: int,
    ) -> bool:
        ffmpeg_path, _ = ensure_ffmpeg_paths()
        count = max(1, hi - lo + 1)
        cmd = [
            ffmpeg_path,
            "-nostdin",
            "-loglevel",
            "error",
            "-threads",
            str(self._cpu_threads),
            "-ss",
            f"{lo / fps:.6f}",
            "-i",
            str(file_path),
            "-an",
            "-sn",
            "-dn",
            "-fps_mode",
            "cfr",
            "-r",
            fps_str,
            "-frames:v",
            str(count),
            "-vf",
            f"scale={out_w}:{out_h}:flags=fast_bilinear",
            "-c:v",
            "mjpeg",
            "-q:v",
            str(self._jpeg_qscale),
            "-f",
            "image2pipe",
            "pipe:1",
        ]
        emitted = 0
        aborted = False
        buf = bytearray()
        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_BG_CREATION_FLAGS,
        ) as proc:
            with self._proc_lock:
                self._fine_proc = proc
            try:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                while emitted < count:
                    with self._lock:
                        if (
                            self._stop_flag
                            or self._generation != gen
                            or self._fine_epoch != my_epoch
                        ):
                            aborted = True
                            break
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while emitted < count:
                        s_idx = buf.find(b"\xff\xd8")
                        if s_idx == -1:
                            if len(buf) > 1:
                                del buf[:-1]
                            break
                        if s_idx > 0:
                            del buf[:s_idx]
                        e_idx = buf.find(b"\xff\xd9", 2)
                        if e_idx == -1:
                            break
                        jpg = bytes(buf[: e_idx + 2])
                        del buf[: e_idx + 2]
                        idx = lo + emitted
                        emitted += 1
                        if 0 <= idx < total:
                            self._store_fine_frame(idx, jpg, gen)
                if aborted and proc.poll() is None:
                    proc.kill()
                proc.wait()
            finally:
                with self._proc_lock:
                    if proc.pid is not None:
                        self._killed_pids.discard(proc.pid)
                    if self._fine_proc is proc:
                        self._fine_proc = None
        return not aborted

    def _fine_loop(self) -> None:
        container = None
        stream = None
        opened_gen = -1

        try:
            while True:
                with self._lock:
                    if self._stop_flag or self._file_path is None:
                        return
                    paused = self._paused
                    target = None if paused else self._fine_target
                    if target is None:
                        gen = self._generation
                        file_path = self._file_path
                    else:
                        self._fine_target = None
                        gen = self._generation
                        my_epoch = self._fine_epoch
                        fine_dir = self._fine_dir
                        file_path = self._file_path
                        fps = self._fps
                        fps_str = self._fps_str
                        total = self._total_frames
                        out_w, out_h = self._scaled_dims_locked()

                if paused or target is None:
                    self._fine_wake.wait(timeout=0.3)
                    self._fine_wake.clear()
                    continue

                if fine_dir >= 0:
                    # Find first missing frame at or ahead of target (with small back cushion)
                    with self._lock:
                        start_lo = target
                        search_hi = min(total - 1, target + 240)
                        while start_lo <= search_hi and (
                            start_lo in self._fine_frames
                            or start_lo in self._scrub_frames
                        ):
                            start_lo += 1
                        if start_lo > search_hi:
                            start_lo = max(0, target - 16)
                        elif start_lo == target and target > 0:
                            start_lo = max(0, target - 16)
                    primary = (start_lo, min(total - 1, max(start_lo, target) + 240))
                    cushion = (max(0, target - 48), max(-1, target - 1))
                    ranges_av: list[tuple[int, int, bool]] = [(primary[0], primary[1], True)]
                    if cushion[1] >= cushion[0]:
                        ranges_av.append((cushion[0], cushion[1], False))
                    ranges_ff = [(max(0, target - 16), min(total - 1, target + 180))]
                else:
                    # Backward: find nearest missing frame walking backward from target
                    with self._lock:
                        miss_hi = target
                        search_lo = max(0, target - 240)
                        while miss_hi >= search_lo and (
                            miss_hi in self._fine_frames
                            or miss_hi in self._scrub_frames
                        ):
                            miss_hi -= 1
                    if miss_hi < search_lo:
                        continue
                    b_lo = max(0, miss_hi - 239)
                    b_hi = min(total - 1, miss_hi + 8)
                    ranges_av = [(b_lo, b_hi, False)]
                    ranges_ff = [(max(0, target - 200), min(total - 1, target + 16))]

                with self._lock:
                    self._fine_active_dir = fine_dir
                    self._fine_active_range = (ranges_av[0][0], ranges_av[0][1])
                    self._fine_stream_cursor = ranges_av[0][0]

                try:
                    used_av = False
                    if av is not None and cv2 is not None:
                        try:
                            if container is None or opened_gen != gen:
                                if container is not None:
                                    try:
                                        container.close()
                                    except Exception:
                                        pass
                                container = av.open(str(file_path))
                                stream = container.streams.video[0]
                                _set_av_auto_threads(stream)
                                opened_gen = gen
                            used_av = True
                            for lo, hi, is_cont in ranges_av:
                                ok = self._decode_fine_range_av(
                                    container,
                                    stream,
                                    lo,
                                    hi,
                                    fps,
                                    total,
                                    out_w,
                                    out_h,
                                    gen,
                                    my_epoch,
                                    continuous_forward=is_cont,
                                )
                                if not ok:
                                    break
                        except Exception:
                            used_av = False
                            if container is not None:
                                try:
                                    container.close()
                                except Exception:
                                    pass
                            container = None
                            stream = None

                    if not used_av:
                        for lo, hi in ranges_ff:
                            ok = self._decode_fine_range_ffmpeg(
                                file_path,
                                lo,
                                hi,
                                fps,
                                fps_str,
                                total,
                                out_w,
                                out_h,
                                gen,
                                my_epoch,
                            )
                            if not ok:
                                break
                finally:
                    with self._lock:
                        self._fine_active_range = None
                        self._fine_active_dir = 0
                        self._fine_stream_cursor = -1
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass
