"""Schema.

Money columns are integer cents. Interest rates are decimal strings ("6.24"
meaning 6.24 % p.a.) so nothing is ever a float. Datetimes are naive UTC.
Every table holding one person's finances has `user_id`, and every read goes
through `services.access.owned` so that column is always in the WHERE clause.
"""

from __future__ import annotations

import datetime as dt
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from fiscus.db import Base

ACCOUNT_TYPES = ('transaction', 'offset', 'savings', 'credit_card')
FREQUENCIES = ('weekly', 'fortnightly', 'monthly', 'bimonthly', 'quarterly', 'yearly', 'one_off')
# Irregular pay has no paydays: it is paid whenever it comes (D74).
PAY_FREQUENCIES = ('weekly', 'fortnightly', 'monthly', 'quarterly', 'irregular')


def _unique_name(table: str) -> Index:
    """Each person's names in `table` unique ignoring case (D95, migration 0043)."""
    return Index(f'uq_{table}_user_name', 'user_id', text('lower(name)'), unique=True)


class Owned:
    """Marker: rows belong to one user and changing them invalidates their forecast."""

    user_id: Mapped[int]


# --------------------------------------------------------------------- identity


class User(Base):
    __tablename__ = 'users'

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(120))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # WebAuthn user handle. Random, never the database id.
    user_handle: Mapped[bytes] = mapped_column(LargeBinary(64), unique=True)
    data_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # Optional sign-in beside passkeys (D94). None: no password, as before.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The authenticator app's secret (base32). Asked after a password only
    # once totp_enabled_at is set; a secret without it is a setup under way.
    totp_secret: Mapped[str | None] = mapped_column(String(64), nullable=True)
    totp_enabled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The last step a code was used for, so no code works twice.
    totp_last_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # SHA-256 of each recovery code not used yet, as a JSON list.
    totp_recovery: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)

    @property
    def totp_on(self) -> bool:
        return self.totp_enabled_at is not None and bool(self.totp_secret)

    credentials: Mapped[list[WebAuthnCredential]] = relationship(
        back_populates='user', cascade='all, delete-orphan'
    )


class WebAuthnCredential(Base):
    __tablename__ = 'webauthn_credentials'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary(1024), unique=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary(2048))
    sign_count: Mapped[int] = mapped_column(Integer, default=0)
    transports: Mapped[list[str]] = mapped_column(JSON, default=list)
    name: Mapped[str] = mapped_column(String(80))
    backed_up: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped[User] = relationship(back_populates='credentials')


class AuthSession(Base):
    __tablename__ = 'sessions'

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime)
    method: Mapped[str] = mapped_column(String(20))
    ip: Mapped[str] = mapped_column(String(64), default='')
    user_agent: Mapped[str] = mapped_column(String(255), default='')
    # When it last proved a passkey: at sign-in, or confirming before a
    # passkey is added or revoked (D90).
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SetupLink(Base):
    """One-time, time-limited link to register a passkey.

    purpose: bootstrap (first admin, no user yet), onboard (new user) or
    recovery (existing user who lost their passkeys).
    """

    __tablename__ = 'setup_links'

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(20))
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey('users.id', ondelete='CASCADE'), nullable=True, index=True
    )
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AuthChallenge(Base):
    """A WebAuthn challenge, single use, five minutes."""

    __tablename__ = 'auth_challenges'

    id: Mapped[int] = mapped_column(primary_key=True)
    handle: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(20))
    challenge: Mapped[bytes] = mapped_column(LargeBinary(64))
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey('users.id', ondelete='CASCADE'), nullable=True
    )
    setup_link_id: Mapped[int | None] = mapped_column(
        ForeignKey('setup_links.id', ondelete='CASCADE'), nullable=True
    )
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class AuditLog(Base):
    """Append-only. A trigger in the migration refuses UPDATE and DELETE."""

    __tablename__ = 'audit_log'

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, index=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    subject_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str] = mapped_column(String(64), default='')
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class AppState(Base):
    __tablename__ = 'app_state'

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class UserSettings(Base, Owned):
    __tablename__ = 'user_settings'

    user_id: Mapped[int] = mapped_column(
        ForeignKey('users.id', ondelete='CASCADE'), primary_key=True
    )
    low_balance_cents: Mapped[int] = mapped_column(Integer, default=0)
    forecast_months: Mapped[int] = mapped_column(Integer, default=12)
    spending_account_id: Mapped[int | None] = mapped_column(
        ForeignKey('accounts.id', ondelete='SET NULL'), nullable=True
    )
    ntfy_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    ntfy_url: Mapped[str] = mapped_column(String(255), default='')
    ntfy_topic: Mapped[str] = mapped_column(String(120), default='')
    ntfy_token: Mapped[str] = mapped_column(String(255), default='')
    ntfy_bill_days: Mapped[int] = mapped_column(Integer, default=3)
    ntfy_bills_due: Mapped[bool] = mapped_column(Boolean, default=True)
    ntfy_overdue: Mapped[bool] = mapped_column(Boolean, default=True)
    ntfy_low_balance: Mapped[bool] = mapped_column(Boolean, default=True)
    # A payday that passed without a payslip.
    ntfy_payslips: Mapped[bool] = mapped_column(Boolean, default=True)
    ntfy_hour: Mapped[int] = mapped_column(Integer, default=8)
    # The budget month runs from this day to the day before it next month.
    budget_start_day: Mapped[int] = mapped_column(Integer, default=1)
    # Forecast chart lines turned off or on in its legend, as JSON
    # {"trend": false, "account:3": true}; the rest show as drawn (D50).
    chart_lines: Mapped[str] = mapped_column(Text, default='{}')
    # The bottom tabs, a JSON list of screen keys; empty is the default (D67).
    tabs: Mapped[str] = mapped_column(Text, default='')
    # auto (as the device is set), light or dark (STANDARDS.md section 3).
    theme: Mapped[str] = mapped_column(String(8), default='auto', server_default='auto')


# ---------------------------------------------------------------- accounts etc.


class Account(Base, Owned):
    __tablename__ = 'accounts'
    # One name each, ignoring case (D95).
    __table_args__ = (_unique_name('accounts'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    type: Mapped[str] = mapped_column(String(20))
    opening_balance_cents: Mapped[int] = mapped_column(Integer, default=0)
    is_set_aside: Mapped[bool] = mapped_column(Boolean, default=False)
    loan_id: Mapped[int | None] = mapped_column(
        ForeignKey('loans.id', ondelete='SET NULL'), nullable=True
    )
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # The day the balance was last typed in by hand.
    balance_updated_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Bumped on every change: a save from a page loaded before another
    # change is refused (D95).
    version: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    __mapper_args__ = {'version_id_col': version}


class AccountBalance(Base, Owned):
    """A balance typed in for an account, one a day: the account's history, so
    a past day's balance is what was known then, not today's."""

    __tablename__ = 'account_balances'
    __table_args__ = (UniqueConstraint('account_id', 'date'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey('accounts.id', ondelete='CASCADE'))
    date: Mapped[date] = mapped_column(Date)
    balance_cents: Mapped[int] = mapped_column(Integer)
    # When it was typed in (UTC). What is put in later, dated its day, moves
    # it (D45). None for one typed before that: it holds its whole day.
    typed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Import(Base, Owned):
    """A batch of transactions from a statement import or Square sync, both gone
    (D37, D55). Nothing writes one now; their transactions still point here."""

    __tablename__ = 'imports'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey('accounts.id', ondelete='CASCADE'))
    file_name: Mapped[str] = mapped_column(String(255))
    stored_path: Mapped[str] = mapped_column(String(255), default='')
    status: Mapped[str] = mapped_column(String(20), default='pending')
    format: Mapped[str] = mapped_column(String(20), default='')
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    imported_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Category(Base, Owned):
    __tablename__ = 'categories'
    __table_args__ = (UniqueConstraint('user_id', 'name'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    is_business: Mapped[bool] = mapped_column(Boolean, default=False)
    is_deductible: Mapped[bool] = mapped_column(Boolean, default=False)
    is_income: Mapped[bool] = mapped_column(Boolean, default=False)
    # Moves between the user's own accounts: never spending, never income.
    is_transfer: Mapped[bool] = mapped_column(Boolean, default=False)
    # Where its line sits on the budget page: a group, and its place in it
    # (0 until moved by hand, then ordered before the budget-size fallback).
    budget_group_id: Mapped[int | None] = mapped_column(
        ForeignKey('budget_groups.id', ondelete='SET NULL'), nullable=True
    )
    budget_position: Mapped[int] = mapped_column(Integer, default=0)
    # The goal this line saves into: putting money aside counts as spent on it.
    # A goal can be saved from several lines.
    goal_id: Mapped[int | None] = mapped_column(
        ForeignKey('goals.id', ondelete='SET NULL'), nullable=True
    )


class BudgetGroup(Base, Owned):
    """A heading on the budget page that budget lines are grouped under."""

    __tablename__ = 'budget_groups'
    __table_args__ = (_unique_name('budget_groups'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    position: Mapped[int] = mapped_column(Integer, default=0)
    # Folded: the budget page shows only the group's totals.
    collapsed: Mapped[bool] = mapped_column(Boolean, default=False)


class Transaction(Base, Owned):
    __tablename__ = 'transactions'
    __table_args__ = (
        UniqueConstraint('account_id', 'dedup_hash'),
        Index('ix_transactions_user_date', 'user_id', 'date'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    account_id: Mapped[int] = mapped_column(
        ForeignKey('accounts.id', ondelete='CASCADE'), index=True
    )
    date: Mapped[date] = mapped_column(Date)
    amount_cents: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(String(500))
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey('categories.id', ondelete='SET NULL'), nullable=True, index=True
    )
    import_id: Mapped[int | None] = mapped_column(
        ForeignKey('imports.id', ondelete='CASCADE'), nullable=True, index=True
    )
    dedup_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # Written for a bill marked paid by hand, a payslip, spending taken off a
    # budget, money taken out of a goal, tax paid with a BAS from an account or
    # a loan repayment marked paid, so the account's balance moves with it
    # (D42, D49, D73, D75, D76). Deleted with it.
    bill_payment_id: Mapped[int | None] = mapped_column(
        ForeignKey('bill_payments.id', ondelete='CASCADE', use_alter=True),
        nullable=True,
        unique=True,
    )
    payslip_id: Mapped[int | None] = mapped_column(
        ForeignKey('payslips.id', ondelete='CASCADE'), nullable=True, unique=True
    )
    budget_spend_id: Mapped[int | None] = mapped_column(
        ForeignKey('budget_spends.id', ondelete='CASCADE'), nullable=True, unique=True
    )
    goal_move_id: Mapped[int | None] = mapped_column(
        ForeignKey('goal_moves.id', ondelete='CASCADE'), nullable=True, unique=True
    )
    # Tax paid with a BAS from an account (D75).
    tax_payment_id: Mapped[int | None] = mapped_column(
        ForeignKey('tax_payments.id', ondelete='CASCADE'), nullable=True, unique=True
    )
    # A home loan repayment marked paid (D76).
    loan_repayment_id: Mapped[int | None] = mapped_column(
        ForeignKey('loan_repayments.id', ondelete='CASCADE'), nullable=True, unique=True
    )


# ------------------------------------------------------------------------ bills


class Bill(Base, Owned):
    """A bill, paid from one of its owner's accounts and filed under a category."""

    __tablename__ = 'bills'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(120))
    amount_cents: Mapped[int] = mapped_column(Integer)
    frequency: Mapped[str] = mapped_column(String(20))
    next_due: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey('accounts.id', ondelete='SET NULL'), nullable=True
    )
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey('categories.id', ondelete='SET NULL'), nullable=True
    )
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Power, water, gas: each is paid at what it came to, and the amount
    # becomes the average of the last three paid (D66).
    varies: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # Bumped on every change: a save from a page loaded before another
    # change is refused (D95).
    version: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    __mapper_args__ = {'version_id_col': version}


class BillPayment(Base, Owned):
    """An occurrence of a bill, marked paid (matched or by hand)."""

    __tablename__ = 'bill_payments'
    __table_args__ = (UniqueConstraint('bill_id', 'user_id', 'due_date'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    bill_id: Mapped[int] = mapped_column(ForeignKey('bills.id', ondelete='CASCADE'), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    due_date: Mapped[date] = mapped_column(Date)
    paid_on: Mapped[date] = mapped_column(Date)
    # What was paid, as the bill said when it was marked paid. The budget
    # counts this, whatever the bill says later (D57).
    amount_cents: Mapped[int] = mapped_column(Integer)
    transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey('transactions.id', ondelete='CASCADE'), nullable=True, unique=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime)


# ----------------------------------------------------------------------- income


class PaySchedule(Base, Owned):
    __tablename__ = 'pay_schedules'
    __table_args__ = (_unique_name('pay_schedules'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    frequency: Mapped[str] = mapped_column(String(20))
    anchor_date: Mapped[date] = mapped_column(Date)
    net_cents: Mapped[int] = mapped_column(Integer)
    gross_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tax_withheld_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey('accounts.id', ondelete='SET NULL'), nullable=True
    )
    # Casual pay: expect the recent average of deposits whose description
    # contains match_text; net_cents is the guess until any arrive.
    # Irregular pay (D74) has no paydays: net_cents is a typical month until
    # it has paid anything, then the last year's average month, and
    # anchor_date is when it started.
    varies: Mapped[bool] = mapped_column(Boolean, default=False)
    match_text: Mapped[str] = mapped_column(String(120), default='')
    # Pay that varies, or irregular pay, expecting what it paid the same
    # month last year rather than its average (D77).
    seasonal: Mapped[bool] = mapped_column(Boolean, default=False)
    # Off for pay that all goes to tax or savings: the budget leaves it out
    # of what it expects to earn (D88). The forecast and tax still count it.
    in_budget: Mapped[bool] = mapped_column(Boolean, default=True)
    # Bumped on every change: a save from a page loaded before another
    # change is refused (D95).
    version: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    __mapper_args__ = {'version_id_col': version}


class PayPause(Base, Owned):
    """A spell a pay schedule pays nothing: a holiday, a job on hold (D87).
    Its paydays, or irregular pay's days, from `start_date` to `end_date`
    expect nothing; no `end_date` runs until it is resumed."""

    __tablename__ = 'pay_pauses'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    schedule_id: Mapped[int] = mapped_column(
        ForeignKey('pay_schedules.id', ondelete='CASCADE'), index=True
    )
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)


class Payslip(Base, Owned):
    __tablename__ = 'payslips'
    # One payslip per payday of a schedule. Unlinked payslips are one-offs.
    __table_args__ = (UniqueConstraint('schedule_id', 'payday'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    date: Mapped[date] = mapped_column(Date)
    gross_cents: Mapped[int] = mapped_column(Integer)
    tax_withheld_cents: Mapped[int] = mapped_column(Integer)
    net_cents: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(120), default='')
    # Where the net lands. A payslip dated after today is forecast as income.
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey('accounts.id', ondelete='SET NULL'), nullable=True
    )
    # The schedule payday this payslip records; it then stands in for that
    # payday's expected pay. Both null for a one-off (bonus, back pay). A
    # payment of irregular pay (D74) has its schedule and no payday.
    schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey('pay_schedules.id', ondelete='SET NULL'), nullable=True, index=True
    )
    payday: Mapped[dt.date | None] = mapped_column(Date, nullable=True)


# ------------------------------------------------------------------------ loans


class Loan(Base, Owned):
    __tablename__ = 'loans'
    __table_args__ = (_unique_name('loans'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    principal_cents: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date)
    term_months: Mapped[int] = mapped_column(Integer)
    repayment_frequency: Mapped[str] = mapped_column(String(20), default='monthly')
    # What is owed today, as the bank says. Projections start here.
    balance_cents: Mapped[int] = mapped_column(Integer)
    balance_date: Mapped[date] = mapped_column(Date)
    repayment_override_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # As the bank set it; None is one period after the start (D71).
    first_repayment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    repayment_account_id: Mapped[int | None] = mapped_column(
        ForeignKey('accounts.id', ondelete='SET NULL', use_alter=True), nullable=True
    )
    # Bumped on every change: a save from a page loaded before another
    # change is refused (D95).
    version: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    __mapper_args__ = {'version_id_col': version}

    rates: Mapped[list[LoanRate]] = relationship(
        back_populates='loan', cascade='all, delete-orphan', order_by='LoanRate.effective_date'
    )


class LoanRate(Base, Owned):
    __tablename__ = 'loan_rates'
    __table_args__ = (UniqueConstraint('loan_id', 'effective_date'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    loan_id: Mapped[int] = mapped_column(ForeignKey('loans.id', ondelete='CASCADE'), index=True)
    effective_date: Mapped[date] = mapped_column(Date)
    rate: Mapped[str] = mapped_column(String(12))

    loan: Mapped[Loan] = relationship(back_populates='rates')


class LoanRepayment(Base, Owned):
    """A scheduled repayment marked paid: it came off the repayment account
    (D76). Keeps what was paid, whatever the loan asks later."""

    __tablename__ = 'loan_repayments'
    __table_args__ = (UniqueConstraint('loan_id', 'due_date'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    loan_id: Mapped[int] = mapped_column(ForeignKey('loans.id', ondelete='CASCADE'), index=True)
    due_date: Mapped[date] = mapped_column(Date)
    amount_cents: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)


# ------------------------------------------------------------------ planning


class RecurringTransfer(Base, Owned):
    """A planned move between the user's own accounts, e.g. tax set-aside."""

    __tablename__ = 'recurring_transfers'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    from_account_id: Mapped[int] = mapped_column(ForeignKey('accounts.id', ondelete='CASCADE'))
    to_account_id: Mapped[int] = mapped_column(ForeignKey('accounts.id', ondelete='CASCADE'))
    amount_cents: Mapped[int] = mapped_column(Integer)
    frequency: Mapped[str] = mapped_column(String(20))
    anchor_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_tax_set_aside: Mapped[bool] = mapped_column(Boolean, default=False)


class Budget(Base, Owned):
    __tablename__ = 'budgets'
    __table_args__ = (UniqueConstraint('user_id', 'category_id'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey('categories.id', ondelete='CASCADE'))
    # What is allocated each month; this person's bills in the category are
    # paid out of it (D29).
    monthly_cents: Mapped[int] = mapped_column(Integer)
    # The amount as typed, for one cycle ($2,480 a year), so it reads back
    # exactly and a saved-up line saves exactly that over its cycle.
    total_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Use this amount instead of the rolling average in the forecast.
    use_in_forecast: Mapped[bool] = mapped_column(Boolean, default=False)
    # Spent every few months (rego, insurance): the monthly share is saved up
    # from saved_since, starting from saved_opening_cents, and spending comes
    # out of what is saved. 1 is an ordinary monthly budget.
    cycle_months: Mapped[int] = mapped_column(Integer, default=1)
    saved_since: Mapped[date | None] = mapped_column(Date, nullable=True)
    saved_opening_cents: Mapped[int] = mapped_column(Integer, default=0)


class BudgetSpend(Base, Owned):
    """Money taken off a category's budget by hand."""

    __tablename__ = 'budget_spends'
    __table_args__ = (Index('ix_budget_spends_user_date', 'user_id', 'date'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    category_id: Mapped[int] = mapped_column(ForeignKey('categories.id', ondelete='CASCADE'))
    date: Mapped[date] = mapped_column(Date)
    amount_cents: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(String(120), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime)


class Goal(Base, Owned):
    """Money set aside for something (a holiday, an emergency fund), usually
    inside one of the person's accounts. What it holds is its moves added up."""

    __tablename__ = 'goals'
    __table_args__ = (_unique_name('goals'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey('accounts.id', ondelete='SET NULL'), nullable=True
    )
    # Both optional: a goal without them is a bucket with no end.
    target_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Its money is not free to spend: the budget leaves it out of the accounts.
    keep_aside: Mapped[bool] = mapped_column(Boolean, default=True)
    # Done: kept for its history, no longer holding money aside.
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    # Holds the person's tax money: counted as set aside for tax. One per person.
    is_tax: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # Bumped on every change: a save from a page loaded before another
    # change is refused (D95).
    version: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    __mapper_args__ = {'version_id_col': version}

    moves: Mapped[list[GoalMove]] = relationship(
        back_populates='goal', cascade='all, delete-orphan', order_by='GoalMove.date'
    )


class GoalMove(Base, Owned):
    """Money put into a goal (positive) or taken out (negative), by hand."""

    __tablename__ = 'goal_moves'
    __table_args__ = (Index('ix_goal_moves_user_date', 'user_id', 'date'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    goal_id: Mapped[int] = mapped_column(ForeignKey('goals.id', ondelete='CASCADE'), index=True)
    date: Mapped[date] = mapped_column(Date)
    amount_cents: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(String(120), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # The budget spend recorded with it, when put aside from a budget line.
    # Removing either removes both (`goals.remove_move`, `goals.remove_spend`).
    spend_id: Mapped[int | None] = mapped_column(
        ForeignKey('budget_spends.id', ondelete='SET NULL'), nullable=True
    )

    goal: Mapped[Goal] = relationship(back_populates='moves')


class TaxDeduction(Base, Owned):
    """Total deductions a person claims for one financial year, typed in."""

    __tablename__ = 'tax_deductions'
    __table_args__ = (UniqueConstraint('user_id', 'year'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    # Financial year label, "2026-27".
    year: Mapped[str] = mapped_column(String(7))
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)


class TaxPayment(Base, Owned):
    """Income tax paid ahead with a BAS: a PAYG instalment (D75). It counts
    against the financial year of the quarter it is for, which can be the
    year before the day it was paid (April to June is paid in July)."""

    __tablename__ = 'tax_payments'
    __table_args__ = (Index('ix_tax_payments_user_quarter', 'user_id', 'quarter'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    date: Mapped[date] = mapped_column(Date)  # paid on
    quarter: Mapped[dt.date] = mapped_column(Date)  # the first day of the quarter it is for
    amount_cents: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # Taken out of the tax goal: that goal move, removed with it either way.
    # Deleting the goal keeps the payment, unlinked.
    goal_move_id: Mapped[int | None] = mapped_column(
        ForeignKey('goal_moves.id', ondelete='SET NULL'), nullable=True, unique=True
    )


class Scenario(Base, Owned):
    __tablename__ = 'scenarios'
    __table_args__ = (_unique_name('scenarios'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime)

    adjustments: Mapped[list[ScenarioAdjustment]] = relationship(
        back_populates='scenario', cascade='all, delete-orphan', order_by='ScenarioAdjustment.id'
    )


class ScenarioAdjustment(Base, Owned):
    __tablename__ = 'scenario_adjustments'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    scenario_id: Mapped[int] = mapped_column(
        ForeignKey('scenarios.id', ondelete='CASCADE'), index=True
    )
    kind: Mapped[str] = mapped_column(String(30))
    params: Mapped[dict[str, Any]] = mapped_column(JSON)

    scenario: Mapped[Scenario] = relationship(back_populates='adjustments')


class ForecastCache(Base):
    __tablename__ = 'forecast_cache'

    user_id: Mapped[int] = mapped_column(
        ForeignKey('users.id', ondelete='CASCADE'), primary_key=True
    )
    cache_key: Mapped[str] = mapped_column(String(120))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class NotificationLog(Base):
    __tablename__ = 'notification_log'
    __table_args__ = (UniqueConstraint('user_id', 'kind', 'key'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    key: Mapped[str] = mapped_column(String(120))
    sent_at: Mapped[datetime] = mapped_column(DateTime)
