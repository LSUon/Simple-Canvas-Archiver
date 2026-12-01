# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| 1.x     | Yes       |

Security fixes are made on the `main` branch and released as a new patch
version.

## Reporting a vulnerability

Please **do not** open a public issue for a security problem.

Use GitHub's private vulnerability reporting:

1. Go to the repository's **Security** tab.
2. Choose **Report a vulnerability** (GitHub Security Advisories).
3. Describe the issue, the affected version, and how to reproduce it.

If private reporting is unavailable, contact the maintainer
[@LSUon](https://github.com/LSUon) through GitHub and ask for a private channel.
Please include enough detail to reproduce the problem, but never send real
cookies or course content.

You can expect an acknowledgement within a few days. Once a fix is ready, the
advisory and a patched release will be published, and you will be credited
unless you prefer otherwise.

## Scope

This project handles authenticated sessions, so the following are treated as
security issues:

- credential or cookie leakage (logs, error messages, files, git history),
- cookies being sent to a host other than the configured `canvas_host`,
- path traversal or symlink escapes from untrusted Canvas names,
- arbitrary code execution or command injection from Canvas-controlled data,
- dependency or CI configuration that exposes secrets.

## Not security issues

- Canvas returning `403`/`404` for content your account may not read; that is
  reported as a skip by design.
- Rate limiting (`429`) or session expiry; both are handled by backoff and a
  fresh `login`.
- Violating an institution's acceptable-use policy or downloading content you
  are not authorized to access. That is outside this project's scope, and the
  [disclaimer](README.md) applies.

## Handling credentials safely

- Stored credentials live at `~/.config/canvas-downloader/credentials.json`
  (mode `0600`). Run `canvas-downloader logout` to remove them.
- The Playwright profile at `<output_dir>/.browser-profile` may contain SSO
  session material and is kept `0700`. Delete it if you stop using the tool.
- If a cookie is exposed, end the Canvas session from your account settings;
  removing the local file is not enough.
