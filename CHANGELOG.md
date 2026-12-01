# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.0] - 2026-12-01

First public release.

### Added

- Cookie-based authentication through a real Chromium browser, supporting SSO
  and interactive MFA without storing the account password.
- Archiving of course files, pages (`Pages/*.html`), and `Syllabus.txt` while
  preserving Canvas's folder hierarchy.
- A live TUI dashboard with a course-progress bar, running totals, throughput,
  a latest-course line, and a failure tail, plus a plain non-TTY fallback.
- Parallel downloads with `Retry-After`-aware 429 backoff, per-request
  timeouts, and atomic `.part` to `os.replace` writes.
- Primary files-index discovery, with a module-walk fallback (page-embedded
  files and directly attached module files) when the index is blocked.
- Single-course mode, `--verbose` detail for `download`/`course`/`tui`, and
  documented exit codes.
- Installable package with a `canvas-downloader` console command, plus a
  `python downloader.py` compatibility shim.

### Changed

- Replaced the old tqdm multi-bar rendering, which always showed 100% and
  clobbered the totals line, with the custom ANSI dashboard.
- Bare Canvas hosts are normalized to `https://`; `concurrency` is clamped to
  1-15.

### Fixed

- `verbose` was passed positionally into `max_attempts`, causing downloads to
  fail after "False attempts".
- Files with colliding names in the same folder could race on one `.part` file
  and silently overwrite each other; the second copy now gets a ` (2)` suffix.
- Non-transient 4xx responses (for example an expired-session `401`) were
  retried five times with backoff; they now skip once with a note.
- Placeholder pages for unavailable page bodies were counted as downloads;
  they are now reported as skips.
- Over-long file and folder names could exceed the filesystem's 255-byte
  component limit; names are now capped with a stable hash.
- `config.json`, which contains a real host and username, was tracked in git;
  it is now ignored, along with the Playwright profile and scratch files.

### Security

- Credential directory and file permissions are enforced (`0700`/`0600`), and
  the persistent browser profile is kept `0700`.
- Cookies are scoped to the exact configured host and marked `Secure` for HTTPS.
- The published git history was scrubbed of a real Canvas host and username.
