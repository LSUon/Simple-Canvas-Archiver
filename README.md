# Canvas Downloader (Linux)

A terminal-based archiver for **all** of your Canvas courses on Arch Linux. It
authenticates with your existing Canvas **login (session cookie)** — no Canvas
API token required — which matters because your institution authenticates via
**SSO (SAML/Entra/Shibboleth) with interactive MFA**.

The upstream [BrkBuilds/Canvas-Downloader](https://github.com/BrkBuilds/Canvas-Downloader)
is a Windows/macOS GUI app and cannot run as a headless script, so this is a
purpose-built Python CLI.

## What it downloads

For **every** enrolled course, preserving Canvas's original folder structure:

- **Files** — teacher-uploaded files (PDFs, docs, images, videos, zips)
- **Pages** — course page bodies saved as `Pages/*.html`
- **Syllabus** — saved as `Syllabus.txt`

## Prerequisites

```bash
# Python 3.8+ (Arch ships one). Create a venv:
python3 -m venv .venv
. .venv/bin/activate

# Install Python dependencies
pip install -r requirements.txt

# Install the Chromium binary used for the interactive SSO/MFA login
playwright install chromium
```

> If you ever run the login on a truly headless server (no display), install
> Xvfb (`sudo pacman -S xorg-server-xvfb`) so the browser window has a display
> to render on.

## Configure

Copy the example and edit it:

```bash
cp config.json.example config.json
```

`config.json`:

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

`config.json` is git-ignored: it contains your host and username and should
never be committed.

| Field | Meaning |
|-------|---------|
| `canvas_host` | Your Canvas base URL (a bare host is accepted and gets `https://`) |
| `username` | Your SSO username (stored with the cookie for reference) |
| `output_dir` | Where the archive is written (~ is expanded) |
| `download_files/pages/syllabus` | Toggle each content type |
| `skip_images` | Skip image files (diagrams, screenshots) instead of archiving them |
| `concurrency` | Parallel download workers (capped at 15) |
| `browser_headless` | `false` = show a browser window for SSO/MFA; `true` = fully headless (needs a display / Xvfb) |
| `login_timeout` | Seconds to wait for the user to finish SSO + MFA (default 600) |
| `connect_timeout` / `read_timeout` | Per-request connect/read timeouts in seconds |
| `max_backoff` | Upper bound on 429 retry delays in seconds |

## Usage

```bash
python downloader.py login      # open a browser, log in via SSO + MFA, save cookies
python downloader.py verify     # check the saved session is still valid
python downloader.py list       # list your enrolled courses
python downloader.py course <course_id>   # archive a single course by ID (useful for testing)
python downloader.py download   # archive everything (plain line output)
python downloader.py download -v  # ...also show per-file skip/failure detail
python downloader.py tui        # archive everything with a live progress dashboard
python downloader.py tui -v     # ...also show per-file skip/failure detail
python downloader.py logout     # clear stored credentials
```

### TUI mode

`tui` keeps a dashboard pinned in place instead of scrolling a line per file:

- a course-progress bar with elapsed time (the only honest denominator known up
  front is the number of courses — per-course progress is shown as a spinner
  plus live file/page/skip/fail counts rather than a fake percentage),
- running totals and throughput,
- the most recently updated course,
- a rolling tail of the latest failures, with a bounded failure list printed
  once at the end (rerun with `--verbose` for per-file detail).

When stdout is not a TTY (piped to a file or CI), `tui` automatically switches
to plain, ANSI-free line output. Colors are disabled on `TERM=dumb` or when
`NO_COLOR` is set. Ctrl-C stops the run, leaves already-downloaded files intact,
and prints a partial summary.

Example archive layout:

```
canvas-archive/
├── Introduction to CS/
│   ├── Syllabus.txt
│   ├── Pages/
│   │   ├── lecture-1.html
│   └── files/
│       ├── syllabus.pdf
│       └── problem-sets/
│           └── ps1.pdf
└── ...
```

## How it works

1. **Auth** (`auth.py`): a Playwright Chromium context drives the IdP login, the
   user completes SSO + MFA in the window, and the Canvas session cookie
   (`canvas_session` on hosted Canvas, `_normandy_session` on many self-hosted
   instances) is harvested, verified against `/api/v1/users/self`, and persisted
   to `~/.config/canvas-downloader/credentials.json` (file mode `0600`). The SSO
   password is never stored.
2. **Client** (`client.py`): a `canvasapi` `Requester` subclass disables the
   bearer-token header and injects the cookies, so data calls authenticate like
   a browser on custom and hosted Canvas hosts alike.
3. **Engine** (`courses.py`): parallel downloads with 429 backoff, atomic
   `.part` → `os.replace` writes, per-request timeouts, and honest skips for
   files you may not be permitted to read. Files come from the course files
   index first; when that endpoint is blocked for student accounts it falls
   back to walking module pages and following the embedded file links.

## Security

- Only Canvas **session cookies** are stored, never your SSO password.
- Cookies are scoped to the exact host in `canvas_host` and only sent there;
  identity-provider and third-party cookies are not harvested.
- Stored credentials are bound to that host: changing `canvas_host` requires a
  fresh `login` rather than silently sending the old cookie to a new host.
- The credential file is created with restrictive permissions (`0600`), and
  the persistent browser profile that holds SSO session material is kept
  private (`0700`).
- `config.json` is git-ignored so your Canvas host/username is not committed.

## Notes / limitations

- Session cookies expire; run `python downloader.py login` again when `verify`
  reports an invalid session.
- Very large courses will take a while; increase `concurrency` carefully —
  Canvas throttles aggressively.
