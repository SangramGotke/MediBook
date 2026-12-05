"""Windowless desktop entrypoint for MediBook on Windows (pythonw.exe)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Redirect stdout/stderr safely when launched under pythonw.exe (no console)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from run import main

if __name__ == "__main__":
    main(default_desktop=True)
