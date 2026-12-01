# Contributing

Thanks for taking the time to improve Canvas Downloader. This guide covers the
development setup and the expectations for a pull request.

## Development setup

```bash
git clone https://github.com/LSUon/Simple-Canvas-Archiver.git
cd Simple-Canvas-Archiver

python3 -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -e ".[dev]"
playwright install chromium   # only needed for manual login testing
```

The test suite is self-contained: it starts local mock Canvas servers and never
contacts a real institution, so it does not need a Canvas account, cookies, or
the Chromium browser binary.

## Running the checks

```bash
make test     # python -m pytest -q
make lint     # python -m ruff check .
make format   # python -m ruff format .
```

You can also run the suites directly, which prints a summary per suite:

```bash
python test_client.py
python test_cli.py
python test_download.py
python test_engine.py
python test_tui.py
```

CI runs `ruff check .` and `pytest` on every supported Python version, so a
green local run is the quickest way to a green PR.

## Project layout

```
canvas_downloader/
├── __init__.py     version metadata
├── __main__.py     `python -m canvas_downloader`
├── auth.py         Playwright login, cookie harvest, credential storage
├── client.py       canvasapi Requester subclass with cookie auth
├── courses.py      download engine (files, pages, syllabus)
└── downloader.py   CLI commands and the TUI dashboard
downloader.py       compatibility shim for `python downloader.py`
test_*.py           script-style suites, also collected by pytest
```

## Guidelines

- Keep changes consistent with the surrounding code: flat modules, plain
  functions, no new runtime dependencies unless they earn their place.
- Prefer fixing the engine or the reporting over adding a special case in the
  dashboard.
- Every behaviour change needs a test. The suites use mock HTTP responses; add
  cases there instead of relying on a live Canvas instance.
- Sanitize anything that comes from Canvas. File names, page titles, and
  failure reasons are untrusted input.
- Never log, print, or commit cookies, `config.json`, the browser profile, or
  real course content. Use `config.json.example` and obviously fake values in
  tests.

## Commits and pull requests

- Keep commits focused and write a short imperative subject line
  (`Fix duplicate filenames in module walk`).
- Explain *why* in the body when the change is not obvious.
- In the PR description, state what changed, how you tested it, and any
  user-visible behaviour changes.
- Update `README.md` and `CHANGELOG.md` when behaviour, commands, or
  configuration change.
- Do not bump the version; releases are cut separately.

## Reporting bugs and security issues

Use the issue templates for bugs and feature requests. For anything involving
credential handling, cookie scoping, or path traversal, follow
[SECURITY.md](SECURITY.md) and report it privately instead of opening a public
issue.

By participating, you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
