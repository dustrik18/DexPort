"""DexPort V1 — Frameless Branded Uninstaller Host (v1.0.1 - Apple Pie).

Uses PySide6 + Microsoft Edge WebView2 (`Qt.FramelessWindowHint`) with animated 54-strand
wave canvas, floating Minimize/Close controls, top drag region, safe self-copy to %TEMP%,
silent Inno Setup uninstallation with numeric 0-100% progress, and Keep/Delete local data.
"""
from __future__ import annotations

import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

BUILD_VERSION = "1.0.1"
EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def resource_base() -> Path:
    if hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def find_frontend_dir() -> Path:
    for p in (
        resource_base() / "frontend_refined",
        Path(__file__).resolve().parent / "frontend_refined",
    ):
        if p.exists():
            return p
    raise FileNotFoundError("Branded uninstaller frontend_refined directory not found.")


def get_local_data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "DexPort"


def _respawn_from_temp_if_needed(args: list[str]) -> bool:
    if not getattr(sys, "frozen", False) or "--from-temp" in args or "--preview" in args:
        return False
    exe_path = Path(sys.executable).resolve()
    app_dir = exe_path.parent
    tmp_dir = Path(tempfile.gettempdir()) / f"dexport_uninst_{secrets.token_hex(6)}"
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_exe = tmp_dir / exe_path.name
        shutil.copy2(exe_path, tmp_exe)
        subprocess.Popen([str(tmp_exe), "--from-temp", "--app-dir", str(app_dir), *args])
        return True
    except Exception:
        return False


class UninstallerState:
    def __init__(self, app_dir: Path, preview: bool, *, frameless: bool = False) -> None:
        self.app_dir = app_dir
        self.preview = preview
        self.frameless = frameless
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.state = "idle"
        self.progress = 0
        self.message = ""
        self.window_action = None
        self.last_activity = time.monotonic()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "preview": self.preview,
                "state": self.state,
                "progress": int(max(0, min(100, self.progress))),
                "message": self.message,
                "has_local_data": get_local_data_dir().is_dir(),
            }

    def start(self) -> dict[str, Any]:
        with self.lock:
            if self.state in ("removing", "succeeded"):
                return {"ok": True, "state": self.state}
            self.state = "removing"
            self.progress = 5
            self.message = "Preparing removal..."

        def worker() -> None:
            if self.preview:
                for pct, msg in ((25, "Removing application files..."), (60, "Removing shortcuts..."), (90, "Cleaning up..."), (100, "DexPort removed.")):
                    time.sleep(0.4)
                    with self.lock:
                        self.progress = pct
                        self.message = msg
                with self.lock:
                    self.state = "succeeded"
                return

            inno_uninst = self.app_dir / "unins000.exe"
            if not inno_uninst.is_file():
                with self.lock:
                    self.state = "failed"
                    self.message = "Inno Setup uninstaller (unins000.exe) was not found."
                return
            try:
                proc = subprocess.Popen([
                    str(inno_uninst), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                ])
                start_ts = time.monotonic()
                while proc.poll() is None:
                    elapsed = time.monotonic() - start_ts
                    est = min(95, 10 + int(min(1.0, elapsed / 12.0) * 85))
                    msg = "Removing application files..." if est < 75 else "Removing shortcuts and registry entries..."
                    with self.lock:
                        if est > self.progress:
                            self.progress = est
                        self.message = msg
                    time.sleep(0.25)
                rc = proc.wait()
                with self.lock:
                    if rc == 0:
                        self.progress = 100
                        self.state = "succeeded"
                        self.message = "DexPort removed."
                    else:
                        self.state = "failed"
                        self.message = f"Uninstall exited with code {rc}."
            except Exception as exc:
                with self.lock:
                    self.state = "failed"
                    self.message = f"Uninstall failed: {exc}"

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "state": "removing", "progress": 5}

    def handle_local_data(self, action: str) -> dict[str, Any]:
        if action == "keep":
            return {"ok": True, "kept": True}
        if action == "delete":
            if self.preview:
                return {"ok": True, "deleted": False, "simulated": True}
            target = get_local_data_dir()
            if not target.is_dir():
                return {"ok": True, "deleted": True}
            try:
                shutil.rmtree(target)
                return {"ok": True, "deleted": True}
            except Exception as exc:
                return {"ok": False, "error": f"Could not remove {target}: {exc}"}
        return {"ok": False, "error": "Invalid local data action."}


def make_handler(frontend_dir: Path, state: UninstallerState):
    class UninstHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(frontend_dir), **kwargs)

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _token_ok(self) -> bool:
            return secrets.compare_digest(self.headers.get("X-DexPort-Token") or "", state.token)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                self.send_error(403, "Forbidden host")
                return
            state.last_activity = time.monotonic()
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/uninstall/info":
                self._send_json(200, {
                    "version": BUILD_VERSION,
                    "preview": state.preview,
                    "frameless": state.frameless,
                    "session_token": state.token,
                    "local_data_dir": str(get_local_data_dir()),
                })
                return
            if path == "/api/uninstall/status":
                self._send_json(200, state.snapshot())
                return
            super().do_GET()

        def do_POST(self):  # noqa: N802
            if not self._host_ok() or not self._token_ok():
                self._send_json(403, {"ok": False, "error": "Unauthorized request."})
                return
            state.last_activity = time.monotonic()
            path = urllib.parse.urlparse(self.path).path
            try:
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            except Exception:
                body = {}
            if path == "/api/window/minimize":
                if state.window_action:
                    state.window_action("minimize")
                self._send_json(200, {"ok": True})
                return
            if path == "/api/window/drag":
                if state.window_action:
                    state.window_action("drag")
                self._send_json(200, {"ok": True})
                return
            if path == "/api/window/close":
                if state.snapshot()["state"] == "removing":
                    self._send_json(409, {"ok": False, "error": "Uninstall is currently running. Please wait for it to finish safely."})
                    return
                if state.window_action:
                    state.window_action("close")
                self._send_json(200, {"ok": True})
                return
            if path == "/api/uninstall/start":
                res = state.start()
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if path == "/api/uninstall/local-data":
                res = state.handle_local_data(str(body.get("action") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
                return
            self._send_json(404, {"ok": False, "error": "Unknown endpoint."})

        def log_message(self, format, *args):  # noqa: A002
            return

    return UninstHandler


def _configure_win32_user32(user32, kernel32) -> None:
    """Declares explicit 64-bit-safe ctypes argtypes/restype for foreground APIs."""
    from ctypes import wintypes
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes_int := __import__("ctypes").c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, __import__("ctypes").POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes_int, ctypes_int, ctypes_int, ctypes_int, wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.SetActiveWindow.argtypes = [wintypes.HWND]
    user32.SetActiveWindow.restype = wintypes.HWND


def _allow_set_foreground_window() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ASFW_ANY = -1
        ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass


def _bring_to_front(win) -> None:
    """Forces a newly launched frameless window to the foreground (temporarily topmost)."""
    try:
        win.raise_()
        win.activateWindow()
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _configure_win32_user32(user32, kernel32)
        hwnd = wintypes.HWND(int(win.winId()))
        SW_RESTORE = 9
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        HWND_TOPMOST = wintypes.HWND(-1)

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def _clear_topmost(win) -> None:
    """Clears temporary HWND_TOPMOST flag so the window does not stay stuck always-on-top."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _configure_win32_user32(user32, kernel32)
        hwnd = wintypes.HWND(int(win.winId()))
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOACTIVATE = 0x0010
        HWND_NOTOPMOST = wintypes.HWND(-2)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception:
        pass


def _apply_win11_rounded_corners(hwnd: int) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        val = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def _log_boot_error(msg: str) -> None:
    try:
        log_path = Path(tempfile.gettempdir()) / "dexport_uninst_boot.log"
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _run_frameless_webview2(url: str, title: str, width: int, height: int, icon_path: Path | None, state: UninstallerState) -> bool:
    try:
        wv2_dir = Path(tempfile.gettempdir()) / f"dexport_uninst_wv2_{os.getpid()}"
        wv2_dir.mkdir(parents=True, exist_ok=True)
        os.environ["WEBVIEW2_USER_DATA_FOLDER"] = str(wv2_dir)
        os.environ["QT_WEBVIEW_PLUGIN"] = "webview2"
        os.environ["WEBVIEW2_DEFAULT_BACKGROUND_COLOR"] = "0xFF0A0A0C"

        # Pre-flight check: verify WebView2 plugin DLL is actually bundled before calling QWebView()
        plugin_candidates = []
        if hasattr(sys, "_MEIPASS"):
            plugin_candidates.append(Path(sys._MEIPASS) / "PySide6" / "plugins" / "webview" / "qtwebview_webview2.dll")
        try:
            import PySide6 as _ps6
            plugin_candidates.append(Path(_ps6.__file__).resolve().parent / "plugins" / "webview" / "qtwebview_webview2.dll")
        except Exception:
            pass
        if not any(p.is_file() for p in plugin_candidates):
            _log_boot_error(f"Missing qtwebview_webview2.dll (checked: {[str(p) for p in plugin_candidates]}); falling back to Edge --app.")
            state.frameless = False
            return False

        from PySide6 import QtCore
        from PySide6.QtCore import Qt, QUrl
        from PySide6.QtGui import QIcon
        from PySide6.QtWebView import QWebView, QtWebView
        from PySide6.QtWidgets import QApplication, QMainWindow, QWidget

        def _qt_msg_handler(mode, ctx, message):
            try:
                if mode in (QtCore.QtMsgType.QtCriticalMsg, QtCore.QtMsgType.QtFatalMsg):
                    _log_boot_error(f"[Qt {mode}] {message}")
            except Exception:
                pass
        QtCore.qInstallMessageHandler(_qt_msg_handler)

        QtWebView.initialize()
        app = QApplication.instance() or QApplication(sys.argv)

        class FramelessUninstWindow(QMainWindow):
            _action_signal = QtCore.Signal(str)

            def __init__(self) -> None:
                super().__init__()
                self.setWindowTitle(title)
                self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
                self.setStyleSheet("QMainWindow { background: #0a0a0c; border: 1px solid #26262e; }")
                if icon_path and icon_path.is_file():
                    self.setWindowIcon(QIcon(str(icon_path)))
                self.resize(width, height)
                avail = QApplication.primaryScreen().availableGeometry() if QApplication.primaryScreen() else None
                if avail:
                    self.move(
                        avail.x() + (avail.width() - width) // 2,
                        avail.y() + (avail.height() - height) // 2,
                    )
                self.web = QWebView()
                self.web_container = QWidget.createWindowContainer(self.web, self)
                self.web_container.setFocusPolicy(Qt.StrongFocus)
                self.web.setUrl(QUrl(url))
                self.setCentralWidget(self.web_container)
                self._action_signal.connect(self._handle_action)
                _apply_win11_rounded_corners(int(self.winId()))

            @QtCore.Slot(str)
            def _handle_action(self, act: str) -> None:
                if act == "minimize":
                    self.showMinimized()
                elif act == "close":
                    self.close()
                elif act == "drag":
                    wh = self.windowHandle()
                    if wh and hasattr(wh, "startSystemMove") and wh.startSystemMove():
                        return
                    if sys.platform == "win32":
                        try:
                            import ctypes
                            ctypes.windll.user32.ReleaseCapture()
                            ctypes.windll.user32.SendMessageW(int(self.winId()), 0x0112, 0xF012, 0)
                        except Exception:
                            pass

            def closeEvent(self, event):  # noqa: N802
                if state.snapshot()["state"] == "removing":
                    event.ignore()
                    return
                try:
                    self.web_container.setParent(None)
                    self.web_container.deleteLater()
                except Exception:
                    pass
                super().closeEvent(event)

        state.frameless = True
        win = FramelessUninstWindow()
        state.window_action = lambda act: win._action_signal.emit(act)
        _topmost_state = {"cleared": False}
        _initial_load_raised = {"done": False}

        def _raise_if_active() -> None:
            if not _topmost_state["cleared"]:
                _bring_to_front(win)

        def _clear_once() -> None:
            if not _topmost_state["cleared"]:
                _topmost_state["cleared"] = True
                _clear_topmost(win)

        if hasattr(win.web, "loadingChanged"):
            def _on_loading_changed(req) -> None:
                try:
                    if not _initial_load_raised["done"] and hasattr(win.web, "isLoading") and not win.web.isLoading():
                        _initial_load_raised["done"] = True
                        _raise_if_active()
                        QtCore.QTimer.singleShot(250, _clear_once)
                except Exception:
                    pass
            win.web.loadingChanged.connect(_on_loading_changed)
        win.show()
        _raise_if_active()
        QtCore.QTimer.singleShot(150, _raise_if_active)
        QtCore.QTimer.singleShot(500, _raise_if_active)
        QtCore.QTimer.singleShot(700, _clear_once)
        app.exec()
        return True
    except Exception as exc:
        _log_boot_error(f"Frameless WebView2 init failed: {exc!r}")
        state.frameless = False
        return False


def find_edge() -> str | None:
    for p in EDGE_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def main(argv: list[str] | None = None) -> int:
    _allow_set_foreground_window()
    args = list(sys.argv[1:] if argv is None else argv)
    if _respawn_from_temp_if_needed(args):
        return 0
    preview = "--preview" in args
    app_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path.cwd()
    if "--app-dir" in args:
        idx = args.index("--app-dir")
        if idx + 1 < len(args):
            app_dir = Path(args[idx + 1])

    frontend_dir = find_frontend_dir()
    state = UninstallerState(app_dir=app_dir, preview=preview, frameless=False)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(frontend_dir, state))
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/uninstall.html"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        icon_path = frontend_dir / "icon.png"
        if _run_frameless_webview2(url, "DexPort Uninstall", 640, 480, icon_path, state):
            return 0
        edge = find_edge()
        launch_time = time.monotonic()
        if edge:
            with tempfile.TemporaryDirectory(prefix="dexport_uninst_prof_", ignore_cleanup_errors=True) as prof:
                proc = subprocess.Popen([
                    edge, f"--app={url}", "--window-size=640,500",
                    f"--user-data-dir={prof}", "--no-first-run", "--disable-extensions",
                ])
                proc.wait()
                if time.monotonic() - launch_time < 5.0:
                    while time.monotonic() - state.last_activity < 600.0:
                        time.sleep(1.0)
        else:
            webbrowser.open(url)
            while time.monotonic() - state.last_activity < 600.0:
                time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
