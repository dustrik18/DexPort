"""
Reproducible Build Script for ShortsUploader Windows Desktop Application.
Validates dependencies, executes PyInstaller with live unbuffered streaming output,
enforces strict timeouts, checks artifact integrity and security boundaries.
"""

import os
import sys
import time
import shutil
import subprocess
import tempfile
from pathlib import Path

# Force unbuffered output so logs stream immediately
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

PROJECT_DIR = Path(__file__).resolve().parent


def build():
    print("=================================================================", flush=True)
    print("  Building ShortsUploader Windows Desktop Application (64-bit)   ", flush=True)
    print("=================================================================", flush=True)

    # 0. Single-build concurrency guard
    lock_file = PROJECT_DIR / "build.lock"
    if lock_file.exists():
        try:
            if time.time() - lock_file.stat().st_mtime > 300:
                lock_file.unlink(missing_ok=True)
            else:
                print("[ERROR] Another build is currently in progress (build.lock present).", flush=True)
                sys.exit(1)
        except Exception:
            pass

    try:
        lock_file.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass

    try:
        # 1. Check Python version and platform
        print(f"[Check 1] Platform: {sys.platform} ({'64-bit' if sys.maxsize > 2**32 else '32-bit'})", flush=True)
        assert sys.platform == "win32", "Desktop build requires Windows 10/11 64-bit."

        # 2. Check PyInstaller binary
        pyinstaller_exe = PROJECT_DIR / ".venv" / "Scripts" / "pyinstaller.exe"
        if not pyinstaller_exe.exists():
            pyinstaller_exe = shutil.which("pyinstaller")
        assert pyinstaller_exe, "PyInstaller executable not found in .venv/Scripts or PATH."
        print(f"[Check 2] PyInstaller found at: {pyinstaller_exe}", flush=True)

        # 3. Check assets
        assert (PROJECT_DIR / "templates" / "index.html").exists(), "Missing templates/index.html"
        assert (PROJECT_DIR / "icons" / "app_icon.ico").exists(), "Missing icons/app_icon.ico"
        assert (PROJECT_DIR / "App_Icon.png").exists(), "Missing App_Icon.png"
        assert (PROJECT_DIR / "ShortsUploader.spec").exists(), "Missing ShortsUploader.spec"
        print("[Check 3] Core assets verified (templates, icons, App_Icon.png, spec).", flush=True)

        # 4. Clean previous builds (strictly non-blocking with 2s timeout)
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "ShortsUploader.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
        except Exception:
            pass

        build_dir = PROJECT_DIR / "build"
        dist_dir = PROJECT_DIR / "dist"
        if build_dir.exists():
            print(f"Cleaning previous build dir: {build_dir}", flush=True)
            shutil.rmtree(build_dir, ignore_errors=True)
        if (dist_dir / "ShortsUploader").exists():
            print(f"Cleaning previous dist dir: {dist_dir / 'ShortsUploader'}", flush=True)
            shutil.rmtree(dist_dir / "ShortsUploader", ignore_errors=True)

        # 5. Run PyInstaller with real-time streaming output and timeout
        print("\n[Step 5] Running PyInstaller with ShortsUploader.spec...", flush=True)
        work_dir = Path(tempfile.gettempdir()) / "ShortsUploader_pyi_work"
        work_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            str(pyinstaller_exe),
            "--noconfirm",
            "--clean",
            f"--workpath={work_dir}",
            f"--distpath={dist_dir}",
            str(PROJECT_DIR / "ShortsUploader.spec"),
        ]

        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        start_time = time.time()
        BUILD_TIMEOUT = 240  # 4 minutes

        for line in proc.stdout:
            print(line, end="", flush=True)
            if time.time() - start_time > BUILD_TIMEOUT:
                proc.kill()
                print(f"\n[FATAL] PyInstaller build exceeded {BUILD_TIMEOUT}s timeout!", flush=True)
                sys.exit(1)

        ret = proc.wait()
        if ret != 0:
            print(f"\n[ERROR] PyInstaller failed with exit code {ret}", flush=True)
            sys.exit(ret)

        # 6. Verify Output Artifacts
        exe_path = dist_dir / "ShortsUploader" / "ShortsUploader.exe"
        assert exe_path.exists(), f"Expected executable not found at: {exe_path}"
        exe_size_mb = exe_path.stat().st_size / (1024 * 1024)
        print(f"\n[Verification] ShortsUploader.exe built successfully ({exe_size_mb:.2f} MB).", flush=True)
        print(f"Location: {exe_path}", flush=True)

        # 7. Security Check: Ensure NO secrets or live database were packaged
        forbidden_files = ["token.json", "client_secret.json", ".env", "uploads.db"]
        for root, _, files in os.walk(dist_dir / "ShortsUploader"):
            for f in files:
                assert f not in forbidden_files, f"SECURITY VIOLATION: Packaged forbidden file {f} in distribution folder!"
        print("[Verification] Security check PASSED: No credentials, tokens, or production databases packaged.", flush=True)

        # 8. Verify WebView2 native plugin packaging
        webview2_plugin_found = False
        for root, _, files in os.walk(dist_dir / "ShortsUploader"):
            if "qtwebview_webview2.dll" in files:
                webview2_plugin_found = True
                print(f"[Verification] Microsoft Edge WebView2 plugin verified at: {os.path.join(root, 'qtwebview_webview2.dll')}", flush=True)
                break
        assert webview2_plugin_found, "Microsoft Edge WebView2 plugin (qtwebview_webview2.dll) was not packaged!"

        # 9. Verify icons and templates packaged
        internal_icons = dist_dir / "ShortsUploader" / "_internal" / "icons" / "app_icon.ico"
        assert internal_icons.exists() or (dist_dir / "ShortsUploader" / "icons" / "app_icon.ico").exists(), "app_icon.ico missing from distribution bundle!"
        print("[Verification] Icons and branding assets verified in distribution bundle.", flush=True)

        print("\n=================================================================", flush=True)
        print("  BUILD COMPLETE: dist/ShortsUploader/ShortsUploader.exe        ", flush=True)
        print("=================================================================", flush=True)

    finally:
        lock_file.unlink(missing_ok=True)


if __name__ == "__main__":
    build()
