# Security policy

## Reporting a vulnerability

If you have discovered a security vulnerability in `LSUon/Simple-Canvas-Archiver`, please report it privately. Do not file a public issue.

**Primary channel (GitHub security advisory):**

Open a [new security advisory](https://github.com/LSUon/Simple-Canvas-Archiver/security/advisories/new) on this repository. Security advisories are visible only to project members. Include:

- A description of the vulnerability.
- The project version (commit SHA or release tag) where you observed it.
- Reproduction steps, ideally as a minimal failing case.
- The impact you assess (data disclosure, integrity, availability, etc.) and a proposed CVSS v3.1 score if you have one.
- Your preferred attribution if and when we disclose publicly.

**Backup channel:**

If for some reason a security advisory cannot be created, email the maintainer (`@LSUon`) directly. The maintainer creates the security advisory on your behalf and credits you as the reporter.

## What to expect

- **Acknowledgement: in 5 business days.** You receive a reply confirming receipt and a tracking handle (the security advisory number).
- **Triage and assessment: in 10 business days.** The maintainer assesses impact and severity, asks any clarifying questions, and confirms the disclosure timeline.
- **Fix and disclosure: in 90 days of acknowledgement.** A fix lands on `main`, a release tag is cut, and the issue is made public (or a CVE is filed, where applicable). Coordinated disclosure with you is the default; we do not publicly disclose before discussing timing.
- If a fix requires longer than 90 days (architectural change, upstream dependency), we reach out before day 90 to discuss an extended timeline.

## Severity rubric

The maintainer scores each report against CVSS v3.1. The general response posture by severity:

| CVSS score | Severity | Posture |
|---|---|---|
| 9.0-10.0 | Critical | Hotfix release on a private branch; coordinated disclosure in 7 days of fix availability. |
| 7.0-8.9 | High | Patch release in 30 days; disclosure in 60 days. |
| 4.0-6.9 | Medium | Fix in the next scheduled minor release in 60 days. |
| 0.1-3.9 | Low | Fix in the next minor release; disclosure with the release notes. |

## Scope

In scope:

- Code in this repository.
- Templates or configuration whose adoption could create a security issue in a downstream consumer.
- Conformance assertions whose failure mode could mask a security issue.

Out of scope:

- Vulnerabilities in the hosting platform (GitHub) rather than in this project's own code.
- Vulnerabilities in third-party dependencies that have not been forked or modified here (report upstream).
- Vulnerabilities in projects that adopt this template; report those to that project's own maintainer per its `SECURITY.md`.

## After fix

- The security advisory becomes public.
- The relevant CHANGELOG entry includes a `Changelog: security` trailer per the `changelog` standard.
- If a CVE was assigned, it is referenced in the release notes.
- The reporter is acknowledged by name or handle, as preferred.

## Defense-in-depth

For broader GitHub security guidance, refer to the [GitHub Security guide](https://github.com/security).
