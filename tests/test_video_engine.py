"""Automated verification for video probing, exact-frame export, and 2-lane RAM frame cache."""

from __future__ import annotations

import io
import json
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from backend.ffmpeg_locator import ensure_ffmpeg_paths
from backend.frame_cache import (
    KIND_DRAG_MAP,
    KIND_FINE,
    KIND_SCRUB,
    FrameCache,
    _compute_window,
)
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


def _read_stream_packets(
    url: str,
    stop_event: threading.Event,
    out_list: list[tuple[int, int, int]],
) -> None:
    """Read chunked /stream endpoint and record (frame_idx, byte_len, kind)."""
    import http.client
    from urllib.parse import urlparse

    parsed = urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.request("GET", f"{parsed.path}?{parsed.query}")
        resp = conn.getresponse()
        buf = bytearray()
        while not stop_event.is_set():
            chunk = resp.read1(65536)  # type: ignore[attr-defined]
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= 9:
                frame_idx, byte_len, kind = struct.unpack("<IIB", buf[:9])
                if len(buf) < 9 + byte_len:
                    break
                del buf[: 9 + byte_len]
                if frame_idx != 0xFFFFFFFF:
                    out_list.append((frame_idx, byte_len, kind))
    except Exception:
        return
    finally:
        conn.close()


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
            _, ffprobe_path = ensure_ffmpeg_paths()
            a_info = subprocess.check_output(
                [
                    ffprobe_path,
                    "-v",
                    "error",
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "stream=codec_name,start_time",
                    "-of",
                    "csv=p=0",
                    res1["output_path"],
                ],
                text=True,
            ).strip()
            self.assertTrue(a_info.startswith("flac,"), f"Unexpected audio info: {a_info}")
            self.assertAlmostEqual(float(a_info.split(",")[1]), 0.0, places=5)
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
            try:
                token = server.register_video(
                    str(src_mp4), total_frames=600, fps=60.0, width=320, height=240, codec_name="h264"
                )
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

    def test_two_lane_ram_cache_stream_fine_drag_map(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "hd_test.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=1280x720:rate=60:duration=12",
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
            stop_stream = threading.Event()
            pushed: list[tuple[int, int, int]] = []
            try:
                token = server.register_video(
                    str(src_mp4),
                    total_frames=720,
                    fps=60.0,
                    fps_str="60/1",
                    width=1280,
                    height=720,
                    codec_name="h264",
                )
                cache = server.get_cache(token)
                self.assertIsNotNone(cache)
                assert cache is not None
                self.assertEqual(cache.scrub_step, 5)  # 60fps -> scrub_step=5

                stream_thread = threading.Thread(
                    target=_read_stream_packets,
                    args=(f"{server.base_url}/stream?token={token}", stop_stream, pushed),
                    daemon=True,
                )
                stream_thread.start()

                # Wait for scrub stream (720/5 = 144 frames) and drag map to populate
                deadline = time.perf_counter() + 12.0
                stats: dict = {}
                while time.perf_counter() < deadline:
                    with opener.open(
                        f"{server.base_url}/cache_stats?token={token}",
                        timeout=5,
                    ) as resp:
                        stats = json.loads(resp.read().decode("utf-8"))
                    if stats["scrub_count"] >= 140 and stats["drag_count"] >= 10:
                        break
                    time.sleep(0.1)

                self.assertGreaterEqual(stats["scrub_count"], 140)
                self.assertEqual(stats["scrub_step"], 5)
                self.assertGreaterEqual(stats["drag_count"], 10)
                self.assertGreater(stats["ram_bytes"], 0)
                self.assertIsInstance(stats.get("cached_ranges"), list)
                self.assertGreaterEqual(len(stats["cached_ranges"]), 1)
                self.assertEqual(stats["cached_ranges"][0][0], 0)
                self.assertGreaterEqual(stats["cached_ranges"][0][1], 690)

                # Verify pushed stream received scrub and drag map frames
                scrub_pushed = [p for p in pushed if p[2] == KIND_SCRUB]
                drag_pushed = [p for p in pushed if p[2] == KIND_DRAG_MAP]
                self.assertGreaterEqual(len(scrub_pushed), 100)
                self.assertGreaterEqual(len(drag_pushed), 10)

                # Verify /frames_stride on 5f grid
                with opener.open(
                    f"{server.base_url}/frames_stride?token={token}&start=0&step=10&count=20",
                    timeout=5,
                ) as resp:
                    stride_items = _unpack_pack(resp.read())
                self.assertEqual(len(stride_items), 20)
                self.assertEqual([f for f, _ in stride_items[:4]], [0, 10, 20, 30])

                # Verify JPEG is 320x180 RGB color
                with Image.open(io.BytesIO(stride_items[0][1])) as im:
                    self.assertEqual(im.size, (320, 180))
                    self.assertEqual(im.mode, "RGB")

                # Verify /fine decodes exact non-grid frame (e.g. 203) and pushes it
                with opener.open(
                    f"{server.base_url}/fine?token={token}&frame=203",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                deadline = time.perf_counter() + 5.0
                got_fine = False
                while time.perf_counter() < deadline:
                    if any(p[0] == 203 and p[2] == KIND_FINE for p in pushed):
                        got_fine = True
                        break
                    time.sleep(0.05)
                self.assertTrue(got_fine, "Expected fine frame 203 pushed over /stream")

                # Verify /frame returns JPEG directly
                with opener.open(
                    f"{server.base_url}/frame?token={token}&frame=203",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    jpg = resp.read()
                self.assertTrue(jpg.startswith(b"\xff\xd8"))

                # Verify /drag_map returns sorted items
                with opener.open(
                    f"{server.base_url}/drag_map?token={token}",
                    timeout=5,
                ) as resp:
                    dm = _unpack_pack(resp.read())
                self.assertGreaterEqual(len(dm), 10)
                idxs = [i for i, _ in dm]
                self.assertEqual(idxs, sorted(idxs))
            finally:
                stop_stream.set()
                server.stop()

    def test_240fps_scrub_step_10_and_no_self_kill(self) -> None:
        ffmpeg_path, _ = ensure_ffmpeg_paths()

        with tempfile.TemporaryDirectory() as tmp:
            src_mp4 = Path(tmp) / "fps240.mp4"
            gen_cmd = [
                ffmpeg_path,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=640x360:rate=240:duration=2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(src_mp4),
            ]
            subprocess.run(gen_cmd, capture_output=True, check=True)

            cache = FrameCache(max_dim=320, jpeg_qscale=11, auto_start=False)
            cache.open(
                src_mp4,
                total_frames=480,
                fps=240.0,
                fps_str="240/1",
                width=640,
                height=360,
                codec_name="h264",
            )
            try:
                self.assertEqual(cache.scrub_step, 10)
                # Verify discontinuous range merging on 10f grid
                gen = cache._generation  # noqa: SLF001
                cache._store_scrub_frame(0, b"a", gen)  # noqa: SLF001
                cache._store_scrub_frame(10, b"b", gen)  # noqa: SLF001
                cache._store_scrub_frame(40, b"c", gen)  # noqa: SLF001
                cache._store_scrub_frame(50, b"d", gen)  # noqa: SLF001
                self.assertEqual(
                    cache.get_stats()["cached_ranges"],
                    [[0, 19], [40, 59]],
                )
                # Bridge the gap (20, 30) and confirm single merged range
                cache._store_scrub_frame(30, b"e", gen)  # noqa: SLF001
                cache._store_scrub_frame(20, b"f", gen)  # noqa: SLF001
                self.assertEqual(cache.get_stats()["cached_ranges"], [[0, 59]])
                # Simulate active forward stream ahead of cursor
                cache._stream_dir = 1  # noqa: SLF001
                cache._stream_start = 0  # noqa: SLF001
                cache._stream_cursor = 200  # noqa: SLF001
                cache._stream_started_at = time.monotonic()  # noqa: SLF001
                epoch_before = cache._scrub_epoch  # noqa: SLF001
                cache.request_motion(180, direction=1, stride=20, is_dragging=False)
                self.assertEqual(cache._scrub_epoch, epoch_before)  # noqa: SLF001

                # Verify directional fine requests inside active range do NOT self-cancel
                cache._fine_active_dir = 1  # noqa: SLF001
                cache._fine_active_range = (100, 340)  # noqa: SLF001
                cache._fine_stream_cursor = 180  # noqa: SLF001
                fine_epoch_before = cache._fine_epoch  # noqa: SLF001
                for f in (120, 121, 122, 130, 145):
                    cache.request_fine(f, direction=1)
                self.assertEqual(cache._fine_epoch, fine_epoch_before)  # noqa: SLF001

                # Backward flip outside active dir DOES switch epoch cleanly
                cache.request_fine(144, direction=-1)
                self.assertEqual(cache._fine_epoch, fine_epoch_before + 1)  # noqa: SLF001

                # Verify pause() and resume() toggle cleanly
                cache.pause()
                self.assertTrue(cache._paused)  # noqa: SLF001
                cache.resume()
                self.assertFalse(cache._paused)  # noqa: SLF001
            finally:
                cache.close()


if __name__ == "__main__":
    unittest.main()
