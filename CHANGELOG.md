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
- An edit saved from a page loaded before a change on another device is
  refused with "This changed on another device, reload to see it", for
  accounts, bills, buckets, pay schedules and loans, so it no longer undoes
  the other change.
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
- Text too long for its field is refused with a plain message instead of
  being cut short.
- Each account, bucket, budget group, pay schedule, loan and scenario has a
  name of its own, ignoring case: a second one by the same name is refused
  with "You already have ... with that name". Names that already clash are
  kept, the later ones numbered " (2)", " (3)" (migration 0043).
- `TZ` sets the time zone when `FISCUS_TIMEZONE` is not set.
- The budget no longer shows the Months ahead card. A month still to come
  keeps Free at month end in place of Free in accounts now.
- Lowest, for a month to come, is the least Free to spend is in the month,
  counting its whole budget coming off as it starts, not what the accounts
  hold.

### Fixed

- The calendar's Today button stays on one line on a phone, instead of
  wrapping a letter to a line beside the month's name.
- The calendar's Week, Day and Agenda buttons have their dividers again.
- A bucket topped up from a budget month still to come now lets that money
  be taken out straight away, as its Holds says. Money put in by hand for a
  later day counts from that day everywhere, not only when taking out.
- A double click on Save saves once: buttons are off while a save runs.
- A form sent back with an error, and the error page, now show; before, the
  page stayed as it was with no message.
- A save with the connection gone says so and keeps what was typed, with
  Reload, instead of leaving for the offline screen.
- Passkey and session dates in Settings, and a setup link's expiry, are in
  Fiscus's time zone, not UTC.
- The forecast chart showed each day one day early in a browser west of
  Greenwich.
- Long names and notes wrap instead of widening the page, and names in
  Arabic or Hebrew show in their own direction.
