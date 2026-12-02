# Canvas Downloader

Archive **all** of your Canvas courses from the command line: files, pages, and
syllabi, with the original folder structure preserved.

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)
[![Tests](https://github.com/LSUon/Simple-Canvas-Archiver/actions/workflows/ci.yml/badge.svg)](https://github.com/LSUon/Simple-Canvas-Archiver/actions/workflows/ci.yml)

It authenticates with your existing Canvas **browser session**, so no API token
is required. That matters when your institution signs in through SSO
(SAML/Entra/Shibboleth) with interactive MFA, where token creation is disabled.

> **Disclaimer:** this is an unofficial tool. It is not affiliated with
> Instructure or any institution. Use it only for accounts and content you are
> authorized to access, and respect your institution's acceptable-use policy
> and the copyright of course materials.

## Why this exists

Most Canvas archivers assume API-token auth. Many universities disable personal
access tokens and force SSO with MFA instead. This tool drives a real Chromium
window through your institution's login, harvests only the resulting Canvas
session cookie, and uses that for both the API and file downloads.

## GenAI Use Disclosure

A local large language model was used extensively to assist the speedy creation of this project, specifically Ornith 1.5 35B. 

## Features

- **Session-cookie auth** through a real browser, with interactive SSO + MFA.
  Your password is never stored.
- **Complete course archive** - files, pages (`Pages/*.html`), and
  `Syllabus.txt`, keeping Canvas's folder hierarchy.
- **Live TUI dashboard** (`tui`) with a course-progress bar, running totals,
  throughput, and a failure tail. Falls back to plain lines when piped.
- **Parallel downloads** with `Retry-After`-aware 429 backoff, per-request
  timeouts, and atomic `.part` writes.
- **Honest reporting** - auth-gated links, skipped images, and unavailable
  pages are counted as skips, not silently dropped or called successes.
- **Single-course mode** for testing before a full archive.
- **Cross-platform** Python package (Linux, macOS, Windows).

## Requirements

- Python **3.10+**
- The Playwright Chromium browser (installed separately, see below)
- A display for the interactive login. On a headless Linux box, use
  [Xvfb](https://www.x.org/releases/X11R7.7/doc/man/man1/Xvfb.1.xhtml); macOS
  and Windows desktops already have one.

## Install

```bash
git clone https://github.com/LSUon/Simple-Canvas-Archiver.git
cd Simple-Canvas-Archiver

python3 -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install .                  # or `pip install -e ".[dev]"` for development
playwright install chromium
```

This installs the `canvas-downloader` command. You can also run the checkout
directly as `python downloader.py` or `python -m canvas_downloader`; both are
equivalent.

## Configure

```bash
cp config.json.example config.json
```

Edit `config.json`:

```json
{
  "canvas_host": "https://canvas.your-university.example",
  "username": "your-sso-username",
  "output_dir": "~/canvas-archive",
  "download_files": true,
  "download_pages": true,
  "download_syllabus": true,
  "skip_images": false,
  "concurrency": 5,
  "browser_headless": false,
  "login_timeout": 600,
  "connect_timeout": 15.0,
  "read_timeout": 60.0,
  "max_backoff": 120.0
}
```

`config.json` is git-ignored. It contains your host and username, so never
commit it. A bare host (`canvas.example.edu`) is accepted; `https://` is added
automatically.

| Field | Meaning |
|-------|---------|
| `canvas_host` | Your Canvas base URL |
| `username` | Your SSO username (stored with the cookie for reference) |
| `output_dir` | Where the archive is written (`~` is expanded) |
| `download_files` / `download_pages` / `download_syllabus` | Toggle each content type |
| `skip_images` | Skip image files instead of archiving them |
| `concurrency` | Parallel download workers (clamped to 1-15) |
| `browser_headless` | `false` shows the login window; `true` runs headless (needs a display on Linux) |
| `login_timeout` | Seconds to wait for you to finish SSO + MFA (default 600) |
| `connect_timeout` / `read_timeout` | Per-request connect/read timeouts in seconds |
| `max_backoff` | Upper bound on 429 retry delays in seconds |

## Usage

```bash
canvas-downloader login                  # open a browser, sign in via SSO + MFA
canvas-downloader verify                 # check the saved session is still valid
canvas-downloader list                   # list enrolled courses
canvas-downloader course <course_id>     # archive one course (great for testing)
canvas-downloader download               # archive everything, plain line output
canvas-downloader download --verbose     # ...plus per-file skip/failure detail
canvas-downloader tui                    # archive everything with the live dashboard
canvas-downloader logout                 # clear stored credentials
```

If you prefer not to install the package, substitute
`python downloader.py` for `canvas-downloader`.

**Exit codes:** `0` success, `1` completed with failures (the archive may be
incomplete), `2` configuration error, `130` interrupted with Ctrl-C.

### TUI mode

`tui` keeps a dashboard pinned in place instead of scrolling a line per file:

- a course-progress bar with elapsed time (completed courses are the only
  denominator known up front; per-course progress is a spinner plus live
  file/page/skip/fail counts rather than a fake percentage),
- running totals and throughput,
- the most recently updated course,
- a rolling failure tail, plus a bounded failure list at the end
  (`--verbose` adds per-file notes).

When stdout is not a TTY, `tui` switches to plain, ANSI-free lines. Colors are
disabled with `NO_COLOR` or `TERM=dumb`. Ctrl-C stops cleanly, keeps completed
files, and prints a partial summary.

## Archive layout

```
canvas-archive/
├── Introduction to CS/
│   ├── Syllabus.txt
│   ├── Pages/
│   │   ├── lecture-1.html
│   │   └── grading.html
│   └── week1/
│       ├── syllabus.pdf
│       └── notes/
│           └── notes.zip
└── ...
```

File and folder names are sanitized and length-capped so untrusted Canvas
content cannot escape the output directory or break the filesystem.

## How it works

1. **Auth** (`canvas_downloader/auth.py`): a Playwright Chromium context opens
   your Canvas host, you complete SSO + MFA in the window, and the Canvas
   session cookie (`canvas_session`, or `_normandy_session` on many self-hosted
   instances) is harvested, verified against `/api/v1/users/self`, and stored
   at `~/.config/canvas-downloader/credentials.json` with mode `0600`.
2. **Client** (`canvas_downloader/client.py`): a `canvasapi` `Requester`
   subclass disables the bearer-token header and injects the cookies, so API
   calls authenticate like a browser on hosted and custom domains alike.
3. **Engine** (`canvas_downloader/courses.py`): parallel downloads with 429
   backoff, atomic `.part` to `os.replace` writes, per-request timeouts, and
   honest skips for content you may not be permitted to read. Files come from
   the course files index first; when that endpoint is blocked for student
   accounts it walks module pages and module file items instead.

## Security and privacy

- Only Canvas **session cookies** are stored, never your SSO password.
- Cookies are scoped to the exact host in `canvas_host`; identity-provider and
  third-party cookies are not harvested or sent.
- Stored credentials are bound to that host, so changing `canvas_host`
  requires a fresh `login` instead of sending the old cookie elsewhere.
- The credential file is `0600` and the persistent browser profile (which can
  hold SSO session material) is kept `0700`.
- `config.json`, the browser profile, and credentials are all git-ignored.
- If a machine is lost or shared, run `canvas-downloader logout` and end the
  Canvas session from your account settings.

Found a security issue? Please read [SECURITY.md](SECURITY.md) instead of
opening a public issue.

## Limitations and acceptable use

- Session cookies expire. When `verify` reports an invalid session, run
  `login` again.
- Canvas throttles aggressively. Raise `concurrency` slowly, and expect very
  large courses to take a while.
- Some courses expose files only through pages or external links; those are
  skipped and reported rather than guessed at.
- Downloading course material does not change its copyright or your
  institution's rules. Keep archives private unless you have permission to
  share them.

## Development

```bash
git clone https://github.com/LSUon/Simple-Canvas-Archiver.git
cd Simple-Canvas-Archiver
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"

make test     # pytest
make lint     # ruff
make format   # ruff format
make build    # sdist + wheel
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full workflow. Changes are
listed in [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE) © 2026 Liam S
