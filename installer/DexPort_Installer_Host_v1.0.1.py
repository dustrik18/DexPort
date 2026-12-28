"""DexPort V1 — Frameless Branded Installer Host (v1.0.1 - Apple Pie).

Uses PySide6 + Microsoft Edge WebView2 (`Qt.FramelessWindowHint`) so there is NO native
title bar and NO seam above the animated wave canvas. Falls back cleanly to Edge `--app=`
if WebView2 is unavailable.
"""
from __future__ import annotations

import hashlib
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
EXPECTED_PAYLOAD_SHA256 = "87119A8055E2C52CD169EA6B7004B2BD2BFF3F7C3544543D372CB95E3F41C782"
PAYLOAD_FILENAME = "DexPort_Setup_v1.0.1_payload_win_x64.exe"
ALLOWED_EXTERNAL_URLS = frozenset({
    "https://aistudio.google.com/apikey",
})
PROTECTED_PREFIXES = (
    r"c:\windows",
    r"c:\program files",
    r"c:\program files (x86)",
    r"c:\programdata",
)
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
    raise FileNotFoundError("Approved frontend_refined directory not found.")


def find_payload() -> Path | None:
    for p in (
        resource_base() / "payload" / PAYLOAD_FILENAME,
        Path(__file__).resolve().parent.parent / "dist_installer_v1.0.1" / PAYLOAD_FILENAME,
    ):
        if p.exists():
            return p
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def default_install_dir() -> str:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return str(Path(local) / "Programs" / "DexPort")


def default_media_dir() -> str:
    return str(Path.home() / "Videos" / "DexPort")


def validate_directory_path(raw: str, *, for_install: bool = False) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        return {"ok": False, "error": "Path cannot be empty."}
    cleaned = raw.strip()
    if ".." in cleaned.replace("/", "\\").split("\\"):
        return {"ok": False, "error": "Path traversal is not allowed."}
    p = Path(cleaned)
    if not p.is_absolute():
        return {"ok": False, "error": "Please enter a full folder path."}
    norm = str(p).lower().rstrip("\\/")
    if for_install:
        for prefix in PROTECTED_PREFIXES:
            if norm == prefix or norm.startswith(prefix + "\\"):
                return {"ok": False, "error": "System directories are not allowed for per-user installation."}
    drive = p.drive
    if drive and not Path(drive + "\\").exists():
        return {"ok": False, "error": f"Drive {drive} is unavailable."}
    try:
        existing = p
        while not existing.exists() and existing.parent != existing:
            existing = existing.parent
        usage = shutil.disk_usage(existing)
        free_mb = usage.free // (1024 * 1024)
    except OSError:
        return {"ok": False, "error": "Unable to check available disk space."}
    if for_install and free_mb < 350:
        return {"ok": False, "error": f"At least 350 MB free disk space required (found {free_mb} MB)."}
    probe = p
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not probe.is_dir() or not os.access(probe, os.W_OK):
        return {"ok": False, "error": "Write permission denied for the selected folder."}
    return {"ok": True, "path": str(p), "free_mb": free_mb}


class InstallerBridgeState:
    def __init__(self, preview: bool, *, frameless: bool = False) -> None:
        self.preview = preview
        self.frameless = frameless
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.state = "idle"
        self.progress = 0
        self.exit_code: int | None = None
        self.message = ""
        self.install_dir = default_install_dir()
        self.proc: subprocess.Popen | None = None
        self.window_action = None
        self.last_activity = time.monotonic()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "preview": self.preview,
                "state": self.state,
                "progress": int(max(0, min(100, self.progress))),
                "exit_code": self.exit_code,
                "message": self.message,
                "install_dir": self.install_dir,
            }

    def start_install(self, target_dir: str, desktop: bool, autostart: bool) -> dict[str, Any]:
        if self.preview:
            return {"ok": False, "error": "Installation is disabled in preview mode."}
        check = validate_directory_path(target_dir, for_install=True)
        if not check["ok"]:
            return check
        payload = find_payload()
        if payload is None:
            return {"ok": False, "error": "Embedded installer payload not found."}
        with self.lock:
            if self.state in ("verifying", "installing"):
                return {"ok": False, "error": "Installation is already in progress."}
            self.state = "verifying"
            self.progress = 5
            self.message = "Verifying package integrity..."
            self.install_dir = check["path"]
            self.exit_code = None

        def worker() -> None:
            try:
                run_install()
            except Exception:
                with self.lock:
                    self.state = "failed"
                    self.message = "Installation could not be completed."

        def run_install() -> None:
            actual = sha256_file(payload)
            if actual != EXPECTED_PAYLOAD_SHA256:
                with self.lock:
                    self.state = "failed"
                    self.message = "Payload integrity verification failed."
                return
            with self.lock:
                if self.state == "cancelled":
                    return
                self.progress = 12
                self.message = "Preparing installation..."
            log_file = Path(tempfile.gettempdir()) / "dexport_inno_install.log"
            try:
                if log_file.exists():
                    log_file.unlink()
            except OSError:
                pass
            args = [
                str(payload),
                "/VERYSILENT",
                "/SUPPRESSMSGBOXES",
                "/NORESTART",
                f"/DIR={check['path']}",
                f"/LOG={log_file}",
            ]
            tasks = []
            if desktop:
                tasks.append("desktopicon")
            if autostart:
                tasks.append("autostart")
            args.append(f"/TASKS={','.join(tasks)}")
            with self.lock:
                if self.state == "cancelled":
                    return
                self.state = "installing"
                self.progress = 15
                self.message = "Installing DexPort..."
                self.proc = subprocess.Popen(args)

            start_ts = time.monotonic()
            expected_files = 1018
            while self.proc.poll() is None:
                extracted = 0
                try:
                    if log_file.is_file():
                        with log_file.open("r", encoding="utf-8", errors="ignore") as lf:
                            for line in lf:
                                if "Filename:" in line or "Extracting" in line:
                                    extracted += 1
                except OSError:
                    pass
                file_pct = 15 + int(min(1.0, extracted / max(1, expected_files)) * 78)
                elapsed = time.monotonic() - start_ts
                time_pct = 15 + int(min(1.0, elapsed / 25.0) * 65)
                est = max(15, min(96, max(file_pct, time_pct)))
                msg = "Installing DexPort..."
                if est >= 88:
                    msg = "Creating shortcuts and finalizing..."
                elif est >= 35:
                    msg = "Extracting application files..."
                with self.lock:
                    if self.state == "cancelled":
                        break
                    if est > self.progress:
                        self.progress = est
                    self.message = msg
                time.sleep(0.25)

            rc = self.proc.wait()
            with self.lock:
                self.exit_code = rc
                if self.state == "cancelled":
                    return
                if rc == 0 and (Path(check["path"]) / "DexPort.exe").exists():
                    self.progress = 100
                    self.state = "succeeded"
                    self.message = "DexPort is installed."
                else:
                    self.state = "failed"
                    self.message = f"Installation exited with code {rc}."

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "state": "verifying", "progress": 5}

    def cancel(self) -> dict[str, Any]:
        with self.lock:
            if self.state == "verifying":
                self.state = "cancelled"
                self.message = "Installation cancelled before execution."
                return {"ok": True}
            if self.state == "installing":
                return {"ok": False, "error": "Installation is running; wait for it to finish safely."}
        return {"ok": False, "error": "No active installation to cancel."}


def pick_folder_native(initial_dir: str = "") -> str | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(
            initialdir=initial_dir if initial_dir and Path(initial_dir).exists() else str(Path.home()),
            title="Select Folder",
        )
        root.destroy()
        return str(Path(chosen)) if chosen else None
    except Exception:
        return None


def make_handler(frontend_dir: Path, bridge: InstallerBridgeState):
    class BridgeHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(frontend_dir), **kwargs)

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _token_ok(self) -> bool:
            return secrets.compare_digest(self.headers.get("X-DexPort-Token") or "", bridge.token)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length == 0:
                    return {}
                if length < 0 or length > 65536:
                    return None
                obj = json.loads(self.rfile.read(length).decode("utf-8"))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                self.send_error(403, "Forbidden host")
                return
            bridge.last_activity = time.monotonic()
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/ping":
                self._send_json(200, {"ok": True})
                return
            if path == "/api/system-info":
                self._send_json(200, {
                    "preview": bridge.preview,
                    "frameless": bridge.frameless,
                    "version": BUILD_VERSION,
                    "default_install_dir": default_install_dir(),
                    "default_media_dir": default_media_dir(),
                    "session_token": bridge.token,
                })
                return
            if path == "/api/install/status":
                self._send_json(200, bridge.snapshot())
                return
            super().do_GET()

        def do_POST(self):  # noqa: N802
            if not self._host_ok() or not self._token_ok():
                self._send_json(403, {"ok": False, "error": "Unauthorized request."})
                return
            bridge.last_activity = time.monotonic()
            path = urllib.parse.urlparse(self.path).path
            body = self._read_json()
            if body is None:
                self._send_json(400, {"ok": False, "error": "Invalid JSON request."})
                return
            if path == "/api/window/minimize":
                if bridge.window_action:
                    bridge.window_action("minimize")
                self._send_json(200, {"ok": True})
                return
            if path == "/api/window/drag":
                if bridge.window_action:
                    bridge.window_action("drag")
                self._send_json(200, {"ok": True})
                return
            if path == "/api/window/close":
                if bridge.snapshot()["state"] == "installing":
                    self._send_json(409, {"ok": False, "error": "Installation is currently running. Please wait for it to finish safely."})
                    return
                if bridge.window_action:
                    bridge.window_action("close")
                self._send_json(200, {"ok": True})
                return
            if path == "/api/validate-path":
                res = validate_directory_path(
                    str(body.get("path") or ""),
                    for_install=bool(body.get("for_install", False)),
                )
                self._send_json(200 if res["ok"] else 400, res)
                return
            if path == "/api/browse-folder":
                if bridge.preview:
                    self._send_json(200, {"ok": True, "cancelled": False, "path": str(body.get("initial") or default_media_dir()), "simulated": True})
                    return
                chosen = pick_folder_native(str(body.get("initial") or ""))
                if not chosen:
                    self._send_json(200, {"ok": True, "cancelled": True})
                    return
                res = validate_directory_path(chosen, for_install=bool(body.get("for_install", False)))
                res["cancelled"] = False
                self._send_json(200 if res["ok"] else 400, res)
                return
            if path == "/api/open-url":
                url = str(body.get("url") or "")
                if url not in ALLOWED_EXTERNAL_URLS:
                    self._send_json(403, {"ok": False, "error": "URL is not allowlisted."})
                    return
                webbrowser.open(url)
                self._send_json(200, {"ok": True})
                return
            if bridge.preview:
                self._send_json(403, {"ok": False, "error": "Operation disabled in preview mode."})
                return
            if path == "/api/install/start":
                res = bridge.start_install(
                    str(body.get("dir") or default_install_dir()),
                    bool(body.get("desktop_shortcut", True)),
                    bool(body.get("autostart", False)),
                )
                self._send_json(200 if res["ok"] else 400, res)
                return
            if path == "/api/install/cancel":
                self._send_json(200, bridge.cancel())
                return
            if path == "/api/launch-app":
                if bridge.snapshot()["state"] != "succeeded":
                    self._send_json(409, {"ok": False, "error": "Installation has not succeeded."})
                    return
                exe = Path(bridge.install_dir) / "DexPort.exe"
                if not exe.exists():
                    self._send_json(404, {"ok": False, "error": "Installed executable not found."})
                    return
                subprocess.Popen([str(exe)])
                if bridge.window_action:
                    bridge.window_action("close")
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"ok": False, "error": "Unknown endpoint."})

        def log_message(self, format, *args):  # noqa: A002
            return

    return BridgeHandler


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
        DWMWA_WINDOW_CORNER_PREFERENCE = 33
        DWMWCP_ROUND = 2
        val = ctypes.c_int(DWMWCP_ROUND)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(val), ctypes.sizeof(val)
        )
    except Exception:
        pass


def _log_boot_error(msg: str) -> None:
    try:
        log_path = Path(tempfile.gettempdir()) / "dexport_setup_boot.log"
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _run_frameless_webview2(url: str, title: str, width: int, height: int, icon_path: Path | None, bridge: InstallerBridgeState) -> bool:
    try:
        wv2_dir = Path(tempfile.gettempdir()) / f"dexport_setup_wv2_{os.getpid()}"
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
            bridge.frameless = False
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

        class FramelessHostWindow(QMainWindow):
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
                if bridge.snapshot()["state"] == "installing":
                    event.ignore()
                    return
                try:
                    self.web_container.setParent(None)
                    self.web_container.deleteLater()
                except Exception:
                    pass
                super().closeEvent(event)

        bridge.frameless = True
        win = FramelessHostWindow()
        bridge.window_action = lambda act: win._action_signal.emit(act)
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
        bridge.frameless = False
        return False


def find_edge() -> str | None:
    for p in EDGE_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def _log_startup_error(msg: str) -> None:
    try:
        log_path = Path(tempfile.gettempdir()) / "dexport_installer_startup.log"
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _wait_for_server_ready(url: str, timeout_sec: float = 10.0) -> bool:
    import urllib.request
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.05)
    return False


def main(argv: list[str] | None = None) -> int:
    _allow_set_foreground_window()
    args = list(sys.argv[1:] if argv is None else argv)
    preview = "--preview" in args
    srv = None
    bridge = None
    try:
        frontend_dir = find_frontend_dir()
        if not (frontend_dir / "index.html").is_file():
            raise FileNotFoundError(f"Installer UI missing: {frontend_dir / 'index.html'}")
        bridge = InstallerBridgeState(preview=preview, frameless=False)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(frontend_dir, bridge))
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}/index.html"
        ready_url = f"http://127.0.0.1:{port}/api/system-info"

        threading.Thread(target=srv.serve_forever, daemon=True).start()
        if not _wait_for_server_ready(ready_url, timeout_sec=10.0):
            raise RuntimeError(f"Loopback installer server did not become ready at {ready_url}")

        icon_path = frontend_dir / "icon.png"
        if _run_frameless_webview2(url, "DexPort Setup", 860, 560, icon_path, bridge):
            return 0

        edge = find_edge()
        launch_time = time.monotonic()
        if edge:
            with tempfile.TemporaryDirectory(prefix="dexport_setup_", ignore_cleanup_errors=True) as prof:
                proc = subprocess.Popen([
                    edge, f"--app={url}", "--window-size=860,580",
                    f"--user-data-dir={prof}", "--no-first-run", "--disable-extensions",
                ])
                proc.wait()
                if time.monotonic() - launch_time < 5.0:
                    while time.monotonic() - bridge.last_activity < 900.0:
                        time.sleep(1.0)
        else:
            webbrowser.open(url)
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        _log_startup_error(f"Installer host startup failure: {exc!r}")
        return 1
    finally:
        if bridge is not None:
            try:
                bridge.cancel()
            except Exception:
                pass
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
