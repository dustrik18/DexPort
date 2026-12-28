"""
DexPort Native Windows Desktop Application
Built with PySide6 & Flask.

Features:
- Managed Flask backend running on loopback (127.0.0.1) with dynamic port allocation.
- Embedded QWebEngineView dashboard (with native UI fallback when WebEngine is absent).
- Single-instance enforcement via QLocalServer.
- Windows System Tray integration with Explorer restart recovery and safe exit on close.
- Active task / upload termination warning dialogs.
- Windows Startup launch toggle via HKCU registry (disabled by default).
- Graceful shutdown without SQLite corruption.
"""

import os
import sys
import math
import time
import socket
import threading
import json
import urllib.error
import urllib.request
import winreg
from pathlib import Path
from typing import Optional

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import (
    Qt, QTimer, QThread, Signal, QSettings, QRect, QRectF,
    QPropertyAnimation, QParallelAnimationGroup, QVariantAnimation, QEasingCurve,
    QFileSystemWatcher,
)
from PySide6.QtGui import (
    QIcon, QAction, QKeySequence, QShortcut,
    QPainter, QPainterPath, QColor, QLinearGradient, QRadialGradient, QPixmap, QFont,
)
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QSystemTrayIcon,
    QMenu,
    QMessageBox,
    QVBoxLayout,
    QGridLayout,
    QWidget,
    QLabel,
    QPushButton,
    QHBoxLayout,
    QGraphicsOpacityEffect,
    QProgressBar,
    QStackedLayout,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket

# Configure WebView2 user data folder in AppData/Local to isolate browser cache and prevent permission issues
webview2_data_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DexPort" / "WebView2"
try:
    webview2_data_dir.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
os.environ.setdefault("WEBVIEW2_USER_DATA_FOLDER", str(webview2_data_dir))
os.environ.setdefault("QT_WEBVIEW_PLUGIN", "webview2")
os.environ.setdefault(
    "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
    "--enable-features=PrecisionTouchpad,TouchpadAndWheelScrollLatching "
    "--disable-features=TouchpadOverscrollHistoryNavigation"
)

# Configure plugin library path if running frozen (PyInstaller sys._MEIPASS)
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    frozen_base = Path(sys._MEIPASS)
    frozen_plugins = frozen_base / "PySide6" / "plugins"
    if frozen_plugins.exists():
        os.environ["QT_PLUGIN_PATH"] = str(frozen_plugins)

# Try initializing Microsoft Edge WebView2 via PySide6.QtWebView
HAS_WEBVIEW2 = False
try:
    from PySide6.QtWebView import QWebView, QtWebView
    QtWebView.initialize()
    HAS_WEBVIEW2 = True
except Exception:
    HAS_WEBVIEW2 = False

# Fallback: check QWebEngineView if WebView2 failed or not present
HAS_WEBENGINE = False
if not HAS_WEBVIEW2:
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWebEngineCore import QWebEngineSettings, QWebEngineProfile
        HAS_WEBENGINE = True
    except (ImportError, Exception):
        HAS_WEBENGINE = False

from logger import logger, IST

_APP_MOD = None
task_manager = None


def _get_app_module():
    """Lazily imports the Flask backend module so Qt/StartupOverlay paints immediately."""
    global _APP_MOD
    if _APP_MOD is None:
        import app as _app_mod
        _APP_MOD = _app_mod
    return _APP_MOD


def _get_task_manager():
    """Returns patched or lazily loaded task_manager without forcing eager app import."""
    if task_manager is not None:
        return task_manager
    return _get_app_module().task_manager

PRIMARY_SINGLE_INSTANCE_KEY = "DexPort_SingleInstance_Mutex"
LEGACY_SINGLE_INSTANCE_KEY = "ShortsUploader_SingleInstance_Mutex"
SINGLE_INSTANCE_KEY = os.environ.get("SHORTSUPLOADER_SINGLE_INSTANCE_KEY", PRIMARY_SINGLE_INSTANCE_KEY)
RUN_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "DexPort"
LEGACY_APP_NAME = "ShortsUploader"


def get_base_dir() -> Path:
    """Returns base application directory (supporting PyInstaller sys._MEIPASS)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def find_free_port() -> int:
    """Finds an available loopback TCP port dynamically."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_CACHED_APP_ICON: Optional[QIcon] = None


def get_app_icon() -> QIcon:
    """Loads and caches the application icon from packaged or local paths."""
    global _CACHED_APP_ICON
    if _CACHED_APP_ICON is not None and not _CACHED_APP_ICON.isNull():
        return _CACHED_APP_ICON
    base_dir = get_base_dir()
    ico_svg_path = base_dir / "static" / "branding" / "vector_compare" / "DexPort_from_svg.ico"
    png_svg_path = base_dir / "static" / "branding" / "vector_compare" / "svg-icon-256.png"
    ico_path = base_dir / "icons" / "app_icon.ico"
    png_path = base_dir / "icons" / "app_icon.png"

    for candidate in (ico_svg_path, png_svg_path, ico_path, png_path):
        if candidate.exists():
            icon = QIcon(str(candidate))
            if not icon.isNull():
                _CACHED_APP_ICON = icon
                return icon
    return QApplication.style().standardIcon(QtWidgets.QStyle.SP_ComputerIcon)


# =====================================================================
# Windows Startup Registry Helpers
# =====================================================================

def _build_startup_command() -> str:
    """Returns the properly quoted executable command for Windows HKCU Run."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    script_path = Path(__file__).resolve()
    return f'"{sys.executable}" "{script_path}"'


def migrate_legacy_startup_entry(_winreg=None) -> bool:
    """
    Idempotently migrates a legacy HKCU Run\\ShortsUploader entry to DexPort.
    - Preserves disabled state (does nothing if legacy key is absent).
    - Removes duplicate legacy entry only after SetValueEx for DexPort succeeds.
    - Blocked in isolated test mode unless an explicit mock _winreg is supplied.
    """
    if _winreg is None and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return False
    reg = _winreg or winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_REGISTRY_KEY, 0, reg.KEY_READ | reg.KEY_SET_VALUE) as key:
            has_new = False
            has_legacy = False
            try:
                reg.QueryValueEx(key, APP_NAME)
                has_new = True
            except FileNotFoundError:
                pass
            try:
                reg.QueryValueEx(key, LEGACY_APP_NAME)
                has_legacy = True
            except FileNotFoundError:
                pass

            if not has_legacy:
                return False

            if not has_new:
                exe_path = _build_startup_command()
                reg.SetValueEx(key, APP_NAME, 0, reg.REG_SZ, exe_path)
                logger.info(f"Migrated Windows Run key from {LEGACY_APP_NAME} to {APP_NAME}: {exe_path}")

            try:
                reg.DeleteValue(key, LEGACY_APP_NAME)
                logger.info(f"Removed legacy {LEGACY_APP_NAME} entry from Windows Run key.")
            except FileNotFoundError:
                pass
            return True
    except FileNotFoundError:
        return False
    except Exception as e:
        logger.warning(f"Startup registry migration skipped: {e}")
        return False


def is_launch_at_startup_enabled(_winreg=None) -> bool:
    """Checks whether DexPort (or legacy ShortsUploader) is registered in HKCU Run key."""
    if _winreg is None and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return False
    reg = _winreg or winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_REGISTRY_KEY, 0, reg.KEY_READ) as key:
            for name in (APP_NAME, LEGACY_APP_NAME):
                try:
                    reg.QueryValueEx(key, name)
                    return True
                except FileNotFoundError:
                    continue
            return False
    except FileNotFoundError:
        return False
    except Exception as e:
        logger.warning(f"Error reading startup registry key: {e}")
        return False


def set_launch_at_startup(enable: bool, _winreg=None) -> bool:
    """Enables or disables automatic launch on Windows login (cleaning up legacy entries)."""
    if _winreg is None and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        logger.warning("Blocked Windows Run key modification in isolated test mode.")
        return False
    reg = _winreg or winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_REGISTRY_KEY, 0, reg.KEY_SET_VALUE) as key:
            if enable:
                exe_path = _build_startup_command()
                reg.SetValueEx(key, APP_NAME, 0, reg.REG_SZ, exe_path)
                logger.info(f"Registered {APP_NAME} in Windows Run key: {exe_path}")
                try:
                    reg.DeleteValue(key, LEGACY_APP_NAME)
                except FileNotFoundError:
                    pass
            else:
                for name in (APP_NAME, LEGACY_APP_NAME):
                    try:
                        reg.DeleteValue(key, name)
                        logger.info(f"Unregistered {name} from Windows Run key.")
                    except FileNotFoundError:
                        pass
        return True
    except Exception as e:
        logger.error(f"Failed to update Windows Run key: {e}")
        return False


# =====================================================================
# Managed Background Flask Server
# =====================================================================

def probe_existing_backend_identity(host: str, port: int, timeout: float = 1.5) -> Optional[dict]:
    """Query /api/health on a loopback port to inspect any occupying backend process."""
    import json
    import urllib.request
    try:
        req = urllib.request.Request(f"http://{host}:{port}/api/health?detail=1", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


class ManagedFlaskServer(QThread):
    """Runs the Flask application in a managed background thread using werkzeug make_server."""
    server_ready = Signal(int)
    server_error = Signal(str)

    def __init__(self, host: str = "127.0.0.1", port: Optional[int] = None):
        super().__init__()
        self.host = host
        self._port_conflict_error: Optional[str] = None
        if port is None:
            env_port = os.environ.get("SHORTSUPLOADER_PORT", "").strip()
            try:
                preferred_port = int(env_port) if env_port else 5000
            except ValueError:
                preferred_port = 5000
        else:
            preferred_port = int(port)

        isolated_mode = os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        try:
            test_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            test_sock.bind((host, preferred_port))
            test_sock.close()
            self.port = preferred_port
        except OSError as bind_err:
            if isolated_mode:
                self.port = find_free_port()
            else:
                occupant = probe_existing_backend_identity(host, preferred_port)
                occupant_desc = (
                    f"pid={occupant.get('pid')}, build={occupant.get('build_version')}, exe={occupant.get('exe_path')}"
                    if occupant
                    else "unknown process"
                )
                self._port_conflict_error = (
                    f"Port {preferred_port} is already in use ({occupant_desc}): {bind_err}"
                )
                self.port = preferred_port

        self._server = None
        self._is_stopped = False

    def run(self):
        from werkzeug.serving import make_server
        if self._port_conflict_error:
            logger.error(f"[PORT_COLLISION] {self._port_conflict_error}")
            self.server_error.emit(self._port_conflict_error)
            return
        try:
            app_mod = _get_app_module()
            self._server = make_server(self.host, self.port, app_mod.app, threaded=True)
            actual_port = self._server.port
            ident = app_mod.get_runtime_identity()
            logger.info(
                f"Managed Flask server bound to http://{self.host}:{actual_port}/ "
                f"[build={ident['build_version']}, launch_id={ident['launch_id']}, pid={ident['pid']}, "
                f"exe={ident['exe_path']}, templates={ident['template_dir']}, db={ident['db_path']}]"
            )
            self.server_ready.emit(actual_port)
            try:
                from app import _run_startup_scan_and_monitoring
                threading.Thread(target=_run_startup_scan_and_monitoring, daemon=True).start()
            except Exception as _st_err:
                logger.warning(f"Startup scan launch notice: {_st_err}")
            self._server.serve_forever(poll_interval=0.15)
        except Exception as e:
            if not self._is_stopped:
                logger.error(f"Managed Flask server error: {e}")
                self.server_error.emit(str(e))

    def stop(self):
        self._is_stopped = True
        if self._server:
            try:
                self._server.shutdown()
            except Exception as e:
                logger.warning(f"Error shutting down Flask server: {e}")


# =====================================================================
# Main Desktop Window
# =====================================================================

# Centralized Startup Branding Configuration (Stage 12.3B — Option A Signature Speed Reveal)
STARTUP_BRANDING = {
    "app_name": "DexPort",
    "subtitle": "Your content, on autopilot!",
    "logo_rel_path": "icons/app_icon.png",
    "startup_logo_rel_path": "static/branding/vector_compare/svg-logo-startup.png",
    "wordmark_font": "Outfit, Inter, Segoe UI, sans-serif",
    "body_font": "Inter, Segoe UI, sans-serif",
    "bg_color": "#0A0A0C",
    "accent_color": "#E50914",
    "text_primary": "#FFFFFF",
    "text_secondary": "#8E8E99",
    "status_text": "Preparing studio workspace...",
}


def _should_use_reduced_motion() -> bool:
    if os.environ.get("SHORTSUPLOADER_REDUCED_MOTION") == "1":
        return True
    try:
        import database
        rm = str(database.get_setting("reduced_motion", "false")).strip().lower() == "true"
        pm = str(database.get_setting("performance_mode", "balanced")).strip().lower() == "low_resource"
        return rm or pm
    except Exception:
        return False


class _SignatureSpeedCanvas(QWidget):
    """Lightweight QPainter canvas rendering Option A: Signature Speed Reveal (0..1450ms)."""

    REVEAL_DURATION_MS = 1450

    def __init__(self, logo_pixmap: Optional[QPixmap], motto: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._pixmap = logo_pixmap
        self._motto = motto
        self._progress = 0.0
        self._wordmark_left_frac, self._wordmark_right_frac = self._measure_wordmark_bounds(logo_pixmap)
        self.setFixedSize(600, 240)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setStyleSheet("background: transparent;")

    @staticmethod
    def _measure_wordmark_bounds(logo_pixmap: Optional[QPixmap]) -> tuple[float, float]:
        """Derive normalized horizontal bounds of the wordmark lettering (excluding left symbol)."""
        if logo_pixmap is None or logo_pixmap.isNull() or logo_pixmap.width() <= 0:
            return (0.0, 1.0)
        img = logo_pixmap.toImage()
        w, h = img.width(), img.height()
        runs = []
        in_run = False
        start = 0
        for x in range(w):
            has_px = False
            for y in range(0, h, 2):
                if (img.pixel(x, y) >> 24) > 8:
                    has_px = True
                    break
            if has_px and not in_run:
                in_run = True
                start = x
            elif not has_px and in_run:
                in_run = False
                runs.append((start, x - 1))
        if in_run:
            runs.append((start, w - 1))
        if len(runs) >= 2:
            # First run in the lockup is the standalone left symbol; remaining runs form the wordmark
            wm_left = runs[1][0]
            wm_right = runs[-1][1]
            if wm_right > wm_left:
                return (wm_left / float(w), wm_right / float(w))
        return (0.0, 1.0)

    def set_progress(self, val: float) -> None:
        self._progress = max(0.0, min(1.0, float(val)))
        self.update()

    def release(self) -> None:
        self._pixmap = None

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        t_ms = self._progress * self.REVEAL_DURATION_MS
        cx = self.width() / 2.0
        lock_w, lock_h = 340.0, 90.0
        lx = cx - lock_w / 2.0
        ly = 56.0
        cy = ly + lock_h / 2.0

        # 1. Restrained elliptical ambient crimson glow (650..1450ms) fading to 0.00 before all edges
        if t_ms >= 650.0:
            gt = min(1.0, (t_ms - 650.0) / 800.0)
            g_alpha = (0.22 * (gt / 0.45)) if gt < 0.45 else max(0.0, 0.22 * (1.0 - (gt - 0.45) / 0.55))
            if g_alpha > 0.001:
                rx, ry = 220.0, 96.0
                painter.save()
                painter.translate(cx, cy)
                painter.scale(1.0, ry / rx)
                grad = QRadialGradient(0.0, 0.0, rx)
                grad.setColorAt(0.0, QColor(255, 0, 0, int(255 * g_alpha)))
                grad.setColorAt(0.40, QColor(255, 0, 0, int(255 * g_alpha * 0.52)))
                grad.setColorAt(0.75, QColor(255, 0, 0, int(255 * g_alpha * 0.12)))
                grad.setColorAt(0.95, QColor(255, 0, 0, int(255 * g_alpha * 0.01)))
                grad.setColorAt(1.0, QColor(255, 0, 0, 0))
                painter.fillRect(QRectF(-rx, -rx, rx * 2.0, rx * 2.0), grad)
                painter.restore()

        # 2. Three crimson speed trails sweeping into the left symbol bars (0..460ms)
        trail_specs = ((0.0, 130.0, 24.0), (45.0, 148.0, 42.0), (90.0, 126.0, 60.0))
        for delay_ms, tw, ty_off in trail_specs:
            if delay_ms <= t_ms <= delay_ms + 420.0:
                u = (t_ms - delay_ms) / 420.0
                ease = 1.0 - (1.0 - u) ** 3
                tx = (lx - 120.0) + ease * 185.0
                alpha = (u / 0.45) if u < 0.45 else max(0.0, 1.0 - (u - 0.45) / 0.55)
                lg = QLinearGradient(tx, 0, tx + tw, 0)
                lg.setColorAt(0.0, QColor(255, 0, 0, 0))
                lg.setColorAt(0.75, QColor(255, 0, 0, int(235 * alpha)))
                lg.setColorAt(1.0, QColor(255, 59, 68, int(245 * alpha)))
                painter.setPen(Qt.NoPen)
                painter.setBrush(lg)
                painter.drawRoundedRect(QRectF(tx, ly + ty_off, tw, 4.5), 2.25, 2.25)

        # 3. Single lockup QPixmap masked via clipRect (0..25% symbol, 25..100% wordmark -> zero jump)
        if self._pixmap and not self._pixmap.isNull() and t_ms >= 180.0:
            if t_ms < 440.0:
                u = (t_ms - 180.0) / 260.0
                ease = 1.0 - (1.0 - u) ** 3
                reveal_frac = 0.25 * ease
                lock_opacity = ease
            elif t_ms < 920.0:
                u = (t_ms - 440.0) / 480.0
                ease = 1.0 - (1.0 - u) ** 3
                reveal_frac = 0.25 + 0.75 * ease
                lock_opacity = 1.0
            else:
                reveal_frac = 1.0
                lock_opacity = 1.0

            painter.save()
            painter.setOpacity(lock_opacity)
            painter.setClipRect(QRectF(lx, ly, lock_w * reveal_frac, lock_h))
            painter.drawPixmap(QRectF(lx, ly, lock_w, lock_h), self._pixmap, QRectF(self._pixmap.rect()))

            # 4. Restrained crimson light sweep masked strictly to logo pixels (never paints a rectangle on #0A0A0C)
            if 860.0 <= t_ms <= 1380.0:
                su = (t_ms - 860.0) / 520.0
                sx = -110.0 + su * (lock_w + 220.0)
                s_alpha = (su / 0.4) if su < 0.4 else max(0.0, 1.0 - (su - 0.4) / 0.6)
                if not hasattr(self, "_sweep_pm") or self._sweep_pm is None or self._sweep_pm.width() != int(lock_w) or self._sweep_pm.height() != int(lock_h):
                    self._sweep_pm = QPixmap(int(lock_w), int(lock_h))
                sweep_pm = self._sweep_pm
                sweep_pm.fill(Qt.transparent)
                sp = QPainter(sweep_pm)
                sp.setRenderHint(QPainter.SmoothPixmapTransform, True)
                sp.drawPixmap(QRectF(0, 0, lock_w, lock_h), self._pixmap, QRectF(self._pixmap.rect()))
                sp.setCompositionMode(QPainter.CompositionMode_SourceAtop)
                sg = QLinearGradient(sx, 0.0, sx + 110.0, 25.0)
                sg.setColorAt(0.0, QColor(255, 0, 0, 0))
                sg.setColorAt(0.5, QColor(255, 80, 90, int(110 * s_alpha)))
                sg.setColorAt(1.0, QColor(255, 0, 0, 0))
                sp.fillRect(QRectF(0, 0, lock_w, lock_h), sg)
                sp.end()
                painter.drawPixmap(QRectF(lx, ly, lock_w, lock_h), sweep_pm, QRectF(sweep_pm.rect()))
            painter.restore()

        # 5. Motto entrance (960..1300ms): subtle fade + 6px upward motion
        if t_ms >= 960.0:
            mu = min(1.0, (t_ms - 960.0) / 340.0)
            m_ease = 1.0 - (1.0 - mu) ** 3
            painter.save()
            painter.setOpacity(m_ease)
            font = QFont("Segoe UI", 10)
            font.setWeight(QFont.Medium)
            painter.setFont(font)
            painter.setPen(QColor(161, 161, 170))
            motto_y = ly + lock_h + 10.0 + (1.0 - m_ease) * 6.0
            wm_left = lx + lock_w * self._wordmark_left_frac
            wm_right = lx + lock_w * self._wordmark_right_frac
            wm_cx = (wm_left + wm_right) * 0.5
            painter.drawText(QRectF(wm_cx - 220.0, motto_y, 440.0, 24.0), Qt.AlignHCenter | Qt.AlignTop, self._motto)
            painter.restore()


class _ElasticProgressLoader(QWidget):
    """Lightweight QPainter horizontal elastic progress indicator synchronized to startup readiness."""

    TRACK_WIDTH = 216.0
    TRACK_HEIGHT = 3.5
    WIDGET_WIDTH = 228
    WIDGET_HEIGHT = 14
    INITIAL_PROGRESS = 0.03
    MAX_PRE_READY_PROGRESS = 0.945

    def __init__(self, reduced_motion: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._reduced_motion = bool(reduced_motion)
        self._minimum = 0
        self._maximum = 0
        self._value = 0
        self._progress = self.INITIAL_PROGRESS
        self._phase_start_progress = self.INITIAL_PROGRESS
        self._phase_target_progress = 0.41
        self._phase_duration_ms = 500.0
        self._phase_mode = "out"  # "out" | "inout" | "ready"
        self._phase_start_ts = time.perf_counter()
        self._creep_ceiling = 0.62
        self._ready_requested = False
        self._anim: Optional[QVariantAnimation] = None
        self.setFixedSize(self.WIDGET_WIDTH, self.WIDGET_HEIGHT)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setStyleSheet("background: transparent;")
        self._sync_anim_state()

    def minimum(self) -> int:
        return self._minimum

    def maximum(self) -> int:
        return self._maximum

    def progress(self) -> float:
        return self._progress

    def setRange(self, minimum: int, maximum: int) -> None:
        self._minimum = int(minimum)
        self._maximum = int(maximum)
        self._sync_anim_state()
        self.update()

    def setValue(self, value: int) -> None:
        self._value = int(value)
        self.update()

    def reset(self) -> None:
        """Reset loader cleanly for a retry startup attempt."""
        self._minimum = 0
        self._maximum = 0
        self._value = 0
        self._progress = self.INITIAL_PROGRESS
        self._phase_start_progress = self.INITIAL_PROGRESS
        self._phase_target_progress = 0.41
        self._phase_duration_ms = 500.0
        self._phase_mode = "out"
        self._creep_ceiling = 0.62
        self._ready_requested = False
        self._phase_start_ts = time.perf_counter()
        self._sync_anim_state()
        self.update()

    def set_milestone(self, target: float, duration_ms: float = 600.0, creep_ceiling: float = 0.85, mode: str = "inout") -> None:
        """Advance monotonic target toward a real startup readiness milestone."""
        if self._ready_requested or self._minimum != 0 or self._maximum != 0:
            return
        clamped_target = max(self._progress, min(self.MAX_PRE_READY_PROGRESS, float(target)))
        if self._reduced_motion:
            self._progress = clamped_target
            self._phase_target_progress = clamped_target
            self.update()
            return
        if clamped_target > self._phase_target_progress or creep_ceiling > self._creep_ceiling:
            self._phase_start_progress = self._progress
            self._phase_target_progress = clamped_target
            self._phase_duration_ms = max(120.0, float(duration_ms))
            self._phase_mode = mode
            self._creep_ceiling = max(clamped_target, min(self.MAX_PRE_READY_PROGRESS, float(creep_ceiling)))
            self._phase_start_ts = time.perf_counter()
            self._sync_anim_state()

    def complete_to_ready(self, duration_ms: float = 180.0) -> None:
        """Smoothly complete remaining progress to 100% once application readiness is confirmed."""
        self._ready_requested = True
        if self._reduced_motion:
            self._progress = 1.0
            self._phase_target_progress = 1.0
            self._stop_anim()
            self.update()
            return
        if self._progress >= 1.0:
            self._stop_anim()
            return
        self._phase_start_progress = self._progress
        self._phase_target_progress = 1.0
        self._phase_duration_ms = max(120.0, min(250.0, float(duration_ms)))
        self._phase_mode = "ready"
        self._phase_start_ts = time.perf_counter()
        self._sync_anim_state()

    def _stop_anim(self) -> None:
        if self._anim is not None and self._anim.state() == QVariantAnimation.Running:
            self._anim.stop()

    def _sync_anim_state(self) -> None:
        should_run = (
            (self._minimum == 0 and self._maximum == 0)
            and not self._reduced_motion
            and self._progress < 1.0
        )
        if should_run:
            if self._anim is None:
                anim = QVariantAnimation(self)
                anim.setDuration(1000)
                anim.setStartValue(0.0)
                anim.setEndValue(1.0)
                anim.setLoopCount(-1)
                anim.valueChanged.connect(self._on_tick)
                self._anim = anim
            if self._anim.state() != QVariantAnimation.Running:
                self._anim.start()
        else:
            self._stop_anim()

    @staticmethod
    def _ease_out_cubic(u: float) -> float:
        u = max(0.0, min(1.0, u))
        return 1.0 - (1.0 - u) ** 3

    @staticmethod
    def _ease_in_out_cubic(u: float) -> float:
        u = max(0.0, min(1.0, u))
        if u < 0.5:
            return 4.0 * u * u * u
        return 1.0 - ((-2.0 * u + 2.0) ** 3) / 2.0

    def _compute_progress_at(self, elapsed_ms: float) -> float:
        u = max(0.0, elapsed_ms / max(1.0, self._phase_duration_ms))
        if u < 1.0:
            if self._phase_mode == "inout":
                eased = self._ease_in_out_cubic(u)
            else:
                eased = self._ease_out_cubic(u)
            val = self._phase_start_progress + (self._phase_target_progress - self._phase_start_progress) * eased
        elif self._ready_requested:
            val = 1.0
        else:
            # Asymptotic forward creep below MAX_PRE_READY_PROGRESS so extended cold starts never appear frozen
            extra_s = (elapsed_ms - self._phase_duration_ms) / 1000.0
            headroom = max(0.0, self._creep_ceiling - self._phase_target_progress)
            val = self._phase_target_progress + headroom * (1.0 - math.exp(-extra_s / 3.2))
        return max(self._progress, min(1.0 if self._ready_requested else self.MAX_PRE_READY_PROGRESS, val))

    def _on_tick(self, _val=None) -> None:
        if self._minimum != 0 or self._maximum != 0:
            self._stop_anim()
            return
        elapsed_ms = (time.perf_counter() - self._phase_start_ts) * 1000.0
        new_progress = self._compute_progress_at(elapsed_ms)
        if abs(new_progress - self._progress) >= 0.0005 or new_progress >= 1.0:
            self._progress = new_progress
            self.update()
        if self._ready_requested and self._progress >= 1.0:
            self._stop_anim()

    def set_progress_for_test(self, progress: float) -> None:
        """Deterministic helper for visual/unit verification without wall-clock waiting."""
        self._progress = max(0.0, min(1.0, float(progress)))
        self.update()

    def release(self) -> None:
        self._minimum = 0
        self._maximum = 1
        if self._anim is not None:
            self._anim.stop()
            self._anim.deleteLater()
            self._anim = None

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)

        pad_x = (self.width() - self.TRACK_WIDTH) * 0.5
        track_y = (self.height() - self.TRACK_HEIGHT) * 0.5
        radius = self.TRACK_HEIGHT * 0.5
        track_rect = QRectF(pad_x, track_y, self.TRACK_WIDTH, self.TRACK_HEIGHT)

        # Subtle dark translucent red background track
        painter.setBrush(QColor(229, 9, 20, 34))
        painter.drawRoundedRect(track_rect, radius, radius)

        if self._minimum != 0 or self._maximum != 0:
            return

        fill_w = max(self.TRACK_HEIGHT, self.TRACK_WIDTH * max(0.0, min(1.0, self._progress)))
        fill_rect = QRectF(pad_x, track_y, fill_w, self.TRACK_HEIGHT)

        # Extremely restrained localized glow at the leading edge (skipped in reduced-motion mode)
        if not self._reduced_motion and fill_w > 0.0:
            lead_cx = pad_x + fill_w
            rx, ry = 16.0, 5.0
            painter.save()
            painter.translate(lead_cx, track_y + radius)
            painter.scale(1.0, ry / rx)
            rg = QRadialGradient(0.0, 0.0, rx)
            rg.setColorAt(0.0, QColor(229, 9, 20, 48))
            rg.setColorAt(0.55, QColor(229, 9, 20, 16))
            rg.setColorAt(1.0, QColor(229, 9, 20, 0))
            painter.fillRect(QRectF(-rx, -rx, rx * 2.0, rx * 2.0), rg)
            painter.restore()

        # Clip fill cleanly to rounded track and paint rounded crimson bar
        clip_path = QPainterPath()
        clip_path.addRoundedRect(track_rect, radius, radius)
        painter.save()
        painter.setClipPath(clip_path)

        if self._reduced_motion:
            painter.setBrush(QColor(229, 9, 20, 235))
        else:
            lg = QLinearGradient(pad_x, 0.0, pad_x + fill_w, 0.0)
            lg.setColorAt(0.0, QColor(200, 8, 18, 235))
            lg.setColorAt(0.82, QColor(229, 9, 20, 245))
            lg.setColorAt(1.0, QColor(255, 48, 58, 250))
            painter.setBrush(lg)

        painter.drawRoundedRect(fill_rect, radius, radius)
        painter.restore()


_SignatureSpeedLoader = _ElasticProgressLoader


class StartupOverlayWidget(QWidget):
    """Native PySide6 startup overlay (own HWND above WebView2) with phased logo, wordmark, and loader."""

    MIN_VISIBLE_MS = 850

    def __init__(self, parent: Optional[QWidget] = None, branding: Optional[dict] = None):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus)
        self.branding = dict(STARTUP_BRANDING)
        if branding:
            self.branding.update(branding)
        self._fade_out_anim: Optional[QPropertyAnimation] = None
        self._entrance_group: Optional[QParallelAnimationGroup] = None
        self._speed_anim: Optional[QVariantAnimation] = None
        self._reduced_motion = _should_use_reduced_motion()
        self._dismissed = False
        self._entrance_started = False
        self._first_visible_ts: Optional[float] = None
        self._on_retry = None
        self._on_exit = None

        self.setAttribute(Qt.WA_StyledBackground, True)
        bg = self.branding["bg_color"]
        accent = self.branding["accent_color"]
        self.setStyleSheet(
            f"StartupOverlayWidget {{ background-color: {bg}; }}"
        )

        outer = QGridLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # DexPort Signature Speed Reveal native canvas (independently centred in window)
        base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        startup_logo_path = base_dir / self.branding["startup_logo_rel_path"]
        startup_pix = QPixmap(str(startup_logo_path)) if startup_logo_path.exists() else None
        self.speed_canvas = _SignatureSpeedCanvas(startup_pix, self.branding["subtitle"], self)
        outer.addWidget(self.speed_canvas, 0, 0, Qt.AlignCenter)

        # Hidden legacy labels preserved for test/attribute compatibility
        self.logo_label = QLabel(self)
        self.logo_label.hide()
        self.wordmark_label = QLabel(self.branding["app_name"], self)
        self.wordmark_label.hide()
        self.subtitle_label = QLabel(self.branding["subtitle"], self)
        self.subtitle_label.hide()

        # Bottom-centred Signature Speed loading indicator (~46 logical px above bottom edge)
        self.bottom_group = QWidget(self)
        self.bottom_group.setStyleSheet("background: transparent;")
        bottom_vbox = QVBoxLayout(self.bottom_group)
        bottom_vbox.setContentsMargins(32, 0, 32, 41)
        bottom_vbox.setAlignment(Qt.AlignHCenter | Qt.AlignBottom)
        bottom_vbox.setSpacing(0)

        # Elastic Progress indicator (216x3.5 rounded crimson track + fill)
        self.progress_bar = _ElasticProgressLoader(reduced_motion=self._reduced_motion, parent=self.bottom_group)
        bottom_vbox.addWidget(self.progress_bar, alignment=Qt.AlignCenter)

        # Status label (hidden during normal startup; shown only for genuine startup errors)
        self.status_label = QLabel("", self.bottom_group)
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setMaximumWidth(560)
        self.status_label.setStyleSheet(
            f"color: {self.branding['text_secondary']}; "
            f"font-family: {self.branding['body_font']}; "
            "font-size: 12px; background: transparent; margin-top: 0px;"
        )
        self.status_label.hide()
        bottom_vbox.addWidget(self.status_label, alignment=Qt.AlignCenter)

        # Error action buttons (hidden unless startup fails)
        self.error_actions = QWidget(self.bottom_group)
        self.error_actions.setStyleSheet("background: transparent;")
        err_row = QHBoxLayout(self.error_actions)
        err_row.setContentsMargins(0, 8, 0, 0)
        err_row.setSpacing(10)
        self.retry_btn = QPushButton("Retry", self.error_actions)
        self.retry_btn.setCursor(Qt.PointingHandCursor)
        self.retry_btn.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: #FFFFFF; border: none; "
            "border-radius: 6px; padding: 7px 18px; font-size: 12px; font-weight: 600; }}"
            "QPushButton:hover { background-color: #F40612; }"
        )
        self.exit_btn = QPushButton("Exit", self.error_actions)
        self.exit_btn.setCursor(Qt.PointingHandCursor)
        self.exit_btn.setStyleSheet(
            "QPushButton { background-color: #1A1A1F; color: #FFFFFF; border: 1px solid #2C2C34; "
            "border-radius: 6px; padding: 7px 18px; font-size: 12px; font-weight: 600; }"
            "QPushButton:hover { background-color: #26262E; }"
        )
        err_row.addWidget(self.retry_btn)
        err_row.addWidget(self.exit_btn)
        self.error_actions.hide()
        bottom_vbox.addWidget(self.error_actions, alignment=Qt.AlignCenter)

        outer.addWidget(self.bottom_group, 0, 0, Qt.AlignHCenter | Qt.AlignBottom)

        # Opacity effects for logo/wordmark entrance; windowOpacity handles crossfade above WebView2 HWND
        self.setWindowOpacity(1.0)

        self._logo_effect = QGraphicsOpacityEffect(self.logo_label)
        self._logo_effect.setOpacity(0.0)
        self.logo_label.setGraphicsEffect(self._logo_effect)

        self._wordmark_effect = QGraphicsOpacityEffect(self.wordmark_label)
        self._wordmark_effect.setOpacity(0.0)
        self.wordmark_label.setGraphicsEffect(self._wordmark_effect)

        self._subtitle_effect = QGraphicsOpacityEffect(self.subtitle_label)
        self._subtitle_effect.setOpacity(0.0)
        self.subtitle_label.setGraphicsEffect(self._subtitle_effect)

    def showEvent(self, event):
        super().showEvent(event)
        if self._first_visible_ts is None:
            self._first_visible_ts = time.perf_counter()
            logger.info("[STARTUP_DIAG] overlay_first_visible")
        if not self._entrance_started:
            self._entrance_started = True
            self.start_entrance_animation()

    def sync_to_host(self, host_widget: QWidget):
        """Keep native overlay HWND aligned to the host central widget."""
        if host_widget is None or self._dismissed:
            return
        top_left = host_widget.mapToGlobal(QtCore.QPoint(0, 0))
        self.setGeometry(top_left.x(), top_left.y(), host_widget.width(), host_widget.height())

    def start_entrance_animation(self):
        """Run Option A Signature Speed Reveal without blocking backend initialization."""
        logger.info("[STARTUP_DIAG] logo_anim_started")
        if self._reduced_motion:
            self.speed_canvas.set_progress(1.0)
            logger.info("[STARTUP_DIAG] wordmark_anim_started")
            return

        anim = QVariantAnimation(self)
        anim.setDuration(_SignatureSpeedCanvas.REVEAL_DURATION_MS)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.valueChanged.connect(lambda v: self.speed_canvas.set_progress(float(v)))
        QTimer.singleShot(440, lambda: logger.info("[STARTUP_DIAG] wordmark_anim_started"))
        self._speed_anim = anim
        anim.start()

    def set_progress_milestone(self, target: float, duration_ms: float = 600.0, creep_ceiling: float = 0.85, mode: str = "inout"):
        """Advance elastic startup progress toward a verified startup milestone."""
        if not self._dismissed and hasattr(self, "progress_bar") and self.progress_bar:
            self.progress_bar.set_milestone(target, duration_ms=duration_ms, creep_ceiling=creep_ceiling, mode=mode)

    def reset_for_retry(self):
        """Reset progress and error UI cleanly for a fresh startup retry."""
        self.error_actions.hide()
        self.status_label.setText("")
        self.status_label.hide()
        if hasattr(self, "progress_bar") and self.progress_bar:
            self.progress_bar.reset()

    def fade_out_and_hide(self, duration_ms: int = 260):
        """Phase 5: Smoothly crossfade from startup surface to ready dashboard."""
        if self._dismissed:
            return
        if not self._reduced_motion and self._first_visible_ts is not None:
            elapsed_ms = (time.perf_counter() - self._first_visible_ts) * 1000.0
            remaining_ms = int(self.MIN_VISIBLE_MS - elapsed_ms)
            if remaining_ms > 20:
                if hasattr(self, "progress_bar") and self.progress_bar:
                    self.progress_bar.complete_to_ready(duration_ms=min(200.0, max(150.0, float(remaining_ms))))
                QTimer.singleShot(remaining_ms, lambda: self.fade_out_and_hide(duration_ms))
                return

        self._dismissed = True
        if hasattr(self, "progress_bar") and self.progress_bar:
            self.progress_bar.complete_to_ready(duration_ms=170.0)
        if self._speed_anim and self._speed_anim.state() == QVariantAnimation.Running:
            self._speed_anim.stop()
            self.speed_canvas.set_progress(1.0)

        logger.info("[STARTUP_DIAG] crossfade_started")
        if self._reduced_motion:
            self.hide()
            vis_ms = ((time.perf_counter() - self._first_visible_ts) * 1000.0) if self._first_visible_ts else 0.0
            logger.info(f"[STARTUP_DIAG] overlay_dismissed visible_duration_ms={vis_ms:.1f}")
            self.release_resources()
            return

        anim = QPropertyAnimation(self, b"windowOpacity", self)
        anim.setDuration(duration_ms)
        anim.setStartValue(self.windowOpacity())
        anim.setEndValue(0.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def _on_done():
            self.hide()
            vis_ms = ((time.perf_counter() - self._first_visible_ts) * 1000.0) if self._first_visible_ts else 0.0
            logger.info(f"[STARTUP_DIAG] overlay_dismissed visible_duration_ms={vis_ms:.1f}")
            # Stage 11.2B Batch A: release startup-only animations, timers, and graphics effects
            self.release_resources()

        anim.finished.connect(_on_done)
        self._fade_out_anim = anim
        anim.start()

    def release_resources(self):
        """Stop startup timers/animations and release temporary graphics effects cleanly."""
        try:
            self.progress_bar.release()
            if self._speed_anim:
                self._speed_anim.stop()
                self._speed_anim.deleteLater()
                self._speed_anim = None
            if hasattr(self, "speed_canvas") and self.speed_canvas:
                self.speed_canvas.release()
            if self._entrance_group:
                self._entrance_group.stop()
                self._entrance_group.deleteLater()
                self._entrance_group = None
            if self._fade_out_anim:
                self._fade_out_anim.deleteLater()
                self._fade_out_anim = None
            for lbl in (self.logo_label, self.wordmark_label, self.subtitle_label):
                lbl.setGraphicsEffect(None)
        except Exception:
            pass

    def show_error(self, message: str, on_retry=None, on_exit=None):
        """Stop loading animation and display a safe error state with Retry/Exit."""
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.status_label.setStyleSheet(
            f"color: #F87171; font-family: {self.branding['body_font']}; "
            "font-size: 12px; background: transparent; margin-top: 8px;"
        )
        self.status_label.setText(message)
        self.status_label.setWordWrap(True)
        self.status_label.show()
        self._on_retry = on_retry
        self._on_exit = on_exit
        try:
            self.retry_btn.clicked.disconnect()
        except Exception:
            pass
        try:
            self.exit_btn.clicked.disconnect()
        except Exception:
            pass
        if on_retry:
            self.retry_btn.clicked.connect(on_retry)
            self.retry_btn.setFocusPolicy(Qt.StrongFocus)
            self.retry_btn.show()
        else:
            self.retry_btn.hide()
        if on_exit:
            self.exit_btn.clicked.connect(on_exit)
        else:
            self.exit_btn.clicked.connect(QApplication.quit)
        self.exit_btn.setFocusPolicy(Qt.StrongFocus)
        self.error_actions.show()
        if on_retry:
            self.retry_btn.setFocus()
        else:
            self.exit_btn.setFocus()


class ShortsUploaderMainWindow(QMainWindow):
    """Primary application window with embedded web view or native dashboard fallback."""
    _window_action_signal = QtCore.Signal(str, object)
    _sync_completed_signal = QtCore.Signal(bool, str)
    _folder_picker_signal = QtCore.Signal(str, str, object)

    def __init__(self, port: Optional[int] = None, server_thread: Optional[ManagedFlaskServer] = None):
        super().__init__()
        self.port = port
        self.server_thread = server_thread
        self.is_quitting = False
        self._close_in_progress = False
        self._sync_in_progress = False
        self._frameless_enabled = False
        self.server_url = f"http://127.0.0.1:{self.port}/" if self.port else ""
        self._frontend_ready_polled = False
        self._window_action_signal.connect(self._handle_desktop_window_action)
        self._sync_completed_signal.connect(self._on_sync_completed)
        self._folder_picker_signal.connect(self._handle_folder_picker_request)

        self.setWindowTitle("DexPort")
        avail = QApplication.primaryScreen().availableGeometry() if QApplication.primaryScreen() else None
        min_w = min(1024, max(800, avail.width() - 32)) if avail else 1024
        min_h = min(640, max(540, avail.height() - 32)) if avail else 640
        self.setMinimumSize(min_w, min_h)
        init_h = min(800, avail.height() - 16) if avail else 780
        init_w = min(1280, avail.width() - 32) if avail else 1280
        self.resize(max(min_w, init_w), max(min_h, init_h))
        self.setWindowIcon(get_app_icon())
        self._init_frameless_chrome()
        self._restore_window_state()

        self._taskbar_created_msg = 0
        if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM") != "offscreen" and os.environ.get("SHORTSUPLOADER_HEADLESS_TEST") != "1":
            try:
                import ctypes
                self._taskbar_created_msg = ctypes.windll.user32.RegisterWindowMessageW("TaskbarCreated")
            except Exception:
                self._taskbar_created_msg = 0

        self.setup_ui()
        self.setup_system_tray()
        self._setup_keyboard_shortcuts()
        if self._frameless_enabled:
            try:
                _get_app_module().register_desktop_window_handler(
                    lambda act, payload: self._window_action_signal.emit(act, payload)
                )
            except Exception:
                pass
        try:
            _get_app_module().register_desktop_folder_picker(self._request_folder_picker)
        except Exception:
            pass

        # Connect adaptive non-blocking server readiness/monitoring (Stage 11.2B Batch A)
        self._host_visible = True
        self._health_in_flight = False
        self._health_fail_streak = 0
        self.monitor_timer = QTimer(self)
        self.monitor_timer.setSingleShot(True)
        self.monitor_timer.timeout.connect(self.check_server_health)
        self.monitor_timer.start(15000)

        # Event-driven Pending folder watcher (Stage 11.2B Batch B: active ONLY when monitoring is ON)
        self._pending_watcher = QFileSystemWatcher(self)
        self._pending_watcher.directoryChanged.connect(self._on_pending_dir_changed)
        self._watch_debounce_timer = QTimer(self)
        self._watch_debounce_timer.setSingleShot(True)
        self._watch_debounce_timer.timeout.connect(self._dispatch_watcher_scan)
        self._sync_folder_watcher_state()

    def _sync_folder_watcher_state(self):
        """Attach or detach QFileSystemWatcher based on authoritative folder_monitor state."""
        if self.is_quitting:
            return
        try:
            from app import folder_monitor, get_pending_dir
            active = bool(folder_monitor.is_active())
            watched = self._pending_watcher.directories()
            if active:
                pdir = str(get_pending_dir())
                if not os.path.isdir(pdir):
                    os.makedirs(pdir, exist_ok=True)
                if pdir not in watched:
                    if watched:
                        self._pending_watcher.removePaths(watched)
                    self._pending_watcher.addPath(pdir)
            else:
                self._watch_debounce_timer.stop()
                if watched:
                    self._pending_watcher.removePaths(watched)
        except Exception as exc:
            logger.debug(f"[MONITOR] Watcher sync notice: {exc}")

    def _on_pending_dir_changed(self, _path: str):
        if self.is_quitting:
            return
        try:
            from app import folder_monitor
            if folder_monitor.is_active():
                self._watch_debounce_timer.start(500)
        except Exception:
            pass

    def _dispatch_watcher_scan(self):
        if self.is_quitting:
            return
        try:
            from app import folder_monitor, request_coalesced_scan
            if folder_monitor.is_active():
                request_coalesced_scan("watcher")
        except Exception as exc:
            logger.debug(f"[MONITOR] Watcher dispatch notice: {exc}")

    def setup_ui(self):
        central_widget = QWidget(self)
        central_widget.setStyleSheet("background-color: #08080A;")
        self.setCentralWidget(central_widget)
        layout = QStackedLayout(central_widget)
        layout.setStackingMode(QStackedLayout.StackAll)
        layout.setContentsMargins(0, 0, 0, 0)

        embedded_success = False

        if HAS_WEBVIEW2:
            try:
                self.web_view = QWebView()
                self.web_view_container = QWidget.createWindowContainer(self.web_view, central_widget)
                self.web_view_container.setFocusPolicy(Qt.StrongFocus)
                self.web_view_container.setAttribute(Qt.WA_AcceptTouchEvents, True)
                self.web_view.loadingChanged.connect(self._on_webview_loading_changed)
                if self.server_url:
                    self.web_view.setUrl(QtCore.QUrl(self.server_url))
                layout.addWidget(self.web_view_container)
                embedded_success = True
                logger.info(f"Embedded Microsoft Edge WebView2 dashboard from {self.server_url or 'pending'}")
            except Exception as e:
                logger.error(f"Failed to embed WebView2 control: {e}")
                embedded_success = False

        if not embedded_success and HAS_WEBENGINE:
            try:
                self.web_view = QWebEngineView(self)
                self.web_view.setStyleSheet("background-color: #08090b;")
                self.web_view.page().setBackgroundColor(QtGui.QColor("#08090b"))
                self.web_view.loadFinished.connect(lambda ok: self._poll_frontend_ready() if ok else None)
                if self.server_url:
                    self.web_view.load(QtCore.QUrl(self.server_url))
                layout.addWidget(self.web_view)
                embedded_success = True
                logger.info(f"Embedded QWebEngineView dashboard from {self.server_url or 'pending'}")
            except Exception as e:
                logger.error(f"Failed to embed QWebEngineView: {e}")
                embedded_success = False

        if not embedded_success:
            # Native fallback panel when neither WebView2 nor WebEngine is available
            fallback_panel = QWidget(self)
            fallback_panel.setStyleSheet("background-color: #08090b; color: #f3f4f6;")
            fb_layout = QVBoxLayout(fallback_panel)
            fb_layout.setContentsMargins(36, 36, 36, 36)
            fb_layout.setSpacing(16)

            title_lbl = QLabel("DexPort Desktop Shell", fallback_panel)
            title_lbl.setStyleSheet("font-size: 20px; font-weight: 700; color: #f3f4f6;")
            fb_layout.addWidget(title_lbl)

            desc_lbl = QLabel(
                f"The DexPort backend is running and healthy on loopback address:\n{self.server_url}\n\n"
                "Embedded browser rendering is not available in this environment. You can operate the full interactive "
                "management dashboard directly in your browser while DexPort runs managed in the background.",
                fallback_panel,
            )
            desc_lbl.setStyleSheet("font-size: 13.5px; color: #9ca3af; line-height: 1.5;")
            fb_layout.addWidget(desc_lbl)

            btn_box = QHBoxLayout()
            btn_browser = QPushButton("Open Dashboard in Browser", fallback_panel)
            btn_browser.setStyleSheet(
                "background-color: #e50914; color: #ffffff; font-weight: 600; padding: 10px 18px; border-radius: 6px; font-size: 13px; border: none;"
            )
            btn_browser.clicked.connect(self.open_in_browser)
            btn_box.addWidget(btn_browser)

            btn_sync = QPushButton("Sync YouTube Status", fallback_panel)
            btn_sync.setStyleSheet(
                "background-color: #161820; color: #f3f4f6; border: 1px solid #252936; padding: 10px 18px; border-radius: 6px; font-size: 13px;"
            )
            btn_sync.clicked.connect(self.trigger_sync)
            btn_box.addWidget(btn_sync)
            btn_box.addStretch()

            fb_layout.addLayout(btn_box)
            fb_layout.addStretch()
            layout.addWidget(fallback_panel)

        self.startup_overlay = StartupOverlayWidget(self)

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, "_first_shown_logged", False):
            self._first_shown_logged = True
            logger.info("[STARTUP_DIAG] main_window_first_shown")
        if hasattr(self, "startup_overlay") and not self.startup_overlay._dismissed:
            self.startup_overlay.sync_to_host(self.centralWidget())
            self.startup_overlay.show()
            self.startup_overlay.raise_()
        self._update_host_visibility(not self.isMinimized())

    def hideEvent(self, event):
        super().hideEvent(event)
        self._update_host_visibility(False)

    def _init_frameless_chrome(self):
        """Enables native Win32 custom non-client integration when WebView2 is active."""
        if (
            sys.platform != "win32"
            or not HAS_WEBVIEW2
            or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
            or os.environ.get("SHORTSUPLOADER_HEADLESS_TEST") == "1"
            or os.environ.get("SHORTSUPLOADER_DISABLE_FRAMELESS") == "1"
        ):
            self._frameless_enabled = False
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi

            class _MARGINS(ctypes.Structure):
                _fields_ = [
                    ("cxLeftWidth", ctypes.c_int),
                    ("cxRightWidth", ctypes.c_int),
                    ("cyTopHeight", ctypes.c_int),
                    ("cyBottomHeight", ctypes.c_int),
                ]

            # Preserve native DWM shadow & Windows 11 rounded corners
            margins = _MARGINS(0, 0, 1, 0)
            dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
            try:
                DWMWA_WINDOW_CORNER_PREFERENCE = 33
                DWMWCP_ROUND = 2
                pref = ctypes.c_int(DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))
            except Exception:
                pass

            self._frameless_enabled = True
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        except Exception as exc:
            logger.warning(f"[FRAMELESS] Falling back to standard window frame: {exc}")
            self._frameless_enabled = False

    def _get_dpi_for_hwnd(self, hwnd: int) -> int:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            if hasattr(user32, "GetDpiForWindow"):
                dpi = int(user32.GetDpiForWindow(hwnd))
                if dpi > 0:
                    return dpi
        except Exception:
            pass
        return 96

    def _handle_frameless_nccalcsize(self, msg) -> bool:
        """Adjusts maximized client rect to monitor work area while removing the native title bar."""
        if not msg.wParam:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            class _NCCALCSIZE_PARAMS(ctypes.Structure):
                _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]

            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                ]

            user32 = ctypes.windll.user32
            hwnd = int(msg.hWnd)
            if user32.IsZoomed(hwnd):
                params = _NCCALCSIZE_PARAMS.from_address(int(msg.lParam))
                MONITOR_DEFAULTTONEAREST = 2
                hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    work = mi.rcWork
                    # Leave 1px at bottom only when taskbar auto-hide makes rcWork == rcMonitor
                    if (
                        work.left == mi.rcMonitor.left
                        and work.top == mi.rcMonitor.top
                        and work.right == mi.rcMonitor.right
                        and work.bottom == mi.rcMonitor.bottom
                    ):
                        work_bottom = work.bottom - 1
                    else:
                        work_bottom = work.bottom
                    params.rgrc[0].left = work.left
                    params.rgrc[0].top = work.top
                    params.rgrc[0].right = work.right
                    params.rgrc[0].bottom = work_bottom
                else:
                    dpi = self._get_dpi_for_hwnd(hwnd)
                    if hasattr(user32, "GetSystemMetricsForDpi"):
                        fx = int(user32.GetSystemMetricsForDpi(32, dpi)) + int(user32.GetSystemMetricsForDpi(92, dpi))
                        fy = int(user32.GetSystemMetricsForDpi(33, dpi)) + int(user32.GetSystemMetricsForDpi(92, dpi))
                    else:
                        fx = int(user32.GetSystemMetrics(32)) + int(user32.GetSystemMetrics(92))
                        fy = int(user32.GetSystemMetrics(33)) + int(user32.GetSystemMetrics(92))
                    params.rgrc[0].left += fx
                    params.rgrc[0].top += fy
                    params.rgrc[0].right -= fx
                    params.rgrc[0].bottom -= fy
        except Exception:
            pass
        return True

    def _handle_frameless_nchittest(self, msg) -> Optional[int]:
        """Provides DPI-aware 8-direction resize hit testing when window is not maximized."""
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = int(msg.hWnd)
            if user32.IsZoomed(hwnd):
                return None
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
            lp = int(msg.lParam)
            x = ctypes.c_short(lp & 0xFFFF).value
            y = ctypes.c_short((lp >> 16) & 0xFFFF).value
            dpi = self._get_dpi_for_hwnd(hwnd)
            bw = max(6, int(round(6 * dpi / 96.0)))
            # Keep extreme top-right window-control strip (112x44 CSS px) owned by WebView2
            # so Close/Max/Min hover and clicks work right up to (top: 0, right: 0).
            ctrl_w = int(round(112 * dpi / 96.0))
            ctrl_h = int(round(44 * dpi / 96.0))
            if rect.right - ctrl_w <= x < rect.right and rect.top <= y < rect.top + ctrl_h:
                return None
            on_left = rect.left <= x < rect.left + bw
            on_right = rect.right - bw <= x < rect.right
            on_top = rect.top <= y < rect.top + bw
            on_bottom = rect.bottom - bw <= y < rect.bottom
            if on_top and on_left:
                return 13  # HTTOPLEFT
            if on_top and on_right:
                return 14  # HTTOPRIGHT
            if on_bottom and on_left:
                return 16  # HTBOTTOMLEFT
            if on_bottom and on_right:
                return 17  # HTBOTTOMRIGHT
            if on_left:
                return 10  # HTLEFT
            if on_right:
                return 11  # HTRIGHT
            if on_top:
                return 12  # HTTOP
            if on_bottom:
                return 15  # HTBOTTOM
        except Exception:
            pass
        return None

    def _sync_window_maximized_state(self):
        if not getattr(self, "_frameless_enabled", False):
            return
        is_max = bool(self.isMaximized())
        js = f"if(typeof window.__suSetWindowMaximized==='function')window.__suSetWindowMaximized({'true' if is_max else 'false'});"
        try:
            if HAS_WEBVIEW2 and hasattr(self, "web_view") and hasattr(self.web_view, "runJavaScript"):
                self.web_view.runJavaScript(js, lambda _=None: None)
        except Exception:
            pass

    def _request_folder_picker(self, title: str, initial_dir: str = "") -> str:
        """Thread-safe native folder picker invoked from Flask worker threads onto the Qt main thread."""
        import threading
        if QtCore.QThread.currentThread() == self.thread():
            holder = {"path": "", "event": threading.Event()}
            self._handle_folder_picker_request(title, initial_dir, holder)
            return str(holder.get("path") or "")
        event = threading.Event()
        holder = {"path": "", "event": event}
        self._folder_picker_signal.emit(str(title or "Select DexPort Media Workspace"), str(initial_dir or ""), holder)
        event.wait(timeout=180.0)
        return str(holder.get("path") or "")

    @QtCore.Slot(str, str, object)
    def _handle_folder_picker_request(self, title: str, initial_dir: str, holder: object):
        """Runs QFileDialog.getExistingDirectory strictly on the Qt GUI thread."""
        chosen = ""
        try:
            from PySide6.QtWidgets import QFileDialog
            start_dir = str(initial_dir or "").strip()
            if not start_dir or not os.path.isdir(start_dir):
                start_dir = str(Path.home() / "Videos")
                if not os.path.isdir(start_dir):
                    start_dir = str(Path.home())
            try:
                self.raise_()
                self.activateWindow()
            except Exception:
                pass
            chosen = QFileDialog.getExistingDirectory(
                self,
                str(title or "Select DexPort Media Workspace"),
                start_dir,
                QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks,
            ) or ""
        except Exception as exc:
            logger.error(f"Native folder picker error: {exc}")
            chosen = ""
        finally:
            if isinstance(holder, dict):
                holder["path"] = str(chosen or "")
                ev = holder.get("event")
                if ev is not None:
                    ev.set()

    @QtCore.Slot(str, object)
    def _handle_desktop_window_action(self, action: str, payload: object = None):
        """Executes allowlisted native window operations on the Qt GUI thread."""
        if not self._frameless_enabled or self.is_quitting:
            return
        if action == "minimize":
            self.showMinimized()
        elif action == "toggle_maximize":
            if self.isMaximized():
                self.showNormal()
            else:
                self.showMaximized()
            self._sync_window_maximized_state()
        elif action == "close":
            self.close()
        elif action == "start_drag":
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
        elif action.startswith("start_resize_") and not self.isMaximized():
            edge_map = {
                "start_resize_n": Qt.TopEdge,
                "start_resize_s": Qt.BottomEdge,
                "start_resize_e": Qt.RightEdge,
                "start_resize_w": Qt.LeftEdge,
                "start_resize_ne": Qt.TopEdge | Qt.RightEdge,
                "start_resize_nw": Qt.TopEdge | Qt.LeftEdge,
                "start_resize_se": Qt.BottomEdge | Qt.RightEdge,
                "start_resize_sw": Qt.BottomEdge | Qt.LeftEdge,
            }
            edges = edge_map.get(action)
            wh = self.windowHandle()
            if edges is not None and wh and hasattr(wh, "startSystemResize"):
                wh.startSystemResize(edges)
        elif action == "system_menu" and sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                hwnd = int(self.winId())
                hmenu = user32.GetSystemMenu(hwnd, False)
                if hmenu:
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    TPM_RETURNCMD = 0x0100
                    TPM_RIGHTBUTTON = 0x0002
                    cmd = user32.TrackPopupMenu(hmenu, TPM_RETURNCMD | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
                    if cmd:
                        user32.PostMessageW(hwnd, 0x0112, int(cmd), 0)
            except Exception:
                pass

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.WindowStateChange:
            is_iconic = False
            if sys.platform == "win32":
                try:
                    import ctypes
                    is_iconic = bool(ctypes.windll.user32.IsIconic(int(self.winId())))
                except Exception:
                    pass
            self._update_host_visibility(self.isVisible() and not self.isMinimized() and not is_iconic)
            self._sync_window_maximized_state()

    def nativeEvent(self, eventType, message):
        """Handle Win32 frameless chrome, minimize/restore visibility, and Explorer TaskbarCreated tray recovery."""
        if sys.platform == "win32" and eventType == b"windows_generic_MSG":
            try:
                import ctypes
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if getattr(self, "_frameless_enabled", False):
                    if msg.message == 0x0083:  # WM_NCCALCSIZE
                        if self._handle_frameless_nccalcsize(msg):
                            return True, 0
                    elif msg.message == 0x0084:  # WM_NCHITTEST
                        ht = self._handle_frameless_nchittest(msg)
                        if ht is not None:
                            return True, ht
                if msg.message == 0x0005:  # WM_SIZE
                    size_type = int(msg.wParam) & 0xFFFF
                    if size_type == 1:  # SIZE_MINIMIZED
                        self._update_host_visibility(False)
                    elif size_type in (0, 2):  # SIZE_RESTORED / SIZE_MAXIMIZED
                        self._update_host_visibility(self.isVisible() and not self.isMinimized())
                        self._sync_window_maximized_state()
                if getattr(self, "_taskbar_created_msg", 0) and msg.message == self._taskbar_created_msg:
                    QTimer.singleShot(250, self._ensure_tray_visible)
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _update_host_visibility(self, visible: bool):
        """Sync window visibility/minimized state to WebView2 and adaptive health timer."""
        prev = getattr(self, "_host_visible", True)
        self._host_visible = bool(visible)
        if prev != self._host_visible:
            js = f"if(typeof window.__suSetHostVisibility==='function')window.__suSetHostVisibility({'true' if self._host_visible else 'false'});"
            try:
                if HAS_WEBVIEW2 and hasattr(self, "web_view") and hasattr(self.web_view, "runJavaScript"):
                    self.web_view.runJavaScript(js, lambda _=None: None)
                elif HAS_WEBENGINE and hasattr(self, "web_view"):
                    self.web_view.page().runJavaScript(js)
            except Exception:
                pass
            if self._host_visible and not self.is_quitting:
                self.check_server_health()
            elif hasattr(self, "monitor_timer") and self.monitor_timer and not self.is_quitting:
                self._schedule_next_health_check()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "startup_overlay") and self.startup_overlay.isVisible():
            self.startup_overlay.sync_to_host(self.centralWidget())

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "startup_overlay") and self.startup_overlay.isVisible():
            self.startup_overlay.sync_to_host(self.centralWidget())

    def _run_js_shortcut(self, action: str):
        """
        Dispatch a keyboard shortcut action to the JS layer via the WebView bridge.
        Sets de-duplication flag before calling handleGlobalShortcutAction() so the
        capture-phase JS keydown handler ignores the same keypress within 200ms.
        """
        js = (
            f"window._s11_lastAction='{action}';"
            f"window._s11_lastActionTime=Date.now();"
            f"if(typeof handleGlobalShortcutAction==='function')handleGlobalShortcutAction('{action}');"
        )
        try:
            if HAS_WEBVIEW2 and hasattr(self, "web_view"):
                # PySide6.QtWebView.QWebView exposes runJavaScript() directly
                if hasattr(self.web_view, "runJavaScript") and callable(self.web_view.runJavaScript):
                    self.web_view.runJavaScript(js)
            elif HAS_WEBENGINE and hasattr(self, "web_view"):
                self.web_view.page().runJavaScript(js)
        except Exception as e:
            logger.debug(f"[KB] JS bridge error for action '{action}': {e}")

    def on_backend_ready(self, actual_port: int):
        """Called once ManagedFlaskServer is listening; verifies launch identity before loading WebView2."""
        app_mod = _get_app_module()
        ident = probe_existing_backend_identity("127.0.0.1", actual_port, timeout=1.5)
        if not ident or ident.get("launch_id") != app_mod.LAUNCH_SESSION_ID or ident.get("build_version") != app_mod.BUILD_VERSION:
            err_msg = (
                f"Backend identity mismatch on port {actual_port}: "
                f"expected launch_id={app_mod.LAUNCH_SESSION_ID}, build={app_mod.BUILD_VERSION}; got {ident}"
            )
            logger.error(f"[BACKEND_MISMATCH] {err_msg}")
            self.on_backend_error(err_msg)
            return

        self.port = actual_port
        self.server_url = f"http://127.0.0.1:{self.port}/"
        try:
            import activity_service
            activity_service.record_event_async(
                category="startup",
                severity="success",
                title="DexPort started",
                description="DexPort is ready to use.",
                outcome="success",
                details={"port": actual_port, "build_version": app_mod.BUILD_VERSION},
            )
        except Exception:
            pass
        if hasattr(self, "web_view") and self.web_view is not None:
            self.startup_overlay.set_progress_milestone(0.73, duration_ms=620.0, creep_ceiling=0.84, mode="inout")
            if hasattr(self.web_view, "setUrl"):
                self.web_view.setUrl(QtCore.QUrl(self.server_url))
            elif hasattr(self.web_view, "load"):
                self.web_view.load(QtCore.QUrl(self.server_url))
        else:
            self.startup_overlay.fade_out_and_hide()

    def on_backend_error(self, err: str):
        """Display safe startup failure UI on the native overlay without exposing secrets."""
        logger.error(f"Backend startup failed: {err}")
        self.startup_overlay.show_error(
            "Could not start the DexPort backend server.\nPlease check logs/uploader.log for details.",
            on_retry=self._retry_backend_startup,
            on_exit=QApplication.quit,
        )

    def _retry_backend_startup(self):
        if self.server_thread is not None and not self.server_thread.isRunning():
            self.startup_overlay.reset_for_retry()
            self.server_thread = ManagedFlaskServer()
            self.server_thread.server_ready.connect(self.on_backend_ready)
            self.server_thread.server_error.connect(self.on_backend_error)
            self.server_thread.start()

    def _on_webview_loading_changed(self, load_request):
        if hasattr(self, "web_view") and not self.web_view.isLoading():
            self.startup_overlay.set_progress_milestone(0.90, duration_ms=480.0, creep_ceiling=0.945, mode="out")
            self._poll_frontend_ready()

    def _poll_frontend_ready(self, attempt: int = 0):
        """Wait for window.__su_dashboard_ready before crossfading from startup overlay."""
        if self.startup_overlay._dismissed:
            return
        if attempt >= 40 or not hasattr(self, "web_view") or not hasattr(self.web_view, "runJavaScript"):
            self.startup_overlay.fade_out_and_hide()
            return
        try:
            self.web_view.runJavaScript(
                "Boolean(window.__su_dashboard_ready)",
                lambda res: (
                    logger.info("[STARTUP_DIAG] dashboard_readiness_received"),
                    self._sync_initial_host_visibility(),
                    self.startup_overlay.fade_out_and_hide(),
                )
                if res
                else QTimer.singleShot(50, lambda: self._poll_frontend_ready(attempt + 1)),
            )
        except Exception:
            self.startup_overlay.fade_out_and_hide()

    def _sync_initial_host_visibility(self):
        vis = self.isVisible() and not self.isMinimized()
        self._host_visible = bool(vis)
        is_max = bool(self.isMaximized())
        js = (
            f"if(typeof window.__suSetHostVisibility==='function')window.__suSetHostVisibility({'true' if self._host_visible else 'false'});"
            f"if(typeof window.__suSetFramelessDesktop==='function')window.__suSetFramelessDesktop({'true' if self._frameless_enabled else 'false'},{'true' if is_max else 'false'});"
        )
        try:
            if HAS_WEBVIEW2 and hasattr(self, "web_view") and hasattr(self.web_view, "runJavaScript"):
                self.web_view.runJavaScript(js, lambda _=None: None)
            elif HAS_WEBENGINE and hasattr(self, "web_view"):
                self.web_view.page().runJavaScript(js)
        except Exception:
            pass

    def _setup_keyboard_shortcuts(self):
        """
        Register PySide6 QShortcut handlers for Stage 11 global keyboard shortcuts.
        Each shortcut calls _run_js_shortcut() to dispatch the action to the
        JS layer, with built-in de-duplication to prevent double-execution.
        Alt+F4 is intentionally excluded — it fires closeEvent() natively.
        Tab/Shift+Tab, Enter, and Space are handled in JS where activeElement
        context (textarea vs input vs video) is known.
        """
        shortcut_map = [
            ("Ctrl+1",     "nav_1"),
            ("Ctrl+2",     "nav_2"),
            ("Ctrl+3",     "nav_3"),
            ("Ctrl+4",     "nav_4"),
            ("Ctrl+5",     "nav_5"),
            ("Ctrl+6",     "nav_6"),
            ("Ctrl+B",     "sidebar_toggle"),
            ("Ctrl+/",     "shortcuts_panel"),
            ("Ctrl+O",     "open_file"),
            ("Ctrl+R",     "sync"),
            ("Ctrl+S",     "save"),
            ("Escape",     "escape"),
        ]
        self._kb_shortcuts = []  # keep references to prevent GC
        for seq_str, action in shortcut_map:
            sc = QShortcut(QKeySequence(seq_str), self)
            sc.setContext(Qt.WindowShortcut)
            sc.setAutoRepeat(False)
            # Capture action in closure correctly
            sc.activated.connect(lambda a=action: self._run_js_shortcut(a))
            self._kb_shortcuts.append(sc)
        logger.info(f"[KB] Registered {len(shortcut_map)} PySide6 keyboard shortcuts.")

    def setup_system_tray(self):
        """Initializes the Windows system tray icon and context menu without duplicates."""
        if getattr(self, "tray_icon", None) is not None:
            if not self.tray_icon.isVisible() and QSystemTrayIcon.isSystemTrayAvailable():
                self.tray_icon.setIcon(get_app_icon())
                self.tray_icon.show()
            return

        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(get_app_icon())
        self.tray_icon.setToolTip("DexPort")

        tray_menu = QMenu(self)
        tray_menu.setStyleSheet(
            "QMenu { background-color: #141417; color: #f7f7fa; border: 1px solid #2b2b33; border-radius: 8px; padding: 4px; }"
            "QMenu::item { padding: 6px 20px; border-radius: 6px; }"
            "QMenu::item:selected { background-color: #e50914; color: #ffffff; }"
        )

        open_action = QAction("Open DexPort", self)
        open_action.triggered.connect(self.show_and_activate)
        tray_menu.addAction(open_action)

        hide_action = QAction("Hide to Tray", self)
        hide_action.triggered.connect(self.hide)
        tray_menu.addAction(hide_action)

        tray_menu.addSeparator()

        self.startup_action = QAction("Launch at Windows Startup", self)
        self.startup_action.setCheckable(True)
        self.startup_action.setChecked(is_launch_at_startup_enabled())
        self.startup_action.triggered.connect(self.toggle_startup_setting)
        tray_menu.addAction(self.startup_action)

        tray_menu.addSeparator()

        quit_action = QAction("Quit DexPort", self)
        quit_action.triggered.connect(self.confirm_and_quit)
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon.show()
        else:
            QTimer.singleShot(1500, self._ensure_tray_visible)

    def _ensure_tray_visible(self):
        if self.is_quitting or getattr(self, "tray_icon", None) is None:
            return
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon.setIcon(get_app_icon())
            self.tray_icon.show()

    def _compute_health_interval_ms(self) -> int:
        if self._health_fail_streak > 0:
            return min(30000, 2000 * (2 ** min(4, self._health_fail_streak - 1)))
        if not getattr(self, "_host_visible", True):
            return 30000
        try:
            if _get_task_manager().is_running():
                return 5000
        except Exception:
            pass
        return 15000

    def _schedule_next_health_check(self):
        if self.is_quitting or not hasattr(self, "monitor_timer"):
            return
        self.monitor_timer.start(self._compute_health_interval_ms())

    def check_server_health(self):
        """Non-blocking adaptive loopback health check executed off the Qt GUI thread."""
        if self.is_quitting or not self.port:
            return
        if self._health_in_flight:
            return
        self._health_in_flight = True
        port = self.port

        def _probe():
            ok = False
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health")
                with urllib.request.urlopen(req, timeout=2.0) as res:
                    ok = (res.status == 200)
            except Exception as e:
                logger.warning(f"Backend loopback check failed: {e}")
                ok = False
            QtCore.QMetaObject.invokeMethod(
                self,
                "_on_health_probe_done",
                Qt.QueuedConnection,
                QtCore.Q_ARG(bool, ok),
            )

        import threading
        threading.Thread(target=_probe, daemon=True).start()

    @QtCore.Slot(bool)
    def _on_health_probe_done(self, ok: bool):
        self._health_in_flight = False
        if ok:
            self._health_fail_streak = 0
        else:
            self._health_fail_streak = min(6, self._health_fail_streak + 1)
        self._sync_folder_watcher_state()
        self._schedule_next_health_check()

    def open_in_browser(self):
        import webbrowser
        webbrowser.open(self.server_url)

    def trigger_sync(self):
        if self._sync_in_progress or self.is_quitting or not self.port:
            return
        self._sync_in_progress = True
        port = self.port

        def _worker():
            try:
                headers = {"Content-Type": "application/json"}
                try:
                    app_mod = _get_app_module()
                    csrf = getattr(app_mod, "CSRF_TOKEN", "")
                    if csrf:
                        headers["X-CSRF-Token"] = csrf
                except Exception:
                    pass
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/history/sync",
                    data=b"{}",
                    headers=headers,
                )
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    body = json.loads(raw) if raw else {}
                    rec = body.get("reconciliation") or {}
                    if body.get("remote_synced") and rec.get("ok"):
                        chk = int(rec.get("checked") or 0)
                        pub = len(rec.get("published") or [])
                        upd = (
                            len(rec.get("drifted") or [])
                            + len(rec.get("visibility_updated") or [])
                            + len(rec.get("unscheduled") or [])
                            + len(rec.get("missing") or [])
                        )
                        if chk == 0:
                            self._sync_completed_signal.emit(True, "Local release states refreshed (0 remote targets required check).")
                        else:
                            self._sync_completed_signal.emit(True, f"Synced with YouTube Studio ({chk} checked, {pub} live, {upd} updated).")
                    elif rec and rec.get("ok") is False:
                        self._sync_completed_signal.emit(False, f"YouTube remote sync failed: {rec.get('error') or 'Unknown error'}")
                    else:
                        self._sync_completed_signal.emit(True, "Local release states refreshed (no remote YouTube call).")
            except urllib.error.HTTPError as http_err:
                if http_err.code == 409:
                    self._sync_completed_signal.emit(True, "Synchronization is already in progress.")
                else:
                    self._sync_completed_signal.emit(False, f"Could not sync YouTube status: HTTP {http_err.code}")
            except Exception as exc:
                self._sync_completed_signal.emit(False, f"Could not sync YouTube status: {exc}")

        threading.Thread(target=_worker, daemon=True, name="tray-sync-worker").start()

    def _show_styled_message_box(self, icon_type, title: str, text: str, buttons=QMessageBox.Ok, default_button=QMessageBox.NoButton):
        """Display a Classic dark-themed QMessageBox matching DexPort's dialog palette."""
        box = QMessageBox(self)
        box.setIcon(icon_type)
        box.setWindowTitle(title)
        box.setText(text)
        box.setStandardButtons(buttons)
        if default_button != QMessageBox.NoButton:
            box.setDefaultButton(default_button)
        box.setStyleSheet(
            "QMessageBox { background-color: #151519; color: #f7f7fa; border: 1px solid #38383e; }"
            "QMessageBox QLabel { color: #e2e2ea; font-size: 13px; min-width: 300px; }"
            "QMessageBox QPushButton { background-color: #202026; color: #f7f7fa; border: 1px solid #3b3b42; "
            "border-radius: 8px; padding: 7px 16px; min-width: 78px; font-weight: 600; }"
            "QMessageBox QPushButton:hover { background-color: #2a2a32; border-color: #4f4f58; }"
            "QMessageBox QPushButton:default { background-color: #df0a17; color: #ffffff; border-color: #df0a17; }"
            "QMessageBox QPushButton:default:hover { background-color: #f31826; }"
        )
        return box.exec()

    def _on_sync_completed(self, ok: bool, message: str):
        self._sync_in_progress = False
        if self.is_quitting:
            return
        if ok:
            self._show_styled_message_box(QMessageBox.Information, "Status Sync", message)
        else:
            self._show_styled_message_box(QMessageBox.Warning, "Sync Error", message)

    def on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_and_activate()

    def _get_window_settings_path(self) -> Path:
        """Returns writable per-environment path for persistent window geometry settings."""
        app_data_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DexPort"
        try:
            app_data_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return app_data_dir / "window_state.ini"

    def _ensure_window_on_screen(self):
        """Clamps restored window geometry within an active screen's available area."""
        screens = QApplication.screens()
        if not screens:
            return
        frame = self.frameGeometry()
        matched_screen = next(
            (
                s for s in screens
                if frame.intersected(s.availableGeometry()).width() >= 100
                and frame.intersected(s.availableGeometry()).height() >= 80
            ),
            None,
        )
        if matched_screen is not None:
            s_avail = matched_screen.availableGeometry()
            if not self.isMaximized() and (self.x() < s_avail.x() or self.y() < s_avail.y()):
                nx = max(s_avail.x(), self.x())
                ny = self.y() + (s_avail.y() - self.y()) if self.y() < s_avail.y() else self.y()
                self.move(nx, ny)
            return
        primary = QApplication.primaryScreen() or screens[0]
        avail = primary.availableGeometry()
        w = min(max(self.minimumWidth(), self.width()), avail.width())
        h = min(max(self.minimumHeight(), self.height()), avail.height())
        self.resize(w, h)
        x = avail.x() + max(0, (avail.width() - w) // 2)
        y = avail.y() + max(0, (avail.height() - h) // 2)
        self.move(x, y)
        if self.y() < avail.y():
            self.move(self.x(), avail.y() + (avail.y() - self.y()))

    def _restore_window_state(self):
        """Restores saved window geometry and maximized state, never minimized."""
        try:
            qs = QSettings(str(self._get_window_settings_path()), QSettings.IniFormat)
            geom = qs.value("window/geometry")
            was_max = qs.value("window/maximized", True, type=bool)
            if geom:
                self.restoreGeometry(geom)
            self._ensure_window_on_screen()
            # Never reopen minimized
            state = self.windowState() & ~Qt.WindowMinimized
            if was_max:
                state |= Qt.WindowMaximized
            self.setWindowState(state)
        except Exception as e:
            logger.debug(f"[WindowState] Restore skipped: {e}")

    def _save_window_state(self):
        """Persists current window geometry and maximized state to writable AppData."""
        try:
            qs = QSettings(str(self._get_window_settings_path()), QSettings.IniFormat)
            qs.setValue("window/geometry", self.saveGeometry())
            qs.setValue("window/maximized", bool(self.isMaximized()))
            qs.sync()
        except Exception as e:
            logger.debug(f"[WindowState] Save skipped: {e}")

    def show_and_activate(self):
        """Brings the window to foreground in a usable normal or maximized state and activates focus."""
        if self.isMinimized():
            self.showNormal()
        elif self.isMaximized():
            self.showMaximized()
        else:
            self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized | Qt.WindowActive)
        self.raise_()
        self.activateWindow()

        if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM") != "offscreen" and os.environ.get("SHORTSUPLOADER_HEADLESS_TEST") != "1":
            try:
                import ctypes
                hwnd = int(self.winId())
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32

                # 1. Un-minimize if iconic, preserve maximized state if maximized
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 9)  # 9 = SW_RESTORE
                elif self.isMaximized() is True:
                    user32.ShowWindow(hwnd, 3)  # 3 = SW_SHOWMAXIMIZED
                else:
                    user32.ShowWindow(hwnd, 5)  # 5 = SW_SHOW

                # 2. Attach thread input to overcome foreground lock
                fg_hwnd = user32.GetForegroundWindow()
                cur_thread = kernel32.GetCurrentThreadId()
                fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0

                attached = False
                if fg_thread != 0 and cur_thread != fg_thread:
                    attached = bool(user32.AttachThreadInput(cur_thread, fg_thread, True))

                try:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                finally:
                    if attached:
                        user32.AttachThreadInput(cur_thread, fg_thread, False)

                # 3. Momentarily set HWND_TOPMOST then HWND_NOTOPMOST to punch through z-order
                # This brings window to front without leaving it always-on-top
                HWND_TOPMOST = -1
                HWND_NOTOPMOST = -2
                SWP_NOSIZE = 0x0001
                SWP_NOMOVE = 0x0002
                SWP_SHOWWINDOW = 0x0040
                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            except Exception as e:
                logger.debug(f"Foreground activation notice: {e}")

        if hasattr(self, "web_view_container") and self.web_view_container:
            self.web_view_container.setFocus()

    def toggle_startup_setting(self):
        new_state = self.startup_action.isChecked()
        success = set_launch_at_startup(new_state)
        if not success:
            # Revert action check on failure
            self.startup_action.setChecked(not new_state)
            self._show_styled_message_box(QMessageBox.Warning, "Startup Setting", "Failed to update Windows startup registry key.")
        else:
            msg = "DexPort will launch on Windows startup." if new_state else "DexPort removed from Windows startup."
            self.tray_icon.showMessage("Startup Setting", msg, QSystemTrayIcon.Information, 2500)

    def closeEvent(self, event):
        """
        Clicking X exits DexPort safely:
        - Upload tasks always prompt for confirmation to protect upload reconciliation.
        - Cancelled/completed/idle tasks exit immediately with no false active warning.
        - Active Gemini analysis tasks prompt before cooperative cancellation, or if already cancelling, wait briefly and exit cleanly.
        """
        if not self.is_quitting:
            if getattr(self, "_close_in_progress", False):
                event.ignore()
                return
            self._close_in_progress = True
            try:
                try:
                    import activity_service
                    activity_service.record_event_async(
                        category="shutdown",
                        severity="info",
                        title="DexPort closing",
                        description="Shutdown requested by user.",
                        outcome="info",
                    )
                except Exception:
                    pass
                try:
                    active_status = _get_task_manager().get_status()
                    cur_status = active_status.get("status")
                    cur_type = active_status.get("type") or ""
                    if cur_status in ("running", "cancelling"):
                        type_labels = {
                            "upload_batch": "batch upload",
                            "upload_now": "direct upload",
                            "prepare_clips": "clip preparation",
                            "sync_status": "YouTube status sync",
                            "analytics_refresh": "analytics sync",
                        }
                        friendly_type = type_labels.get(cur_type, cur_type.replace("_", " ") or "background task")
                        is_upload = cur_type in ("upload_batch", "upload_now")
                        if is_upload:
                            reply = self._show_styled_message_box(
                                QMessageBox.Warning,
                                "Active Operation In Progress",
                                f"An active {friendly_type} ({active_status.get('message')}) is currently running.\n\n"
                                "Exiting now may interrupt an upload or require manual reconciliation.\n\n"
                                "Are you sure you want to exit DexPort?",
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No,
                            )
                            if reply != QMessageBox.Yes:
                                event.ignore()
                                return
                        elif cur_status == "running":
                            reply = self._show_styled_message_box(
                                QMessageBox.Warning,
                                "Active Operation In Progress",
                                f"An active {friendly_type} ({active_status.get('message')}) is currently running.\n\n"
                                "Cancel this operation and exit DexPort?",
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No,
                            )
                            if reply != QMessageBox.Yes:
                                event.ignore()
                                return
                            _get_app_module()
                            _get_task_manager().request_cancel()
                        else:
                            # Already cancelling a non-upload task: ensure abort hook has fired cleanly
                            _get_task_manager().request_cancel()
                except Exception:
                    pass

                self.confirm_and_quit()
                event.accept()
            finally:
                self._close_in_progress = False
        else:
            event.accept()

    def confirm_and_quit(self):
        """Gracefully shuts down DexPort, Flask backend, background tasks, and tray icon."""
        self.is_quitting = True
        self._save_window_state()
        self.monitor_timer.stop()
        if hasattr(self, "_watch_debounce_timer") and self._watch_debounce_timer:
            self._watch_debounce_timer.stop()
        if hasattr(self, "_pending_watcher") and self._pending_watcher:
            watched = self._pending_watcher.directories()
            if watched:
                self._pending_watcher.removePaths(watched)

        # Cooperatively cancel and briefly await any active non-upload worker before stopping Flask
        try:
            tm = _get_task_manager()
            active_status = tm.get_status()
            cur_status = active_status.get("status")
            cur_type = active_status.get("type") or ""
            if cur_status in ("running", "cancelling") and cur_type not in ("upload_batch", "upload_now"):
                tm.request_cancel()
                tm.wait_for_completion(timeout=2.0)
        except Exception:
            pass

        try:
            import activity_service
            activity_service.shutdown_async_writer(timeout=3.0)
        except Exception:
            pass

        self.hide()
        # Explicitly detach & dispose WebView2 widget before quitting so child processes tear down cleanly
        if hasattr(self, "web_view") and self.web_view is not None:
            try:
                if hasattr(self.web_view, "stop"):
                    self.web_view.stop()
                self.web_view.setParent(None)
                self.web_view.deleteLater()
            except Exception:
                pass
            self.web_view = None
            QApplication.processEvents()
        if hasattr(self, "tray_icon") and self.tray_icon:
            self.tray_icon.hide()
            self.tray_icon.deleteLater()
            self.tray_icon = None
            QApplication.processEvents()

        # Stop managed Flask server cleanly and release port
        if self.server_thread:
            self.server_thread.stop()
            self.server_thread.wait(3000)

        # Remove dashboard PID file
        try:
            from app import remove_pid_file
            remove_pid_file()
        except Exception:
            pass

        QApplication.quit()


# =====================================================================
# Main Application Entry Point & Single-Instance Guard
# =====================================================================

def _get_single_instance_keys() -> tuple[str, ...]:
    """Returns active single-instance mutex/pipe keys (custom isolated key or dual DexPort+legacy keys)."""
    custom = os.environ.get("SHORTSUPLOADER_SINGLE_INSTANCE_KEY", "").strip()
    if custom:
        return (custom,)
    return (PRIMARY_SINGLE_INSTANCE_KEY, LEGACY_SINGLE_INSTANCE_KEY)


def try_activate_existing_instance(keys: Optional[tuple[str, ...]] = None, timeout_ms: int = 500) -> bool:
    """Checks any active instance across DexPort/legacy keys and sends ACTIVATE if found."""
    for key in (keys or _get_single_instance_keys()):
        socket_client = QLocalSocket()
        socket_client.connectToServer(key)
        if socket_client.waitForConnected(timeout_ms):
            if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM") != "offscreen" and os.environ.get("SHORTSUPLOADER_HEADLESS_TEST") != "1":
                try:
                    import ctypes
                    ctypes.windll.user32.AllowSetForegroundWindow(-1)
                except Exception:
                    pass
            socket_client.write(b"ACTIVATE\n")
            socket_client.flush()
            socket_client.waitForBytesWritten(timeout_ms)
            socket_client.disconnectFromServer()
            return True
    return False


def main():
    # Set Windows App User Model ID for clean taskbar grouping and icons
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DexPort.Desktop.1")
        except Exception:
            pass

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("DexPort")
    app.setOrganizationName("DexPort")
    app.setWindowIcon(get_app_icon())
    app.setQuitOnLastWindowClosed(True)

    # 1. Single-Instance Check via QLocalServer (checks both DexPort and legacy ShortsUploader)
    instance_keys = _get_single_instance_keys()
    if try_activate_existing_instance(instance_keys):
        print("[SingleInstance] Another instance of DexPort is already running. Activated existing window.")
        sys.exit(0)

    # 1b. Idempotent Windows Run key migration (skipped automatically in isolated test mode)
    migrate_legacy_startup_entry()

    # 2. Start Single-Instance Server(s) so neither DexPort nor legacy ShortsUploader can double-launch
    local_servers: list[QLocalServer] = []
    for key in instance_keys:
        srv = QLocalServer()
        srv.removeServer(key)
        if srv.listen(key):
            local_servers.append(srv)
        else:
            logger.warning(f"Could not listen on single-instance server ({key}): {srv.errorString()}")

    # 3. Create Main Window immediately with native dark startup overlay
    logger.info("[STARTUP_DIAG] app_process_start")
    server_thread = ManagedFlaskServer()
    main_window = ShortsUploaderMainWindow(None, server_thread)
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen" and os.environ.get("SHORTSUPLOADER_HEADLESS_TEST") != "1":
        main_window.show_and_activate()
    else:
        if main_window.isMaximized():
            main_window.showMaximized()
        else:
            main_window.show()
    app.processEvents()

    # Connect single-instance listener(s) to main window activation
    def make_connection_handler(srv_ref: QLocalServer):
        def handle_new_instance():
            client = srv_ref.nextPendingConnection()
            if client:
                if client.bytesAvailable() > 0:
                    on_client_message(client)
                else:
                    client.readyRead.connect(lambda: on_client_message(client))
        return handle_new_instance

    def on_client_message(client):
        msg = client.readAll().data().decode("utf-8", errors="ignore").strip()
        if "ACTIVATE" in msg:
            main_window.show_and_activate()
            QTimer.singleShot(50, main_window.show_and_activate)

    for srv in local_servers:
        srv.newConnection.connect(make_connection_handler(srv))

    server_thread.server_ready.connect(main_window.on_backend_ready)
    server_thread.server_error.connect(main_window.on_backend_error)
    QTimer.singleShot(25, server_thread.start)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
