# Fiscus guide

Setting up, running and looking after Fiscus. The [README](../README.md) has
the short version.

- [Setup](#setup)
- [First run: the bootstrap link](#first-run-the-bootstrap-link)
- [Passkeys and recovery](#passkeys-and-recovery)
- [Installing the app on iOS and Android](#installing-the-app-on-ios-and-android)
- [Budget import from a spreadsheet](#budget-import-from-a-spreadsheet)
- [Buckets](#buckets)
- [Importing bills from a file](#importing-bills-from-a-file)
- [Irregular pay](#irregular-pay)
- [Pay that changes with the time of year](#pay-that-changes-with-the-time-of-year)
- [Pausing pay](#pausing-pay)
- [Pay you do not spend](#pay-you-do-not-spend)
- [Home loan repayments](#home-loan-repayments)
- [Tax paid with your BAS](#tax-paid-with-your-bas)
- [Reminders with ntfy](#reminders-with-ntfy)
- [Backup and restore](#backup-and-restore)
- [Configuration](#configuration)
- [Tax tables](#tax-tables)
- [Developing](#developing)

## Setup

You need Docker, a domain or subdomain (for example `fiscus.home.example.com`)
and a reverse proxy that serves it over HTTPS. **HTTPS is not optional:**
browsers only allow passkeys and service workers on HTTPS (or `localhost`), and
Fiscus refuses to start a passkey ceremony otherwise.

### With Dockge

1. Create a new stack called `fiscus`.
2. Paste the contents of [`docker-compose.yml`](../docker-compose.yml).
3. In the stack's `.env`, set at least:

   ```env
   FISCUS_BASE_URL=https://fiscus.home.example.com
   ```

   See [`.env.example`](../.env.example) for the rest.
4. Deploy.

### With plain Docker Compose

```bash
mkdir fiscus && cd fiscus
curl -O https://raw.githubusercontent.com/f3nici/fiscus/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/f3nici/fiscus/main/.env.example
# edit .env: FISCUS_BASE_URL
docker compose up -d
```

To build from source instead of pulling the published image:

```bash
git clone https://github.com/f3nici/fiscus && cd fiscus
cp .env.example .env   # and edit it
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

### Reverse proxy (NPMplus)

Add a proxy host for your domain pointing at the Fiscus container on port
8000, with an SSL certificate and "Force SSL" on. Websockets are not needed.

Compose publishes the port on `127.0.0.1` only (`FISCUS_HOST_BIND`), so the
proxy reaches Fiscus and nothing else on the network can, over plain HTTP,
around it. NPMplus on the same host (it runs with host networking) forwards
to `127.0.0.1:8000`. A proxy on another machine needs `FISCUS_HOST_BIND=0.0.0.0`;
a proxy container on a shared Docker network reaches `fiscus:8000` without a
published port at all.

Fiscus only believes `X-Forwarded-For` from addresses in
`FISCUS_TRUSTED_PROXIES`. The default, `172.16.0.0/12`, is every usual Docker
network, so it works out of the box, but it also trusts any other container
that can reach Fiscus directly to say which address a request came from, and
so to get around the sign-in rate limits. Narrow it to the one address the
proxy connects from. NPMplus on the host, forwarding to `127.0.0.1:8000`,
arrives from the gateway of Fiscus's Docker network:

```bash
docker network inspect fiscus_default --format '{{(index .IPAM.Config 0).Gateway}}'
```

Put that address in `.env`, as `FISCUS_TRUSTED_PROXIES=172.18.0.1` say. A
proxy elsewhere: its address as Fiscus sees it. That keeps sign-in rate
limits and the audit log accurate.

Check it is up:

```bash
curl https://fiscus.home.example.com/readyz
# {"status":"ready","version":"1.3.0","build":"...","checks":{"database":true,"migrations":true,"data_dir_writable":true}}
```

## First run: the bootstrap link

On first start, with no users, Fiscus prints a one-time link to its logs:

```
  No users yet. Register the first admin passkey at:

    https://fiscus.home.example.com/setup/Xa1...

  This bootstrap link expires 2026-10-03T00:02 UTC and is replaced on every restart
  until somebody uses it.
```

Find it with `docker compose logs fiscus` (or the Dockge log view). Open it
**on the device you want to sign in with** (usually your phone), pick a
username, and create a passkey. That account is the admin. The link stops
working as soon as it is used, and a new one is printed on each restart until
someone does.

If you lose it before using it, restart the container or run:

```bash
docker compose exec fiscus python -m fiscus.cli bootstrap
```

## Passkeys and recovery

Fiscus is kept by one person (D52): the account made with the bootstrap link
is the only one, and its admin. There is no users page. Passkeys are the
quickest way in; a password, and an authenticator code after it, are optional
(D94).

**Add another device**: Settings, Passkeys, "Add a passkey on this device",
on the device you are signed in on. Name each one (phone, laptop, security
key) so you can tell them apart; Settings shows when each was last used. To
add a device you are not holding, sign in on it with a passkey you already
have (most browsers offer a QR code to scan with your phone), then add one
there. A passkey has to check who is holding it (a face, fingerprint, PIN or
screen lock, D60), so a security key needs a PIN set.

**Revoke a passkey**: Settings, Passkeys, Manage, Revoke. You cannot revoke
your last one. Revoking signs out every other device, so a lost phone that
was still signed in is signed out too (D56).

**Where you are signed in**: Settings, Signed in, lists each device with when
it was last seen. "Sign out everywhere else" ends all but the one you are
using. From the server, this ends every one:

```bash
docker compose exec fiscus python -m fiscus.cli sign-out <username>
```

**A password** (optional): Settings, Password. Confirm it is you with a
passkey first, then set one of ten characters or more. The sign-in page then
takes your username and password where no passkey is to hand. Changing or
removing it signs out every other device.

**An authenticator code** (optional, after the password): Settings,
Authenticator code, "Set up an authenticator". Add the key to an app such as
Google Authenticator or 1Password, type the 6-digit code it shows, and save
the ten recovery codes it shows once; each gets you in once without the app.
A passkey never asks for the code.

**Forgot your password**: set a new one on the server (it asks twice, or
`--generate` prints one; `--no-code` also turns the authenticator code off).
Every device is signed out.

```bash
docker compose exec fiscus python -m fiscus.cli reset-password <username>
```

**Lost every passkey**: get a recovery link on the server, open it on your
new device, create a passkey, then revoke the lost ones in Settings. Using
the link signs you out everywhere else first.

```bash
docker compose exec fiscus python -m fiscus.cli recovery-link <username>
```

**People added before**: earlier versions could add more people and share
bills with them. On upgrade a shared bill became one bill each, at each
person's share, so no figure moved. To remove someone and everything of
theirs (take a backup first; it asks for their username again):

```bash
docker compose exec fiscus python -m fiscus.cli users
docker compose exec fiscus python -m fiscus.cli remove-user <username>
```

## Installing the app on iOS and Android

Fiscus is a Progressive Web App: install it from the browser and it opens
full-screen with a bottom navigation bar, like a native app. The app shell is
cached; your figures never are. Offline, it shows an offline screen rather
than old numbers.

On a phone the bar holds two to five screens of your choosing, in your order:
**Settings, Bottom tabs** (or **Choose the bottom tabs** at the foot of the
menu). Every screen is in the menu, the button at the top right. Pages slide
in from the side their tab is on; with Reduce Motion turned on in the phone's
settings they change without moving.

**iPhone and iPad (Safari)**

1. Open your Fiscus address in **Safari** and sign in.
2. Tap the Share button, then **Add to Home Screen**, then **Add**.
3. Open Fiscus from the home screen. Your passkey works inside the app
   (Face ID or Touch ID). iOS 16 or later is needed for passkeys.

File uploads (budget spreadsheets, bill files, payslip PDFs) use the file
picker, which opens the Files app, including iCloud Drive and Downloads.

**Android (Chrome)**

1. Open your Fiscus address in **Chrome** and sign in.
2. Tap the menu (three dots), then **Install app** (or **Add to Home
   screen**).
3. Open Fiscus from the home screen or app drawer.

**Desktop (Chrome, Edge)**: the install icon in the address bar.

**Updates**: when a new version is deployed the app shows "A new version of
Fiscus is ready" with a Reload button. The version running is at the foot of
Settings and of the menu.

## Budget import from a spreadsheet

If you already keep a household budget in Excel, bring it in: Budget, **Import
spreadsheet**, choose the `.xlsx` (or a CSV), Upload and preview.

Fiscus looks for a header row with **Item**, **Amount** and **Frequency**
columns (Notes is optional) on any sheet, so a workbook with an assumptions tab
in front of the budget tab is fine. Formulas are read through the values Excel
last calculated, so save the file in Excel before uploading. Rows of their own
like `HOME & PROPERTY` are treated as section headings, rows starting with
"Total" are skipped, and each line keeps its amount and how often it is
spent. A line spent every few months (quarterly, yearly) is saved up a month
at a time, so the month you pay it is not over budget. So is a monthly line
with a bill in it paid less often (a phone plan and its yearly device cover):
what it does not spend carries into the next month until the bill is due.

The preview lists every line. Untick any you do not want, change the category
a line goes to (lines sharing a category are added together), or adjust its
amount and how often. Some lines start unticked, with the reason shown:

- one-off costs (stamp duty and other settlement costs), which are not monthly;
- the mortgage repayment when you have a home loan in Fiscus, which tracks it;
- lines whose amount or frequency could not be read.

Choose whether imported amounts replace or add to the budget you have, or
clear it first so only the file's lines are in it. Nothing is saved until you
press Import. An imported amount is the
category's whole budget: bills already in that category count towards it, and
what is left over is budgeted on top of them. A line is never budgeted below
its bills. Anything that should appear on the calendar and in the forecast is a
bill; add it on the Bills page (or import it, below). The Budget page also has
a CSV template.

## Buckets

A bucket is money set aside inside one of your accounts for something: a
trip, a rainy-day fund, the next car, the tax money. Nothing moves between
accounts. The money stays where it is, so an offset keeps saving you
interest, but it no longer counts as free to spend. The Accounts page shows
each account split into its buckets, with what is left over as unallocated.

On **Buckets**, press **Add a bucket**: a name, the account it sits in and,
if you like, a target and a date to save by. With both, it says what to put
in each month to fill it in time. Leave them blank for one with no end, like
general savings. **Already saved** starts it with what it holds today.

- **Put in or take out** on a bucket's page. Putting money in marks it as set
  aside. Taking it out is spending it (the flights, say), so it comes off the
  account too, until you next type that balance in. You can take out only
  what it holds: money put in for a later day is not there yet, and money
  already set to come out later is spoken for.
- To free money without spending it, change **Holds now** under **Edit**.
- **Keep this money out of what is free to spend** is ticked to begin with.
  Untick it for a bucket you only want to keep an eye on.
- Tick **This is my tax money** on one bucket and the Tax page counts what it
  holds as set aside for tax. A BAS payment can then come out of it.
- Buckets sit outside the budget. Give one budget lines to save from (the
  yearly bills, say) and each of those lines gets a **Put aside** button: it
  takes the money off the line as spent and drops it into the bucket in one
  go, so the budget shows it used and Free in accounts does not go up. Paying
  the bill out of the bucket later is not spent a second time. A line saves
  into one bucket; a bucket can save from several lines.
- When you are finished with one, **Mark done** under **Edit**. What it held is
  free again, and its history stays.

## Importing bills from a file

Every recurring cost lives in one place, **Bills**: rent, rates, insurance,
strata, water, power, subscriptions. Each bill is on the calendar, in the
forecast, and counts towards its category's budget at a monthly rate (weekly
x 52 / 12, quarterly / 3 and so on). You never enter a cost twice.

A bill that comes to something different each time (power, water, gas) is
marked **The amount varies**. Marking it paid then asks what it came to, and
its amount becomes the average of the last 3 paid (of those paid so far, at
first), which the budget, the forecast and the calendar expect from then on.
Ticked on a bill already paid, it takes the average at once. A new price
typed in is used until the next one is marked paid.

Type bills in one at a time, or Bills, **Import**, and upload a CSV or JSON
file. Download a template from that page in either format.

**CSV**

```csv
name,amount,frequency,category,due_date
Council rates,520.00,quarterly,Housing,2026-11-15
Home insurance,1850.00,yearly,Insurance,2027-03-01
Water,310.00,quarterly,Utilities,
```

**JSON**

```json
{
  "bills": [
    {"name": "Council rates", "amount": "520.00", "frequency": "quarterly", "category": "Housing", "due_date": "2026-11-15"},
    {"name": "Home insurance", "amount": "1850.00", "frequency": "yearly", "category": "Insurance", "due_date": "2027-03-01"}
  ]
}
```

| Field | Required | Notes |
| --- | --- | --- |
| name | yes | How a re-import matches a bill you own |
| amount | yes | The whole bill each time it is due |
| frequency | yes | weekly, fortnightly, monthly, bimonthly (every 2 months), quarterly, yearly or one-off |
| category | no | Created if it does not exist |
| due_date | no (yes for one-off) | YYYY-MM-DD, the next time it is due; left out, an existing bill keeps its own |

A CSV with other column names gets a mapping step. Every import shows a
preview first, compared with the bills you own by name: what will be added,
what will change, and what is not in the file. Bills not in the file are left
alone unless you tick the box, and then they are stopped rather than deleted,
so their payment history stays. A file from an earlier version with
shared_with and split_percent columns still imports: those are left out and
each bill comes in at its full amount. So does a housing costs file.

## Irregular pay

Pay that comes on no set days and for no set amount, such as pay from your own
business, is a pay schedule that is **Irregular (whenever it comes)**. Give
it the day it started and what a typical month brings in. Each time money
comes, press **Add a payment** beside it on the Pay page and put in what came
and when. Gross and tax can be left blank: nothing withheld, and gross the same
as net. The payment comes into its account straight away, as a payslip does.

It has no paydays, so it never asks for a payslip. The budget, the forecast
and the tax estimate expect a typical month: the average of what it paid over
the last year (from when it started, at first), or the month you put in until
it has paid anything. A budget month under way or still to come expects a
typical month, or what came in when that is more, and Expected to earn says
how much is in so far. A budget month gone by counts only what came in. The
forecast spreads a typical month over every day, and the tax estimate adds a
typical month for each month left to 30 June.

One-off payslips already put in for it can be moved onto it: **Put one-offs
on** under the pay schedules lists the last year's, with those its name
matches ticked. A payslip put in with **Match to a payday by date** goes on it
when no payday matches and the employer names it (or an earlier payment's
employer does), and a payslip PDF does the same.

## Pay that changes with the time of year

With a year of payslips in, pay that varies (casual or shift work) or
irregular pay can expect what it paid the same month last year instead of its
average: tick **Expect what it paid the same month last year** on the pay
schedule (ticking it also marks the pay as varying). A quiet January then
shows as one in the budget, the forecast, the calendar and the tax estimate,
and a busy December as one too.

- A payday expects its share of the same month last year: what that month's
  paydays paid over how many paydays it had, so a month with five weekly
  paydays brings in more than one with four. A payday with no payslip counts
  as nothing paid, as the average does.
- Irregular pay expects what came in that month last year, shared over its
  days in the forecast, so the month comes to it. A budget month gone by
  still counts only what came in, and one under way counts what came in when
  that is more.
- "Last year" is the twelve whole months before this one, so this month
  looks at the same month a year ago, and a month more than a year ahead
  looks at the same one.
- A month from before the pay's first payslip (or, for irregular pay, before
  it started), or with no paydays, expects the average, and so does every
  month until something has been paid in the year. Quarterly pay keeps its
  average where the budget spreads it over the months.

The Pay page shows what the next payday expects (for irregular pay, this
month) and says when it is last year's.

## Pausing pay

When pay stops for a while, on holiday or with a job on hold, press **Pause**
beside it on the Pay page. Choose the first day with no pay and, if you know
it, the last; leave **Until** blank while the job is on hold.

- Paydays in the pause expect nothing: the budget, the forecast, the calendar
  and the tax estimate leave them out, and no payslip is asked for or reminded
  about. A payday that already has a payslip still counts.
- Irregular pay expects nothing on those days. A budget month paused in part
  expects that much less of a typical month.
- A paused payday is not counted in an average, so pay that varies expects
  what it did before the holiday once it is over, and the same month next
  year is not dragged down by it.
- If you are paid a week behind, start the pause a week later: the first
  payday of a holiday still pays for the week before it.

The row shows the pause under way, or the next one, and its note opens the
pause sheet, where each pause can be changed or removed and another added.
While one is under way the row has **Resume**: pay is expected again from
today, and the days before stay paused. A pause cannot share a day with
another of the same pay.

## Pay you do not spend

Some pay never reaches the spending account: a job whose pay all goes to the
tax money or into savings. Edit its pay schedule on the Pay page and tick
**Leave out of expected to earn**.

- The budget's Expected to earn, and Unbudgeted with it, leave it out, so
  the budget does not count it as money to spend. Its note behind the
  question mark names the pay left out.
- The budget's history leaves its payslips out of In.
- Everything else still counts it: the forecast puts it in the account it is
  paid into, the calendar shows its paydays, the tax estimate counts it as
  income, and its payslips are still asked for.

Its row on the Pay page says **not in the budget**. Untick the box to count
it again.

## Home loan repayments

With a home loan in Fiscus, its repayments are the first line in the budget.
Fiscus works out each one from the loan, but cannot see the bank take it, so
once one falls due the line shows it with **Paid** beside it ("$914.63 due
today, not off Everyday yet"). Press Paid once it has come out: it comes off
the account the repayments come from (chosen on the loan), dated the day it
was due, until you next type that balance in. Until then it is still to spend
in the budget, and the forecast takes it off tomorrow, so what is free to
spend is right either way.

Type a balance in a day or more after a repayment and it already has it:
there is nothing to mark. Marked one by mistake? Open **Marked paid** on the
line and press **Not paid**; the money goes back on the account. A loan whose
repayments are "Not tracked" has nothing to mark. The dashboard says when a
repayment is waiting to be marked.

## Tax paid with your BAS

If you pay PAYG instalments on a BAS, put each one in on the Tax page under
**Tax paid with your BAS**: what you paid, the quarter it is for, the day you
paid it and where from. It is income tax paid ahead, so it comes off what the
tax estimate says you will owe at 30 June, and off what you should have set
aside by today. Leave out any GST.

It counts in the financial year of the quarter it is for, not the day it was
paid: April to June, paid in July, counts in the year before, as the ATO
counts it. The quarter offered first is the one just gone.

Paid out of your tax bucket, it is taken out of the bucket, and comes off
the bucket's account, so what you have set aside and what you owe drop
together. Removing that entry on the bucket's page removes the payment too. Paid from an
account, it comes off that account until you next type its balance in. Not
through Fiscus moves no balance, for one a balance you typed in already has.

## Reminders with ntfy

Fiscus can push reminders to your phone through [ntfy](https://docs.ntfy.sh):
the public ntfy.sh, or a server of your own. Off by default.

1. Install the ntfy app on your phone and subscribe to a topic. On ntfy.sh
   anyone who knows a topic can read it, so pick one that is hard to guess
   (`fiscus-alex-7f3k9q`), or reserve it with an account and use an access
   token. A server of your own (for example `binwiederhier/ntfy` in Dockge)
   works the same way.
2. In Fiscus: Settings, Reminders. Tick "Send me reminders", enter the server
   (`https://ntfy.sh`, `http://192.168.1.20:8080` or
   `https://ntfy.home.example.com`), the topic and any token, choose what to
   hear about, Save, then "Send a test". A topic's address as ntfy shows it
   (`ntfy.sh/fiscus-alex-7f3k9q`) works in the server box too.

You get one push per bill due within your chosen number of days, one per
overdue bill, one per low-balance warning, and one per payday that passed
without a payslip (the day after, for the last week's paydays), each once, at
the hour you choose. Messages contain the bill or employer name, date and
amount only. Public servers and private LAN addresses are allowed; the
container's own loopback and link-local addresses are not.

## Backup and restore

The whole database is copied to `/data/backups` every night at 02:00 (local
time, `FISCUS_BACKUP_HOUR`) and kept for 14 days
(`FISCUS_BACKUP_RETENTION_DAYS`). The copy uses SQLite's online backup, so it
is consistent while Fiscus runs.

**Download one**: Settings, Backups, "Download a backup now". Keep a copy off
the homelab: it holds all your finances, so store it like you would a bank
statement.

**Back up the volume** with your usual tool if you prefer; `/data` is
everything (`fiscus.db`, `backups/`, `uploads/`).

**Restore**:

```bash
docker compose stop fiscus
# copy the file you want into the volume if it is not already in /data/backups
docker compose run --rm fiscus python -m fiscus.cli restore /data/backups/fiscus-20261001-020000.db
docker compose start fiscus
```

Restore checks the file is a sound Fiscus database, keeps a copy of the
current one in `/data/backups` (`fiscus-pre-restore-...`), then replaces it.
Migrations run on the next start.

## Configuration

All configuration is environment variables (set in `.env`):

| Variable | Default | |
| --- | --- | --- |
| `FISCUS_BASE_URL` | required | Your HTTPS address. Setup links use it. |
| `FISCUS_ORIGIN` | from base URL | The origin browsers see, for WebAuthn |
| `FISCUS_RP_ID` | origin's host | WebAuthn relying party ID (your domain) |
| `FISCUS_TRUSTED_PROXIES` | `172.16.0.0/12` in compose | Who may set forwarded headers: narrow it to your proxy's address |
| `FISCUS_TIMEZONE` | `TZ` if it names a zone, else `Australia/Perth` | Decides what "today" is, and the zone every date and time is shown in |
| `FISCUS_BACKUP_HOUR` | `2` | Local hour for the nightly backup |
| `FISCUS_BACKUP_RETENTION_DAYS` | `14` | |
| `FISCUS_SETUP_LINK_HOURS` | `48` | Recovery links |
| `FISCUS_BOOTSTRAP_HOURS` | `24` | The first-run link |
| `FISCUS_SESSION_IDLE_DAYS` | `30` | Sliding |
| `FISCUS_SESSION_ABSOLUTE_DAYS` | `90` | |
| `FISCUS_LOG_LEVEL` | `info` | |
| `FISCUS_HOST_BIND` | `127.0.0.1` | Host address in compose; `0.0.0.0` for a proxy elsewhere |
| `FISCUS_HOST_PORT` | `8000` | Host port in compose |

Health: `/healthz` (liveness, used by the container healthcheck) and
`/readyz` (database, migrations, writable volume).

## Tax tables

Tax rates live in `config/tax/<financial year>.yaml`, one file per year (1
July to 30 June). The current year is 2026-27. **Check the file against the
ATO's published resident rates every July**; each file links to the pages.
To add a year without rebuilding, mount a directory over `/app/config/tax`
in the container.

## Developing

```bash
uv venv -p 3.12 .venv && . .venv/bin/activate
uv pip install --require-hashes -r requirements-dev.lock
FISCUS_DATA_DIR=./data FISCUS_BASE_URL=http://localhost:8000 python -m fiscus
```

Checks, as CI runs them:

```bash
ruff format --check fiscus tests scripts
mypy
ruff check fiscus tests scripts
djlint fiscus/templates --lint
pytest                     # includes a real Chromium test of passkeys and the service worker
docker build -t fiscus:local . && scripts/smoke.sh fiscus:local
```

Dependencies are pinned exactly in `pyproject.toml` and locked with hashes in
`requirements.lock` and `requirements-dev.lock`; regenerate with
`uv pip compile pyproject.toml --generate-hashes -o requirements.lock` (add
`--extra dev` for the dev lock). Frontend libraries are vendored in
`fiscus/static/vendor` (see its README).

The README's screenshots come from a made-up household:
`PYTHONPATH=. python scripts/screenshots.py` seeds it through the app's forms
on a fixed date and writes `docs/screenshots/`, light and dark. Run it when a
screen changes. It needs Chromium; set `CHROMIUM_PATH` if Playwright's own is
not installed.

Read [`CLAUDE.md`](../CLAUDE.md) and [the design notes](.) before changing anything:
the rules there (ownership on every query, money in cents, no data in the
service worker cache) are tested.

### CI and releases

Every push and pull request runs the checks, builds the image, smoke tests it
and scans it with Trivy (it fails only on a critical vulnerability that already
has a fix). Only a green push to `main` publishes: to GitHub's registry as
`ghcr.io/f3nici/fiscus:beta`, `:beta-<short commit>` and `:sha-<commit>`, for
amd64 and arm64. Other branches and pull requests publish nothing. With
`DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` set as repository secrets, the same
tags also go to Docker Hub (`f3nici/fiscus`) as a mirror.

Releases publish themselves: bump the `VERSION` file in a pull request and
merge it. Once CI is green on `main`, the **Auto release** workflow tags that
commit with the version, publishes the GitHub release (that version's
`CHANGELOG.md` section where there is one, then the merged pull requests) and
starts the **Release** workflow. A merge that leaves `VERSION` as it is
publishes nothing new. Publishing a release by hand on GitHub still works, and
Auto release then leaves it alone.

The **Release** workflow runs the checks again, then publishes the image as
the release's version, without a leading `v` (release `v1.0.0` is
`ghcr.io/f3nici/fiscus:1.0.0`, and the same on the Docker Hub mirror), and
`:latest` moved to it. A pre-release gets its
version only. The version is set in one place, the `VERSION` file at the root,
which the app, the package and the image read; change it before releasing, as
a release whose tag does not match it is refused. Running Release by hand from
the Actions tab rebuilds a version, for example from its tag.

| Tag | What it is |
| --- | --- |
| `latest` | The newest release; what `docker-compose.yml` pulls |
| `1.0.0` | A release, to pin in `.env` |
| `beta` | The newest merge to `main`, not yet released |
