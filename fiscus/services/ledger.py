"""Balances, spending summaries and categorisation over one user's transactions."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from fiscus.clock import Clock, utcnow_naive
from fiscus.models import (
    Account,
    AccountBalance,
    Bill,
    BillPayment,
    Budget,
    BudgetSpend,
    Category,
    GoalMove,
    LoanRepayment,
    Payslip,
    TaxPayment,
    Transaction,
    User,
)
from fiscus.money import fmt
from fiscus.services.access import owned
from fiscus.services.users import settings_for

# Transactions shown on an account as moving it since its balance was typed in.
MOVES_SHOWN = 30


def accounts(db: Session, user: User, *, include_archived: bool = False) -> list[Account]:
    q = owned(Account, user).order_by(Account.name)
    if not include_archived:
        q = q.where(Account.archived.is_(False))
    return list(db.execute(q).scalars())


def _put_in_after(db: Session, user: User) -> dict[int, int]:
    """For each balance typed in, the transactions dated its day that were put
    in after it was typed: it could not have had them (D45). Keyed by the
    balance's id."""
    return {
        bid: int(total)
        for bid, total in db.execute(
            select(AccountBalance.id, func.sum(Transaction.amount_cents))
            .join(
                Transaction,
                and_(
                    Transaction.account_id == AccountBalance.account_id,
                    Transaction.date == AccountBalance.date,
                    Transaction.created_at > AccountBalance.typed_at,
                ),
            )
            .where(AccountBalance.user_id == user.id, Transaction.user_id == user.id)
            .group_by(AccountBalance.id)
        )
    }


def _last_rows(db: Session, user: User, as_of: date) -> dict[int, AccountBalance]:
    """Each account's last balance typed in on or before `as_of`."""
    out: dict[int, AccountBalance] = {}
    for r in db.execute(
        owned(AccountBalance, user)
        .where(AccountBalance.date <= as_of)
        .order_by(AccountBalance.date)
    ).scalars():
        out[r.account_id] = r
    return out


def typed_days(db: Session, user: User, as_of: date) -> dict[int, date]:
    """The day of each account's last balance typed in on or before `as_of`."""
    return {aid: r.date for aid, r in _last_rows(db, user, as_of).items()}


def _last_typed(db: Session, user: User, as_of: date) -> dict[int, tuple[date, int]]:
    """Each account's last balance typed in on or before `as_of`, as at the
    end of its day: with what was put in that day after it was typed."""
    late = _put_in_after(db, user)
    return {
        aid: (r.date, r.balance_cents + late.get(r.id, 0))
        for aid, r in _last_rows(db, user, as_of).items()
    }


def _holds(r: AccountBalance) -> ColumnElement[bool]:
    """Transactions the typed balance `r` already has: dated before its day,
    or on it and put in before it was typed (all of that day, if no time)."""
    if r.typed_at is None:
        return Transaction.date <= r.date
    return or_(
        Transaction.date < r.date,
        and_(Transaction.date == r.date, Transaction.created_at <= r.typed_at),
    )


def balances(db: Session, user: User, as_of: date) -> dict[int, int]:
    """Each account's balance at the end of `as_of`: the last balance typed in
    on or before it, plus the transactions dated after that day and those put
    in on its day after it was typed (D45). An account never typed in is its
    opening balance plus every transaction to `as_of`."""
    accts = accounts(db, user, include_archived=True)
    typed = _last_typed(db, user, as_of)
    out = {a.id: typed[a.id][1] if a.id in typed else a.opening_balance_cents for a in accts}
    for aid, day, total in db.execute(
        select(Transaction.account_id, Transaction.date, func.sum(Transaction.amount_cents))
        .where(Transaction.user_id == user.id, Transaction.date <= as_of)
        .group_by(Transaction.account_id, Transaction.date)
    ):
        on = typed.get(aid)
        if aid in out and (on is None or day > on[0]):
            out[aid] += int(total)
    return out


def set_balance(db: Session, clock: Clock, user: User, acct: Account, cents: int) -> None:
    """Keep `cents` as the account's balance now, in its history: it has
    everything put in so far, dated today or before."""
    today = clock.today()
    acct.balance_updated_on = today
    row = db.execute(
        owned(AccountBalance, user).where(
            AccountBalance.account_id == acct.id, AccountBalance.date == today
        )
    ).scalar_one_or_none()
    if row is None:
        row = AccountBalance(user_id=user.id, account_id=acct.id, date=today)
        db.add(row)
    row.balance_cents = cents
    row.typed_at = utcnow_naive(clock)
    db.flush()


def moved_since_typed(db: Session, user: User, acct: Account, today: date) -> list[Transaction]:
    """What has moved the account since its balance was last typed in, newest
    first: bills marked paid, payslips and anything synced. Nothing for an
    account never typed in."""
    on = _last_rows(db, user, today).get(acct.id)
    if on is None:
        return []
    return list(
        db.execute(
            owned(Transaction, user)
            .where(
                Transaction.account_id == acct.id,
                Transaction.date <= today,
                ~_holds(on),
            )
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .limit(MOVES_SHOWN)
        ).scalars()
    )


def spending_account(db: Session, user: User, accts: list[Account]) -> int | None:
    pref = settings_for(db, user).spending_account_id
    if pref and any(a.id == pref for a in accts):
        return pref
    for kind in ('transaction', 'offset', 'savings', 'credit_card'):
        for a in accts:
            if a.type == kind and not a.is_set_aside:
                return a.id
    return accts[0].id if accts else None


def paid_into(db: Session, user: User, account_id: int | None) -> int | None:
    """The account money for `account_id` goes in or out of: that one while it
    is open, else the spending account, as the forecast has it."""
    accts = accounts(db, user)
    if account_id is not None and any(a.id == account_id for a in accts):
        return account_id
    return spending_account(db, user, accts)


type Link = Payslip | BillPayment | BudgetSpend | GoalMove | TaxPayment | LoanRepayment


def _link(link: Link) -> tuple[InstrumentedAttribute[int | None], str]:
    """The transaction column that points at `link`, and its dedup prefix."""
    if isinstance(link, Payslip):
        return Transaction.payslip_id, 'payslip'
    if isinstance(link, BillPayment):
        return Transaction.bill_payment_id, 'bill-payment'
    if isinstance(link, GoalMove):
        return Transaction.goal_move_id, 'goal-move'
    if isinstance(link, TaxPayment):
        return Transaction.tax_payment_id, 'tax-payment'
    if isinstance(link, LoanRepayment):
        return Transaction.loan_repayment_id, 'loan-repayment'
    return Transaction.budget_spend_id, 'budget-spend'


def linked(db: Session, user: User, link: Link) -> Transaction | None:
    """The transaction `follow` wrote for `link`, if any."""
    col, _prefix = _link(link)
    return db.execute(owned(Transaction, user).where(col == link.id)).scalar_one_or_none()


def follow(
    db: Session,
    clock: Clock,
    user: User,
    link: Link,
    *,
    account_id: int | None,
    day: date,
    cents: int,
    description: str,
    category_id: int | None = None,
) -> None:
    """Move an account's balance with a payslip, a bill marked paid by hand
    (D42), spending taken off a budget (D49), money taken out of a goal
    (D73), tax paid with a BAS from an account (D75) or a loan repayment
    marked paid (D76): one transaction linked to it,
    changed when it is and deleted with it (the foreign key cascades). It goes
    into `paid_into(account_id)`. Nothing is written for a zero amount or a
    person with no accounts."""
    col, prefix = _link(link)
    txn = linked(db, user, link)
    target = paid_into(db, user, account_id)
    if target is None or cents == 0:
        if txn is not None:
            db.delete(txn)
            db.flush()
        return
    if txn is None:
        txn = Transaction(
            user_id=user.id, dedup_hash=f'{prefix}:{link.id}', created_at=utcnow_naive(clock)
        )
        setattr(txn, col.key, link.id)
        db.add(txn)
    txn.account_id = target
    txn.date = day
    txn.amount_cents = cents
    txn.description = description[:500]
    txn.category_id = category_id
    db.flush()


def held(db: Session, user: User, link: Link, today: date) -> tuple[str, date] | None:
    """The account and day of the balance typed in that already has the
    transaction of a payslip, bill, spend, goal move or loan repayment, so it
    moved nothing;
    None if it counts, is still to come, or wrote nothing."""
    col, _prefix = _link(link)
    txn = linked(db, user, link)
    if txn is None or txn.date > today:
        return None
    on = _last_rows(db, user, today).get(txn.account_id)
    if (
        on is None
        or db.execute(select(Transaction.id).where(col == link.id, _holds(on))).first() is None
    ):
        return None
    acct = db.get(Account, txn.account_id)
    return (acct.name if acct else 'Its account'), on.date


def now_at(db: Session, user: User, before: dict[int, int], today: date) -> str:
    """'. Everyday is now $812.40' for each account whose balance today is no
    longer `before`, for a flash message; empty when none moved."""
    after = balances(db, user, today)
    names = {a.id: a.name for a in accounts(db, user, include_archived=True)}
    moved = [
        f'{names[aid]} is now {fmt(cents)}'
        for aid, cents in after.items()
        if cents != before.get(aid, cents)
    ]
    return '. ' + ', '.join(moved) if moved else ''


def balance_history(
    db: Session,
    user: User,
    account_ids: list[int],
    start: date,
    end: date,
    *,
    credit_only: bool = False,
) -> tuple[dict[date, int], date]:
    """The accounts' combined end-of-day balance for each day in [start, end],
    as known on the day, and the first day all of them are known. With
    `credit_only`, an account overdrawn on a day counts as nothing that day,
    as an offset account does (`loan.offset_of`).

    An account's balance is its last typed-in figure on or before the day,
    with any transactions after it added (D45). Before its first one the account is
    unknown and left out. An account never typed in (transactions only) is its
    opening balance and transactions, as before.
    """
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    out = dict.fromkeys(days, 0)
    known_from = start
    if not account_ids:
        return out, known_from
    accts = {a.id: a for a in accounts(db, user, include_archived=True) if a.id in account_ids}
    records: dict[int, list[tuple[date, int]]] = defaultdict(list)
    late = _put_in_after(db, user)
    for r in db.execute(
        owned(AccountBalance, user)
        .where(AccountBalance.account_id.in_(account_ids), AccountBalance.date <= end)
        .order_by(AccountBalance.date)
    ).scalars():
        records[r.account_id].append((r.date, r.balance_cents + late.get(r.id, 0)))
    moves: dict[int, list[tuple[date, int]]] = defaultdict(list)
    for aid, d, amt in db.execute(
        select(Transaction.account_id, Transaction.date, Transaction.amount_cents)
        .where(
            Transaction.user_id == user.id,
            Transaction.account_id.in_(account_ids),
            Transaction.date <= end,
        )
        .order_by(Transaction.date)
    ):
        moves[aid].append((d, amt))
    for aid, acct in accts.items():
        moved = _Running(moves[aid])
        recs = records.get(aid)
        floor = 0 if credit_only else None
        if not recs:
            for day in days:
                out[day] += _at_least(acct.opening_balance_cents + moved.to(day), floor)
            continue
        rec_dates = [d for d, _ in recs]
        known_from = max(known_from, rec_dates[0])
        for day in days:
            i = bisect_right(rec_dates, day) - 1
            if i < 0:
                continue
            on, cents = recs[i]
            out[day] += _at_least(cents + moved.to(day) - moved.to(on), floor)
    return out, known_from


def _at_least(cents: int, floor: int | None) -> int:
    return cents if floor is None else max(floor, cents)


class _Running:
    """Transactions added up to any day, from a date-ordered list."""

    def __init__(self, moves: list[tuple[date, int]]) -> None:
        self.dates = [d for d, _ in moves]
        self.totals = [0]
        for _d, amt in moves:
            self.totals.append(self.totals[-1] + amt)

    def to(self, day: date) -> int:
        return self.totals[bisect_right(self.dates, day)]


# The dedup key of a spend's transaction kept when its category was deleted
# (D58), of money taken out of a goal kept when the goal was (D73), or of a
# loan repayment kept when the loan was (D76). Like their own, it stays out
# of the spending average.
KEPT = 'kept-spend:'


def keep_spent(db: Session, user: User, cat: Category) -> int:
    """Unlink the transactions of `cat`'s spends, so deleting the category
    (and its spends with it) leaves the money they took off accounts off
    (D58). Each gets a key of its own: a deleted spend's id can come back."""
    spends = select(BudgetSpend.id).where(BudgetSpend.category_id == cat.id)
    kept = list(
        db.execute(
            owned(Transaction, user).where(Transaction.budget_spend_id.in_(spends))
        ).scalars()
    )
    for txn in kept:
        txn.budget_spend_id = None
        txn.dedup_hash = f'{KEPT}{txn.id}'
    db.flush()
    return len(kept)


def keep_taken_out(db: Session, user: User, goal_id: int) -> None:
    """Unlink the transactions of money taken out of the goal, so deleting it
    (and its moves with it) leaves what was spent off its accounts (D73), as
    deleting a category does (D58)."""
    moves = select(GoalMove.id).where(GoalMove.goal_id == goal_id)
    for txn in db.execute(
        owned(Transaction, user).where(Transaction.goal_move_id.in_(moves))
    ).scalars():
        txn.goal_move_id = None
        txn.dedup_hash = f'{KEPT}{txn.id}'
    db.flush()


def keep_repaid(db: Session, user: User, loan_id: int) -> None:
    """Unlink the transactions of the loan's repayments marked paid, so
    deleting it (and them with it) leaves what was repaid off its accounts
    (D76), as deleting a goal does (D73)."""
    marked = select(LoanRepayment.id).where(LoanRepayment.loan_id == loan_id)
    for txn in db.execute(
        owned(Transaction, user).where(Transaction.loan_repayment_id.in_(marked))
    ).scalars():
        txn.loan_repayment_id = None
        txn.dedup_hash = f'{KEPT}{txn.id}'
    db.flush()


def categories(db: Session, user: User) -> list[Category]:
    return list(db.execute(owned(Category, user).order_by(Category.name)).scalars())


def spend_usage(db: Session, user: User, today: date) -> dict[int, int]:
    """How often each category had spending taken off it in the last year,
    so the ones used most come first where a category is chosen (D85)."""
    return {
        int(cid): int(n)
        for cid, n in db.execute(
            select(BudgetSpend.category_id, func.count())
            .where(BudgetSpend.user_id == user.id, BudgetSpend.date >= today - timedelta(days=365))
            .group_by(BudgetSpend.category_id)
        )
    }


def bill_usage(db: Session, user: User) -> dict[int, int]:
    """How many bills each category holds, for choosing a bill's (D85)."""
    return {
        int(cid): int(n)
        for cid, n in db.execute(
            select(Bill.category_id, func.count())
            .where(Bill.user_id == user.id, Bill.category_id.is_not(None))
            .group_by(Bill.category_id)
        )
        if cid is not None
    }


def category_named(db: Session, user: User, name: str) -> Category:
    """This person's category by name, ignoring case; made if missing."""
    name = name.strip()
    # Older data can hold names differing only in case: the exact one, else the first.
    cat = (
        db.execute(
            owned(Category, user)
            .where(func.lower(Category.name) == name.lower())
            .order_by(Category.name != name, Category.id)
        )
        .scalars()
        .first()
    )
    if cat is None:
        cat = Category(user_id=user.id, name=name[:80])
        db.add(cat)
        db.flush()
    return cat


def category_exists(db: Session, user: User, name: str, besides: Category | None = None) -> bool:
    """Whether this person has another category by this name, ignoring case."""
    q = owned(Category, user).where(func.lower(Category.name) == name.strip().lower())
    if besides is not None:
        q = q.where(Category.id != besides.id)
    return db.execute(q.limit(1)).first() is not None


def move_aside(db: Session, user: User, name: str, besides: Category) -> Category | None:
    """Free `name` for `besides` when another category has it but is no longer
    in the budget: that one is renamed "<name> (old)", keeping its history.
    Returns the category in the way when it is still a budget line."""
    others = list(
        db.execute(
            owned(Category, user).where(
                func.lower(Category.name) == name.strip().lower(), Category.id != besides.id
            )
        ).scalars()
    )
    for other in others:
        if db.execute(owned(Budget, user).where(Budget.category_id == other.id)).first():
            return other
    for other in others:
        base = other.name[:70]
        aside, n = f'{base} (old)', 2
        while category_exists(db, user, aside):
            aside, n = f'{base} (old {n})', n + 1
        other.name = aside
        db.flush()
    return None
