# Changelog

Every notable change to Fiscus. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
the `VERSION` file. Releases up to 1.9.0 are listed on the
[GitHub releases page](https://github.com/f3nici/fiscus/releases).

## [Unreleased]

### Added

- Auto, Light or Dark in Settings, kept for you on every device. Auto follows
  the device, as before.
- An optional password beside passkeys, with an optional authenticator app
  code (and ten recovery codes) after it. Nobody has a password until they set
  one in Settings, so passkeys alone work as before.
- `python -m fiscus.cli reset-password <username>` sets a new password from
  the server.
- Screenshots of the sign-in page and the main screens, light and dark, phone
  and desktop, made by CI on every pull request
  (`scripts/screenshots.py --review`).

### Changed

- The image is published to GitHub's registry, `ghcr.io/f3nici/fiscus`, for
  amd64 and arm64. Docker Hub (`f3nici/fiscus`) still gets the same tags as a
  mirror, so an existing `.env` keeps working.
- Every image is scanned for known vulnerabilities before it is published.
- Branch builds are no longer published; only `main` (as `beta`) and releases.
- Follows the Fenici build standard (`STANDARDS.md`).
- The README's screenshots are taken again with the current look, and show the
  sign-in page. CI takes the README's set on every pull request too.
