# 3. Data model

Money columns are integer cents. Interest rates are decimal strings ("6.24"
means 6.24 % a year). Datetimes are naive UTC; dates are the household's local
dates. Tables marked **owned** carry `user_id`, and changing a row bumps that
user's `data_version` (the forecast cache key).

Since migration 0043 (D95) each person's accounts, buckets (`goals`), budget
groups, pay schedules, loans and scenarios have names unique ignoring case
(a unique index on `user_id, lower(name)`), and accounts, bills, buckets, pay
schedules and loans carry a `version` that SQLAlchemy bumps on every change
(`version_id_col`), so a save from a stale page is refused. Categories keep
`UNIQUE (user_id, name)` and are matched ignoring case in the code.

## Identity

| Table | Notes |
| --- | --- |
| users | username, display name, admin and active flags, random `user_handle` for WebAuthn, `data_version`. Optional sign-in beside passkeys (D94, migration 0042): `password_hash` (scrypt, null for no password), `totp_secret`, `totp_enabled_at` (the code is asked only once set), `totp_last_step` (so no code works twice), `totp_recovery` (SHA-256 of each unused recovery code, JSON) |
| webauthn_credentials | credential id, COSE public key, sign count, transports, name, backed-up flag, created and last used |
| sessions | SHA-256 of the cookie token, idle and absolute expiry, sign-in method, IP, user agent, when it last proved a passkey (`verified_at`, D90) |
| setup_links | SHA-256 of the token, purpose (`bootstrap`, `recovery`; `onboard` from before D52), user, expiry, used and revoked times |
| auth_challenges | WebAuthn challenge by opaque handle, purpose, five-minute expiry, deleted on first use |
| audit_log | append-only (triggers refuse UPDATE and DELETE) |
| app_state | small key/value for instance state |
| user_settings (owned) | low-balance threshold, forecast horizon, spending account, ntfy settings (`ntfy_payslips`: a payday passed without a payslip), `budget_start_day` (the budget month runs from this day), `chart_lines` (forecast chart lines turned off or on in its legend, JSON, D50), `tabs` (the screens on the bottom tabs in order, a JSON list of keys, empty for the default, D67), `theme` (`auto`, `light` or `dark`, D94) |

## Money

| Table | Notes |
| --- | --- |
| accounts (owned) | type, opening balance (used only while no balance has been typed in), set-aside flag, `loan_id` for an offset, archived, `balance_updated_on` |
| account_balances (owned) | each balance typed in: account, date (one a day, the last wins), cents, `typed_at` (when; none before D45). Any day's balance, today's too, is the last one on or before it plus the transactions dated after that day and those dated its day put in after `typed_at`; offset savings read it (D39, D42, D45) |
| transactions (owned) | date, signed amount, description, category, import, `dedup_hash` unique per account. Kept from Square sync and statement imports (both gone, D37 and D55), and written for a bill marked paid by hand (`bill_payment_id`), a payslip (`payslip_id`), a budget spend (`budget_spend_id`), money taken out of a bucket (`goal_move_id`), tax paid with a BAS from an account (`tax_payment_id`, D75) or a loan repayment marked paid (`loan_repayment_id`, D76) so the balance moves with it; deleted with that row (D42, D49, D73, D75, D76), but kept when its category, bucket or loan is deleted (D58, D73, D76). The account page lists those since the balance was typed in |
| imports (owned) | a Square sync batch or statement import from before D55 and D37; nothing writes one now, but their transactions point here |
| categories (owned) | name unique per user; income, business, deductible, transfer flags; the budget group its line sits in and its place there (0 until moved); the bucket (`goal_id`) its line saves into (optional) |
| budget_groups (owned) | a heading on the budget page: name, position, collapsed (shows only its totals) |

## Bills

| Table | Notes |
| --- | --- |
| bills (owned) | amount, frequency, next due (the recurrence anchor), end date, the account it is paid from and its category (both optional), `varies` (marked paid at what it came to; the amount is then the average of the last three paid, D66). Not shared since D52: migration 0025 gave each person their share of a shared bill as a bill of their own, and dropped `bill_shares` |
| bill_payments (owned) | an occurrence marked paid by hand (or, before D55, matched to a synced transaction), with what was paid (`amount_cents`, D57); unique per bill, user and due date, and per transaction |

## Income, loans, planning

| Table | Notes |
| --- | --- |
| pay_schedules (owned) | frequency (weekly, fortnightly, monthly, quarterly, or irregular: no paydays, the anchor is when it started and the net a typical month until it has paid anything, D74), anchor payday, net, optional gross and withholding, end date, account; `varies` and `match_text` for casual pay (expects the 13-week average (a year, for quarterly pay) per payday of deposits containing the text, the net until any arrive; no longer on the form since D25, so the net is used; a varying schedule averages its own payslips first); `seasonal`: pay that varies, or irregular pay, expects what it paid the same month last year rather than its average (D77); `in_budget`, off for pay that all goes to tax or savings, which the budget's expected pay and history leave out (D88) |
| pay_pauses (owned) | a spell a pay schedule pays nothing (D87): the schedule (deleted with it), the first day and the last (none: until it is resumed). A payday in one expects nothing unless a payslip records it, irregular pay brings in nothing on its days, and averages leave its days out. One schedule's pauses never share a day |
| payslips (owned) | date, gross, withheld, net, source, account (paid into, else the schedule's); `schedule_id` and `payday`, unique together, when it records a schedule payday and replaces that payday's expected pay (zero figures: nothing was paid). Both null for a one-off, which is extra income in the forecast, calendar and tax projection when dated after today. A payment of irregular pay has its `schedule_id` and no `payday` (D74) |
| loans (owned) | principal, start, term, repayment frequency, optional first repayment date (D71), current balance and its date, optional repayment override, repayment account |
| loan_rates (owned) | rate from an effective date; the history |
| loan_repayments (owned) | a scheduled repayment marked paid from the budget (D76): the loan, the repayment day (unique per loan) and what was paid, kept whatever the loan asks later. Its transaction in the repayment account is dated that day. One not marked counts as made when a balance typed in after its day has it, when the loan's repayments are not tracked in an account, or when it is over 62 days old |
| recurring_transfers (owned) | from, to, amount, frequency, tax set-aside flag |
| budgets (owned) | per category, the monthly amount budgeted on top of this person's bills in it, which are in its budget by themselves (D64; every spending category holding a bill has one), `use_in_forecast` (no longer read: every budget is used in the forecast), `cycle_months` (1, 2, 3, 6 or 12; above 1 the line is saved up, as is a monthly spending line holding a bill paid less often, D63), `total_cents` (the amount on top as typed for one cycle, so a cycle saves exactly that), `saved_since` and `saved_opening_cents` (where the saving starts) |
| budget_spends (owned) | money taken off a category's budget by hand: category, date, amount (negative for a refund), note. The account it was paid from is its transaction's (D49); one put aside into a bucket (D34) or paid in cash has none |
| goals (owned) | a bucket on screen (D86): name, the account it sits in (optional), target amount and date (both optional; with both it shows a monthly amount to put in), `keep_aside` (its money is not free to spend), `is_tax` (holds the tax money; one per person), archived (done). The budget lines it is saved from are the categories pointing at it |
| goal_moves (owned) | money put into (positive) or taken out of (negative) a bucket by hand: date, amount, note, and the budget spend recorded with it when put aside from a budget line (removed together). Money taken out writes a transaction in the goal's account (D73). What a bucket holds is the sum |
| tax_deductions (owned) | one total of deductions per person per financial year (`year` like "2026-27"), typed in on the tax page (D31) |
| tax_payments (owned) | income tax paid ahead with a BAS (a PAYG instalment, D75): the day it was paid, the first day of the quarter it is for (which sets its financial year), the amount, and the goal move that took it out of the tax bucket, if it came from there (`goal_move_id`, set null when the bucket is deleted). One paid from an account has a transaction instead |
| scenarios, scenario_adjustments (owned) | named what-ifs; adjustments are a kind plus JSON parameters (`one_off`, `income_change`, `rate_change`, `new_bill`, `new_income`, `extra_repayment`) |
| forecast_cache | one row per user: key (data version and date) and a serialised result per horizon asked for |
| notification_log | one row per reminder sent, so each is sent once |
