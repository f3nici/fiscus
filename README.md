<p align="center">
  <img src="fiscus/static/icons/icon-192.png" width="96" height="96" alt="">
</p>

<h1 align="center">Fiscus</h1>

<p align="center">
  <strong>Know what is free to spend.</strong><br>
  Self-hosted money for an Australian household: budget, bills, pay, buckets,<br>
  home loan, forecast and tax, on your own server and in your pocket.
</p>

<p align="center">
  <img src="https://img.shields.io/github/v/release/f3nici/fiscus?sort=semver&label=release&color=1d4ed8" alt="Latest release">
  <img src="https://img.shields.io/badge/runs%20on-Docker-2496ed" alt="Runs on Docker">
  <img src="https://img.shields.io/badge/sign%20in-passkeys-14b8a6" alt="Passkeys">
  <img src="https://img.shields.io/badge/made%20for-Australia-f59e0b" alt="Made for Australia">
  <img src="https://img.shields.io/badge/licence-PolyForm%20Noncommercial-555" alt="Licence: PolyForm Noncommercial">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#features">Features</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="docs/guide.md">Guide</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/dashboard-dark.png">
  <img src="docs/screenshots/dashboard.png" alt="The dashboard: free to spend, every account, unbudgeted money, tax set aside, what the offset saved, the next 14 days with the balance after each, free to spend over three months, and what is left in each budget line">
</picture>

## Features

### Why Fiscus

Most budgeting apps want your bank login, a subscription, or both. Fiscus wants
neither. It runs in one container on your own server, keeps everything in one
SQLite file, and never phones home.

You type your balances in from your banking app now and then. Between times,
bills, pay, loan repayments and spending move them for you, and Fiscus opens
on one number: **what is free to spend** once the bills, the budget and your
buckets have had their share.

It is built for the way an Australian household runs:

- Pay that comes weekly, fortnightly, monthly, or whenever your own business
  is paid.
- A financial year to 30 June, ATO resident rates, the Medicare levy and PAYG
  instalments paid with your BAS.
- A home loan with an offset account, repaid weekly, fortnightly or monthly.
- Rego, council rates and insurance saved up a month at a time, so the month
  they fall due is not over budget.

### What it does

**🏠 Dashboard.** Free to spend first, then overdue bills, balances, what is
left in each budget line, the next 14 days with the balance after each, your
tax position and what the offset saved.

**🥧 A budget you keep by hand.** The month starts on payday. Take spending off
as you go, right from the dashboard, and it comes off the account you paid
from. Each line is its bills plus an estimate on top. Group lines,
put them in your own order, save up for yearly costs, and see day-to-day
spending against last month to the same day. A year of months side by side
shows where it all goes. Already budget in Excel? Import the spreadsheet.

**🪣 Buckets.** Money set aside inside your real accounts: a trip, a rainy-day
fund, the next car. It stays where it is (an offset keeps saving you interest)
but stops counting as free to spend. Give one a target and a date and it says
what to put in each month. Mark one as your tax money, or fill one straight
from budget lines with a Put aside button.

**🧾 Bills and the calendar.** Every recurring cost in one place, weekly to
yearly, with due-soon and overdue states, marked paid in a tap. A bill that
varies (power, water) expects the average of its last three. The calendar
shows bills, paydays and loan repayments with the forecast balance at the
foot of each day. Import bills from CSV or JSON.

**💵 Pay and payslips.** Pay schedules and payslips, typed in or read from PDFs
(up to 40 at once), each matched to its payday. Irregular pay from your own
business expects a typical month; pay that changes with the seasons can
expect the same month last year. Pause pay for a holiday or while a job is
on hold, and nothing is expected until it starts again. Pay that all goes to
tax or savings can be kept out of what the budget expects you to earn.

**📈 Forecast.** Every account, day by day, up to 24 months ahead, with its
trend and what is free to spend. Try what-ifs (a pay rise, a new bill, a rate
change, an extra repayment) side by side without touching your real data.

**🏡 Home loan and offset.** Repayments, rate changes, interest saved this
month and this financial year, and the payoff date with and without the
offset.

**🧮 Tax estimate.** The financial year projected to 30 June, each job taxed on
its own figures, less deductions and BAS payments, against what you have set
aside.

**🔔 Reminders.** Optional pushes through [ntfy](https://ntfy.sh) (or your own
ntfy server) for bills due soon, overdue bills, low balances and paydays
missing a payslip.

**🔒 Private by design.** Passkey sign-in (Face ID, a fingerprint, Windows
Hello or a security key), with an optional password and authenticator code. No bank feeds, telemetry, CDN or
outside calls, except ntfy if you turn it on. One tap blurs every amount when
someone is looking over your shoulder.

**📱 Made for your phone.** Install it to your home screen. Choose your own
bottom tabs, Auto, Light or Dark, and forms that slide up from
the bottom.

Forecast and tax figures are estimates from your own data, labelled as such,
and not financial or tax advice.

## Screenshots

<table>
  <tr>
    <td width="33%"><img src="docs/screenshots/sign-in.png" alt="The sign-in page: a passkey first, or a password and authenticator code"></td>
    <td width="33%"><img src="docs/screenshots/budget.png" alt="Budget lines in groups, with what is left, spent and budgeted, and yearly costs saved up"></td>
    <td width="33%"><img src="docs/screenshots/forecast.png" alt="The forecast chart for the next 12 months, every account and free to spend, with trend lines"></td>
  </tr>
  <tr>
    <td align="center"><sub>Sign in with a passkey, or a password</sub></td>
    <td align="center"><sub>The budget: lines in groups, yearly costs saved up</sub></td>
    <td align="center"><sub>A year ahead, with the trend and what is free to spend</sub></td>
  </tr>
</table>

<table>
  <tr>
    <td width="33%"><img src="docs/screenshots/phone-dashboard.png" alt="The dashboard on a phone, with bottom tabs"></td>
    <td width="33%"><img src="docs/screenshots/calendar.png" alt="The calendar's month view on a phone, with the forecast balance on each day"></td>
    <td width="33%"><img src="docs/screenshots/buckets.png" alt="Buckets on a phone: Christmas, a Japan trip, an emergency fund and the tax money"></td>
  </tr>
  <tr>
    <td align="center"><sub>Free to spend, at a glance</sub></td>
    <td align="center"><sub>Bills and paydays, with the balance each day</sub></td>
    <td align="center"><sub>Buckets inside your real accounts</sub></td>
  </tr>
  <tr>
    <td width="33%"><img src="docs/screenshots/pay.png" alt="Pay schedules and payslips on a phone, in dark mode"></td>
    <td width="33%"><img src="docs/screenshots/loan.png" alt="The home loan page on a phone, in dark mode"></td>
    <td width="33%"><img src="docs/screenshots/tax.png" alt="The tax estimate on a phone, in dark mode"></td>
  </tr>
  <tr>
    <td align="center"><sub>Pay and payslips</sub></td>
    <td align="center"><sub>What the offset saves</sub></td>
    <td align="center"><sub>Tax to set aside, by 30 June</sub></td>
  </tr>
</table>

<sub>Everything in these screenshots is made up. CI takes a fresh set, light and dark, desktop and phone, on every pull request.</sub>

## Quick start

You need Docker and a domain served over **HTTPS** by a reverse proxy.
Passkeys and the installable app only work over HTTPS.

```bash
mkdir fiscus && cd fiscus
curl -O https://raw.githubusercontent.com/f3nici/fiscus/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/f3nici/fiscus/main/.env.example
# In .env, set FISCUS_BASE_URL to the HTTPS address you will open it at
docker compose up -d
docker compose logs fiscus   # prints a one-time setup link
```

Open the setup link on your phone, choose a username and create a passkey.
Then add Fiscus to your home screen: **Share, Add to Home Screen** in Safari,
or **Install app** in Chrome.

The [guide](docs/guide.md) covers Dockge, the reverse proxy, every setting,
and the image tags (`latest` for releases, `beta` for what is on `main`).

### Your first ten minutes

1. **Accounts.** Add your everyday, offset and savings accounts, and type in
   what your banking app shows.
2. **Pay.** Add a pay schedule, then drop in your recent payslip PDFs.
3. **Bills.** Add your recurring costs, or import them from a file.
4. **Budget.** Pick the day your budget month starts (payday works well) and
   give each line an amount, or import your spreadsheet.
5. **Buckets.** Split your savings into what they are for.

From then on: take spending off as it happens, mark bills paid, and type your
balances in whenever you check the bank.

## Configuration

Settings go in `.env` beside `docker-compose.yml`; [`.env.example`](.env.example)
lists every one with what it does. The ones most installs touch:

| Variable | What it sets |
| --- | --- |
| `FISCUS_BASE_URL` | Required: the HTTPS address you open Fiscus at |
| `TAG` | `latest` (the newest release), a version such as `1.9.0`, or `beta` |
| `IMAGE_PREFIX` | `ghcr.io/f3nici/fiscus`, or the Docker Hub mirror `docker.io/f3nici/fiscus` |
| `FISCUS_TRUSTED_PROXIES` | Your reverse proxy's address, so sign-in limits count the right people |
| `FISCUS_TIMEZONE` | Decides what "today" is (default `Australia/Perth`) |
| `FISCUS_BACKUP_HOUR`, `FISCUS_BACKUP_RETENTION_DAYS` | When the nightly backup runs and how long each is kept |

The [guide](docs/guide.md#configuration) explains each in full.

## Backups and recovery

The database is copied to `/data/backups` every night and kept for 14 days.
Download a copy at any time from **Settings**; restoring one is covered in the
[guide](docs/guide.md#backup-and-restore).

Lost every passkey? This prints a one-time recovery link:

```bash
docker compose exec fiscus python -m fiscus.cli recovery-link <username>
```

Forgot your password? This sets a new one and signs you out everywhere:

```bash
docker compose exec fiscus python -m fiscus.cli reset-password <username>
```

## Development

```bash
uv venv -p 3.12 .venv && . .venv/bin/activate
uv pip install --require-hashes -r requirements-dev.lock
FISCUS_DATA_DIR=./data FISCUS_BASE_URL=http://localhost:8000 python -m fiscus
pytest
```

Python 3.12, FastAPI, SQLAlchemy on SQLite, and Jinja2 with HTMX. No frontend
build step and no JavaScript framework. The design notes are in [`docs/`](docs),
[`CLAUDE.md`](CLAUDE.md) lists the rules the tests hold, and
[`STANDARDS.md`](STANDARDS.md) is the build standard shared with Fenici's other
apps. Changes are listed in [`CHANGELOG.md`](CHANGELOG.md).

## Licence

[PolyForm Noncommercial 1.0.0](LICENSE), copyright Fenici. Free for
noncommercial use, including running it for your own household. Commercial use
needs a written licence: see [COMMERCIAL-LICENCE.md](COMMERCIAL-LICENCE.md). Bundled: htmx
(0BSD), uPlot (MIT), vue-cal's stylesheet (MIT) and Geist (OFL).
