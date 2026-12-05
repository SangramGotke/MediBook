"""Reliable desktop & offline server launcher for MediBook."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from app.db import APP_HOME

DEFAULT_PORT = 8765


def _is_medibook_running(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=0.8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status == 200 and data.get("mode") == "offline"
    except Exception:
        return False


def _find_open_port(preferred: int = DEFAULT_PORT) -> int:
    for port in (preferred, *range(8766, 8790)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return preferred


def _find_desktop_browser() -> str | None:
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if path and Path(path).exists():
            return str(path)
    return None


def launch_desktop_window(url: str) -> subprocess.Popen | None:
    """Open MediBook in a dedicated standalone desktop window (no browser tabs/URL bar)."""
    browser = _find_desktop_browser()
    if browser:
        profile_dir = APP_HOME / "desktop_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        return subprocess.Popen(
            [
                browser,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1380,880",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    webbrowser.open(url)
    return None


def _wait_until_ready(host: str, port: int, timeout_s: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _is_medibook_running(host, port):
            return True
        time.sleep(0.15)
    return False


def main(default_desktop: bool = True) -> None:
    parser = argparse.ArgumentParser(description="Run MediBook offline desktop application.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Preferred port (default: {DEFAULT_PORT})")
    parser.add_argument("--browser", action="store_true", help="Open in normal browser tab instead of desktop window")
    parser.add_argument("--no-browser", action="store_true", help="Run server only without opening a window")
    args = parser.parse_args()

    # Reuse already-running local MediBook server cleanly
    if _is_medibook_running(args.host, args.port):
        url = f"http://{args.host}:{args.port}"
        if not args.no_browser:
            if args.browser or not default_desktop:
                webbrowser.open(url)
            else:
                launch_desktop_window(url)
        return

    port = _find_open_port(args.port)
    url = f"http://{args.host}:{port}"

    if not args.no_browser:
        def _open_when_ready() -> None:
            if _wait_until_ready(args.host, port):
                if args.browser or not default_desktop:
                    webbrowser.open(url)
                else:
                    launch_desktop_window(url)

        threading.Thread(target=_open_when_ready, daemon=True).start()

    if sys.stdout:
        print(f"MediBook Offline Desktop Server running at {url}")
        print(f"SQLite Database: {APP_HOME / 'data' / 'medibook.db'}")
        print("Press Ctrl+C to stop.")

    from app.main import app as fastapi_app

    uvicorn.run(
        fastapi_app,
        host=args.host,
        port=port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
