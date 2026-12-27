"""Adaptive frame cache (320px color full-video disk store & HQ RAM window).

Features:
- Persistent dynamic priority worker pool (zero stale queued futures on drag).
- Express Keyframe-Ahead Stream (`-skip_frame nokey` + `showinfo` pts_time) for
  heavy 2.7K/4K 240fps HEVC videos where full decode lags behind Ctrl+Arrow (650f/s).
- Adaptive thread count & guarded `hevc_cuvid` resize for >= 2.5MP HEVC/AV1 videos.
- Non-discarding single-flight Latest-Wins cold decoder so frames update live
  during continuous stepping instead of self-aborting to zero output.
"""

from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from backend.ffmpeg_locator import ensure_ffmpeg_paths
from backend.frame_store import DiskFrameStore

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
_BG_CREATION_FLAGS = _CREATION_FLAGS | _BELOW_NORMAL

_CUVID_SEMAPHORE = threading.Semaphore(2)
_CUVID_HIGH_RES_DECODERS = {
    "hevc": "hevc_cuvid",
    "h265": "hevc_cuvid",
    "av1": "av1_cuvid",
}
_PTS_RE = re.compile(r"pts_time:([0-9.]+)")


def _default_worker_config() -> tuple[int, int]:
    """Return (max_workers, ffmpeg_threads) tuned to stay laptop-friendly."""
    cores = os.cpu_count() or 4
    ffmpeg_threads = min(4, max(2, cores // 4))
    if cores <= 6:
        return 2, ffmpeg_threads
    if cores <= 12:
        return 3, ffmpeg_threads
    return 4, ffmpeg_threads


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


def _build_sparse_indices(total_frames: int) -> list[int]:
    """Return binary-subdivision frame indices covering [0, total_frames - 1]."""
    if total_frames <= 0:
        return []
    if total_frames == 1:
        return [0]

    target = min(36, max(16, total_frames // 90))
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


def _encode_cv_frame(
    frame: object,
    max_dim: int = 320,
    grayscale: bool = False,
    quality: int = 65,
) -> bytes | None:
    import cv2

    img = frame
    h, w = img.shape[:2]
    longest = max(h, w)
    if max_dim > 0 and longest > max_dim and longest > 0:
        scale = max_dim / float(longest)
        new_w = max(2, int(round(w * scale)) & ~1)
        new_h = max(2, int(round(h * scale)) & ~1)
        img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)

    if grayscale and len(img.shape) == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    ok_enc, buf = cv2.imencode(
        ".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality]
    )
    if not ok_enc:
        return None
    return buf.tobytes()


class FrameCache:
    """Thread-safe frame cache supporting full-video disk store or RAM sliding window."""

    def __init__(
        self,
        max_dim: int = 320,
        grayscale: bool = False,
        window_size: int = 240,
        jpeg_qscale: int = 11,
        max_workers: int | None = None,
        ffmpeg_threads: int | None = None,
        tier1_size: int = 300,
        chunk_size: int = 600,
        abort_jump_threshold: int = 600,
        evict_margin: int = 40,
        auto_start: bool = True,
        disk_backed: bool = False,
        full_video: bool = False,
    ) -> None:
        default_workers, default_threads = _default_worker_config()
        self._max_dim = max_dim
        self._grayscale = grayscale
        self._disk_backed = disk_backed
        self._full_video = full_video
        self._window_size = window_size
        self._jpeg_qscale = jpeg_qscale
        self._max_workers = max(
            1, max_workers if max_workers is not None else default_workers
        )
        self._ffmpeg_threads = max(
            1, ffmpeg_threads if ffmpeg_threads is not None else default_threads
        )
        self._tier1_size = max(1, tier1_size)
        self._chunk_size = max(1, chunk_size)
        self._effective_chunk_size = self._chunk_size
        self._abort_jump_threshold = max(100, abort_jump_threshold)
        self._evict_margin = evict_margin
        self._hard_cap = window_size + evict_margin * 2
        self._auto_start = auto_start

        self._cache_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._startup_kf_ready = threading.Event()

        self._file_path: Path | None = None
        self._total_frames: int = 0
        self._fps: float = 30.0
        self._fps_str: str = "30"
        self._width: int = 0
        self._height: int = 0
        self._codec_name: str = ""
        self._hw_mode: str = "cpu"

        self._generation: int = 0
        self._priority_epoch: int = 0
        self._anchor_center: int = 0
        self._target_center: int = 0
        self._direction: int = 1
        self._stride: int = 1
        self._stop_flag: bool = False

        # RAM sliding-window storage (when disk_backed=False)
        self._frames: dict[int, bytes] = {}
        # Disk segmented storage (when disk_backed=True)
        self._store: DiskFrameStore | None = None
        self._attempted: set[int] = set()

        # Sparse global map (<= 36 points) & separate live ahead keyframes
        self._sparse_frames: dict[int, bytes] = {}
        self._kf_frames: dict[int, bytes] = {}
        self._sparse_done: bool = False
        self._sparse_thread: threading.Thread | None = None
        self._kf_covered_ranges: list[tuple[int, int]] = []

        # Dynamic persistent worker pool (dense full-frame backfill)
        self._workers: list[threading.Thread] = []
        self._in_flight_chunks: dict[int, tuple[int, int]] = {}

        # Dedicated independent keyframe-ahead thread (0ms startup, never blocked)
        self._kf_wake = threading.Event()
        self._kf_thread: threading.Thread | None = None
        self._kf_epoch: int = 0
        self._kf_active_range: tuple[int, int] | None = None
        self._kf_stream_cursor: int = 0
        self._kf_started_at: float = 0.0
        self._kf_proc: subprocess.Popen[bytes] | None = None

        # Active ffmpeg dense subprocesses and their (lo, hi, epoch) metadata
        self._active_proc_meta: dict[
            subprocess.Popen[bytes], tuple[int, int, int]
        ] = {}
        self._killed_pids: set[int] = set()

        # Non-discarding single-flight Latest-Wins cold decoder
        self._cold_cv = threading.Condition()
        self._cold_worker: threading.Thread | None = None
        self._cold_latest_seq: int = 0
        self._cold_active_seq: int = 0
        self._cold_pending: tuple[int, int, bool, int] | None = None
        self._cold_waiters: dict[
            int, tuple[threading.Event, list[bytes | None]]
        ] = {}
        self._sync_cap: object | None = None

    @property
    def cache_dir(self) -> Path | None:
        with self._cache_lock:
            return self._store.cache_dir if self._store is not None else None

    def _select_initial_hw_mode(
        self, width: int, height: int, codec_name: str
    ) -> str:
        # Only use cuvid resize for high-res (>= 2.5MP) HEVC/AV1 where GPU resize
        # avoids PCIe bottleneck; <= 1080p h264 is much faster on CPU.
        if (
            self._max_dim > 0
            and width * height >= 2_500_000
            and codec_name in _CUVID_HIGH_RES_DECODERS
        ):
            return "cuvid"
        return "cpu"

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
        """Reset cache for a new video file and optionally start background workers."""
        self.close()
        total = max(1, int(total_frames))
        store = DiskFrameStore(total) if self._disk_backed else None

        with self._cache_lock:
            self._file_path = file_path
            self._total_frames = total
            self._fps = fps if fps > 0 else 30.0
            self._fps_str = fps_str or f"{self._fps:.6f}"
            self._width = max(0, int(width))
            self._height = max(0, int(height))
            self._codec_name = (codec_name or "").strip().lower()
            self._hw_mode = self._select_initial_hw_mode(
                self._width, self._height, self._codec_name
            )
            if self._full_video:
                self._effective_chunk_size = max(
                    self._chunk_size, min(1800, int(round(self._fps * 6)))
                )
            else:
                self._effective_chunk_size = self._chunk_size

            self._generation += 1
            self._priority_epoch = 0
            self._anchor_center = 0
            self._target_center = 0
            self._direction = 1
            self._stride = 1
            self._stop_flag = False
            self._frames.clear()
            self._store = store
            self._attempted.clear()
            self._in_flight_chunks.clear()
            self._kf_active_range = None
            self._kf_stream_cursor = 0
            self._kf_started_at = 0.0
            self._kf_epoch = 0
            self._kf_covered_ranges.clear()
            with self._proc_lock:
                self._killed_pids.clear()
            self._sparse_frames.clear()
            self._kf_frames.clear()
            self._sparse_done = not self._disk_backed
            self._stop_event.clear()
            if self._disk_backed and self._full_video and self._auto_start:
                self._startup_kf_ready.clear()
            else:
                self._startup_kf_ready.set()

        if self._auto_start:
            # Rocket-Start: give movcut-kf-ahead exclusive priority for opening frames
            self._ensure_kf_worker_started()
            self._ensure_workers_started()
        if self._disk_backed:
            self._ensure_sparse_started()

    def _ensure_workers_started(self) -> None:
        with self._cache_lock:
            if self._stop_flag or self._file_path is None:
                return
            alive = [w for w in self._workers if w.is_alive()]
            self._workers = alive
            needed = self._max_workers - len(alive)
            for idx in range(needed):
                worker_id = len(self._workers) + idx
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(worker_id,),
                    daemon=True,
                    name=f"movcut-worker-{worker_id}",
                )
                self._workers.append(t)
                t.start()
        self._wake_event.set()

    def _ensure_kf_worker_started(self) -> None:
        with self._cache_lock:
            if (
                self._stop_flag
                or self._file_path is None
                or not (self._disk_backed and self._full_video)
            ):
                return
            if self._kf_thread is not None and self._kf_thread.is_alive():
                return
            self._kf_thread = threading.Thread(
                target=self._kf_worker_loop,
                daemon=True,
                name="movcut-kf-ahead",
            )
            self._kf_thread.start()
        self._kf_wake.set()

    def _kill_kf_proc(self) -> None:
        with self._proc_lock:
            proc = self._kf_proc
            if proc is not None and proc.pid is not None:
                self._killed_pids.add(proc.pid)
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def _ensure_sparse_started(self) -> None:
        with self._cache_lock:
            if self._stop_flag or self._file_path is None or not self._disk_backed:
                return
            if self._sparse_thread is not None and self._sparse_thread.is_alive():
                return
            self._sparse_thread = threading.Thread(
                target=self._sparse_loop,
                daemon=True,
                name="movcut-sparse-map",
            )
            self._sparse_thread.start()

    def _ensure_cold_worker_started(self) -> None:
        with self._cold_cv:
            if self._cold_worker is not None and self._cold_worker.is_alive():
                return
            self._cold_worker = threading.Thread(
                target=self._cold_decode_loop,
                daemon=True,
                name="movcut-cold-decode",
            )
            self._cold_worker.start()

    def _terminate_procs(
        self, keep_near_center: int | None = None, direction: int = 1
    ) -> None:
        """Kill active ffmpeg procs, sparing any decoding ahead of keep_near_center."""
        with self._proc_lock:
            items = list(self._active_proc_meta.items())
            to_kill: list[subprocess.Popen[bytes]] = []
            for proc, (lo, hi, _epoch) in items:
                if keep_near_center is not None:
                    if direction >= 0:
                        if keep_near_center - 400 <= hi and lo <= keep_near_center + 12000:
                            continue
                    else:
                        if lo <= keep_near_center + 400 and hi >= keep_near_center - 12000:
                            continue
                if proc.pid is not None:
                    self._killed_pids.add(proc.pid)
                to_kill.append(proc)
        for proc in to_kill:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        """Stop all workers, terminate active ffmpeg processes, and delete temp store."""
        with self._cache_lock:
            self._stop_flag = True
            self._generation += 1
            workers = list(self._workers)
            self._workers.clear()
            self._in_flight_chunks.clear()
            self._kf_active_range = None
            self._kf_covered_ranges.clear()
            kf_thread = self._kf_thread
            self._kf_thread = None
            sparse_thread = self._sparse_thread
            self._sparse_thread = None

        self._stop_event.set()
        self._startup_kf_ready.set()
        self._wake_event.set()
        self._kf_wake.set()
        self._terminate_procs(keep_near_center=None)
        self._kill_kf_proc()

        with self._cold_cv:
            cold_worker = self._cold_worker
            self._cold_worker = None
            self._cold_pending = None
            self._cold_active_seq = 0
            for ev, slot in self._cold_waiters.values():
                slot[0] = None
                ev.set()
            self._cold_waiters.clear()
            self._cold_cv.notify_all()

        for w in workers:
            if w.is_alive():
                w.join(timeout=2.0)
        if kf_thread is not None and kf_thread.is_alive():
            kf_thread.join(timeout=2.0)
        if sparse_thread is not None and sparse_thread.is_alive():
            sparse_thread.join(timeout=2.0)
        if cold_worker is not None and cold_worker.is_alive():
            cold_worker.join(timeout=2.0)

        if self._sync_cap is not None:
            try:
                self._sync_cap.release()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._sync_cap = None

        with self._cache_lock:
            self._frames.clear()
            self._attempted.clear()
            self._sparse_frames.clear()
            self._kf_frames.clear()
            store = self._store
            self._store = None
            self._file_path = None

        if store is not None:
            store.close()

    def release_memory(self) -> None:
        """Abort active workers and clear cached frames without closing the video."""
        with self._cache_lock:
            self._generation += 1
            self._priority_epoch += 1
            self._frames.clear()
            self._attempted.clear()
            self._in_flight_chunks.clear()
            self._kf_active_range = None
            self._kf_epoch += 1
            self._kf_covered_ranges.clear()
            store = self._store
        self._terminate_procs(keep_near_center=None)
        self._kill_kf_proc()
        if store is not None:
            store.clear()

    def _has_frame_locked(self, frame_idx: int) -> bool:
        if self._store is not None:
            return self._store.has(frame_idx)
        return frame_idx in self._frames

    def _get_cached_frame_locked(self, frame_idx: int) -> bytes | None:
        if self._store is not None:
            return self._store.get(frame_idx)
        return self._frames.get(frame_idx)

    def _put_frame(self, frame_idx: int, data: bytes, gen: int) -> None:
        with self._cache_lock:
            if self._generation != gen or self._stop_flag:
                return
            store = self._store
            center = self._target_center
            if store is None:
                self._frames[frame_idx] = data
                return
        store.put_many({frame_idx: data}, center_frame=center)

    def request_center(
        self, center_frame: int, direction: int = 1, stride: int = 1
    ) -> dict[str, int | str | bool]:
        """Update target center/direction/stride and wake dense + keyframe workers."""
        should_abort_far = False
        should_abort_kf = False
        clamped = 0
        with self._cache_lock:
            clamped = max(0, min(self._total_frames - 1, int(center_frame)))
            dir_norm = 1 if direction >= 0 else -1
            stride_norm = max(1, min(120, abs(int(stride)) if stride else 1))

            max_idx = self._total_frames - 1
            probe_offsets = (0, 20, 40, 80, 160)
            area_cached = all(
                self._has_frame_locked(
                    max(0, min(max_idx, clamped + dir_norm * off))
                )
                for off in probe_offsets
            )
            if dir_norm >= 0:
                covered_dense = any(
                    clamped - 200 <= hi and lo <= clamped + 2000
                    for lo, hi in self._in_flight_chunks.values()
                )
            else:
                covered_dense = any(
                    lo <= clamped + 200 and hi >= clamped - 2000
                    for lo, hi in self._in_flight_chunks.values()
                )
            kf_rng = self._kf_active_range
            if kf_rng is not None:
                kf_lo, kf_hi = kf_rng
                cursor = self._kf_stream_cursor
                kf_age = time.monotonic() - self._kf_started_at
                # Give newly spawned keyframe workers 5s startup grace on huge 10GB MP4s
                # before considering them fallen behind the playhead.
                covered_kf = (
                    (kf_lo - 400 <= clamped <= kf_hi + 400)
                    and (
                        kf_age < 5.0
                        or clamped <= max(kf_lo, cursor) + 6000
                        or kf_hi - kf_lo <= 6000
                    )
                )
            else:
                covered_kf = False
            jumped_far = (
                abs(clamped - self._anchor_center) > self._abort_jump_threshold
            )

            self._target_center = clamped
            self._direction = dir_norm
            self._stride = stride_norm

            if kf_rng is not None and not covered_kf:
                self._kf_epoch += 1
                should_abort_kf = True

            # Smoothly advance anchor when moving into active ahead workers
            # so continuous forward stepping never self-kills ahead prefetchers.
            if covered_dense:
                self._anchor_center = clamped
            elif jumped_far and not area_cached:
                self._priority_epoch += 1
                self._anchor_center = clamped
                should_abort_far = True

            store = self._store
            total = self._total_frames
            hw_mode = self._hw_mode
            sparse_count = len(self._sparse_frames) + len(self._kf_frames)
            sparse_done = self._sparse_done
            ram_count = len(self._frames)
            cached_min = min(self._frames) if ram_count else -1
            cached_max = max(self._frames) if ram_count else -1

        if should_abort_kf:
            self._kill_kf_proc()
        if should_abort_far:
            self._terminate_procs(keep_near_center=clamped, direction=dir_norm)

        self._ensure_workers_started()
        self._ensure_kf_worker_started()
        self._wake_event.set()
        self._kf_wake.set()

        if store is not None:
            st = store.stats()
            count = st["cached_count"]
            disk_bytes = st["disk_bytes"]
            disk_cap_bytes = st["disk_cap_bytes"]
            target_count = total
        else:
            count = ram_count
            disk_bytes = 0
            disk_cap_bytes = 0
            target_count = min(total, self._window_size)

        return {
            "center": clamped,
            "cached_min": cached_min,
            "cached_max": cached_max,
            "count": count,
            "target_count": target_count,
            "cached_count": count,
            "total_frames": total,
            "sparse_count": sparse_count,
            "sparse_done": sparse_done,
            "disk_bytes": disk_bytes,
            "disk_cap_bytes": disk_cap_bytes,
            "hw_accel": hw_mode,
        }

    def get_stats(self) -> dict[str, int | str | bool]:
        with self._cache_lock:
            store = self._store
            total = self._total_frames
            ram_count = len(self._frames)
            sparse_count = len(self._sparse_frames) + len(self._kf_frames)
            sparse_done = self._sparse_done
            hw_mode = self._hw_mode

        if store is not None:
            st = store.stats()
            cached_count = st["cached_count"]
            disk_bytes = st["disk_bytes"]
            disk_cap_bytes = st["disk_cap_bytes"]
        else:
            cached_count = ram_count
            disk_bytes = 0
            disk_cap_bytes = 0

        return {
            "cached_count": cached_count,
            "total_frames": total,
            "sparse_count": sparse_count,
            "sparse_done": sparse_done,
            "disk_bytes": disk_bytes,
            "disk_cap_bytes": disk_cap_bytes,
            "hw_accel": hw_mode,
        }

    def get_sparse_map(self) -> tuple[list[tuple[int, bytes]], bool]:
        with self._cache_lock:
            items = sorted(self._sparse_frames.items(), key=lambda kv: kv[0])
            done = self._sparse_done
        return items, done

    def get_keyframes_in_range(
        self, start_frame: int, end_frame: int, max_items: int = 240
    ) -> list[tuple[int, bytes]]:
        """Return sorted keyframe/sparse samples within [start_frame, end_frame]."""
        lo = int(start_frame)
        hi = int(end_frame)
        limit = max(1, min(400, int(max_items)))
        with self._cache_lock:
            merged: dict[int, bytes] = {}
            for k, v in self._sparse_frames.items():
                if lo <= k <= hi:
                    merged[k] = v
            for k, v in self._kf_frames.items():
                if lo <= k <= hi:
                    merged[k] = v
        hits = sorted(merged.items(), key=lambda kv: kv[0])
        if len(hits) > limit:
            step = len(hits) / float(limit)
            hits = [hits[int(i * step)] for i in range(limit)]
        return hits

    def get_frame(self, frame_idx: int, exact: bool = False) -> bytes | None:
        """Return cached JPEG or decode via non-discarding single-flight worker.

        Only supersedes *pending unstarted* waiters; an actively running cold decode
        always delivers its frame so continuous stepping keeps updating live.
        """
        with self._cache_lock:
            if self._file_path is None:
                return None
            idx = max(0, min(self._total_frames - 1, int(frame_idx)))
            cached = self._get_cached_frame_locked(idx)
            gen = self._generation
        if cached is not None:
            return cached

        self._ensure_cold_worker_started()

        ev = threading.Event()
        slot: list[bytes | None] = [None]
        with self._cold_cv:
            self._cold_latest_seq += 1
            seq = self._cold_latest_seq
            # Supersede only pending (unstarted) waiters, never the active decode
            for old_seq, (old_ev, old_slot) in list(self._cold_waiters.items()):
                if old_seq == self._cold_active_seq:
                    continue
                old_slot[0] = None
                old_ev.set()
                del self._cold_waiters[old_seq]
            self._cold_waiters[seq] = (ev, slot)
            use_exact = bool(exact or not self._disk_backed)
            self._cold_pending = (seq, idx, use_exact, gen)
            self._cold_cv.notify_all()

        ev.wait(timeout=6.0)
        with self._cold_cv:
            self._cold_waiters.pop(seq, None)
        return slot[0]

    def _decode_single_ffmpeg(
        self, file_path: Path, frame_idx: int
    ) -> bytes | None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()
        start_sec = frame_idx / self._fps
        cmd = [
            ffmpeg_path,
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            f"{start_sec:.6f}",
            "-i",
            str(file_path),
            "-an",
            "-sn",
            "-dn",
            "-fps_mode",
            "cfr",
            "-r",
            self._fps_str,
            "-frames:v",
            "1",
        ]
        if self._max_dim > 0:
            scaled = _compute_scaled_size(
                self._width, self._height, self._max_dim
            )
            if scaled is not None:
                cmd.extend(
                    ["-vf", f"scale={scaled[0]}:{scaled[1]}:flags=fast_bilinear"]
                )
            else:
                cmd.extend(
                    ["-vf", f"scale={self._max_dim}:-2:flags=fast_bilinear"]
                )
        cmd.extend(
            [
                "-c:v",
                "mjpeg",
                "-q:v",
                str(self._jpeg_qscale),
                "-f",
                "image2pipe",
                "pipe:1",
            ]
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                creationflags=_CREATION_FLAGS,
                timeout=5.0,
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

    def _decode_single_cv(self, file_path: Path, frame_idx: int) -> bytes | None:
        try:
            import cv2
        except ImportError:
            return None

        if self._sync_cap is None:
            self._sync_cap = cv2.VideoCapture(str(file_path))
        cap = self._sync_cap
        if cap is None or not cap.isOpened():  # type: ignore[attr-defined]
            return None
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)  # type: ignore[attr-defined]
        ok, frame = cap.read()  # type: ignore[attr-defined]
        if not ok or frame is None:
            return None
        cv_quality = 65 if self._max_dim > 0 else 88
        return _encode_cv_frame(
            frame,
            max_dim=self._max_dim,
            grayscale=self._grayscale,
            quality=cv_quality,
        )

    def _cold_decode_loop(self) -> None:
        while True:
            with self._cold_cv:
                while self._cold_pending is None:
                    with self._cache_lock:
                        if self._stop_flag:
                            return
                    self._cold_cv.wait(timeout=0.5)
                seq, idx, use_exact, gen = self._cold_pending
                self._cold_pending = None
                self._cold_active_seq = seq

            with self._cache_lock:
                if (
                    self._stop_flag
                    or self._generation != gen
                    or self._file_path is None
                ):
                    data = None
                    file_path = None
                else:
                    data = self._get_cached_frame_locked(idx)
                    file_path = self._file_path

            if data is None and file_path is not None:
                if use_exact:
                    data = self._decode_single_ffmpeg(file_path, idx)
                    if data is None:
                        data = self._decode_single_cv(file_path, idx)
                else:
                    data = self._decode_single_cv(file_path, idx)
                    if data is None:
                        data = self._decode_single_ffmpeg(file_path, idx)

                if data is not None:
                    self._put_frame(idx, data, gen)

            with self._cold_cv:
                if self._cold_active_seq == seq:
                    self._cold_active_seq = 0
                waiter = self._cold_waiters.pop(seq, None)
                if waiter is not None:
                    ev, slot = waiter
                    slot[0] = data
                    ev.set()

    def get_cached_batch(
        self, start_frame: int, count: int
    ) -> list[tuple[int, bytes]]:
        """Return cached frames in [start_frame, start_frame + count) without blocking."""
        with self._cache_lock:
            if self._file_path is None or count <= 0:
                return []
            store = self._store
            if store is None:
                start = max(0, int(start_frame))
                end = min(self._total_frames, start + int(count))
                batch: list[tuple[int, bytes]] = []
                for idx in range(start, end):
                    data = self._frames.get(idx)
                    if data is not None:
                        batch.append((idx, data))
                return batch
        return store.get_batch(start_frame, count)

    def get_cached_stride(
        self, start_frame: int, step: int, count: int
    ) -> list[tuple[int, bytes]]:
        """Return cached frames along start_frame + k * step without blocking."""
        with self._cache_lock:
            if self._file_path is None or count <= 0 or step == 0:
                return []
            store = self._store
            if store is None:
                out: list[tuple[int, bytes]] = []
                idx = int(start_frame)
                max_idx = self._total_frames - 1
                for _ in range(int(count)):
                    if idx < 0 or idx > max_idx:
                        break
                    data = self._frames.get(idx)
                    if data is not None:
                        out.append((idx, data))
                    idx += step
                return out
        return store.get_stride(start_frame, step, count)

    def _evict_outside_ram(self, center: int) -> None:
        with self._cache_lock:
            if self._store is not None:
                return
            total = self._total_frames
            full_lo, full_hi = _compute_window(center, total, self._window_size)
            lo = full_lo - self._evict_margin
            hi = full_hi + self._evict_margin
            stale = [k for k in self._frames if k < lo or k > hi]
            for k in stale:
                del self._frames[k]
            stale_att = [k for k in self._attempted if k < lo or k > hi]
            for k in stale_att:
                self._attempted.discard(k)
            if len(self._frames) > self._hard_cap:
                excess = len(self._frames) - self._hard_cap
                farthest = sorted(
                    self._frames.keys(),
                    key=lambda f: abs(f - center),
                    reverse=True,
                )[:excess]
                for k in farthest:
                    del self._frames[k]

    def _is_range_in_flight_locked(self, lo: int, hi: int) -> bool:
        for fl, fh in self._in_flight_chunks.values():
            if not (hi < fl or lo > fh):
                return True
        return False

    def _is_kf_range_covered_locked(self, lo: int, hi: int) -> bool:
        for cl, ch in self._kf_covered_ranges:
            if cl <= lo + 200 and ch >= lo + min(1500, (hi - lo) // 2):
                return True
        return False

    def _find_first_chunk_locked(
        self, lo: int, hi: int, chunk_size: int, from_end: bool = False
    ) -> tuple[int, int] | None:
        if lo > hi:
            return None
        if not from_end:
            cur = lo
            while cur <= hi:
                while cur <= hi and (
                    self._has_frame_locked(cur)
                    or cur in self._attempted
                    or self._is_range_in_flight_locked(cur, cur)
                ):
                    cur += 1
                if cur > hi:
                    return None
                span_start = cur
                while (
                    cur <= hi
                    and (cur - span_start) < chunk_size
                    and not self._has_frame_locked(cur)
                    and cur not in self._attempted
                    and not self._is_range_in_flight_locked(cur, cur)
                ):
                    cur += 1
                return span_start, cur - span_start
            return None

        cur = hi
        while cur >= lo:
            while cur >= lo and (
                self._has_frame_locked(cur)
                or cur in self._attempted
                or self._is_range_in_flight_locked(cur, cur)
            ):
                cur -= 1
            if cur < lo:
                return None
            span_end = cur
            while (
                cur >= lo
                and (span_end - cur) < chunk_size
                and not self._has_frame_locked(cur)
                and cur not in self._attempted
                and not self._is_range_in_flight_locked(cur, cur)
            ):
                cur -= 1
            span_start = cur + 1
            return span_start, span_end - span_start + 1
        return None

    def _claim_next_task(
        self, worker_id: int
    ) -> tuple[str, int, int, int, int, int] | None:
        """Dynamically claim highest-priority dense chunk for worker_id."""
        with self._cache_lock:
            if self._stop_flag or self._file_path is None:
                return None
            gen = self._generation
            epoch = self._priority_epoch
            center = self._target_center
            direction = self._direction
            total = self._total_frames
            max_idx = max(0, total - 1)

            csize_main = self._effective_chunk_size
            # Priority 1: Immediate neighborhood (tagged is_tier1=1 for fast CPU start)
            if not self._full_video:
                t1_lo, t1_hi = _compute_window(center, total, self._tier1_size)
                win_lo, win_hi = _compute_window(center, total, self._window_size)
                search_plan: list[tuple[int, int, int, bool, int]] = [
                    (t1_lo, t1_hi, self._tier1_size, False, 1),
                    (min(total, t1_hi + 1), win_hi, csize_main, False, 0),
                    (win_lo, max(-1, t1_lo - 1), csize_main, True, 0),
                ]
            elif direction >= 0:
                t1_lo = max(0, center - 60)
                t1_hi = min(max_idx, center + self._tier1_size)
                near_ahead_hi = min(max_idx, t1_hi + 6000)
                near_back_lo = max(0, t1_lo - 1800)
                search_plan = [
                    (center, t1_hi, self._tier1_size, False, 1),
                    (t1_lo, max(-1, center - 1), self._tier1_size, True, 1),
                    (min(total, t1_hi + 1), near_ahead_hi, csize_main, False, 0),
                    (near_back_lo, max(-1, t1_lo - 1), csize_main, True, 0),
                    (min(total, near_ahead_hi + 1), max_idx, csize_main, False, 0),
                    (0, max(-1, near_back_lo - 1), csize_main, True, 0),
                ]
            else:
                t1_lo = max(0, center - self._tier1_size)
                t1_hi = min(max_idx, center + 60)
                near_ahead_lo = max(0, t1_lo - 6000)
                near_back_hi = min(max_idx, t1_hi + 1800)
                search_plan = [
                    (t1_lo, center, self._tier1_size, True, 1),
                    (min(total, center + 1), t1_hi, self._tier1_size, False, 1),
                    (near_ahead_lo, max(-1, t1_lo - 1), csize_main, True, 0),
                    (min(total, t1_hi + 1), near_back_hi, csize_main, False, 0),
                    (0, max(-1, near_ahead_lo - 1), csize_main, True, 0),
                    (min(total, near_back_hi + 1), max_idx, csize_main, False, 0),
                ]

            for lo, hi, csize, from_end, is_tier1 in search_plan:
                found = self._find_first_chunk_locked(
                    lo, hi, csize, from_end=from_end
                )
                if found is not None:
                    start, count = found
                    self._in_flight_chunks[worker_id] = (
                        start,
                        start + count - 1,
                    )
                    return ("dense", start, count, is_tier1, gen, epoch)

            return None

    def _build_ffmpeg_dense_cmd(
        self,
        ffmpeg_path: str,
        file_path: Path,
        start_frame: int,
        count: int,
        hw_mode: str,
    ) -> list[str]:
        start_sec = start_frame / self._fps
        scaled = _compute_scaled_size(self._width, self._height, self._max_dim)
        cmd = [ffmpeg_path, "-nostdin", "-loglevel", "error"]
        use_cuvid = (
            hw_mode == "cuvid" and self._codec_name in _CUVID_HIGH_RES_DECODERS
        )
        if use_cuvid:
            dec = _CUVID_HIGH_RES_DECODERS[self._codec_name]
            cmd.extend(["-threads", "2", "-c:v", dec])
            if scaled is not None:
                cmd.extend(["-resize", f"{scaled[0]}x{scaled[1]}"])
        else:
            cmd.extend(["-threads", str(self._ffmpeg_threads)])

        cmd.extend(
            [
                "-ss",
                f"{start_sec:.6f}",
                "-i",
                str(file_path),
                "-an",
                "-sn",
                "-dn",
                "-fps_mode",
                "cfr",
                "-r",
                self._fps_str,
                "-frames:v",
                str(count),
            ]
        )
        vf_parts: list[str] = []
        if not use_cuvid and self._max_dim > 0:
            if scaled is not None:
                vf_parts.append(
                    f"scale={scaled[0]}:{scaled[1]}:flags=fast_bilinear"
                )
            else:
                vf_parts.append(
                    f"scale={self._max_dim}:-2:flags=fast_bilinear"
                )
        if self._grayscale:
            vf_parts.append("format=gray")
        if vf_parts:
            cmd.extend(["-vf", ",".join(vf_parts)])
        cmd.extend(
            [
                "-c:v",
                "mjpeg",
                "-q:v",
                str(self._jpeg_qscale),
                "-f",
                "image2pipe",
                "pipe:1",
            ]
        )
        return cmd

    def _stream_keyframes_ffmpeg(
        self,
        ffmpeg_path: str,
        file_path: Path,
        kf_lo: int,
        kf_hi: int,
        gen: int,
        my_epoch: int,
        is_continuous: bool = False,
    ) -> int:
        """Stream only keyframes in [kf_lo, kf_hi] with exact pts_time from showinfo.

        When is_continuous=True, omits -t cutoff so a single ffmpeg process streams
        unbroken to EOF with smart ahead-pacing (pauses if >30,000f ahead of playhead).
        """
        with self._cache_lock:
            if self._stop_flag or self._generation != gen:
                return 0
            fps = self._fps
            total = self._total_frames
            width = self._width
            height = self._height
            threads = self._ffmpeg_threads
            qscale = self._jpeg_qscale
            self._kf_stream_cursor = kf_lo

        start_sec = kf_lo / fps
        scaled = _compute_scaled_size(width, height, self._max_dim)
        scale_filter = (
            f"scale={scaled[0]}:{scaled[1]}:flags=fast_bilinear"
            if scaled is not None
            else f"scale={self._max_dim}:-2:flags=fast_bilinear"
        )
        cmd = [
            ffmpeg_path,
            "-nostdin",
            "-skip_frame",
            "nokey",
            "-threads",
            str(threads),
            "-ss",
            f"{start_sec:.6f}",
            "-i",
            str(file_path),
        ]
        if not is_continuous:
            dur_sec = max(0.5, (kf_hi - kf_lo + 1) / fps)
            cmd.extend(["-t", f"{dur_sec:.6f}"])
        cmd.extend(
            [
                "-an",
                "-sn",
                "-dn",
                "-vf",
                f"{scale_filter},showinfo",
                "-fps_mode",
                "vfr",
                "-c:v",
                "mjpeg",
                "-q:v",
                str(qscale),
                "-f",
                "image2pipe",
                "pipe:1",
            ]
        )

        emitted = 0
        aborted = False
        buf = bytearray()
        pts_q: queue.Queue[float | None] = queue.Queue()

        def read_stderr(stream: object) -> None:
            try:
                assert stream is not None
                for raw_line in stream:  # type: ignore[union-attr]
                    line = raw_line.decode("utf-8", errors="ignore")
                    m = _PTS_RE.search(line)
                    if m:
                        pts_q.put(float(m.group(1)))
            except Exception:
                pass
            finally:
                pts_q.put(None)

        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_BG_CREATION_FLAGS,
        ) as proc:
            with self._proc_lock:
                self._kf_proc = proc
            with self._cache_lock:
                self._kf_started_at = time.monotonic()
            stderr_thread = threading.Thread(
                target=read_stderr, args=(proc.stderr,), daemon=True
            )
            stderr_thread.start()
            try:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                while True:
                    with self._cache_lock:
                        if self._stop_flag or self._generation != gen:
                            aborted = True
                            break
                        if self._kf_epoch != my_epoch:
                            if not (
                                kf_lo - 400
                                <= self._target_center
                                <= kf_hi + 400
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

                        try:
                            rel_pts = pts_q.get(timeout=2.0)
                        except queue.Empty:
                            rel_pts = None
                        if rel_pts is None:
                            aborted = True
                            break

                        frame_idx = max(
                            0,
                            min(
                                total - 1,
                                int(round((start_sec + rel_pts) * fps)),
                            ),
                        )
                        with self._cache_lock:
                            if not self._stop_flag and self._generation == gen:
                                self._kf_frames[frame_idx] = jpg
                                self._kf_stream_cursor = frame_idx
                                if len(self._kf_frames) > 4000:
                                    # Evict frames farthest BEHIND playhead; never drop ahead frames
                                    center_now = self._target_center
                                    behind = [
                                        f
                                        for f in self._kf_frames
                                        if f < center_now - 3000
                                    ]
                                    if behind:
                                        drop_k = min(behind)
                                    else:
                                        drop_k = max(
                                            self._kf_frames.keys(),
                                            key=lambda f: abs(f - center_now),
                                        )
                                    self._kf_frames.pop(drop_k, None)
                        emitted += 1
                        if emitted == 8:
                            self._startup_kf_ready.set()

                        # Smart ahead pacing for continuous forward stream
                        if is_continuous:
                            while True:
                                with self._cache_lock:
                                    if (
                                        self._stop_flag
                                        or self._generation != gen
                                        or self._kf_epoch != my_epoch
                                    ):
                                        aborted = True
                                        break
                                    ahead = frame_idx - self._target_center
                                    if ahead <= 30000:
                                        break
                                if self._stop_event.wait(0.05):
                                    aborted = True
                                    break
                            if aborted:
                                break
                    if aborted:
                        break

                # Detect external proc.kill() even when os.read() exited via EOF
                with self._proc_lock:
                    if proc.pid is not None and proc.pid in self._killed_pids:
                        aborted = True
                with self._cache_lock:
                    if self._stop_flag or self._generation != gen:
                        aborted = True

                if aborted and proc.poll() is None:
                    proc.kill()
                proc.wait()
            finally:
                self._startup_kf_ready.set()
                with self._proc_lock:
                    if proc.pid is not None:
                        self._killed_pids.discard(proc.pid)
                    if self._kf_proc is proc:
                        self._kf_proc = None
                stderr_thread.join(timeout=1.5)

        if not aborted and emitted > 0:
            with self._cache_lock:
                if self._generation == gen and not self._stop_flag:
                    self._kf_covered_ranges.append((kf_lo, kf_hi))
                    if len(self._kf_covered_ranges) > 256:
                        del self._kf_covered_ranges[:-256]
        return emitted

    def _run_pipe_once(
        self,
        cmd: list[str],
        start_frame: int,
        count: int,
        frame_step: int,
        gen: int,
        my_epoch: int,
        chunk_lo: int,
        chunk_hi: int,
    ) -> tuple[bool, bool, int]:
        """Stream JPEG frames from ffmpeg pipe and write at start_frame + k * frame_step."""
        emitted = 0
        aborted = False
        pending: dict[int, bytes] = {}
        buf = bytearray()

        def flush_pending() -> None:
            if not pending:
                return
            need_evict = False
            evict_center = chunk_lo
            with self._cache_lock:
                if self._generation != gen or self._stop_flag:
                    pending.clear()
                    return
                store = self._store
                evict_center = self._target_center
                if store is None:
                    self._frames.update(pending)
                    if len(self._frames) > self._hard_cap:
                        need_evict = True
                    pending.clear()
            if store is not None:
                batch = dict(pending)
                pending.clear()
                store.put_many(batch, center_frame=evict_center)
            elif need_evict:
                self._evict_outside_ram(evict_center)

        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_BG_CREATION_FLAGS,
        ) as proc:
            with self._proc_lock:
                self._active_proc_meta[proc] = (chunk_lo, chunk_hi, my_epoch)
            try:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                while emitted < count:
                    with self._cache_lock:
                        if self._stop_flag or self._generation != gen:
                            aborted = True
                            break
                        if self._priority_epoch != my_epoch:
                            target = self._target_center
                            cur_dir = self._direction
                            if cur_dir >= 0:
                                keep = target - 400 <= chunk_hi and chunk_lo <= target + 12000
                            else:
                                keep = chunk_lo <= target + 400 and chunk_hi >= target - 12000
                            if not keep:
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
                        pending[start_frame + emitted * frame_step] = jpg
                        emitted += 1
                        flush_threshold = 4 if emitted <= 32 else 16
                        if len(pending) >= flush_threshold:
                            flush_pending()

                # Detect external proc.kill() even when os.read() returned EOF (b"")
                # Prevents false CUVID->CPU demotion & _attempted poisoning!
                with self._proc_lock:
                    if proc.pid is not None and proc.pid in self._killed_pids:
                        aborted = True
                with self._cache_lock:
                    if self._stop_flag or self._generation != gen:
                        aborted = True

                if aborted and proc.poll() is None:
                    proc.kill()
                flush_pending()
                rc = proc.wait()
            finally:
                with self._proc_lock:
                    if proc.pid is not None:
                        self._killed_pids.discard(proc.pid)
                    self._active_proc_meta.pop(proc, None)

        return (not aborted and rc == 0 and emitted > 0), aborted, emitted

    def _kf_worker_loop(self) -> None:
        """Dedicated thread streaming keyframes continuously forward with ahead-pacing."""
        while True:
            with self._cache_lock:
                if self._stop_flag or self._file_path is None:
                    return
                gen = self._generation
                kf_epoch = self._kf_epoch
                center = self._target_center
                direction = self._direction
                total = self._total_frames
                file_path = self._file_path
                max_idx = max(0, total - 1)

                if direction >= 0:
                    candidates: list[tuple[int, int, bool]] = [
                        (center, max_idx, True),
                        (max(0, center - 2400), center, False),
                    ]
                else:
                    candidates = [
                        (max(0, center - 6000), center, False),
                        (center, max_idx, True),
                    ]

                chosen: tuple[int, int, bool] | None = None
                for lo, hi, is_cont in candidates:
                    if hi - lo < 30:
                        continue
                    probe_end = min(hi, lo + 6000) if is_cont else hi
                    probe = [
                        lo + (probe_end - lo) * k // 8 for k in range(8)
                    ]
                    dense_covered = all(self._has_frame_locked(f) for f in probe)
                    if dense_covered and not is_cont:
                        continue
                    if self._is_kf_range_covered_locked(lo, probe_end):
                        continue
                    chosen = (lo, hi, is_cont)
                    break

                if chosen is not None:
                    self._kf_active_range = (chosen[0], chosen[1])

            if chosen is None:
                self._kf_wake.wait(timeout=0.5)
                self._kf_wake.clear()
                continue

            kf_lo, kf_hi, is_cont = chosen
            try:
                ffmpeg_path, _ = ensure_ffmpeg_paths()
                self._stream_keyframes_ffmpeg(
                    ffmpeg_path,
                    file_path,
                    kf_lo,
                    kf_hi,
                    gen,
                    kf_epoch,
                    is_continuous=is_cont,
                )
            except Exception:
                pass
            finally:
                with self._cache_lock:
                    self._kf_active_range = None

    def _worker_loop(self, worker_id: int) -> None:
        if self._disk_backed and self._full_video:
            self._startup_kf_ready.wait(timeout=0.5)
        while True:
            task = self._claim_next_task(worker_id)
            if task is None:
                with self._cache_lock:
                    if self._stop_flag or self._file_path is None:
                        return
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue

            _kind, arg1, arg2, is_tier1, gen, epoch = task
            try:
                with self._cache_lock:
                    if (
                        self._stop_flag
                        or self._generation != gen
                        or self._file_path is None
                    ):
                        continue
                    file_path = self._file_path
                    is_full = self._full_video
                    center = self._target_center
                    hw_mode = self._hw_mode

                ffmpeg_path, _ = ensure_ffmpeg_paths()
                start_frame, count = arg1, arg2
                chunk_lo = start_frame
                chunk_hi = start_frame + count - 1
                if not is_full:
                    self._evict_outside_ram(center)

                ok = False
                aborted = False
                # Hybrid GPU+CPU parallelism: Tier-1 starts immediately on CPU
                # (~0.08s startup, no CUDA init wait); wider chunks use non-blocking
                # GPU slot acquire so idle workers immediately run CPU in parallel!
                got_gpu = False
                if hw_mode == "cuvid" and is_tier1 == 0:
                    got_gpu = _CUVID_SEMAPHORE.acquire(blocking=False)

                if got_gpu:
                    try:
                        cmd_gpu = self._build_ffmpeg_dense_cmd(
                            ffmpeg_path,
                            file_path,
                            start_frame,
                            count,
                            hw_mode="cuvid",
                        )
                        ok, aborted, _emitted = self._run_pipe_once(
                            cmd_gpu,
                            start_frame,
                            count,
                            1,
                            gen,
                            epoch,
                            chunk_lo,
                            chunk_hi,
                        )
                    finally:
                        _CUVID_SEMAPHORE.release()

                    if not ok and not aborted:
                        with self._cache_lock:
                            if self._hw_mode == "cuvid":
                                self._hw_mode = "cpu"
                        cmd_cpu = self._build_ffmpeg_dense_cmd(
                            ffmpeg_path,
                            file_path,
                            start_frame,
                            count,
                            hw_mode="cpu",
                        )
                        ok, aborted, _emitted = self._run_pipe_once(
                            cmd_cpu,
                            start_frame,
                            count,
                            1,
                            gen,
                            epoch,
                            chunk_lo,
                            chunk_hi,
                        )
                else:
                    cmd_cpu = self._build_ffmpeg_dense_cmd(
                        ffmpeg_path,
                        file_path,
                        start_frame,
                        count,
                        hw_mode="cpu",
                    )
                    ok, aborted, _emitted = self._run_pipe_once(
                        cmd_cpu,
                        start_frame,
                        count,
                        1,
                        gen,
                        epoch,
                        chunk_lo,
                        chunk_hi,
                    )

                if not aborted:
                    with self._cache_lock:
                        if self._generation == gen and not self._stop_flag:
                            self._attempted.update(
                                range(start_frame, start_frame + count)
                            )
                if not is_full:
                    self._evict_outside_ram(center)
            except Exception:
                pass
            finally:
                with self._cache_lock:
                    self._in_flight_chunks.pop(worker_id, None)

    def _extract_sparse_sample(
        self, ffmpeg_path: str, file_path: Path, frame_idx: int, gen: int
    ) -> None:
        with self._cache_lock:
            if self._stop_flag or self._generation != gen:
                return
            fps = self._fps
        sec = frame_idx / fps
        cmd = [
            ffmpeg_path,
            "-nostdin",
            "-loglevel",
            "error",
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
            "scale=320:-2:flags=fast_bilinear",
            "-c:v",
            "mjpeg",
            "-q:v",
            "11",
            "-f",
            "image2pipe",
            "pipe:1",
        ]
        try:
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
                        jpg = proc.stdout[s_idx : e_idx + 2]
                        with self._cache_lock:
                            if not self._stop_flag and self._generation == gen:
                                self._sparse_frames[frame_idx] = jpg
        except Exception:
            return

    def _sparse_loop(self) -> None:
        # Staged startup: wait for opening keyframes + brief grace period
        # so global moov-table seeks never starve initial Ctrl+Arrow scrubbing.
        self._startup_kf_ready.wait(timeout=0.6)
        if self._stop_event.wait(timeout=0.4):
            return

        with self._cache_lock:
            if self._stop_flag or self._file_path is None:
                return
            file_path = self._file_path
            total = self._total_frames
            gen = self._generation

        ffmpeg_path, _ = ensure_ffmpeg_paths()
        sample_indices = _build_sparse_indices(total)
        with ThreadPoolExecutor(max_workers=1) as pool:
            futures = [
                pool.submit(
                    self._extract_sparse_sample, ffmpeg_path, file_path, idx, gen
                )
                for idx in sample_indices
            ]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    pass
                with self._cache_lock:
                    if self._stop_flag or self._generation != gen:
                        return

        with self._cache_lock:
            if self._generation == gen:
                self._sparse_done = True
