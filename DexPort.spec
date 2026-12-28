# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller Specification File for DexPort Windows Desktop Application (Stage 12.5).
Produces a standalone 64-bit Windows desktop application: dist/DexPort/DexPort.exe.
"""

import sys
import os
from pathlib import Path
import PySide6
from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

PROJ_DIR = os.path.abspath(SPECPATH)

# Required static assets, design tokens, fonts, templates, and explicit PUBLIC doc allowlist
# Excludes internal docs (INDIAN_DPDP_COMPLIANCE_MATRIX.md, PRODUCTION_DPAPI_MIGRATION_RUNBOOK.md).
_LEGAL_DIR = os.path.join(PROJ_DIR, 'docs', 'legal')
_PUBLIC_LEGAL_DOCS = [
    'PRIVACY_POLICY_DRAFT.md',
    'TERMS_AND_EULA_DRAFT.md',
    'THIRD_PARTY_LICENSES.md',
    'RELEASE_NOTES_RC.md',
    'KNOWN_ISSUES_PUBLIC.md',
    'PUBLIC_OAUTH_SETUP_GUIDE.md',
]
_PREP_LIC_DIR = os.path.join(PROJ_DIR, 'release_prep_rc10', 'LICENSES')
_PREP_NOTICES = os.path.join(PROJ_DIR, 'release_prep_rc10', 'THIRD_PARTY_NOTICES.txt')
datas = [
    (os.path.join(PROJ_DIR, 'templates'), 'templates'),
    (os.path.join(PROJ_DIR, 'icons'), 'icons'),
    (os.path.join(PROJ_DIR, 'static'), 'static'),
    (os.path.join(PROJ_DIR, 'App_Icon.png'), '.'),
] + [
    (os.path.join(_LEGAL_DIR, _doc), os.path.join('docs', 'legal'))
    for _doc in _PUBLIC_LEGAL_DOCS
    if os.path.isfile(os.path.join(_LEGAL_DIR, _doc))
]
if os.path.isfile(_PREP_NOTICES):
    datas.append((_PREP_NOTICES, os.path.join('docs', 'legal')))
if os.path.isdir(_PREP_LIC_DIR):
    datas.append((_PREP_LIC_DIR, 'LICENSES'))

# Include native PySide6 webview plugins (qtwebview_webview2.dll) for Microsoft Edge WebView2
pyside6_dir = Path(PySide6.__file__).resolve().parent
webview_plugins = pyside6_dir / 'plugins' / 'webview'
binaries = []
if webview_plugins.exists():
    for f in webview_plugins.glob('*.dll'):
        binaries.append((str(f), os.path.join('PySide6', 'plugins', 'webview')))

hiddenimports = [
    'jinja2',
    'jinja2.ext',
    'werkzeug',
    'werkzeug.serving',
    'flask',
    'sqlite3',
    'winreg',
    'pydantic',
    'dotenv',
    'python-dotenv',
    'PySide6.QtCore',
    'PySide6.QtGui',
    'PySide6.QtWidgets',
    'PySide6.QtNetwork',
    'PySide6.QtWebView',
    'creators',
    'database',
    'planner_service',
    'analytics_service',
    'thumbnail_service',
    'folder_monitor',
    'media_metadata',
    'logger',
    'youtube_auth',
    'youtube_upload',
    'automation',
    'batch_scheduler',
    'test_gemini',
    'unittest',
    'unittest.mock',
    'pyparsing',
    'pyparsing.testing',
    'googleapiclient',
    'googleapiclient.discovery',
    'googleapiclient.http',
    'google.genai',
    'google.genai.types',
    'httplib2',
    'httplib2.auth',
] + collect_submodules('google.genai')

excludes = [
    'tkinter',
    'pytest',
]

a = Analysis(
    [os.path.join(PROJ_DIR, 'desktop_app.py')],
    pathex=[PROJ_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Exclude unused GPLv3-only Qt Virtual Keyboard plugin/library and unused WebEngine bridge
_EXCLUDED_QT_BINARIES = {
    'qt6virtualkeyboard.dll',
    'qtvirtualkeyboardplugin.dll',
    'qtwebview_webengine.dll',
}
a.binaries = [
    _b for _b in a.binaries
    if os.path.basename(_b[0]).lower() not in _EXCLUDED_QT_BINARIES
]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='DexPort',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(PROJ_DIR, 'static', 'branding', 'vector_compare', 'DexPort_from_svg.ico'),
    version=os.path.join(PROJ_DIR, 'dexport_version_info.txt'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='DexPort',
)
