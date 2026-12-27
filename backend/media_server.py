"""Local HTTP Range server for streaming source videos and cached frame previews."""

from __future__ import annotations

import json
import mimetypes
import re
import struct
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from backend.frame_cache import FrameCache
from backend.frame_store import cleanup_stale_cache_dirs

_MIME_OVERRIDES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}


_IGNORED_SOCKET_ERRORS = (
    BrokenPipeError,
    ConnectionAbortedError,
    ConnectionResetError,
    TimeoutError,
)


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses normal browser keep-alive disconnects."""

    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        import sys

        _, exc, _ = sys.exc_info()
        if isinstance(exc, _IGNORED_SOCKET_ERRORS):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (
            10053,
            10054,
            10038,
        ):
            return
        super().handle_error(request, client_address)


class MediaServer:
    """Daemon ThreadingHTTPServer supporting HTTP Range requests and 480px RAM frame cache."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, Path] = {}
        self._captures: dict[str, object] = {}
        self._frame_caches: dict[str, FrameCache] = {}
        self._hq_caches: dict[str, FrameCache] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0

    def start(self) -> int:
        if self._server is not None:
            return self._port

        cleanup_stale_cache_dirs()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 5.0

            def log_message(self, format: str, *args: object) -> None:
                return

            def handle(self) -> None:
                try:
                    super().handle()
                except _IGNORED_SOCKET_ERRORS:
                    return
                except OSError as exc:
                    if getattr(exc, "winerror", None) in (10053, 10054, 10038):
                        return
                    raise

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    body = b"ok"
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                params = parse_qs(parsed.query)
                token = (params.get("token") or [""])[0]
                file_path = parent.get_path(token)
                if file_path is None or not file_path.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "Video token not found")
                    return

                if parsed.path == "/video":
                    parent._serve_video(self, file_path)
                    return

                if parsed.path == "/frame":
                    frame_str = (params.get("frame") or ["0"])[0]
                    max_dim_str = (params.get("max_dim") or [""])[0]
                    quality = (params.get("quality") or [""])[0].lower()
                    exact = (params.get("exact") or ["0"])[0] in ("1", "true")
                    try:
                        frame_idx = max(0, int(frame_str))
                    except ValueError:
                        frame_idx = 0
                    try:
                        max_dim = int(max_dim_str) if max_dim_str else 0
                    except ValueError:
                        max_dim = 0
                    parent._serve_frame(
                        self, token, file_path, frame_idx, max_dim, quality, exact
                    )
                    return

                if parsed.path == "/prefetch":
                    center_str = (params.get("center") or ["0"])[0]
                    quality = (params.get("quality") or ["fast"])[0].lower()
                    dir_str = (params.get("dir") or ["1"])[0]
                    stride_str = (params.get("stride") or ["1"])[0]
                    try:
                        center = max(0, int(center_str))
                    except ValueError:
                        center = 0
                    try:
                        direction = -1 if int(dir_str) < 0 else 1
                    except ValueError:
                        direction = 1
                    try:
                        stride = max(1, min(120, abs(int(stride_str)) or 1))
                    except ValueError:
                        stride = 1
                    parent._serve_prefetch(
                        self, token, center, quality, direction, stride
                    )
                    return

                if parsed.path == "/frames_batch":
                    start_str = (params.get("start") or ["0"])[0]
                    count_str = (params.get("count") or ["120"])[0]
                    quality = (params.get("quality") or ["fast"])[0].lower()
                    try:
                        start_frame = max(0, int(start_str))
                    except ValueError:
                        start_frame = 0
                    try:
                        count = max(1, min(1500, int(count_str)))
                    except ValueError:
                        count = 1000
                    parent._serve_frames_batch(
                        self, token, start_frame, count, quality
                    )
                    return

                if parsed.path == "/frames_stride":
                    start_str = (params.get("start") or ["0"])[0]
                    step_str = (params.get("step") or ["1"])[0]
                    count_str = (params.get("count") or ["48"])[0]
                    quality = (params.get("quality") or ["fast"])[0].lower()
                    try:
                        start_frame = max(0, int(start_str))
                    except ValueError:
                        start_frame = 0
                    try:
                        step = int(step_str)
                        if step == 0:
                            step = 1
                    except ValueError:
                        step = 1
                    try:
                        count = max(1, min(120, int(count_str)))
                    except ValueError:
                        count = 48
                    parent._serve_frames_stride(
                        self, token, start_frame, step, count, quality
                    )
                    return

                if parsed.path == "/sparse_map":
                    parent._serve_sparse_map(self, token)
                    return

                if parsed.path == "/keyframes_range":
                    start_str = (params.get("start") or ["0"])[0]
                    end_str = (params.get("end") or ["0"])[0]
                    limit_str = (params.get("limit") or ["240"])[0]
                    try:
                        start_frame = max(0, int(start_str))
                    except ValueError:
                        start_frame = 0
                    try:
                        end_frame = max(start_frame, int(end_str))
                    except ValueError:
                        end_frame = start_frame
                    try:
                        limit = max(1, min(400, int(limit_str)))
                    except ValueError:
                        limit = 240
                    parent._serve_keyframes_range(
                        self, token, start_frame, end_frame, limit
                    )
                    return

                if parsed.path == "/cache_stats":
                    quality = (params.get("quality") or ["fast"])[0].lower()
                    parent._serve_cache_stats(self, token, quality)
                    return

                if parsed.path == "/release":
                    quality = (params.get("quality") or ["original"])[0].lower()
                    parent._serve_release(self, token, quality)
                    return

                self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")

            def do_HEAD(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != "/video":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                params = parse_qs(parsed.query)
                token = (params.get("token") or [""])[0]
                file_path = parent.get_path(token)
                if file_path is None or not file_path.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                size = file_path.stat().st_size
                ctype = _guess_mime(file_path)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(size))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()

        self._server = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self._port

    @property
    def base_url(self) -> str:
        port = self.start()
        return f"http://127.0.0.1:{port}"

    def register_video(
        self,
        file_path: str,
        total_frames: int = 1,
        fps: float = 30.0,
        fps_str: str | None = None,
        width: int = 0,
        height: int = 0,
        codec_name: str = "",
    ) -> str:
        self.start()
        token = uuid.uuid4().hex
        path_obj = Path(file_path)
        fast_cache = FrameCache(
            max_dim=320,
            grayscale=False,
            disk_backed=True,
            full_video=True,
            jpeg_qscale=11,
            tier1_size=400,
            chunk_size=600,
            abort_jump_threshold=600,
            auto_start=True,
        )
        fast_cache.open(
            path_obj,
            total_frames=max(1, total_frames),
            fps=fps,
            fps_str=fps_str,
            width=width,
            height=height,
            codec_name=codec_name,
        )

        hq_cache = FrameCache(
            max_dim=0,
            grayscale=False,
            disk_backed=False,
            full_video=False,
            window_size=240,
            jpeg_qscale=4,
            tier1_size=30,
            chunk_size=60,
            abort_jump_threshold=100,
            evict_margin=40,
            auto_start=False,
        )
        hq_cache.open(
            path_obj,
            total_frames=max(1, total_frames),
            fps=fps,
            fps_str=fps_str,
            width=width,
            height=height,
            codec_name=codec_name,
        )

        with self._lock:
            for cap in self._captures.values():
                try:
                    cap.release()  # type: ignore[attr-defined]
                except Exception:
                    pass
            self._captures.clear()
            for old_cache in self._frame_caches.values():
                old_cache.close()
            self._frame_caches.clear()
            for old_hq in self._hq_caches.values():
                old_hq.close()
            self._hq_caches.clear()

            self._tokens[token] = path_obj
            self._frame_caches[token] = fast_cache
            self._hq_caches[token] = hq_cache
        return token

    def get_path(self, token: str) -> Path | None:
        with self._lock:
            return self._tokens.get(token)

    def get_cache(self, token: str, quality: str = "fast") -> FrameCache | None:
        with self._lock:
            if quality == "original":
                return self._hq_caches.get(token)
            return self._frame_caches.get(token)

    def stop(self) -> None:
        with self._lock:
            for cap in self._captures.values():
                try:
                    cap.release()  # type: ignore[attr-defined]
                except Exception:
                    pass
            self._captures.clear()
            for cache in self._frame_caches.values():
                cache.close()
            self._frame_caches.clear()
            for hq in self._hq_caches.values():
                hq.close()
            self._hq_caches.clear()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def _serve_video(self, handler: BaseHTTPRequestHandler, file_path: Path) -> None:
        file_size = file_path.stat().st_size
        content_type = _guess_mime(file_path)
        range_header = handler.headers.get("Range")

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
            if match:
                start_str, end_str = match.groups()
                if start_str == "" and end_str != "":
                    suffix_len = int(end_str)
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
                else:
                    start = int(start_str) if start_str else 0
                    end = int(end_str) if end_str else file_size - 1

                if start >= file_size or end < start:
                    handler.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    handler.send_header("Content-Range", f"bytes */{file_size}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
                end = min(end, file_size - 1)
                status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1)
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(length))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Access-Control-Allow-Origin", "*")
        if status == HTTPStatus.PARTIAL_CONTENT:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        handler.end_headers()

        if length == 0:
            return

        chunk_size = 256 * 1024
        remaining = length
        try:
            with open(file_path, "rb") as fp:
                fp.seek(start)
                while remaining > 0:
                    data = fp.read(min(chunk_size, remaining))
                    if not data:
                        break
                    handler.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _serve_frame(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        file_path: Path,
        frame_idx: int,
        max_dim: int,
        quality: str = "",
        exact: bool = False,
    ) -> None:
        cache_quality = (
            quality
            if quality in ("fast", "original")
            else ("fast" if max_dim > 0 else "")
        )
        if cache_quality:
            cache = self.get_cache(token, cache_quality)
            if cache is not None:
                jpg_bytes = cache.get_frame(frame_idx, exact=exact)
                if jpg_bytes is not None:
                    _send_bytes(handler, "image/jpeg", jpg_bytes)
                    return
                # Superseded by a newer Latest-Wins request or failed cleanly;
                # return 204 immediately so HTTP connections are never starved.
                handler.send_response(HTTPStatus.NO_CONTENT)
                handler.send_header("Content-Length", "0")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Access-Control-Allow-Origin", "*")
                handler.end_headers()
                return

        try:
            import cv2
        except ImportError:
            handler.send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR, "OpenCV not installed"
            )
            return

        with self._lock:
            cap = self._captures.get(token)
            if cap is None:
                cap = cv2.VideoCapture(str(file_path))
                self._captures[token] = cap
            if not cap.isOpened():  # type: ignore[attr-defined]
                handler.send_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR, "Cannot open video"
                )
                return
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)  # type: ignore[attr-defined]
            ok, frame = cap.read()  # type: ignore[attr-defined]
            if not ok or frame is None:
                handler.send_error(HTTPStatus.NOT_FOUND, "Frame not readable")
                return
            ok_enc, buf = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88]
            )
            if not ok_enc:
                handler.send_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR, "JPEG encode failed"
                )
                return
            jpg_bytes = buf.tobytes()

        _send_bytes(handler, "image/jpeg", jpg_bytes)

    def _serve_prefetch(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        center: int,
        quality: str = "fast",
        direction: int = 1,
        stride: int = 1,
    ) -> None:
        cache = self.get_cache(token, quality)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        stats = cache.request_center(center, direction=direction, stride=stride)
        body = json.dumps(stats).encode("utf-8")
        _send_bytes(handler, "application/json", body)

    def _serve_frames_batch(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        start_frame: int,
        count: int,
        quality: str = "fast",
    ) -> None:
        cache = self.get_cache(token, quality)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        items = cache.get_cached_batch(start_frame, count)
        chunks = [struct.pack("<I", len(items))]
        for idx, data in items:
            chunks.append(struct.pack("<II", idx, len(data)))
            chunks.append(data)
        payload = b"".join(chunks)
        _send_bytes(handler, "application/octet-stream", payload)

    def _serve_frames_stride(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        start_frame: int,
        step: int,
        count: int,
        quality: str = "fast",
    ) -> None:
        cache = self.get_cache(token, quality)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        items = cache.get_cached_stride(start_frame, step, count)
        chunks = [struct.pack("<I", len(items))]
        for idx, data in items:
            chunks.append(struct.pack("<II", idx, len(data)))
            chunks.append(data)
        payload = b"".join(chunks)
        _send_bytes(handler, "application/octet-stream", payload)

    def _serve_sparse_map(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
    ) -> None:
        cache = self.get_cache(token, "fast")
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        items, done = cache.get_sparse_map()
        chunks = [struct.pack("<I", len(items))]
        for idx, data in items:
            chunks.append(struct.pack("<II", idx, len(data)))
            chunks.append(data)
        payload = b"".join(chunks)
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Access-Control-Expose-Headers", "X-Sparse-Done")
        handler.send_header("X-Sparse-Done", "1" if done else "0")
        handler.end_headers()
        try:
            handler.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _serve_keyframes_range(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        start_frame: int,
        end_frame: int,
        limit: int = 240,
    ) -> None:
        cache = self.get_cache(token, "fast")
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        items = cache.get_keyframes_in_range(start_frame, end_frame, limit)
        chunks = [struct.pack("<I", len(items))]
        for idx, data in items:
            chunks.append(struct.pack("<II", idx, len(data)))
            chunks.append(data)
        payload = b"".join(chunks)
        _send_bytes(handler, "application/octet-stream", payload)

    def _serve_cache_stats(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        quality: str = "fast",
    ) -> None:
        cache = self.get_cache(token, quality)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        body = json.dumps(cache.get_stats()).encode("utf-8")
        _send_bytes(handler, "application/json", body)

    def _serve_release(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        quality: str,
    ) -> None:
        cache = self.get_cache(token, quality)
        if cache is not None:
            cache.release_memory()
        _send_bytes(handler, "application/json", b'{"ok":true}')


def _send_bytes(
    handler: BaseHTTPRequestHandler, content_type: str, data: bytes
) -> None:
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return


def _guess_mime(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"
