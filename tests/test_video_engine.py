"""Automated verification for video probing, exact-frame export, metadata shift, and Range server."""

from __future__ import annotations

import io
import json
import struct
import subprocess
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from backend.ffmpeg_locator import ensure_ffmpeg_paths
from backend.frame_cache import _compute_window
from backend.media_server import MediaServer
from backend.video_engine import export_clip, parse_iso_datetime, probe_video


def _local_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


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

            # Create 10s 60fps MP4 with audio and known creation_time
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

            # Export clip "1": frames 120..239 => 120 frames, +2.000s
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

            # Export clip "2": frames 305..364 => 60 frames, +5.083333s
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

            # Inspect clip 1
            meta1 = _ffprobe_inspect(res1["output_path"])
            self.assertEqual(int(meta1["streams"][0]["nb_read_frames"]), 120)
            self.assertEqual(meta1["streams"][0]["r_frame_rate"], "60/1")
            ct1 = parse_iso_datetime(meta1["format"]["tags"]["creation_time"])
            expected1 = datetime(2026, 12, 17, 5, 0, 2, 0, tzinfo=timezone.utc)
            self.assertIsNotNone(ct1)
            self.assertLess(abs((ct1.astimezone(timezone.utc) - expected1).total_seconds()), 0.002)

            # Inspect clip 2 (check sub-second precision via quicktime tag / creation_time)
            meta2 = _ffprobe_inspect(res2["output_path"])
            self.assertEqual(int(meta2["streams"][0]["nb_read_frames"]), 60)
            self.assertEqual(meta2["streams"][0]["r_frame_rate"], "60/1")
            tags2 = meta2["format"]["tags"]
            tag_val2 = tags2.get("com.apple.quicktime.creationdate") or tags2.get("creation_time")
            ct2 = parse_iso_datetime(tag_val2)
            expected2 = datetime(2026, 12, 17, 5, 0, 5, 83333, tzinfo=timezone.utc)
            self.assertIsNotNone(ct2)
            self.assertLess(abs((ct2.astimezone(timezone.utc) - expected2).total_seconds()), 0.002)

            # Collision test: exporting "1" again creates 1_1.mp4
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

            # MediaServer HTTP Range smoke test
            server = MediaServer()
            opener = _local_opener()
            try:
                token = server.register_video(str(src_mp4))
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

    def test_frame_cache_prefetch_and_batch_endpoint(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "hd_test.mp4"
            # Generate 20s 60fps 1280x720 MP4 (1200 frames) to verify throughput & 256px grayscale output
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

                # Trigger prefetch around frame 600
                with opener.open(
                    f"{server.base_url}/prefetch?token={token}&center=600",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                # Wait for all 1200 frames to populate
                batch_items: list[tuple[int, bytes]] = []
                deadline = time.perf_counter() + 10.0
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/frames_batch?token={token}&start=0&count=1200",
                        timeout=5,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        raw = resp.read()
                    count = struct.unpack("<I", raw[:4])[0]
                    if count >= 1150:
                        offset = 4
                        batch_items = []
                        for _ in range(count):
                            idx, blen = struct.unpack("<II", raw[offset : offset + 8])
                            offset += 8
                            batch_items.append((idx, raw[offset : offset + blen]))
                            offset += blen
                        break
                    time.sleep(0.05)
                elapsed_s = time.perf_counter() - t_start
                fps_throughput = len(batch_items) / max(0.001, elapsed_s)
                print(
                    f"\n[FrameCache Benchmark] {len(batch_items)} frames (720p -> 256px gray) in {elapsed_s:.2f}s = {fps_throughput:.0f} f/s"
                )

                self.assertGreaterEqual(len(batch_items), 1150)
                # Verify decoded JPEG dimensions are <= 256px and grayscale ('L')
                sample_idx, sample_jpg = batch_items[0]
                self.assertGreaterEqual(sample_idx, 0)
                with Image.open(io.BytesIO(sample_jpg)) as im:
                    self.assertLessEqual(max(im.size), 256)
                    self.assertEqual(im.size, (256, 144))
                    if im.mode != "L":
                        r, g, b = im.getpixel((100, 70))[:3]
                        self.assertEqual((r, g), (g, b))

                # Verify single-frame cache hit latency < 5ms directly on FrameCache
                cache = server.get_cache(token)
                self.assertIsNotNone(cache)
                t0 = time.perf_counter()
                hit_bytes = cache.get_frame(600)  # type: ignore[union-attr]
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertIsNotNone(hit_bytes)
                self.assertLess(elapsed_ms, 5.0)

                # Verify original-quality cache stays lazy until requested, then serves full 1280x720 color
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
                        raw = resp.read()
                    count = struct.unpack("<I", raw[:4])[0]
                    if count >= 35:
                        offset = 4
                        hq_items = []
                        for _ in range(count):
                            idx, blen = struct.unpack("<II", raw[offset : offset + 8])
                            offset += 8
                            hq_items.append((idx, raw[offset : offset + blen]))
                            offset += blen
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


if __name__ == "__main__":
    unittest.main()
