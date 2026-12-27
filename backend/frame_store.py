"""Windows-safe segmented disk-backed frame store with mmap reads and O(1) index."""

from __future__ import annotations

import mmap
import os
import shutil
import tempfile
import threading
from array import array
from pathlib import Path
from typing import BinaryIO

CACHE_DIR_PREFIX = "movcut_cache_"

_ACTIVE_DIRS_LOCK = threading.Lock()
_ACTIVE_DIRS: set[Path] = set()


def cleanup_stale_cache_dirs() -> None:
    """Remove orphaned movcut_cache_* temp directories from previous sessions."""
    tmp_root = Path(tempfile.gettempdir())
    with _ACTIVE_DIRS_LOCK:
        active = set(_ACTIVE_DIRS)
    try:
        entries = list(tmp_root.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(CACHE_DIR_PREFIX):
            continue
        if not entry.is_dir():
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            resolved = entry
        if resolved in active:
            continue
        shutil.rmtree(entry, ignore_errors=True)


class _Segment:
    __slots__ = (
        "seg_id",
        "path",
        "file_obj",
        "mm",
        "size",
        "min_frame",
        "max_frame",
        "frames",
    )

    def __init__(self, seg_id: int, path: Path, file_obj: BinaryIO) -> None:
        self.seg_id = seg_id
        self.path = path
        self.file_obj = file_obj
        self.mm: mmap.mmap | None = None
        self.size = 0
        self.min_frame = -1
        self.max_frame = -1
        self.frames: list[int] = []

    def seal(self) -> None:
        if self.mm is not None:
            return
        try:
            self.file_obj.flush()
            if self.size > 0:
                self.mm = mmap.mmap(
                    self.file_obj.fileno(), 0, access=mmap.ACCESS_READ
                )
        except Exception:
            self.mm = None

    def read_slice(self, offset: int, length: int) -> bytes | None:
        if length <= 0 or offset < 0 or offset + length > self.size:
            return None
        if self.mm is not None:
            return bytes(self.mm[offset : offset + length])
        pos = self.file_obj.tell()
        try:
            self.file_obj.seek(offset)
            data = self.file_obj.read(length)
            return data if len(data) == length else None
        finally:
            try:
                self.file_obj.seek(pos)
            except Exception:
                pass

    def close_and_delete(self) -> None:
        if self.mm is not None:
            try:
                self.mm.close()
            except Exception:
                pass
            self.mm = None
        try:
            self.file_obj.close()
        except Exception:
            pass
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass


class DiskFrameStore:
    """Thread-safe segmented disk store for full-video compressed JPEG frames.

    Uses compact array.array tables for O(1) lookup by frame index while keeping
    RAM overhead to a few megabytes even for 100k+ frame videos.
    """

    def __init__(
        self,
        total_frames: int,
        segment_bytes: int = 64 * 1024 * 1024,
        max_bytes: int | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._total_frames = max(1, int(total_frames))
        self._segment_bytes = max(1 * 1024 * 1024, int(segment_bytes))
        self._closed = False

        raw_dir = tempfile.mkdtemp(prefix=f"{CACHE_DIR_PREFIX}{os.getpid()}_")
        self._dir = Path(raw_dir).resolve()
        with _ACTIVE_DIRS_LOCK:
            _ACTIVE_DIRS.add(self._dir)

        if max_bytes is None:
            try:
                free = shutil.disk_usage(self._dir).free
            except OSError:
                free = 4 * 1024**3
            self._max_bytes = min(
                2 * 1024**3, max(128 * 1024**2, int(free * 0.20))
            )
        else:
            self._max_bytes = max(16 * 1024**2, int(max_bytes))

        # seg_id stored as 1-based uint16 (0 means uncached)
        self._seg_ids = array("H", [0]) * self._total_frames
        self._offsets = array("I", [0]) * self._total_frames
        self._lengths = array("I", [0]) * self._total_frames

        self._segments: dict[int, _Segment] = {}
        self._active_seg: _Segment | None = None
        self._next_seg_id = 1
        self._cached_count = 0
        self._total_bytes = 0

    @property
    def cache_dir(self) -> Path:
        return self._dir

    @property
    def total_frames(self) -> int:
        return self._total_frames

    def _allocate_seg_id(self) -> int:
        # Find an unused uint16 ID in 1..65534
        start = self._next_seg_id
        for offset in range(65534):
            cand = ((start - 1 + offset) % 65534) + 1
            if cand not in self._segments:
                self._next_seg_id = (cand % 65534) + 1
                return cand
        raise RuntimeError("DiskFrameStore segment ID table exhausted")

    def _open_new_segment(self) -> _Segment:
        seg_id = self._allocate_seg_id()
        seg_path = self._dir / f"seg_{seg_id:05d}.bin"
        fp = open(seg_path, "w+b")  # noqa: SIM115
        seg = _Segment(seg_id, seg_path, fp)
        self._segments[seg_id] = seg
        self._active_seg = seg
        return seg

    def _evict_farthest_if_needed(self, center_frame: int) -> None:
        while self._total_bytes > self._max_bytes:
            candidates = [
                seg
                for seg in self._segments.values()
                if seg is not self._active_seg and seg.frames
            ]
            if not candidates:
                break
            farthest = max(
                candidates,
                key=lambda s: abs(((s.min_frame + s.max_frame) // 2) - center_frame),
            )
            self._remove_segment(farthest)

    def _remove_segment(self, seg: _Segment) -> None:
        for f in seg.frames:
            if 0 <= f < self._total_frames and self._seg_ids[f] == seg.seg_id:
                self._seg_ids[f] = 0
                self._offsets[f] = 0
                self._lengths[f] = 0
                self._cached_count = max(0, self._cached_count - 1)
        self._total_bytes = max(0, self._total_bytes - seg.size)
        self._segments.pop(seg.seg_id, None)
        if self._active_seg is seg:
            self._active_seg = None
        seg.close_and_delete()

    def has(self, frame_idx: int) -> bool:
        with self._lock:
            if self._closed or frame_idx < 0 or frame_idx >= self._total_frames:
                return False
            return self._seg_ids[frame_idx] != 0

    def get(self, frame_idx: int) -> bytes | None:
        with self._lock:
            if self._closed or frame_idx < 0 or frame_idx >= self._total_frames:
                return None
            seg_id = self._seg_ids[frame_idx]
            if seg_id == 0:
                return None
            seg = self._segments.get(seg_id)
            if seg is None:
                return None
            return seg.read_slice(
                self._offsets[frame_idx], self._lengths[frame_idx]
            )

    def get_batch(
        self, start_frame: int, count: int
    ) -> list[tuple[int, bytes]]:
        with self._lock:
            if self._closed or count <= 0:
                return []
            start = max(0, int(start_frame))
            end = min(self._total_frames, start + int(count))
            out: list[tuple[int, bytes]] = []
            for idx in range(start, end):
                seg_id = self._seg_ids[idx]
                if seg_id == 0:
                    continue
                seg = self._segments.get(seg_id)
                if seg is None:
                    continue
                data = seg.read_slice(self._offsets[idx], self._lengths[idx])
                if data is not None:
                    out.append((idx, data))
            return out

    def get_stride(
        self, start_frame: int, step: int, count: int
    ) -> list[tuple[int, bytes]]:
        with self._lock:
            if self._closed or count <= 0 or step == 0:
                return []
            out: list[tuple[int, bytes]] = []
            idx = int(start_frame)
            max_idx = self._total_frames - 1
            for _ in range(int(count)):
                if idx < 0 or idx > max_idx:
                    break
                seg_id = self._seg_ids[idx]
                if seg_id != 0:
                    seg = self._segments.get(seg_id)
                    if seg is not None:
                        data = seg.read_slice(
                            self._offsets[idx], self._lengths[idx]
                        )
                        if data is not None:
                            out.append((idx, data))
                idx += step
            return out

    def put_many(self, items: dict[int, bytes], center_frame: int = 0) -> int:
        if not items:
            return 0
        with self._lock:
            if self._closed:
                return 0

            # Filter new, valid frames first
            new_entries: list[tuple[int, bytes]] = []
            for frame_idx, data in items.items():
                if (
                    0 <= frame_idx < self._total_frames
                    and data
                    and self._seg_ids[frame_idx] == 0
                ):
                    new_entries.append((frame_idx, data))
            if not new_entries:
                return 0

            seg = self._active_seg
            if seg is None:
                seg = self._open_new_segment()

            # Write in a single contiguous buffer per segment
            buf = bytearray()
            local_meta: list[tuple[int, int, int]] = []
            base_offset = seg.size
            for frame_idx, data in new_entries:
                length = len(data)
                local_meta.append((frame_idx, base_offset, length))
                buf.extend(data)
                base_offset += length

            seg.file_obj.seek(seg.size)
            seg.file_obj.write(buf)
            seg.size = base_offset

            for frame_idx, offset, length in local_meta:
                self._seg_ids[frame_idx] = seg.seg_id
                self._offsets[frame_idx] = offset
                self._lengths[frame_idx] = length
                seg.frames.append(frame_idx)
                if seg.min_frame == -1 or frame_idx < seg.min_frame:
                    seg.min_frame = frame_idx
                if frame_idx > seg.max_frame:
                    seg.max_frame = frame_idx

            added = len(local_meta)
            self._cached_count += added
            self._total_bytes += len(buf)

            if seg.size >= self._segment_bytes:
                seg.seal()
                self._active_seg = None

            if self._total_bytes > self._max_bytes:
                self._evict_farthest_if_needed(center_frame)

            return added

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "cached_count": self._cached_count,
                "total_frames": self._total_frames,
                "disk_bytes": self._total_bytes,
                "disk_cap_bytes": self._max_bytes,
            }

    def clear(self) -> None:
        with self._lock:
            for seg in list(self._segments.values()):
                seg.close_and_delete()
            self._segments.clear()
            self._active_seg = None
            self._seg_ids = array("H", [0]) * self._total_frames
            self._offsets = array("I", [0]) * self._total_frames
            self._lengths = array("I", [0]) * self._total_frames
            self._cached_count = 0
            self._total_bytes = 0

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for seg in list(self._segments.values()):
                seg.close_and_delete()
            self._segments.clear()
            self._active_seg = None
            self._cached_count = 0
            self._total_bytes = 0
            dir_path = self._dir

        shutil.rmtree(dir_path, ignore_errors=True)
        with _ACTIVE_DIRS_LOCK:
            _ACTIVE_DIRS.discard(dir_path)
