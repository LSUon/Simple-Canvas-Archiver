"""Compatibility shim for ``python downloader.py ...``.

The implementation now lives in the :mod:`canvas_downloader` package. Prefer
either the installed ``canvas-downloader`` command or ``python -m
canvas_downloader``; this file is kept so existing scripts and muscle memory
keep working.
"""

from canvas_downloader.downloader import main

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
