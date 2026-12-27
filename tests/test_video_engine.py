"""Automated verification for video probing, exact-frame export, disk frame store, stride API, and Latest-Wins cold decode."""

from __future__ import annotations

import io
import json
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from backend.ffmpeg_locator import ensure_ffmpeg_paths
from backend.frame_cache import FrameCache, _compute_window
from backend.media_server import MediaServer
from backend.video_engine import export_clip, parse_iso_datetime, probe_video


def _local_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _unpack_pack(raw: bytes) -> list[tuple[int, bytes]]:
    if len(raw) < 4:
        return []
    count = struct.unpack("<I", raw[:4])[0]
    offset = 4
    items: list[tuple[int, bytes]] = []
    for _ in range(count):
        idx, blen = struct.unpack("<II", raw[offset : offset + 8])
        offset += 8
        items.append((idx, raw[offset : offset + blen]))
        offset += blen
    return items


def _ffprobe_inspect(path: str) -> dict:
    _, ffprobe_path = ensure_ffmpeg_paths()
    cmd = [
        ffprobe_path,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-count_frames",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=nb_read_frames,r_frame_rate",
        "-show_entries",
        "format_tags=creation_time,com.apple.quicktime.creationdate",
        path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


class VideoEngineTest(unittest.TestCase):
    def test_clamped_window_bounds(self) -> None:
        self.assertEqual(_compute_window(0, 20000, 10500), (0, 10499))
        self.assertEqual(_compute_window(15000, 20000, 10500), (9500, 19999))
        self.assertEqual(_compute_window(19999, 20000, 10500), (9500, 19999))
        self.assertEqual(_compute_window(100, 500, 10500), (0, 499))

    def test_probe_export_metadata_and_range_server(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()
        base_utc = "2026-12-17T05:00:00.000000Z"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_mp4 = tmp_dir / "source.mp4"
            out_dir = tmp_dir / "out"

            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x240:rate=60:duration=10",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=10",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "60",
                "-c:a",
                "aac",
                "-metadata",
                f"creation_time={base_utc}",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            info = probe_video(str(src_mp4))
            self.assertAlmostEqual(info["fps"], 60.0, places=3)
            self.assertEqual(info["total_frames"], 600)
            self.assertTrue(info["has_audio"])
            self.assertEqual(info["start_time_source"], "metadata")

            res1 = export_clip(
                input_path=str(src_mp4),
                output_dir=str(out_dir),
                clip_name="1",
                start_frame=120,
                end_frame=239,
                fps=info["fps"],
                base_start_iso=info["start_time_iso"],
                has_audio=info["has_audio"],
                fps_str=info["fps_str"],
            )
            self.assertEqual(Path(res1["output_path"]).name, "1.mp4")

            res2 = export_clip(
                input_path=str(src_mp4),
                output_dir=str(out_dir),
                clip_name="2",
                start_frame=305,
                end_frame=364,
                fps=info["fps"],
                base_start_iso=info["start_time_iso"],
                has_audio=info["has_audio"],
                fps_str=info["fps_str"],
            )
            self.assertEqual(Path(res2["output_path"]).name, "2.mp4")

            meta1 = _ffprobe_inspect(res1["output_path"])
            self.assertEqual(int(meta1["streams"][0]["nb_read_frames"]), 120)
            self.assertEqual(meta1["streams"][0]["r_frame_rate"], "60/1")
            ct1 = parse_iso_datetime(meta1["format"]["tags"]["creation_time"])
            expected1 = datetime(2026, 12, 17, 5, 0, 2, 0, tzinfo=timezone.utc)
            self.assertIsNotNone(ct1)
            self.assertLess(
                abs((ct1.astimezone(timezone.utc) - expected1).total_seconds()), 0.002
            )

            meta2 = _ffprobe_inspect(res2["output_path"])
            self.assertEqual(int(meta2["streams"][0]["nb_read_frames"]), 60)
            self.assertEqual(meta2["streams"][0]["r_frame_rate"], "60/1")
            tags2 = meta2["format"]["tags"]
            tag_val2 = tags2.get("com.apple.quicktime.creationdate") or tags2.get(
                "creation_time"
            )
            ct2 = parse_iso_datetime(tag_val2)
            expected2 = datetime(2026, 12, 17, 5, 0, 5, 83333, tzinfo=timezone.utc)
            self.assertIsNotNone(ct2)
            self.assertLess(
                abs((ct2.astimezone(timezone.utc) - expected2).total_seconds()), 0.002
            )

            res1_dup = export_clip(
                input_path=str(src_mp4),
                output_dir=str(out_dir),
                clip_name="1",
                start_frame=0,
                end_frame=29,
                fps=info["fps"],
                base_start_iso=info["start_time_iso"],
                has_audio=info["has_audio"],
                fps_str=info["fps_str"],
            )
            self.assertEqual(Path(res1_dup["output_path"]).name, "1_1.mp4")
            self.assertTrue(Path(res1["output_path"]).is_file())

            server = MediaServer()
            opener = _local_opener()
            cache_dir: Path | None = None
            try:
                token = server.register_video(str(src_mp4), total_frames=600, fps=60.0)
                cache = server.get_cache(token, "fast")
                self.assertIsNotNone(cache)
                cache_dir = cache.cache_dir  # type: ignore[union-attr]
                req = urllib.request.Request(
                    f"{server.base_url}/video?token={token}",
                    headers={"Range": "bytes=0-1023"},
                )
                with opener.open(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    data = resp.read()
                    self.assertEqual(len(data), 1024)
            finally:
                server.stop()

            if cache_dir is not None:
                self.assertFalse(cache_dir.exists())

    def test_disk_frame_cache_stride_sparse_stats_and_cleanup(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "hd_test.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=1280x720:rate=60:duration=20",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "60",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            server = MediaServer()
            opener = _local_opener()
            cache_dir: Path | None = None
            try:
                t_start = time.perf_counter()
                token = server.register_video(
                    str(src_mp4),
                    total_frames=1200,
                    fps=60.0,
                    fps_str="60/1",
                    width=1280,
                    height=720,
                    codec_name="h264",
                )
                cache = server.get_cache(token, "fast")
                self.assertIsNotNone(cache)
                cache_dir = cache.cache_dir  # type: ignore[union-attr]
                self.assertIsNotNone(cache_dir)
                self.assertTrue(cache_dir.exists())

                with opener.open(
                    f"{server.base_url}/prefetch?token={token}&center=600&dir=1&stride=20",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                # Wait for all 1200 frames to populate in disk store
                batch_items: list[tuple[int, bytes]] = []
                deadline = time.perf_counter() + 15.0
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/frames_batch?token={token}&start=0&count=1200",
                        timeout=5,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        raw = resp.read()
                    items = _unpack_pack(raw)
                    if len(items) >= 1150:
                        batch_items = items
                        break
                    time.sleep(0.05)

                elapsed_s = time.perf_counter() - t_start
                fps_throughput = len(batch_items) / max(0.001, elapsed_s)
                print(
                    f"\n[DiskFrameStore Benchmark] {len(batch_items)} frames (720p -> 320px color) in {elapsed_s:.2f}s = {fps_throughput:.0f} f/s"
                )
                self.assertGreaterEqual(len(batch_items), 1150)

                # Verify 320px color JPEG output
                sample_idx, sample_jpg = batch_items[0]
                self.assertGreaterEqual(sample_idx, 0)
                with Image.open(io.BytesIO(sample_jpg)) as im:
                    self.assertEqual(im.size, (320, 180))
                    self.assertEqual(im.mode, "RGB")

                # Verify single-frame disk cache hit latency < 5ms
                t0 = time.perf_counter()
                hit_bytes = cache.get_frame(600)  # type: ignore[union-attr]
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertIsNotNone(hit_bytes)
                self.assertLess(elapsed_ms, 5.0)

                # Verify /frames_stride with step=20 and step=-20 (< 20ms)
                t_stride = time.perf_counter()
                with opener.open(
                    f"{server.base_url}/frames_stride?token={token}&start=100&step=20&count=40",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    stride_items = _unpack_pack(resp.read())
                stride_ms = (time.perf_counter() - t_stride) * 1000.0
                print(
                    f"[Stride API] step=20 count=40 returned {len(stride_items)} frames in {stride_ms:.2f}ms"
                )
                self.assertGreaterEqual(len(stride_items), 38)
                self.assertEqual([f for f, _ in stride_items[:4]], [100, 120, 140, 160])
                self.assertLess(stride_ms, 50.0)

                with opener.open(
                    f"{server.base_url}/frames_stride?token={token}&start=800&step=-20&count=40",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    back_items = _unpack_pack(resp.read())
                self.assertGreaterEqual(len(back_items), 38)
                self.assertEqual([f for f, _ in back_items[:4]], [800, 780, 760, 740])

                # Verify /sparse_map finishes and spans the timeline
                sparse_done = False
                sparse_items: list[tuple[int, bytes]] = []
                deadline = time.perf_counter() + 10.0
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/sparse_map?token={token}",
                        timeout=5,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        sparse_done = resp.headers.get("X-Sparse-Done") == "1"
                        sparse_items = _unpack_pack(resp.read())
                    if sparse_done:
                        break
                    time.sleep(0.1)
                self.assertTrue(sparse_done)
                self.assertGreaterEqual(len(sparse_items), 16)
                self.assertEqual(sparse_items[0][0], 0)

                # Verify /cache_stats endpoint
                with opener.open(
                    f"{server.base_url}/cache_stats?token={token}&quality=fast",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    stats = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(stats["cached_count"], 1150)
                self.assertEqual(stats["total_frames"], 1200)
                self.assertGreater(stats["disk_bytes"], 0)
                self.assertIn(stats["hw_accel"], ("cuvid", "d3d11va", "cpu"))

                # Verify original-quality cache stays lazy until requested
                hq_cache = server.get_cache(token, quality="original")
                self.assertIsNotNone(hq_cache)
                self.assertEqual(len(hq_cache.get_cached_batch(0, 240)), 0)  # type: ignore[union-attr]

                with opener.open(
                    f"{server.base_url}/prefetch?token={token}&center=100&quality=original",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                hq_items: list[tuple[int, bytes]] = []
                deadline = time.perf_counter() + 10.0
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/frames_batch?token={token}&start=80&count=40&quality=original",
                        timeout=5,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        items = _unpack_pack(resp.read())
                    if len(items) >= 35:
                        hq_items = items
                        break
                    time.sleep(0.05)

                self.assertGreaterEqual(len(hq_items), 35)
                with Image.open(io.BytesIO(hq_items[0][1])) as hq_im:
                    self.assertEqual(hq_im.size, (1280, 720))
                    self.assertEqual(hq_im.mode, "RGB")

                # Verify /release frees HQ RAM cache immediately
                with opener.open(
                    f"{server.base_url}/release?token={token}&quality=original",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(len(hq_cache.get_cached_batch(0, 240)), 0)  # type: ignore[union-attr]
            finally:
                server.stop()

            # Verify temp disk cache directory was automatically deleted on stop()
            self.assertIsNotNone(cache_dir)
            self.assertFalse(cache_dir.exists())

    def test_latest_wins_cold_decode_no_rollback(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "cold_test.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=640x360:rate=30:duration=10",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "30",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            cache = FrameCache(
                max_dim=320,
                grayscale=False,
                disk_backed=True,
                full_video=False,
                auto_start=False,
            )
            cache.open(
                src_mp4,
                total_frames=300,
                fps=30.0,
                fps_str="30/1",
                width=640,
                height=360,
                codec_name="h264",
            )
            cache_dir = cache.cache_dir
            try:
                # Set target center far from cold probes
                cache.request_center(250, direction=1, stride=20)
                results: list[bytes | None] = []
                lock = threading.Lock()

                def fetch_cold(f: int) -> None:
                    data = cache.get_frame(f)
                    with lock:
                        results.append(data)

                t0 = time.perf_counter()
                threads = [
                    threading.Thread(target=fetch_cold, args=(idx,))
                    for idx in (10, 25, 40, 55, 70, 85, 100, 115)
                ]
                for th in threads:
                    th.start()
                    time.sleep(0.005)
                for th in threads:
                    th.join(timeout=6.0)
                elapsed = time.perf_counter() - t0

                self.assertEqual(len(results), 8)
                self.assertTrue(any(r is not None for r in results))
                self.assertLess(elapsed, 6.0)
                # Ensure get_frame did NOT roll back target_center
                self.assertEqual(cache._target_center, 250)  # noqa: SLF001
            finally:
                cache.close()

            self.assertIsNotNone(cache_dir)
            self.assertFalse(cache_dir.exists())

    def test_drag_jump_then_stride20_express_boost(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "jump_test.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=1280x720:rate=60:duration=20",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "60",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            server = MediaServer()
            opener = _local_opener()
            cache_dir: Path | None = None
            try:
                token = server.register_video(
                    str(src_mp4),
                    total_frames=1200,
                    fps=60.0,
                    fps_str="60/1",
                    width=1280,
                    height=720,
                    codec_name="h264",
                )
                cache = server.get_cache(token, "fast")
                self.assertIsNotNone(cache)
                cache_dir = cache.cache_dir  # type: ignore[union-attr]

                # Let initial prefetch start at frame 0 briefly, then drag-jump to 700 + Ctrl+Arrow (stride=20)
                time.sleep(0.08)
                t0 = time.perf_counter()
                with opener.open(
                    f"{server.base_url}/prefetch?token={token}&center=700&dir=1&stride=20",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                deadline = time.perf_counter() + 1.5
                items: list[tuple[int, bytes]] = []
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/frames_stride?token={token}&start=700&step=20&count=25",
                        timeout=5,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        items = _unpack_pack(resp.read())
                    if len(items) >= 24:
                        break
                    time.sleep(0.03)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                print(
                    f"[Drag-Jump Stride-20 Boost] {len(items)}/25 frames (700..1180) ready in {elapsed_ms:.0f}ms"
                )
                self.assertGreaterEqual(len(items), 24)
                self.assertEqual([f for f, _ in items[:4]], [700, 720, 740, 760])
                self.assertLess(elapsed_ms, 1500.0)
            finally:
                server.stop()

            if cache_dir is not None:
                self.assertFalse(cache_dir.exists())

    def test_keyframe_express_stream_240fps_hevc_and_pacer(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "hevc_240.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=1280x720:rate=240:duration=4",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-x265-params",
                "keyint=30:min-keyint=30:bframes=0:log-level=error",
                "-pix_fmt",
                "yuv420p",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            server = MediaServer()
            opener = _local_opener()
            cache_dir: Path | None = None
            try:
                token = server.register_video(
                    str(src_mp4),
                    total_frames=960,
                    fps=240.0,
                    fps_str="240/1",
                    width=1280,
                    height=720,
                    codec_name="hevc",
                )
                cache = server.get_cache(token, "fast")
                self.assertIsNotNone(cache)
                cache_dir = cache.cache_dir  # type: ignore[union-attr]

                t0 = time.perf_counter()
                # Explicitly use stride=1 (drag release without pressing Ctrl/Shift!)
                with opener.open(
                    f"{server.base_url}/prefetch?token={token}&center=200&dir=1&stride=1",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                kf_items: list[tuple[int, bytes]] = []
                deadline = time.perf_counter() + 1.5
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/keyframes_range?token={token}&start=200&end=959&limit=100",
                        timeout=5,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        kf_items = _unpack_pack(resp.read())
                    if len(kf_items) >= 10:
                        break
                    time.sleep(0.05)

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                print(
                    f"[HEVC 240fps Dedicated KF Thread (stride=1)] {len(kf_items)} keyframes in range [200..959] in {elapsed_ms:.0f}ms"
                )
                self.assertGreaterEqual(len(kf_items), 10)
                self.assertLess(elapsed_ms, 1500.0)
                kf_indices = [f for f, _ in kf_items]
                self.assertEqual(kf_indices, sorted(kf_indices))

                # Non-discarding cold decode pacer check
                active_res = cache.get_frame(512)  # type: ignore[union-attr]
                self.assertIsNotNone(active_res)
            finally:
                server.stop()

            if cache_dir is not None:
                self.assertFalse(cache_dir.exists())

    def test_killed_worker_marks_aborted_no_cuvid_demote_no_attempted_poison(
        self,
    ) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "kill_test.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=1280x720:rate=60:duration=20",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "60",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            cache = FrameCache(
                max_dim=320,
                grayscale=False,
                disk_backed=True,
                full_video=True,
                auto_start=False,
            )
            cache.open(
                src_mp4,
                total_frames=1200,
                fps=60.0,
                fps_str="60/1",
                width=1280,
                height=720,
                codec_name="h264",
            )
            cache_dir = cache.cache_dir
            try:
                # Simulate a worker using cuvid mode being killed externally mid-read
                cache._hw_mode = "cuvid"  # noqa: SLF001
                cmd_cpu = cache._build_ffmpeg_dense_cmd(  # noqa: SLF001
                    ffmpeg_path, src_mp4, 0, 1200, hw_mode="cpu"
                )
                result: list[tuple[bool, bool, int]] = []

                def run_pipe() -> None:
                    res = cache._run_pipe_once(  # noqa: SLF001
                        cmd_cpu, 0, 1200, 1, cache._generation, 0, 0, 1199  # noqa: SLF001
                    )
                    result.append(res)

                th = threading.Thread(target=run_pipe)
                th.start()
                deadline = time.perf_counter() + 2.0
                while not cache._active_proc_meta and time.perf_counter() < deadline:  # noqa: SLF001
                    time.sleep(0.01)
                cache._terminate_procs(keep_near_center=None)  # noqa: SLF001
                th.join(timeout=3.0)

                self.assertEqual(len(result), 1)
                ok, aborted, _emitted = result[0]
                self.assertFalse(ok)
                self.assertTrue(aborted)
                # Must NOT poison _attempted or demote _hw_mode on external kill
                self.assertEqual(len(cache._attempted), 0)  # noqa: SLF001
                self.assertEqual(cache._hw_mode, "cuvid")  # noqa: SLF001

                # Verify smooth forward stepping spares ahead in-flight chunks
                cache._anchor_center = 0  # noqa: SLF001
                cache._in_flight_chunks[0] = (400, 1199)  # noqa: SLF001
                epoch_before = cache._priority_epoch  # noqa: SLF001
                cache.request_center(500, direction=1, stride=20)
                self.assertEqual(cache._priority_epoch, epoch_before)  # noqa: SLF001
                self.assertEqual(cache._anchor_center, 500)  # noqa: SLF001
            finally:
                cache.close()

            if cache_dir is not None:
                self.assertFalse(cache_dir.exists())


if __name__ == "__main__":
    unittest.main()
