"""Local HTTP server for Range video streaming, live push frame stream, and RAM cache API."""

from __future__ import annotations

import json
import mimetypes
import queue
import re
import struct
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from backend.frame_cache import FrameCache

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
    """Daemon ThreadingHTTPServer supporting HTTP Range video and 320px RAM frame push."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, Path] = {}
        self._frame_caches: dict[str, FrameCache] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0

    def start(self) -> int:
        if self._server is not None:
            return self._port

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 10.0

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
                    _send_bytes(self, "text/plain", b"ok")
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

                if parsed.path == "/stream":
                    parent._serve_stream(self, token)
                    return

                if parsed.path == "/frame":
                    frame_str = (params.get("frame") or ["0"])[0]
                    try:
                        frame_idx = max(0, int(frame_str))
                    except ValueError:
                        frame_idx = 0
                    parent._serve_frame(self, token, frame_idx)
                    return

                if parsed.path == "/prefetch":
                    center_str = (params.get("center") or ["0"])[0]
                    dir_str = (params.get("dir") or ["1"])[0]
                    stride_str = (params.get("stride") or ["1"])[0]
                    dragging_str = (params.get("dragging") or ["0"])[0]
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
                    is_dragging = dragging_str in ("1", "true")
                    parent._serve_prefetch(
                        self, token, center, direction, stride, is_dragging
                    )
                    return

                if parsed.path == "/fine":
                    frame_str = (params.get("frame") or ["0"])[0]
                    dir_str = (params.get("dir") or ["1"])[0]
                    try:
                        frame_idx = max(0, int(frame_str))
                    except ValueError:
                        frame_idx = 0
                    try:
                        direction = -1 if int(dir_str) < 0 else 1
                    except ValueError:
                        direction = 1
                    parent._serve_fine(self, token, frame_idx, direction)
                    return

                if parsed.path == "/frames_batch":
                    start_str = (params.get("start") or ["0"])[0]
                    count_str = (params.get("count") or ["120"])[0]
                    try:
                        start_frame = max(0, int(start_str))
                    except ValueError:
                        start_frame = 0
                    try:
                        count = max(1, min(1500, int(count_str)))
                    except ValueError:
                        count = 120
                    parent._serve_frames_batch(self, token, start_frame, count)
                    return

                if parsed.path == "/frames_stride":
                    start_str = (params.get("start") or ["0"])[0]
                    step_str = (params.get("step") or ["1"])[0]
                    count_str = (params.get("count") or ["60"])[0]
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
                        count = max(1, min(200, int(count_str)))
                    except ValueError:
                        count = 60
                    parent._serve_frames_stride(
                        self, token, start_frame, step, count
                    )
                    return

                if parsed.path == "/drag_map":
                    parent._serve_drag_map(self, token)
                    return

                if parsed.path == "/cache_stats":
                    parent._serve_cache_stats(self, token)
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
        cache = FrameCache(max_dim=320, jpeg_qscale=11, auto_start=True)
        cache.open(
            path_obj,
            total_frames=max(1, total_frames),
            fps=fps,
            fps_str=fps_str,
            width=width,
            height=height,
            codec_name=codec_name,
        )

        with self._lock:
            for old_cache in self._frame_caches.values():
                old_cache.close()
            self._frame_caches.clear()
            self._tokens.clear()

            self._tokens[token] = path_obj
            self._frame_caches[token] = cache
        return token

    def get_path(self, token: str) -> Path | None:
        with self._lock:
            return self._tokens.get(token)

    def get_cache(self, token: str) -> FrameCache | None:
        with self._lock:
            return self._frame_caches.get(token)

    def pause_all(self) -> None:
        with self._lock:
            caches = list(self._frame_caches.values())
        for cache in caches:
            cache.pause()

    def resume_all(self) -> None:
        with self._lock:
            caches = list(self._frame_caches.values())
        for cache in caches:
            cache.resume()

    def stop(self) -> None:
        with self._lock:
            for cache in self._frame_caches.values():
                cache.close()
            self._frame_caches.clear()
            self._tokens.clear()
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
        except _IGNORED_SOCKET_ERRORS:
            return

    def _serve_stream(self, handler: BaseHTTPRequestHandler, token: str) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return

        sub_q = cache.subscribe()
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()

        def write_chunk(payload: bytes) -> None:
            header = f"{len(payload):x}\r\n".encode("ascii")
            handler.wfile.write(header)
            handler.wfile.write(payload)
            handler.wfile.write(b"\r\n")
            handler.wfile.flush()

        heartbeat = struct.pack("<IIB", 0xFFFFFFFF, 0, 0)
        try:
            for idx, jpg, kind in cache.get_initial_burst(120):
                pkt = struct.pack("<IIB", idx, len(jpg), kind) + jpg
                write_chunk(pkt)

            while True:
                try:
                    item = sub_q.get(timeout=2.0)
                except queue.Empty:
                    write_chunk(heartbeat)
                    continue
                if item is None:
                    handler.wfile.write(b"0\r\n\r\n")
                    handler.wfile.flush()
                    return
                idx, jpg, kind = item
                pkt = struct.pack("<IIB", idx, len(jpg), kind) + jpg
                write_chunk(pkt)
        except (*_IGNORED_SOCKET_ERRORS, OSError):
            return
        finally:
            cache.unsubscribe(sub_q)

    def _serve_frame(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        frame_idx: int,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        jpg_bytes = cache.get_frame(frame_idx)
        if jpg_bytes is not None:
            _send_bytes(handler, "image/jpeg", jpg_bytes)
            return
        handler.send_response(HTTPStatus.NO_CONTENT)
        handler.send_header("Content-Length", "0")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.end_headers()

    def _serve_prefetch(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        center: int,
        direction: int,
        stride: int,
        is_dragging: bool,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        stats = cache.request_motion(
            center, direction=direction, stride=stride, is_dragging=is_dragging
        )
        _send_bytes(handler, "application/json", json.dumps(stats).encode("utf-8"))

    def _serve_fine(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        frame_idx: int,
        direction: int = 1,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        cache.request_fine(frame_idx, direction=direction)
        _send_bytes(handler, "application/json", b'{"ok":true}')

    def _serve_frames_batch(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        start_frame: int,
        count: int,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        _send_bytes(
            handler,
            "application/octet-stream",
            _pack_items(cache.get_cached_batch(start_frame, count)),
        )

    def _serve_frames_stride(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
        start_frame: int,
        step: int,
        count: int,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        _send_bytes(
            handler,
            "application/octet-stream",
            _pack_items(cache.get_cached_stride(start_frame, step, count)),
        )

    def _serve_drag_map(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        _send_bytes(
            handler,
            "application/octet-stream",
            _pack_items(cache.get_drag_map()),
        )

    def _serve_cache_stats(
        self,
        handler: BaseHTTPRequestHandler,
        token: str,
    ) -> None:
        cache = self.get_cache(token)
        if cache is None:
            handler.send_error(HTTPStatus.NOT_FOUND, "Cache not found")
            return
        body = json.dumps(cache.get_stats()).encode("utf-8")
        _send_bytes(handler, "application/json", body)


def _pack_items(items: list[tuple[int, bytes]]) -> bytes:
    chunks = [struct.pack("<I", len(items))]
    for idx, data in items:
        chunks.append(struct.pack("<II", idx, len(data)))
        chunks.append(data)
    return b"".join(chunks)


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
    except (_IGNORED_SOCKET_ERRORS, OSError):
        return


def _guess_mime(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"
