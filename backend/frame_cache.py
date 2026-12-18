"""Sliding-window RAM frame cache (fast 256px gray & original-resolution color) using parallel ffmpeg."""

from __future__ import annotations

import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from backend.ffmpeg_locator import ensure_ffmpeg_paths

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_CUVID_DECODERS = {
    "h264": "h264_cuvid",
    "hevc": "hevc_cuvid",
    "h265": "hevc_cuvid",
    "av1": "av1_cuvid",
    "vp9": "vp9_cuvid",
    "vp8": "vp8_cuvid",
    "mpeg4": "mpeg4_cuvid",
    "mpeg2video": "mpeg2_cuvid",
    "mpeg1video": "mpeg1_cuvid",
    "vc1": "vc1_cuvid",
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


def _encode_cv_frame(
    frame: object,
    max_dim: int = 256,
    grayscale: bool = True,
    quality: int = 40,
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
    """Thread-safe sliding-window RAM frame cache fed by parallel ffmpeg workers."""

    def __init__(
        self,
        max_dim: int = 256,
        grayscale: bool = True,
        window_size: int = 10500,
        jpeg_qscale: int = 15,
        max_workers: int = 8,
        tier1_size: int = 300,
        chunk_size: int = 1000,
        abort_jump_threshold: int = 400,
        evict_margin: int = 600,
        auto_start: bool = True,
    ) -> None:
        self._max_dim = max_dim
        self._grayscale = grayscale
        self._window_size = window_size
        self._jpeg_qscale = jpeg_qscale
        self._max_workers = max_workers
        self._tier1_size = tier1_size
        self._chunk_size = chunk_size
        self._abort_jump_threshold = max(
            abort_jump_threshold, window_size // 3
        )
        self._evict_margin = evict_margin
        self._hard_cap = window_size + evict_margin * 2
        self._auto_start = auto_start

        self._cache_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._wake_event = threading.Event()

        self._file_path: Path | None = None
        self._total_frames: int = 0
        self._fps: float = 30.0
        self._fps_str: str = "30"
        self._width: int = 0
        self._height: int = 0
        self._codec_name: str = ""
        self._cuvid_enabled: bool = True

        self._generation: int = 0
        self._target_center: int = 0
        self._stop_flag: bool = False

        self._frames: dict[int, bytes] = {}
        self._attempted: set[int] = set()
        self._sync_cap: object | None = None
        self._active_procs: set[subprocess.Popen[bytes]] = set()
        self._worker: threading.Thread | None = None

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
        """Reset cache for a new video file and optionally start background prefetcher."""
        self.close()
        with self._cache_lock:
            self._file_path = file_path
            self._total_frames = max(1, total_frames)
            self._fps = fps if fps > 0 else 30.0
            self._fps_str = fps_str or f"{self._fps:.6f}"
            self._width = max(0, int(width))
            self._height = max(0, int(height))
            self._codec_name = (codec_name or "").strip().lower()
            self._cuvid_enabled = self._codec_name in _CUVID_DECODERS

            self._generation += 1
            self._target_center = 0
            self._stop_flag = False
            self._frames.clear()
            self._attempted.clear()

        if self._auto_start:
            self._ensure_worker_started()

    def _ensure_worker_started(self) -> None:
        with self._cache_lock:
            if self._stop_flag or self._file_path is None:
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._prefetch_loop,
                daemon=True,
                name="movcut-frame-prefetch",
            )
            self._worker.start()
        self._wake_event.set()

    def _terminate_active_procs(self) -> None:
        with self._proc_lock:
            procs = list(self._active_procs)
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        """Stop background prefetcher, terminate active ffmpeg processes, release resources."""
        with self._cache_lock:
            self._stop_flag = True
            self._generation += 1
            worker = self._worker
            self._worker = None
        self._wake_event.set()
        self._terminate_active_procs()

        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)

        with self._read_lock:
            if self._sync_cap is not None:
                try:
                    self._sync_cap.release()  # type: ignore[attr-defined]
                except Exception:
                    pass
                self._sync_cap = None

        with self._cache_lock:
            self._frames.clear()
            self._attempted.clear()
            self._file_path = None

    def release_memory(self) -> None:
        """Abort active ffmpeg workers and clear RAM cache without closing the video."""
        with self._cache_lock:
            self._generation += 1
            self._frames.clear()
            self._attempted.clear()
        self._terminate_active_procs()

    def request_center(self, center_frame: int) -> dict[str, int]:
        """Update target center frame and wake prefetcher (lazy-starting worker if needed)."""
        with self._cache_lock:
            clamped = max(0, min(self._total_frames - 1, center_frame))
            moved_far = (
                abs(clamped - self._target_center) > self._abort_jump_threshold
            )
            self._target_center = clamped
            count = len(self._frames)
            cached_min = min(self._frames) if count else -1
            cached_max = max(self._frames) if count else -1
            target_count = min(self._total_frames, self._window_size)
        if moved_far:
            self._terminate_active_procs()
        self._ensure_worker_started()
        self._wake_event.set()
        return {
            "center": clamped,
            "cached_min": cached_min,
            "cached_max": cached_max,
            "count": count,
            "target_count": target_count,
        }

    def get_frame(self, frame_idx: int) -> bytes | None:
        """Return cached JPEG or decode synchronously on a cold miss."""
        with self._cache_lock:
            if self._file_path is None:
                return None
            idx = max(0, min(self._total_frames - 1, frame_idx))
            cached = self._frames.get(idx)
            file_path = self._file_path
            gen = self._generation
        if cached is not None:
            return cached

        try:
            import cv2
        except ImportError:
            return None

        cv_quality = 40 if self._grayscale else 85
        encoded: bytes | None = None
        with self._read_lock:
            with self._cache_lock:
                cached = self._frames.get(idx)
            if cached is not None:
                return cached
            if self._sync_cap is None:
                self._sync_cap = cv2.VideoCapture(str(file_path))
            cap = self._sync_cap
            if cap is not None and cap.isOpened():  # type: ignore[attr-defined]
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)  # type: ignore[attr-defined]
                ok, frame = cap.read()  # type: ignore[attr-defined]
                if ok and frame is not None:
                    encoded = _encode_cv_frame(
                        frame,
                        max_dim=self._max_dim,
                        grayscale=self._grayscale,
                        quality=cv_quality,
                    )

        if encoded is not None:
            with self._cache_lock:
                if self._generation == gen and not self._stop_flag:
                    self._frames[idx] = encoded
            self.request_center(idx)

        return encoded

    def get_cached_batch(
        self, start_frame: int, count: int
    ) -> list[tuple[int, bytes]]:
        """Return cached frames in [start_frame, start_frame + count) without blocking."""
        with self._cache_lock:
            if self._file_path is None or count <= 0:
                return []
            start = max(0, start_frame)
            end = min(self._total_frames, start + count)
            batch: list[tuple[int, bytes]] = []
            for idx in range(start, end):
                data = self._frames.get(idx)
                if data is not None:
                    batch.append((idx, data))
            return batch

    def _evict_outside(self, center: int) -> None:
        with self._cache_lock:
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
                    self._frames.keys(), key=lambda f: abs(f - center), reverse=True
                )[:excess]
                for k in farthest:
                    del self._frames[k]

    def _build_ffmpeg_cmd(
        self,
        ffmpeg_path: str,
        file_path: Path,
        start_frame: int,
        count: int,
        use_cuvid: bool,
    ) -> list[str]:
        start_sec = start_frame / self._fps
        scaled = _compute_scaled_size(self._width, self._height, self._max_dim)

        cmd = [ffmpeg_path, "-nostdin", "-loglevel", "error"]
        if use_cuvid:
            dec = _CUVID_DECODERS[self._codec_name]
            cmd.extend(["-threads", "2", "-c:v", dec])
            if scaled is not None:
                cmd.extend(["-resize", f"{scaled[0]}x{scaled[1]}"])
        else:
            cmd.extend(["-threads", "4"])

        cmd.extend(["-ss", f"{start_sec:.6f}", "-i", str(file_path)])
        cmd.extend(
            [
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

    def _run_pipe_once(
        self,
        cmd: list[str],
        start_frame: int,
        count: int,
        gen: int,
        initial_center: int,
    ) -> tuple[bool, int]:
        emitted = 0
        aborted = False
        pending: dict[int, bytes] = {}
        buf = bytearray()

        def flush_pending() -> None:
            if not pending:
                return
            need_evict = False
            evict_center = initial_center
            with self._cache_lock:
                if self._generation == gen and not self._stop_flag:
                    self._frames.update(pending)
                    if len(self._frames) > self._hard_cap:
                        need_evict = True
                        evict_center = self._target_center
            pending.clear()
            if need_evict:
                self._evict_outside(evict_center)

        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATION_FLAGS,
        ) as proc:
            with self._proc_lock:
                self._active_procs.add(proc)
            try:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                while emitted < count:
                    with self._cache_lock:
                        if (
                            self._stop_flag
                            or self._generation != gen
                            or abs(self._target_center - initial_center)
                            > self._abort_jump_threshold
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
                        pending[start_frame + emitted] = jpg
                        emitted += 1
                        if len(pending) >= 12:
                            flush_pending()

                if aborted and proc.poll() is None:
                    proc.kill()
                flush_pending()
                rc = proc.wait()
            finally:
                with self._proc_lock:
                    self._active_procs.discard(proc)

        return (not aborted and rc == 0 and emitted > 0), emitted

    def _stream_chunk_ffmpeg(
        self,
        start_frame: int,
        count: int,
        gen: int,
        initial_center: int,
    ) -> int:
        with self._cache_lock:
            if self._stop_flag or self._generation != gen or self._file_path is None:
                return 0
            file_path = self._file_path
            use_cuvid = self._cuvid_enabled and self._codec_name in _CUVID_DECODERS

        ffmpeg_path, _ = ensure_ffmpeg_paths()

        if use_cuvid:
            cmd_gpu = self._build_ffmpeg_cmd(
                ffmpeg_path, file_path, start_frame, count, use_cuvid=True
            )
            ok, emitted = self._run_pipe_once(
                cmd_gpu, start_frame, count, gen, initial_center
            )
            if ok:
                with self._cache_lock:
                    if self._generation == gen:
                        self._attempted.update(range(start_frame, start_frame + count))
                return emitted
            with self._cache_lock:
                if (
                    self._stop_flag
                    or self._generation != gen
                    or abs(self._target_center - initial_center)
                    > self._abort_jump_threshold
                ):
                    return emitted
                self._cuvid_enabled = False

        cmd_cpu = self._build_ffmpeg_cmd(
            ffmpeg_path, file_path, start_frame, count, use_cuvid=False
        )
        _, emitted = self._run_pipe_once(
            cmd_cpu, start_frame, count, gen, initial_center
        )
        with self._cache_lock:
            if (
                self._generation == gen
                and not self._stop_flag
                and abs(self._target_center - initial_center)
                <= self._abort_jump_threshold
            ):
                self._attempted.update(range(start_frame, start_frame + count))
        return emitted

    def _collect_missing_chunks(
        self, lo: int, hi: int, chunk_size: int
    ) -> list[tuple[int, int]]:
        """Collect contiguous missing ranges in [lo, hi], split into <= chunk_size."""
        chunks: list[tuple[int, int]] = []
        with self._cache_lock:
            cur = lo
            while cur <= hi:
                while cur <= hi and (cur in self._frames or cur in self._attempted):
                    cur += 1
                if cur > hi:
                    break
                span_start = cur
                while (
                    cur <= hi
                    and (cur - span_start) < chunk_size
                    and cur not in self._frames
                    and cur not in self._attempted
                ):
                    cur += 1
                chunks.append((span_start, cur - span_start))
        return chunks

    def _prefetch_loop(self) -> None:
        while True:
            self._wake_event.wait(timeout=0.5)
            self._wake_event.clear()

            with self._cache_lock:
                if self._stop_flag or self._file_path is None:
                    break
                gen = self._generation
                center = self._target_center
                total = self._total_frames

            # Always evict frames outside the new window immediately before decoding
            self._evict_outside(center)

            # Tier 1: Immediate neighborhood via single fast worker
            t1_lo, t1_hi = _compute_window(center, total, self._tier1_size)
            t1_chunks = self._collect_missing_chunks(
                t1_lo, t1_hi, chunk_size=self._tier1_size
            )
            for s, c in t1_chunks:
                with self._cache_lock:
                    if (
                        self._stop_flag
                        or self._generation != gen
                        or abs(self._target_center - center)
                        > self._abort_jump_threshold
                    ):
                        break
                self._stream_chunk_ffmpeg(s, c, gen, center)

            with self._cache_lock:
                if (
                    self._stop_flag
                    or self._generation != gen
                    or abs(self._target_center - center)
                    > self._abort_jump_threshold
                ):
                    continue

            # Tier 2: Full sliding window in parallel across multiple ffmpeg workers
            win_lo, win_hi = _compute_window(center, total, self._window_size)
            fwd_chunks = self._collect_missing_chunks(
                min(win_hi + 1, t1_hi + 1), win_hi, chunk_size=self._chunk_size
            )
            bwd_chunks = self._collect_missing_chunks(
                win_lo, max(win_lo - 1, t1_lo - 1), chunk_size=self._chunk_size
            )
            bwd_chunks.reverse()
            all_chunks = fwd_chunks + bwd_chunks

            if all_chunks:
                workers = min(self._max_workers, len(all_chunks))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [
                        pool.submit(
                            self._stream_chunk_ffmpeg, s, c, gen, center
                        )
                        for s, c in all_chunks
                    ]
                    for fut in as_completed(futures):
                        try:
                            fut.result()
                        except Exception:
                            pass

            self._evict_outside(center)
