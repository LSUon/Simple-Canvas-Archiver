"""Allow ``python -m canvas_downloader`` to behave like the console script."""

from .downloader import main

if __name__ == "__main__":
    raise SystemExit(main())
