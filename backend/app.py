"""pywebview application entry point and JS-to-Python API bridge."""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import webview

from backend.ffmpeg_locator import ensure_ffmpeg_paths
from backend.media_server import MediaServer
from backend.video_engine import (
    export_clip,
    probe_video,
    resolve_unique_output_path,
)


class Api:
    """Methods exposed to the React frontend via window.pywebview.api."""

    def __init__(self, media_server: MediaServer) -> None:
        self._media_server = media_server
        self._window: webview.Window | None = None
        self._export_lock = threading.Lock()
        self._export_thread: threading.Thread | None = None
        self._export_state: dict[str, Any] = {
            "running": False,
            "completed": 0,
            "total": 0,
            "current_clip_id": None,
            "current_progress": 0.0,
            "results": {},
            "output_dir": "",
            "error": None,
        }

    def attach_window(self, window: webview.Window) -> None:
        self._window = window

    def select_video_file(self) -> dict | None:
        if self._window is None:
            return None
        dialog_type = (
            webview.FileDialog.OPEN
            if hasattr(webview, "FileDialog")
            else webview.OPEN_DIALOG
        )
        file_types = (
            "動画ファイル (*.mp4;*.mov;*.avi;*.mkv;*.m4v;*.webm)",
            "すべてのファイル (*.*)",
        )
        selected = self._window.create_file_dialog(
            dialog_type, allow_multiple=False, file_types=file_types
        )
        if not selected:
            return None
        file_path = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
        return self.load_video_path(file_path)

    def load_video_path(self, file_path: str) -> dict:
        ensure_ffmpeg_paths()
        info = probe_video(file_path)
        token = self._media_server.register_video(
            info["file_path"],
            total_frames=info["total_frames"],
            fps=info["fps"],
            fps_str=info["fps_str"],
            width=info["width"],
            height=info["height"],
            codec_name=info["codec_name"],
        )
        cache = self._media_server.get_cache(token)
        base = self._media_server.base_url
        info["token"] = token
        info["scrub_step"] = cache.scrub_step if cache is not None else 1
        info["video_url"] = f"{base}/video?token={token}"
        info["stream_url"] = f"{base}/stream?token={token}"
        info["frame_url_template"] = f"{base}/frame?token={token}&frame={{frame}}"
        info["prefetch_url_template"] = f"{base}/prefetch?token={token}&center={{center}}"
        info["fine_url_template"] = f"{base}/fine?token={token}&frame={{frame}}"
        info["batch_url_template"] = (
            f"{base}/frames_batch?token={token}&start={{start}}&count={{count}}"
        )
        info["stride_url_template"] = (
            f"{base}/frames_stride?token={token}&start={{start}}&step={{step}}&count={{count}}"
        )
        info["drag_map_url"] = f"{base}/drag_map?token={token}"
        info["stats_url_template"] = f"{base}/cache_stats?token={token}"
        return info

    def select_output_folder(self) -> str | None:
        if self._window is None:
            return None
        dialog_type = (
            webview.FileDialog.FOLDER
            if hasattr(webview, "FileDialog")
            else webview.FOLDER_DIALOG
        )
        selected = self._window.create_file_dialog(dialog_type)
        if not selected:
            return None
        folder = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
        return str(Path(folder).resolve())

    def get_export_status(self) -> dict[str, Any]:
        with self._export_lock:
            return json.loads(json.dumps(self._export_state))

    def export_clips(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._export_lock:
            if self._export_state["running"]:
                return {"started": False, "reason": "すでに書き出しを実行中です。"}

            clips = list(payload.get("clips") or [])
            if not clips:
                return {"started": False, "reason": "書き出すクリップがありません。"}

            output_dir = str(payload.get("output_dir") or "").strip()
            if not output_dir:
                return {"started": False, "reason": "出力フォルダを選択してください。"}

            self._export_state = {
                "running": True,
                "completed": 0,
                "total": len(clips),
                "current_clip_id": clips[0].get("id"),
                "current_progress": 0.0,
                "results": {
                    str(c.get("id")): {"status": "pending"} for c in clips
                },
                "output_dir": output_dir,
                "error": None,
            }

        self._emit_progress()

        thread = threading.Thread(
            target=self._run_export_worker,
            args=(payload,),
            daemon=True,
        )
        self._export_thread = thread
        thread.start()
        return {"started": True}

    def open_output_folder(self, folder_path: str) -> bool:
        target = Path(folder_path)
        if not target.exists():
            return False
        os.startfile(str(target))
        return True

    def _emit_progress(self) -> None:
        if self._window is None:
            return
        snapshot = self.get_export_status()
        js_payload = json.dumps(snapshot, ensure_ascii=False)
        try:
            self._window.evaluate_js(
                f"window.__onExportProgress && window.__onExportProgress({js_payload});"
            )
        except Exception:
            pass

    def _run_export_worker(self, payload: dict[str, Any]) -> None:
        input_path = str(payload["input_path"])
        output_dir = str(payload["output_dir"])
        fps = float(payload["fps"])
        fps_str = payload.get("fps_str")
        has_audio = bool(payload.get("has_audio", False))
        base_start_iso = str(payload["base_start_iso"])
        color_info = payload.get("color_info")
        if not isinstance(color_info, dict):
            color_info = None
        clips = list(payload.get("clips") or [])

        # Pause preview prefetchers so export gets full disk & CPU bandwidth
        self._media_server.pause_all()
        try:
            reserved: set[str] = set()
            jobs: list[tuple[int, dict[str, Any], str]] = []
            for idx, clip in enumerate(clips):
                out_path = resolve_unique_output_path(
                    output_dir,
                    str(clip.get("name") or f"{idx + 1}"),
                    reserved=reserved,
                )
                jobs.append((idx, clip, out_path))

            workers = min(4, max(1, len(jobs)))
            ff_threads = max(2, (os.cpu_count() or 8) // workers)
            last_emit_at = [0.0]

            def compute_overall_progress() -> float:
                if not jobs:
                    return 1.0
                total_p = 0.0
                for r in self._export_state["results"].values():
                    if r.get("status") in ("done", "error"):
                        total_p += 1.0
                    else:
                        total_p += float(r.get("progress") or 0.0)
                return min(1.0, total_p / len(jobs))

            def run_one(job: tuple[int, dict[str, Any], str]) -> None:
                idx, clip, out_path = job
                clip_id = str(clip["id"])
                with self._export_lock:
                    self._export_state["current_clip_id"] = clip_id
                    self._export_state["results"][clip_id] = {
                        "status": "exporting",
                        "progress": 0.0,
                    }
                    self._export_state["current_progress"] = compute_overall_progress()
                self._emit_progress()

                def on_prog(frac: float, cid: str = clip_id) -> None:
                    should_emit = False
                    now = time.monotonic()
                    with self._export_lock:
                        prev_p = float(
                            self._export_state["results"].get(cid, {}).get("progress") or 0.0
                        )
                        self._export_state["results"][cid] = {
                            "status": "exporting",
                            "progress": frac,
                        }
                        self._export_state["current_progress"] = compute_overall_progress()
                        if frac >= 1.0 or abs(frac - prev_p) >= 0.03 or now - last_emit_at[0] >= 0.15:
                            last_emit_at[0] = now
                            should_emit = True
                    if should_emit:
                        self._emit_progress()

                try:
                    res = export_clip(
                        input_path=input_path,
                        output_dir=output_dir,
                        clip_name=str(clip.get("name") or f"{idx + 1}"),
                        start_frame=int(clip["start_frame"]),
                        end_frame=int(clip["end_frame"]),
                        fps=fps,
                        base_start_iso=base_start_iso,
                        has_audio=has_audio,
                        fps_str=str(fps_str) if fps_str else None,
                        color_info=color_info,
                        threads=ff_threads,
                        output_path=out_path,
                        on_progress=on_prog,
                    )
                    with self._export_lock:
                        self._export_state["completed"] += 1
                        self._export_state["results"][clip_id] = {
                            "status": "done",
                            "progress": 1.0,
                            **res,
                        }
                        self._export_state["current_progress"] = compute_overall_progress()
                except Exception as clip_exc:
                    with self._export_lock:
                        self._export_state["completed"] += 1
                        self._export_state["results"][clip_id] = {
                            "status": "error",
                            "error": str(clip_exc),
                        }
                        self._export_state["current_progress"] = compute_overall_progress()
                self._emit_progress()

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(run_one, job) for job in jobs]
                for fut in as_completed(futures):
                    fut.result()
        except Exception as exc:
            with self._export_lock:
                self._export_state["error"] = str(exc)
        finally:
            self._media_server.resume_all()
            with self._export_lock:
                self._export_state["running"] = False
                self._export_state["current_clip_id"] = None
                self._export_state["current_progress"] = 1.0
            self._emit_progress()


def _resolve_frontend_entry() -> str:
    dev_url = os.environ.get("MOV_CUT_DEV_URL")
    if dev_url:
        return dev_url
    root = Path(__file__).resolve().parent.parent
    dist_index = root / "frontend" / "dist" / "index.html"
    if not dist_index.is_file():
        raise FileNotFoundError(
            f"ビルド済みフロントエンドが見つかりません: {dist_index}\n"
            "frontend ディレクトリで npm run build を実行してください。"
        )
    return str(dist_index)


def _set_windows_app_id(app_id: str = "MOVCUT.VideoCutter.1") -> None:
    """Assign a dedicated Windows AppUserModelID so the taskbar separates MOV-CUT from pythonw."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _apply_windows_window_icons(
    window: webview.Window, icon_path: Path
) -> list[int]:
    """Explicitly apply crisp 48x48 and 24x24 icons to the native WinForms HWND."""
    if os.name != "nt" or not icon_path.is_file():
        return []
    handles: list[int] = []
    try:
        native = getattr(window, "native", None)
        if native is None:
            return []
        hwnd = int(native.Handle.ToInt64())
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        image_icon = 1
        lr_loadfromfile = 0x0010
        wm_seticon = 0x0080
        icon_small = 0
        icon_big = 1

        hicon_big = user32.LoadImageW(
            None, str(icon_path), image_icon, 48, 48, lr_loadfromfile
        )
        if hicon_big:
            handles.append(int(hicon_big))
            user32.SendMessageW(hwnd, wm_seticon, icon_big, hicon_big)

        hicon_small = user32.LoadImageW(
            None, str(icon_path), image_icon, 24, 24, lr_loadfromfile
        )
        if hicon_small:
            handles.append(int(hicon_small))
            user32.SendMessageW(hwnd, wm_seticon, icon_small, hicon_small)
    except Exception:
        pass
    return handles


def _destroy_windows_icons(handles: list[int]) -> None:
    if os.name != "nt" or not handles:
        return
    try:
        user32 = ctypes.windll.user32
        user32.DestroyIcon.argtypes = [ctypes.c_void_p]
        for h in handles:
            if h:
                user32.DestroyIcon(h)
    except Exception:
        pass


def launch() -> None:
    _set_windows_app_id()
    ensure_ffmpeg_paths()
    media_server = MediaServer()
    media_server.start()
    atexit.register(media_server.stop)
    api = Api(media_server)
    entry = _resolve_frontend_entry()

    window = webview.create_window(
        title="MOV-CUT",
        url=entry,
        js_api=api,
        width=1360,
        height=860,
        min_size=(1024, 680),
        easy_drag=False,
    )
    api.attach_window(window)
    icon_path = Path(__file__).resolve().parent.parent / "assets" / "mov-cut.ico"
    icon_handles: list[int] = []

    def _on_shown() -> None:
        icon_handles.extend(_apply_windows_window_icons(window, icon_path))

    window.events.shown += _on_shown
    try:
        webview.start(
            debug=bool(os.environ.get("MOV_CUT_DEBUG")),
            icon=str(icon_path) if icon_path.is_file() else None,
        )
    finally:
        _destroy_windows_icons(icon_handles)
        media_server.stop()
