# Changelog

Every notable change to Fiscus. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
the `VERSION` file. Releases up to 1.9.0 are listed on the
[GitHub releases page](https://github.com/f3nici/fiscus/releases).

## [Unreleased]

### Changed

- The image is published to GitHub's registry, `ghcr.io/f3nici/fiscus`, for
  amd64 and arm64. Docker Hub (`f3nici/fiscus`) still gets the same tags as a
  mirror, so an existing `.env` keeps working.
- Every image is scanned for known vulnerabilities before it is published.
- Branch builds are no longer published; only `main` (as `beta`) and releases.
- Follows the Fenici build standard (`STANDARDS.md`).
