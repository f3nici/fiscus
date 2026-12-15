# 6. Security

## Authentication

- **Passkeys** through py_webauthn. Registration asks for a discoverable
  credential (`residentKey: required`), and registration and sign-in require
  user verification (D60): a face, fingerprint, PIN or screen lock.
  Sign-in offers usernameless (conditional autofill and a button) and
  username-first. An unknown username gets one passkey id, the same each time
  it is asked: it is made from the name and a key kept in `app_state`, not
  drawn afresh. A known username lists each of its passkeys with the
  transports it gave, so one with several, or with a security key, can
  still be told apart. The name alone signs nobody in.
- **Challenges** are stored server-side by an opaque handle, last five minutes
  and are deleted on first use, success or not.
- **Origin**: passkeys are refused (503) unless `FISCUS_ORIGIN` is HTTPS or
  localhost. The verifier checks origin and RP ID on every ceremony.
- **Setup links** (bootstrap, recovery): 32 random bytes, only the SHA-256
  stored, single use, expire (`FISCUS_SETUP_LINK_HOURS`, bootstrap
  `FISCUS_BOOTSTRAP_HOURS`), revoked by a newer link for the same person. The
  bootstrap link exists only while there are no users and is replaced on each
  restart. Since D52 nothing in the app issues one: bootstrap prints itself,
  and recovery is the CLI.
- **Password, optional** (D94, superseding the password half of D52): set in
  Settings, hashed with scrypt (n = 2^15, r = 8, p = 1, 16-byte salt, the
  cost stored in the hash and rehashed at sign-in when it rises). Nobody has
  one until they set it. An unknown name, a person with no password and a
  wrong password take the same hash work and get the same answer. Sign-in is
  rate limited by IP and by username, and audited when it fails. A password
  sign-in is not a passkey for D90. Setting, changing or removing it asks
  for Confirm it is you, and signs out every other device.
- **Authenticator code**, optional after a password (TOTP, RFC 6238: SHA-1,
  six digits, 30 seconds, one step either side, `hmac` only). The step after
  a right password is an opaque handle stored server-side for five minutes,
  ended after five wrong codes; codes are also limited per person from
  anywhere. A step already used is refused, so a code works once. Ten
  recovery codes of 80 random bits are shown once when it is turned on,
  stored as SHA-256, each used once. Turning it on takes a right code from
  the app; any change asks for Confirm it is you.
- **Migration 0026** rebuilt `users` without the old password columns (D52)
  and refuses to run with foreign keys on, which would cascade the rebuild's
  drop into every owned table. 0042 only adds nullable columns.
- **Last passkey**: cannot be revoked.
- **Changing passkeys** asks for one first (D90): adding or revoking one
  needs the session to have proved a passkey in the last ten minutes, at
  sign-in or with Confirm it is you in Settings, so a device left signed in
  is not enough to add a passkey of someone else's.
- **Break-glass**: `python -m fiscus.cli recovery-link <user>` inside the
  container, audited; `reset-password <user>` sets a password (asked twice,
  or `--generate`), signs out everywhere and with `--no-code` turns the
  authenticator code off, audited. Never an email or an HTTP reset. `remove-user` deletes a person and everything they own
  (database cascades), refuses the last person and the last admin, and is
  audited.

## Sessions and requests

- Server-side sessions; the cookie holds a random token, the table its
  SHA-256. `__Host-` prefixed, `Secure`, `HttpOnly`, `SameSite=Lax`. Idle
  expiry 30 days (sliding), absolute 90. Revoking a passkey ends every other
  session, a recovery link ends them all, and Settings or `cli sign-out` end
  them by hand (D56).
- Every request re-checks the user is active (no screen disables anyone since
  D52; a recovery link from the CLI re-enables).
- The flash message and hide-amounts cookies are `__Host-` prefixed too, so
  another site on a sibling subdomain cannot set them.
- CSRF: a `__Host-` cookie, `SameSite=Strict`, compared in constant time with
  the form field or header, plus an `Origin`/`Referer` check, on every unsafe
  request.
- Redirects after a form go to a path on this site only (`web.local_path`):
  never `//host`, a backslash or a control character (browsers drop tabs and
  newlines, so `/<tab>/host` is `//host`) that a browser could read as
  another origin.
- An unexpected error answers with an error page carrying the usual headers
  and `no-store` (JSON instead for a script's request); nothing is saved (the
  request's session rolls back).
- Rate limits on `/auth/*` and `/setup/*` per IP and per username.
- A request body over its limit is refused with 413 before it is read into
  memory (D62): 64 KB to `/auth/*` and `/setup/*`, 1 MB for a form or JSON,
  and 64 MB for files, only from a live session (`web.body_limit`). The CSRF
  cookie is checked before a form is read for its token.
- Client IPs come from `X-Forwarded-For` only when the peer is in
  `FISCUS_TRUSTED_PROXIES`. Compose publishes the port on `127.0.0.1` by
  default, so only the proxy on the same host reaches it (D61). Its default,
  every Docker network, should be narrowed to the proxy's address
  (`docs/guide.md`).
- Headers: strict CSP, `X-Frame-Options: DENY`, `nosniff`,
  `Referrer-Policy: same-origin`, HSTS over HTTPS, `no-store` on everything
  but static assets.

## Data

- Ownership on every query (`services/access.py`); 404 for others' rows, and
  for an id too big to be a row.
- Bill and budget import files are staged under random names in
  `/data/uploads`, size-capped, with the owner's id in the name, checked
  against it; they are deleted on apply or after a day. A statement staged by
  an import from before D37 and never finished is deleted by housekeeping.
- XLSX files are size-checked before unzipping and parsed through defusedxml
  (no entity expansion); only cached cell values are read, nothing is executed.
- Payslip PDFs are size-checked (10 MB, 100 pages) and read in memory in a
  child process (`services/pdf_reader.py`) capped at 1 GB of memory and 30
  CPU seconds a PDF, so one that inflates to gigabytes fails to read and the
  app carries on; the file is never kept. Nothing in a PDF is executed;
  encrypted ones are refused.
- A damaged import (a CSV field past the csv module's limit, JSON nested too
  deeply, a bad cell in an XLSX) is refused with a message, not a crash.
- The service worker never stores data responses; offline shows a static
  screen.
- ntfy: off by default; public servers (ntfy.sh) and private LAN addresses
  allowed; refuses loopback, link-local and unspecified targets, and connects
  to the address it checked (a name is resolved once, then the request goes
  to that address with the name as Host and for TLS), so a name cannot be
  rebound to the container between the check and the send.
  Messages carry bill and employer names, dates and amounts only.
- Backups contain every row in the database: the admin's only (Settings,
  Backups; 404 for anyone else), audited.

## Supply chain

- Python packages install from hashed lockfiles, and CI checks the locked
  packages for known vulnerabilities (pip-audit) on every push and release.
- Workflow actions and the base image are pinned by digest; Dependabot
  proposes new ones monthly. Checkouts keep no git credentials.
