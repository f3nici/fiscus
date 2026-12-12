"""The budget's history: what came in and went out each budget month, and each
line's pace over a year (D81); day-to-day spending this budget month against
the last (D80).

Out is what the budget counts as spent: spending taken off by hand, bills
marked paid (by due date, at what was paid, D57) and home loan repayments
made, as the budget page's Spent so far has them. In is payslips by their date,
but for pay kept out of the budget (D88), and income taken off an income line.
A month before records began (the first spend or bill marked paid) has no
figures rather than nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from fiscus.domain import history as H
from fiscus.domain import recurrence
from fiscus.models import (
    Bill,
    BillPayment,
    BudgetSpend,
    Category,
    GoalMove,
    PaySchedule,
    Payslip,
    User,
)
from fiscus.money import round_div
from fiscus.services import budgeting, ledger, loans

COUNT = 12
# The bars start at the first month with figures, but never fewer than this.
FEWEST_BARS = 6


@dataclass(frozen=True)
class Month:
    start: date
    end: date
    in_cents: int
    out_cents: int
    recorded: bool  # records had begun by its end
    under_way: bool  # it holds today, so its figures are so far

    @property
    def left_cents(self) -> int:
        return self.in_cents - self.out_cents


@dataclass(frozen=True)
class Line:
    """A budget line, or a home loan's repayments, month by month."""

    name: str
    href: str
    months: tuple[int | None, ...]  # spent each month; None before records began
    # A year at the pace of the budget months gone by: what was taken off by
    # hand on average, and its bills at what they come to in a year.
    year_cents: int | None
    bills_year_cents: int = 0

    @property
    def month_cents(self) -> int | None:
        return None if self.year_cents is None else round_div(self.year_cents, 12)

    @property
    def total_cents(self) -> int:
        return sum(m for m in self.months if m)

    @property
    def bars(self) -> list[int | None]:
        return H.scaled(self.months)


@dataclass(frozen=True)
class History:
    months: list[Month]
    lines: list[Line]
    since: date | None  # when records began

    @property
    def recorded(self) -> list[Month]:
        return [m for m in self.months if m.recorded]

    @property
    def complete(self) -> list[Month]:
        """Recorded budget months gone by, which a pace is taken from."""
        return [m for m in self.months if m.recorded and not m.under_way]

    @property
    def in_cents(self) -> int:
        return sum(m.in_cents for m in self.recorded)

    @property
    def out_cents(self) -> int:
        return sum(m.out_cents for m in self.recorded)

    @property
    def average_in_cents(self) -> int | None:
        done = self.complete
        return round_div(sum(m.in_cents for m in done), len(done)) if done else None

    @property
    def average_out_cents(self) -> int | None:
        done = self.complete
        return round_div(sum(m.out_cents for m in done), len(done)) if done else None

    @property
    def average_left_cents(self) -> int | None:
        done = self.complete
        return round_div(sum(m.left_cents for m in done), len(done)) if done else None

    @property
    def first_shown(self) -> int:
        """The first month drawn: the first with figures, so a short history
        is not mostly empty, but at least FEWEST_BARS from the end."""
        first = next((i for i, m in enumerate(self.months) if m.recorded), len(self.months))
        return max(0, min(first, len(self.months) - FEWEST_BARS))

    @property
    def shown(self) -> list[Month]:
        return self.months[self.first_shown :]

    @property
    def bars(self) -> list[tuple[Month, int | None, int | None]]:
        """Each month drawn with its in and out bars, out of 100 of the tallest."""
        both = H.scaled(
            [
                v
                for m in self.shown
                for v in ((m.in_cents, m.out_cents) if m.recorded else (None, None))
            ]
        )
        return [(m, both[2 * i], both[2 * i + 1]) for i, m in enumerate(self.shown)]

    def line_bars(self, line: Line) -> list[tuple[Month, int | None]]:
        """A line's bars for the months drawn."""
        return list(zip(self.shown, line.bars[self.first_shown :], strict=True))


def first_record(db: Session, user: User) -> date | None:
    """The first spend taken off a budget or bill marked paid, whichever came first."""
    found = [
        db.execute(
            select(func.min(BudgetSpend.date)).where(BudgetSpend.user_id == user.id)
        ).scalar(),
        db.execute(
            select(func.min(BillPayment.due_date)).where(BillPayment.user_id == user.id)
        ).scalar(),
    ]
    days = [d for d in found if d is not None]
    return min(days) if days else None


def day_to_day(db: Session, user: User, start: date, end: date) -> int:
    """Spending taken off a spending line by hand in [start, end]: not bills,
    not income, and not what was put aside from a line into a goal (D80)."""
    put_aside = select(GoalMove.id).where(GoalMove.spend_id == BudgetSpend.id).exists()
    total = db.execute(
        select(func.sum(BudgetSpend.amount_cents))
        .join(Category, Category.id == BudgetSpend.category_id)
        .where(
            BudgetSpend.user_id == user.id,
            BudgetSpend.date >= start,
            BudgetSpend.date <= end,
            Category.is_income.is_(False),
            Category.is_transfer.is_(False),
            ~put_aside,
        )
    ).scalar()
    return int(total or 0)


def pace(db: Session, user: User, today: date) -> H.Pace | None:
    """Day-to-day spending this budget month to today against the last budget
    month's to the same day (D80). None until something was taken off a
    budget before this budget month."""
    first = budgeting.start_day(db, user)
    start, _end = recurrence.month_period(today, first)
    began = db.execute(
        select(func.min(BudgetSpend.date)).where(BudgetSpend.user_id == user.id)
    ).scalar()
    if began is None or began >= start:
        return None
    before = recurrence.month_period(start - timedelta(days=1), first)
    point = H.same_point(start, today, before)
    return H.Pace(
        day=(today - start).days + 1,
        now_cents=day_to_day(db, user, start, today),
        then_cents=day_to_day(db, user, before[0], point),
        then_total_cents=day_to_day(db, user, *before),
    )


def history(db: Session, user: User, today: date, count: int = COUNT) -> History:
    """The last `count` budget months, this one last, side by side (D81)."""
    periods = H.periods(today, budgeting.start_day(db, user), count)
    lo, hi = periods[0][0], periods[-1][1]
    cats = {c.id: c for c in ledger.categories(db, user)}
    spending = {cid for cid, c in cats.items() if not c.is_income and not c.is_transfer}
    income = {cid for cid, c in cats.items() if c.is_income}
    spent = H.bucket(
        periods,
        db.execute(
            select(BudgetSpend.date, BudgetSpend.category_id, BudgetSpend.amount_cents).where(
                BudgetSpend.user_id == user.id, BudgetSpend.date >= lo, BudgetSpend.date <= hi
            )
        ),
    )
    paid = H.bucket(
        periods,
        db.execute(
            select(BillPayment.due_date, Bill.category_id, BillPayment.amount_cents)
            .join(Bill, Bill.id == BillPayment.bill_id)
            .where(
                BillPayment.user_id == user.id,
                BillPayment.due_date >= lo,
                BillPayment.due_date <= hi,
                Bill.category_id.is_not(None),
            )
        ),
    )
    slips = H.bucket(
        periods,
        (
            (d, 0, cents)
            for d, cents in db.execute(
                select(Payslip.date, Payslip.net_cents)
                .outerjoin(PaySchedule, PaySchedule.id == Payslip.schedule_id)
                .where(
                    Payslip.user_id == user.id,
                    Payslip.date >= lo,
                    Payslip.date <= hi,
                    # Pay kept out of the budget is not money in for it (D88).
                    or_(PaySchedule.id.is_(None), PaySchedule.in_budget.is_(True)),
                )
            )
        ),
    )
    made = [r for r in loans.scheduled(db, user, lo, hi, today) if r.made]
    repaid = H.bucket(periods, ((r.day, r.loan.id, r.cents) for r in made))
    since = first_record(db, user)

    months: list[Month] = []
    for i, (start, end) in enumerate(periods):
        out = (
            sum(v for k, v in spent[i].items() if k in spending)
            + sum(v for k, v in paid[i].items() if k in spending)
            + sum(repaid[i].values())
        )
        came = sum(slips[i].values()) + sum(v for k, v in spent[i].items() if k in income)
        months.append(
            Month(
                start,
                end,
                came,
                out,
                recorded=since is not None and since <= end,
                under_way=start <= today <= end,
            )
        )
    done = [i for i, m in enumerate(months) if m.recorded and not m.under_way]

    def series(values: list[int]) -> tuple[int | None, ...]:
        return tuple(v if months[i].recorded else None for i, v in enumerate(values))

    yearly = budgeting.bills_yearly(db, user, periods[-1][0])
    lines: list[Line] = []
    for cid in spending:
        hand = [spent[i].get(cid, 0) for i in range(len(periods))]
        each = series([hand[i] + paid[i].get(cid, 0) for i in range(len(periods))])
        bills_year = yearly.get(cid, 0)
        if not any(each) and not bills_year:
            continue
        at_pace = H.year_at_pace([hand[i] for i in done])
        lines.append(
            Line(
                cats[cid].name,
                f'/budget#line-{cid}',
                each,
                None if at_pace is None else at_pace + bills_year,
                bills_year,
            )
        )
    by_loan = {r.loan.id: r.loan for r in made}
    for loan_id, loan in by_loan.items():
        each = series([repaid[i].get(loan_id, 0) for i in range(len(periods))])
        if not any(each):
            continue
        lines.append(
            Line(
                f'{loan.name} repayments',
                f'/loans/{loan_id}',
                each,
                H.year_at_pace([repaid[i].get(loan_id, 0) for i in done]),
            )
        )
    lines.sort(key=lambda x: (-(x.year_cents or 0), -x.total_cents, x.name.lower()))
    return History(months, lines, since)
