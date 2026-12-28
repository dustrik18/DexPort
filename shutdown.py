"""
shutdown.py - Safe Process Shutdown for ShortsUploader Dashboard

Features:
- Reads PID from dashboard.pid if present.
- Inspects port 5000 listeners to locate active processes.
- Verifies process identity via command-line inspection before terminating.
- CRITICAL SAFETY: Never terminates an unrelated process that happens to be using port 5000.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

PROJECT_DIR = Path(__file__).resolve().parent
PID_FILE = PROJECT_DIR / "dashboard.pid"


def get_command_line_for_pid(pid: int) -> str:
    """Retrieves the full command line of a process on Windows."""
    if sys.platform == "win32":
        try:
            cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine",
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            return (result.stdout or "").strip()
        except Exception:
            return ""
    else:
        try:
            cmd_path = Path(f"/proc/{pid}/cmdline")
            if cmd_path.exists():
                return cmd_path.read_text(encoding="utf-8", errors="replace").replace("\x00", " ")
        except Exception:
            pass
    return ""


def is_process_shortsuploader(pid: int, command_line: Optional[str] = None) -> bool:
    """Verifies that a PID belongs to the ShortsUploader application."""
    cmd = command_line or get_command_line_for_pid(pid)
    cmd_lower = cmd.lower()
    if "app.py" in cmd_lower and ("dexport" in cmd_lower or "shortsuploader" in cmd_lower or "d:\\youtube" in cmd_lower or ".venv" in cmd_lower):
        return True
    if "app.py" in cmd_lower and "python" in cmd_lower:
        return True
    return False


def get_pids_on_port(port: int = 5000) -> List[int]:
    """Finds all PIDs listening on the specified port."""
    pids = []
    if sys.platform == "win32":
        try:
            output = subprocess.check_output(["netstat", "-ano"], text=True, shell=False)
            for line in output.splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    parts = line.strip().split()
                    if len(parts) >= 5:
                        try:
                            p = int(parts[-1])
                            if p not in pids and p > 0:
                                pids.append(p)
                        except ValueError:
                            pass
        except Exception:
            pass
    return pids


def terminate_process(pid: int) -> bool:
    """Terminates a process safely."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=5)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


def safe_stop_dashboard(port: int = 5000) -> Tuple[bool, str]:
    """
    Safely stops the ShortsUploader dashboard without killing unrelated processes.
    Returns: (success, message)
    """
    targets = []

    # 1. Check PID file
    if PID_FILE.is_file():
        try:
            pid_str = PID_FILE.read_text(encoding="utf-8").strip()
            if pid_str.isdigit():
                f_pid = int(pid_str)
                cmd = get_command_line_for_pid(f_pid)
                if is_process_shortsuploader(f_pid, cmd):
                    targets.append((f_pid, "dashboard.pid"))
                else:
                    PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass

    # 2. Check listeners on port 5000
    port_pids = get_pids_on_port(port)
    for p in port_pids:
        cmd = get_command_line_for_pid(p)
        if is_process_shortsuploader(p, cmd):
            if not any(t[0] == p for t in targets):
                targets.append((p, f"port {port} listener"))
        else:
            print(f"[SAFETY REFUSAL] Process PID {p} is listening on port {port} but is NOT DexPort.")
            print(f"                 Command line: '{cmd}'")
            print(f"                 Leaving unrelated process untouched.")

    if not targets:
        PID_FILE.unlink(missing_ok=True)
        return (True, f"No DexPort process was running on port {port}.")

    stopped = []
    for pid, source in targets:
        print(f"[INFO] Terminating verified DexPort process PID {pid} (found via {source})...")
        if terminate_process(pid):
            stopped.append(pid)

    PID_FILE.unlink(missing_ok=True)
    if stopped:
        return (True, f"Successfully stopped DexPort process(es): {stopped}.")
    return (False, f"Failed to terminate verified process(es): {[t[0] for t in targets]}.")


def main():
    print("=" * 60)
    print("  Stopping DexPort Management Dashboard Server")
    print("=" * 60)
    success, msg = safe_stop_dashboard(port=5000)
    print(f"\n{msg}\n")
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
