# 4. Routes

All pages are server-rendered HTML. Unsafe methods need the CSRF token (form
field `csrf_token` or header `X-CSRF-Token`) and a same-origin `Origin` or
`Referer`. Ids that are not yours are 404.

## Public

| Method | Path | |
| --- | --- | --- |
| GET | /login | Sign-in page (a passkey first, then username and password) |
| POST | /auth/passkey/options, /auth/passkey/verify | WebAuthn sign-in (JSON) |
| POST | /auth/password | Password sign-in; with the authenticator code on, answers its second step (D94) |
| POST | /auth/code | The authenticator code, or a recovery code, for that step |
| GET | /setup/{token} | Setup link page |
| POST | /setup/{token}/options, /setup/{token}/verify | First passkey from a link (JSON) |
| GET | /healthz, /readyz | Liveness; readiness (database, migrations, writable /data) |
| GET | /manifest.webmanifest, /sw.js, /offline | PWA |

Rate limited: everything under `/auth/` and `/setup/`, by IP and by username.

## Signed in

| Area | Paths |
| --- | --- |
| Dashboard | `/`, `/more` |
| Accounts | `/accounts`, `/accounts/new`, `/accounts/{id}`, `/accounts/{id}/edit`, `POST /accounts[/{id}]`, `POST /accounts/balances`, `POST /accounts/{id}/balance`, `POST /accounts/{id}/delete` |
| Categories | `/categories`, `POST /categories[/{id}]`, `/delete` |
| Bills | `/bills`, `/bills/new`, `/bills/{id}`, `/edit`, `POST /bills[/{id}]`, `/delete`, `/bills/{id}/occurrence/{date}`, `POST .../paid` (`amount`, what a bill that varies came to, D66), `POST .../unpaid` (`back` returns to a path on this site only) |
| Pay | `/pay?page=` (payslips ten a page), `POST /pay/schedules[/{id}]`, `/delete`, `/pay?slip={id}`, `/pay?payday={schedule}:{date}` and `/pay?payday=pay:{schedule}` (the payslip form, for a payday or a payment of irregular pay, D74), `POST /payslips[/{id}]`, `POST /payslips/read` (PDFs fill the form or the review list), `POST /payslips/bulk`, `POST /pay/schedules/{id}/no-pay`, `POST /pay/payments` (one-offs put on irregular pay), `/payslips/{id}/delete`, `/pay?pause={schedule}[&change={pause}]` (the pause sheet, D87), `POST /pay/schedules/{id}/pauses`, `POST /pay/pauses/{id}`, `/resume`, `/delete` |
| Calendar | `/calendar?view=month\|week\|day\|agenda&date=` (HTMX partial when `HX-Target: cal`) |
| Loans | `/loans` (straight to the loan when there is one), `/loans/new`, `/loans/{id}`, `/edit`, `POST /loans[/{id}]`, `/rates`, `/rates/{id}/delete`, `/offsets`, `/offsets/{account}/unlink`, `/delete`, `POST /loans/{id}/repayments/{date}/paid` and `/unpaid` (a repayment fallen due marked paid from the budget, or undone, D76; `back` returns to a path on this site only) |
| Forecast | `/forecast?months=&scenario_id=` (repeated for several, D69), `POST /transfers`, `/transfers/{id}/delete`, `/scenarios`, `POST /scenarios`, `/scenarios/{id}`, `/delete`, `/adjustments`, `/adjustments/{id}/delete` |
| Budget | `/budget?month=YYYY-MM`, `POST /budget`, `POST /budget/spend`, `/spend/{id}/delete`, `/start-day`, `POST /budget/{category}/move`, `/remove`, `/saved`, `POST /budget/groups/fold`, `POST /budget/groups`, `POST /budget/groups/{id}`, `/move`, `/delete`, `/budget/template.csv`, `POST /budget/import`, `/budget/import/{file}?sheet=`, `POST .../apply` |
| Bill import | `/bills/import`, `POST /bills/import`, `/bills/template.csv`, `/bills/template.json`, `/bills/import/{file}`, `POST .../apply`; `/housing` redirects to `/bills` |
| Buckets | `/buckets`, `POST /buckets`, `/buckets/{id}`, `POST /buckets/{id}`, `/move`, `/moves/{move}/delete`, `/done`, `/delete`; `/goals` and anything under it answer 308 to the same path under `/buckets` (D86) |
| Tax | `/tax`, `/tax?payment={id}` (a BAS payment's form), `POST /tax/deductions`, `POST /tax/payments[/{id}]`, `/tax/payments/{id}/delete` (D75) |
| Settings | `/settings`, `POST /settings/passkeys/options`, `/verify`, `/{id}/rename`, `/{id}/revoke`, `POST /settings/password`, `/password/remove`, `/code/start`, `/code/enable`, `/code/recovery`, `/code/disable`, `POST /settings/theme`, `POST /settings/forecast`, `POST /settings/ntfy`, `/ntfy/test`, `/ntfy/clear-token`; the admin's `POST /settings/backups/run`, `/backups/download` (404 for anyone else) |
| Sign out | `POST /auth/logout` |
