"""Instant-start desktop & offline server launcher for MediBook (<0.3s cold startup)."""

from __future__ import annotations

import argparse
import http.client
import json
import shutil
import socket
import subprocess
import sys
import webbrowser
from pathlib import Path

from app.db import APP_HOME
from app.server import MediBookHTTPServer

DEFAULT_PORT = 8765


def _is_port_free(host: str, port: int) -> bool:
    """Check port availability via instant bind() (~0.1ms) instead of slow connect_ex()."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def _is_medibook_running(host: str, port: int) -> bool:
    """Check if MediBook is already listening on host:port via direct loopback HTTP."""
    if _is_port_free(host, port):
        return False
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=0.4)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        if resp.status != 200:
            return False
        data = json.loads(resp.read().decode("utf-8"))
        return data.get("mode") == "offline"
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


def _find_open_port(host: str, preferred: int = DEFAULT_PORT) -> int:
    for port in (preferred, *range(8766, 8790)):
        if _is_port_free(host, port):
            return port
    return preferred


def _find_desktop_browser() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge"),
        shutil.which("chrome"),
    ]
    for path in candidates:
        if path and Path(path).exists():
            return str(path)
    return None


def launch_desktop_window(url: str) -> subprocess.Popen | None:
    """Open MediBook immediately in a standalone desktop app window."""
    browser = _find_desktop_browser()
    if browser:
        return subprocess.Popen(
            [
                browser,
                f"--app={url}",
                "--window-size=1380,880",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    webbrowser.open(url)
    return None


def main(default_desktop: bool = True) -> None:
    parser = argparse.ArgumentParser(description="Run MediBook offline desktop application.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Preferred port (default: {DEFAULT_PORT})")
    parser.add_argument("--browser", action="store_true", help="Open in normal browser tab instead of desktop window")
    parser.add_argument("--no-browser", action="store_true", help="Run server only without opening a window")
    args = parser.parse_args()

    # Reuse already-running local MediBook server instantly
    if _is_medibook_running(args.host, args.port):
        url = f"http://{args.host}:{args.port}"
        if not args.no_browser:
            if args.browser or not default_desktop:
                webbrowser.open(url)
            else:
                launch_desktop_window(url)
        return

    port = _find_open_port(args.host, args.port)
    url = f"http://{args.host}:{port}"

    # Bind socket immediately (~0.2s) before opening desktop window
    server = MediBookHTTPServer((args.host, port))

    if not args.no_browser:
        if args.browser or not default_desktop:
            webbrowser.open(url)
        else:
            launch_desktop_window(url)

    if sys.stdout:
        print(f"MediBook Offline Desktop Server running at {url}")
        print(f"SQLite Database: {APP_HOME / 'data' / 'medibook.db'}")
        print("Press Ctrl+C to stop.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
