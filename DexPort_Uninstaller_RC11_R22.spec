# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for DexPort-Uninstall.exe (bundles QtWebView WebView2 plugin)."""
import os
from pathlib import Path
import PySide6

PROJ_DIR = os.path.abspath(SPECPATH)
pyside6_dir = Path(PySide6.__file__).resolve().parent
webview_plugins = pyside6_dir / 'plugins' / 'webview'

binaries = []
if webview_plugins.exists():
    for f in webview_plugins.glob('*.dll'):
        if f.name.lower() != 'qtwebview_webengine.dll':
            binaries.append((str(f), os.path.join('PySide6', 'plugins', 'webview')))

_EXCLUDED_QT_BINARIES = {
    'qt6virtualkeyboard.dll',
    'qtvirtualkeyboardplugin.dll',
    'qtwebview_webengine.dll',
}

a = Analysis(
    [os.path.join(PROJ_DIR, 'installer', 'DexPort_Uninstaller_Host_RC11_R22.py')],
    pathex=[PROJ_DIR, os.path.join(PROJ_DIR, 'installer')],
    binaries=binaries,
    datas=[
        (os.path.join(PROJ_DIR, 'installer', 'frontend_refined'), 'frontend_refined'),
    ],
    hiddenimports=[
        'PySide6.QtCore',
        'PySide6.QtGui',
        'PySide6.QtWidgets',
        'PySide6.QtNetwork',
        'PySide6.QtWebView',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['pytest'],
    noarchive=False,
)

a.binaries = [
    b for b in a.binaries
    if os.path.basename(b[0]).lower() not in _EXCLUDED_QT_BINARIES
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='DexPort-Uninstall',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    icon=os.path.join(PROJ_DIR, 'static', 'branding', 'vector_compare', 'DexPort_from_svg.ico'),
)
