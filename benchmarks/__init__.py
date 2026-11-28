"""Benchmarks for the Voice Assistant With Eyes (tests only, kept OUT of the live server).

They reuse the server's own code (vision, assistant, enhancement...), so what is measured is
exactly what runs live. That code is the `app` package in server/: this file puts server/ on
Python's import path, so `from app import vision` works from here.

Run everything from the repository root with the server's virtual environment, e.g.
    server\\.venv\\Scripts\\python -m benchmarks.cli objects
See benchmarks/README.md.
"""
import sys
from pathlib import Path

BENCHMARKS_DIR = Path(__file__).resolve().parent
SERVER_DIR = BENCHMARKS_DIR.parent / "server"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
