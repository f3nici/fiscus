"""Loan maths, the forecast engine and tax, against hand-calculated cases."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from fiscus.domain import loan as L
from fiscus.domain import tax
from fiscus.domain.forecast import (
    BudgetLine,
    Flow,
    ForecastInput,
    ScenarioError,
    apply_scenario,
    months_ahead,
    run,
    still_to_spend,
    trend,
)
from fiscus.money import round_div

# ---------------------------------------------------------------------- loan


def test_standard_repayment() -> None:
    # $500,000 at 6 % over 30 years monthly: the textbook $2,997.75.
    assert L.repayment(500_000_00, Decimal('6'), 360, 12) == 2_997_75
    # Zero rate is principal over periods.
    assert L.repayment(120_000_00, Decimal('0'), 120, 12) == 1_000_00
    # $300,000 at 5.5 % over 25 years fortnightly, a year of 365.25 days (D70):
    # r = 0.055 x 14 / 365.25, n = 25 x 365.25 / 14 = 652.23.
    fortnights = L.PERIODS_PER_YEAR['fortnightly']
    assert L.repayment(300_000_00, Decimal('5.5'), 25 * fortnights, fortnights) == 846_88


def spec(**kw: object) -> L.LoanSpec:
    base: dict[str, object] = dict(
        id=1,
        name='Home',
        principal_cents=500_000_00,
        start_date=date(2026, 1, 15),
        term_months=360,
        frequency='monthly',
        balance_cents=500_000_00,
        balance_date=date(2026, 1, 15),
        rates=[(date(2026, 1, 15), Decimal('6'))],
        account_id=10,
        offset_account_ids=(11,),
    )
    base.update(kw)
    return L.LoanSpec(**base)  # type: ignore[arg-type]


def test_interest_is_daily_on_balance_less_offset_and_charged_monthly() -> None:
    s = spec()
    sim = L.LoanSim(s)
    day = s.start_date
    charged_on = []
    # 31 days from 16 Jan to 15 Feb with a constant $100,000 offset.
    while day < date(2026, 2, 15):
        day += timedelta(days=1)
        sim.repayments_due(day)
        before = sim.interest_charged
        sim.end_of_day(day, 100_000_00)
        if sim.interest_charged != before:
            charged_on.append(day)
    # 30 days on $400,000, then the 15 Feb repayment lands before that day's
    # interest: 400,000 x 6 % / 365 x 30 + 397,002.25 x 6 % / 365 = $2,037.86
    assert sim.interest_charged == 2_037_86
    assert charged_on == [date(2026, 2, 15)]


def test_offset_larger_than_loan_means_no_interest() -> None:
    sim = L.LoanSim(spec(balance_cents=50_000_00))
    for i in range(1, 40):
        sim.end_of_day(date(2026, 1, 15) + timedelta(days=i), 80_000_00)
    assert sim.interest_charged == 0


def test_repayment_on_anniversary_reduces_balance() -> None:
    sim = L.LoanSim(spec())
    assert sim.repayments_due(date(2026, 2, 14)) == []
    assert sim.repayments_due(date(2026, 2, 15)) == [(2_997_75, 10)]
    assert sim.balance == 500_000_00 - 2_997_75


def test_rate_change_reprices_over_the_remaining_term() -> None:
    s = spec(rates=[(date(2026, 1, 15), Decimal('6')), (date(2026, 3, 1), Decimal('7'))])
    sim = L.LoanSim(s)
    sim.repayments_due(date(2026, 3, 1))
    remaining = s.periods_between(date(2026, 3, 1))
    # 15 Mar 2026 to 15 Jan 2056 inclusive.
    assert remaining == 359
    assert sim.payment == L.repayment(sim.balance, Decimal('7'), 359, 12)
    assert sim.payment > 2_997_75


def test_a_rate_change_on_a_repayment_day_counts_that_repayment() -> None:
    """That day's repayment is at the new amount, so it is one of those the
    loan is repriced over: as for a change the day before."""

    def repriced(on: date) -> tuple[int, date | None]:
        s = spec(rates=[(date(2026, 1, 15), Decimal('6')), (on, Decimal('7'))])
        sim = L.LoanSim(s)
        day = s.start_date
        while day <= on:
            day += timedelta(days=1)
            sim.repayments_due(day)
            sim.end_of_day(day, 0)
        return sim.payment, L.project_payoff(s, s.start_date, lambda _d: 0).paid_off

    # 15 Mar 2026 to 15 Jan 2056 is 359 repayments either way, so the loan
    # ends on its term, not a month early.
    on_the_day = repriced(date(2026, 3, 15))
    assert on_the_day == repriced(date(2026, 3, 14))
    assert on_the_day[1] == date(2056, 1, 15)


def test_rate_change_before_the_balance_date_reprices_from_that_balance() -> None:
    s = spec(
        balance_cents=490_000_00,
        balance_date=date(2026, 9, 20),
        rates=[(date(2026, 1, 15), Decimal('6')), (date(2026, 8, 1), Decimal('5.5'))],
    )
    remaining = s.periods_between(date(2026, 9, 20))
    assert L.LoanSim(s).payment == L.repayment(490_000_00, Decimal('5.5'), remaining, 12)
    # Set by hand still wins.
    assert L.LoanSim(spec(repayment_override_cents=3_500_00)).payment == 3_500_00


def test_repayments_list_follows_a_later_rate_change() -> None:
    s = spec(rates=[(date(2026, 1, 15), Decimal('6')), (date(2026, 4, 1), Decimal('7'))])
    got = dict(L.repayments(s, date(2026, 2, 1), date(2026, 5, 31)))
    assert list(got) == [date(2026, m, 15) for m in (2, 3, 4, 5)]
    assert got[date(2026, 2, 15)] == got[date(2026, 3, 15)] == 2_997_75
    assert got[date(2026, 4, 15)] == got[date(2026, 5, 15)] > 2_997_75


def test_payoff_without_offset_runs_the_full_term_and_offset_shortens_it() -> None:
    s = spec()
    without = L.project_payoff(s, s.start_date, lambda _d: 0)
    with_offset = L.project_payoff(s, s.start_date, lambda _d: 100_000_00)
    assert without.paid_off is not None and with_offset.paid_off is not None
    # Daily accrual makes the last payment land within a month of the 30-year term.
    assert abs((without.paid_off - date(2056, 1, 15)).days) <= 31
    assert with_offset.paid_off < without.paid_off - timedelta(days=365 * 7)
    assert with_offset.total_interest < without.total_interest


def anz(**kw: object) -> L.LoanSpec:
    # ANZ's weekly minimum on this was $914.63 (D70).
    base: dict[str, object] = dict(
        principal_cents=623_774_90,
        start_date=date(2026, 10, 26),
        frequency='weekly',
        balance_cents=623_774_90,
        balance_date=date(2026, 10, 26),
        rates=[(date(2026, 10, 26), Decimal('6.59'))],
    )
    base.update(kw)
    return spec(**base)


def test_weekly_repayment_is_worked_on_a_year_of_365_25_days() -> None:
    # r = 0.0659 x 7 / 365.25, n = 30 x 365.25 / 7 = 1,565.36 weeks, not
    # 0.0659 / 52 over 1,560 ($917.77).
    assert anz().scheduled_repayment() == 914_63
    assert anz(principal_cents=624_000_00).scheduled_repayment() == 914_96
    # Daily interest charged monthly pays it off within weeks of the term,
    # where 52 weeks a year was five months early.
    paid_off = L.project_payoff(anz(), date(2026, 10, 26), lambda _d: 0).paid_off
    assert paid_off is not None
    assert date(2056, 8, 26) < paid_off <= date(2056, 10, 26)


def test_weekly_rate_change_reprices_over_the_days_left() -> None:
    s = anz(rates=[(date(2026, 10, 26), Decimal('6.59')), (date(2027, 1, 1), Decimal('6.34'))])
    sim = L.LoanSim(s)
    day = s.balance_date
    while day < date(2027, 1, 1):
        day += timedelta(days=1)
        sim.repayments_due(day)
        sim.end_of_day(day, 0)
    # 1 Jan 2027 to 26 Oct 2056 is 10,891 days.
    assert s.periods_between(date(2027, 1, 1)) == Decimal(10_891) / 7
    weeks = L.PERIODS_PER_YEAR['weekly']
    assert sim.payment == L.repayment(sim.balance, Decimal('6.34'), Decimal(10_891) / 7, weeks)
    assert sim.payment < 914_63


def test_a_rate_the_same_as_before_is_no_change() -> None:
    # Entered the day after settlement at the same rate: a later balance does
    # not reprice the repayment from it.
    s = anz(
        rates=[(date(2026, 10, 27), Decimal('6.59'))],
        balance_cents=622_000_00,
        balance_date=date(2026, 11, 20),
    )
    assert s.scheduled_repayment() == 914_63
    moved = anz(
        rates=[(date(2026, 10, 26), Decimal('6.59')), (date(2026, 11, 1), Decimal('6.84'))],
        balance_cents=622_000_00,
        balance_date=date(2026, 11, 20),
    )
    weeks = L.PERIODS_PER_YEAR['weekly']
    left = moved.periods_between(date(2026, 11, 20))
    assert moved.scheduled_repayment() == L.repayment(622_000_00, Decimal('6.84'), left, weeks)


def test_repayments_run_from_the_first_repayment_date() -> None:
    # Settled Monday 26 Oct, the bank's first repayment Thursday 5 Nov (D71).
    s = anz(first_repayment=date(2026, 11, 5))
    got = L.repayments(s, date(2026, 10, 27), date(2026, 11, 20))
    assert got == [
        (date(2026, 11, 5), 914_63),
        (date(2026, 11, 12), 914_63),
        (date(2026, 11, 19), 914_63),
    ]
    assert s.next_repayment(date(2026, 10, 27)) == date(2026, 11, 5)
    assert s.next_repayment(date(2026, 11, 6)) == date(2026, 11, 12)
    assert s.next_repayment(date(2056, 10, 27)) is None
    # Without one, a week after settlement.
    assert [d for d, _ in L.repayments(anz(), date(2026, 10, 27), date(2026, 11, 20))] == [
        date(2026, 11, 2),
        date(2026, 11, 9),
        date(2026, 11, 16),
    ]
    # Interest is charged on settlement's day of the month either way.
    assert L.is_charge_day(s, date(2026, 11, 26)) and not L.is_charge_day(s, date(2026, 11, 5))


def test_monthly_repayments_from_the_first_repayment_date() -> None:
    # Settled 15 Jan 2026, repaid on the 1st from 1 Feb.
    s = spec(first_repayment=date(2026, 2, 1))
    days = s.repayment_days(date(2026, 1, 1), date(2026, 4, 30))
    assert days == [date(2026, m, 1) for m in (2, 3, 4)]
    # After 15 Feb: 1 Mar 2026 to 1 Jan 2056, before maturity on 15 Jan 2056.
    assert s.periods_between(date(2026, 2, 15)) == 359
    # Without one, the anniversary keeps its day: 31 Jan, 28 Feb, 31 Mar.
    end_of_month = spec(start_date=date(2026, 1, 31), balance_date=date(2026, 1, 31))
    assert end_of_month.repayment_days(date(2026, 1, 1), date(2026, 4, 30)) == [
        date(2026, 2, 28),
        date(2026, 3, 31),
        date(2026, 4, 30),
    ]


def test_interest_saved_hand_calculated() -> None:
    days = {date(2026, 9, d): 50_000_00 for d in range(1, 31)}
    # $50,000 x 6 % / 365 x 30 = $246.58
    assert L.interest_saved(500_000_00, [(date(2026, 1, 1), Decimal('6'))], days) == 246_58


# ------------------------------------------------------------------ forecast


def base_input(**kw: object) -> ForecastInput:
    inp = ForecastInput(
        today=date(2026, 10, 1),
        days=30,
        balances={1: 1_000_00, 2: 5_000_00},
        account_names={1: 'Everyday', 2: 'Savings'},
        account_types={1: 'transaction', 2: 'savings'},
    )
    for k, v in kw.items():
        setattr(inp, k, v)
    return inp


def test_forecast_hand_calculated() -> None:
    inp = base_input(
        flows=[
            Flow(date(2026, 10, 2), 1, 2_000_00, 'pay', 'Salary'),
            Flow(date(2026, 10, 5), 1, -1_500_00, 'bill', 'Rent'),
            Flow(date(2026, 10, 5), 2, 100_00, 'transfer', 'Save'),
            Flow(date(2026, 10, 5), 1, -100_00, 'transfer', 'Save'),
        ],
        daily={1: Decimal(-10_00)},
    )
    r = run(inp)
    assert r.dates[0] == date(2026, 10, 1) and len(r.dates) == 31
    assert r.accounts[1][0] == 1_000_00
    # 2 Oct: 1000 + 2000 - 10 = 2990
    assert r.accounts[1][1] == 2_990_00
    # 5 Oct: 2990 - 10 - 10 - 1500 - 100 - 10 = 1360
    assert r.accounts[1][4] == 1_360_00
    assert r.accounts[2][4] == 5_100_00
    # 31 Oct: 1000 + 2000 - 1600 - 300 = 1100
    assert r.accounts[1][-1] == 1_100_00
    assert r.combined[-1] == 1_100_00 + 5_100_00
    assert r.month_end[0]['date'] == date(2026, 10, 31)


def test_forecast_trend_is_the_line_of_best_fit() -> None:
    # Pay every other day: the line rises 200 a day through the middle of it.
    t = trend([0, 1000, 0, 1000])
    assert t.line == [200, 400, 600, 800]
    assert t.per_month == 6088  # 200 x 365.25 / 12 = 6,087.5
    r = run(base_input(days=2, flows=[Flow(date(2026, 10, 3), 1, 1_00, 'pay', 'Salary')]))
    assert r.combined == [6_000_00, 6_000_00, 6_001_00]
    # Rising 50 cents a day from 5,999.83 and a third.
    assert r.trend.line == [5_999_83, 6_000_33, 6_000_83]
    assert r.trend.per_month == 15_22
    assert trend([5]).line == [5] and trend([5]).per_month == 0


def test_still_to_spend_follows_the_forecast_through_budget_months() -> None:
    oct_1 = date(2026, 10, 1)
    groceries = BudgetLine(
        left_cents=300_00,
        monthly_cents=400_00,
        per_day=Fraction(10_00),
        # Due this month and next; one overdue from September is paid tomorrow
        # but was never this month's.
        bills=(
            (date(2026, 10, 2), date(2026, 9, 20), 50_00),
            (date(2026, 10, 10), date(2026, 10, 10), 40_00),
            (date(2026, 11, 10), date(2026, 11, 10), 40_00),
        ),
    )
    rego = BudgetLine(
        left_cents=500_00,
        monthly_cents=75_00,
        per_day=Fraction(0),
        bills=((date(2026, 11, 20), date(2026, 11, 20), 900_00),),
        saved=True,
    )
    over = BudgetLine(left_cents=-20_00, monthly_cents=100_00, per_day=Fraction(0))
    loan = [(d, d, 2_000_00) for d in (date(2026, 10, 15), date(2026, 11, 15))]
    r = still_to_spend(oct_1, 60, 1, [groceries, rego, over], loan)
    day = {oct_1 + timedelta(days=i): v for i, v in enumerate(r)}
    # Today: what each line has left (nothing for one overspent) and the loan.
    assert day[oct_1] == 300_00 + 500_00 + 2_000_00
    assert day[date(2026, 10, 2)] == 290_00 + 500_00 + 2_000_00
    assert day[date(2026, 10, 10)] == 300_00 - 90_00 - 40_00 + 500_00 + 2_000_00
    assert day[date(2026, 10, 15)] == 300_00 - 140_00 - 40_00 + 500_00
    # Groceries ran out on 27 October at the forecast's pace.
    assert day[date(2026, 10, 31)] == 500_00
    # A new budget month: each line's budget again, on top of what rego holds.
    assert day[date(2026, 11, 1)] == 390_00 + 575_00 + 100_00 + 2_000_00
    # Rego's bill takes more than it holds: it has nothing left, not less.
    assert day[date(2026, 11, 20)] == 400_00 - 200_00 - 40_00 + 100_00
    assert len(r) == 61


def test_months_ahead_free_at_each_end_and_the_lowest_day() -> None:
    # Budget months from the 15th; today is 10 October, inside 15 Sep to 14 Oct.
    today = date(2026, 10, 10)
    dates = [today + timedelta(days=i) for i in range(70)]
    # Free steps down when a budget month starts and up when pay comes in.
    free = [1_000_00 - (2_000_00 if d.day >= 15 or d.month == 12 else 0) for d in dates]
    # Rent leaves on each budget month's first day, pay arrives on the 1st.
    cash = []
    held = 3_000_00
    for d in dates:
        if d.day == 15:
            held -= 2_500_00
        if d.day == 1:
            held += 1_800_00
        cash.append(held)
    rows = months_ahead(dates, free, cash, 15)
    # 10 to 14 Oct, 15 Oct to 14 Nov, 15 Nov to 14 Dec; the last is cut short.
    assert [(m.start, m.end) for m in rows] == [
        (date(2026, 9, 15), date(2026, 10, 14)),
        (date(2026, 10, 15), date(2026, 11, 14)),
        (date(2026, 11, 15), date(2026, 12, 14)),
    ]
    assert rows[0].low_cents == 3_000_00 and rows[0].low_day == today
    assert not rows[0].short
    # Rent on the 15th before pay on 1 November: short from the first day.
    assert rows[1].low_cents == 500_00 and rows[1].low_day == date(2026, 10, 15)
    assert rows[2].low_cents == -200_00 and rows[2].low_day == date(2026, 11, 15)
    assert rows[2].short
    assert rows[1].free_end_cents == 1_000_00
    assert rows[2].free_end_cents == -1_000_00
    assert months_ahead([], [], [], 1) == []


def test_fractional_daily_spending_carries() -> None:
    r = run(base_input(daily={1: Decimal('-33.333')}))
    # 30 days at 33.333 cents is 999.99 cents: 1000 after rounding the carry.
    assert 1_000_00 - r.accounts[1][-1] in (999, 1000)


def test_low_balance_warning_finds_first_day() -> None:
    inp = base_input(
        flows=[Flow(date(2026, 10, 10), 1, -1_200_00, 'bill', 'Car rego')], low_balance_cents=0
    )
    r = run(inp)
    assert r.low_balance is not None
    assert r.low_balance['date'] == date(2026, 10, 10)
    assert r.low_balance['account_id'] == 1
    assert r.low_balance['balance'] == -200_00


def test_credit_card_is_not_a_low_balance_warning() -> None:
    inp = base_input(
        balances={1: 1_000_00, 3: -500_00},
        account_names={1: 'E', 3: 'Card'},
        account_types={1: 'transaction', 3: 'credit_card'},
    )
    assert run(inp).low_balance is None


def test_offset_interest_in_the_forecast() -> None:
    loan = spec(
        balance_cents=400_000_00,
        balance_date=date(2026, 10, 1),
        start_date=date(2026, 1, 15),
        offset_account_ids=(2,),
        account_id=1,
    )
    r = run(base_input(loans=[loan], days=45))
    # Repayment out of account 1 on 15 Oct.
    idx = (date(2026, 10, 15) - date(2026, 10, 1)).days
    assert r.accounts[1][idx] == 1_000_00 - L.LoanSim(loan).payment
    # The 15 Oct charge holds 16 Sep to 1 Oct, accrued before the balance was
    # known (16 x 395,000 x 6 % / 365 = $1,038.90), then 2..14 Oct on
    # (400,000 - 5,000 offset) and the 15th after its repayment:
    # 13 x 395,000 x 6 % / 365 + (397,002.25 - 5,000) x 6 % / 365 = $908.55
    assert r.loans[1][idx] == 400_000_00 - L.LoanSim(loan).payment + 1_038_90 + 908_55


def test_an_overdrawn_offset_account_adds_nothing_to_the_loan() -> None:
    """Each offset account takes its own credit off the loan, as the loan
    page has it: one overdrawn does not cancel another's."""
    assert L.offset_of({2: 5_000_00, 3: -3_000_00}, (2, 3)) == 5_000_00
    loan = spec(
        balance_cents=400_000_00,
        balance_date=date(2026, 10, 1),
        offset_account_ids=(2,),
        account_id=1,
    )
    one = run(base_input(loans=[loan], days=45))
    both = run(
        base_input(
            loans=[spec(**{**loan.__dict__, 'offset_account_ids': (2, 3)})],
            days=45,
            balances={1: 1_000_00, 2: 5_000_00, 3: -3_000_00},
            account_names={1: 'Everyday', 2: 'Savings', 3: 'Card'},
            account_types={1: 'transaction', 2: 'savings', 3: 'offset'},
        )
    )
    assert both.loans[1] == one.loans[1]


def test_scenarios_do_not_touch_the_base_input() -> None:
    inp = base_input(flows=[Flow(date(2026, 10, 2), 1, 2_000_00, 'pay', 'Salary', 1)])
    before = run(inp)
    changed = apply_scenario(
        inp,
        [
            (
                'one_off',
                {'date': '2026-10-03', 'account_id': 1, 'amount_cents': -500_00, 'label': 'Tyres'},
            ),
            (
                'income_change',
                {'from_date': '2026-10-01', 'pay_schedule_id': 1, 'new_net_cents': 2_500_00},
            ),
            (
                'new_bill',
                {
                    'name': 'Gym',
                    'amount_cents': 20_00,
                    'frequency': 'weekly',
                    'start_date': '2026-10-05',
                    'account_id': 1,
                },
            ),
        ],
    )
    after = run(changed)
    assert run(inp).combined == before.combined  # base unchanged
    assert len(inp.flows) == 1
    # +500 pay, -500 tyres, -20 x 4 gym (5, 12, 19, 26 Oct)
    assert after.combined[-1] - before.combined[-1] == 500_00 - 500_00 - 80_00


def test_scenario_new_income_is_not_a_pay_schedule() -> None:
    inp = base_input(flows=[Flow(date(2026, 10, 2), 1, 2_000_00, 'pay', 'Salary', 1)])
    before = run(inp)
    tutoring = {
        'name': 'Tutoring',
        'amount_cents': 150_00,
        'frequency': 'fortnightly',
        'start_date': '2026-09-30',
        'end_date': '2026-10-27',
        'account_id': 2,
    }
    after = run(apply_scenario(inp, [('new_income', tutoring)]))
    # 14 Oct only: 30 Sep is before today and 28 Oct after it ends.
    assert after.accounts[2][-1] - before.accounts[2][-1] == 150_00
    assert after.accounts[1] == before.accounts[1]
    # A raise to every pay schedule leaves the new income as it is.
    raised = run(
        apply_scenario(
            inp,
            [
                ('new_income', tutoring),
                ('income_change', {'from_date': '2026-10-01', 'delta_cents': 100_00}),
            ],
        )
    )
    assert raised.combined[-1] - before.combined[-1] == 150_00 + 100_00


def test_scenario_rate_change_and_extra_repayment() -> None:
    loan = spec(
        balance_cents=400_000_00,
        balance_date=date(2026, 10, 1),
        offset_account_ids=(),
        account_id=1,
    )
    inp = base_input(loans=[loan], days=60)
    base = run(inp)
    higher = run(
        apply_scenario(
            inp, [('rate_change', {'loan_id': 1, 'from_date': '2026-10-01', 'rate': '7'})]
        )
    )
    assert higher.loans[1][-1] > base.loans[1][-1]
    extra = run(
        apply_scenario(
            inp,
            [
                (
                    'extra_repayment',
                    {
                        'loan_id': 1,
                        'date': '2026-10-20',
                        'amount_cents': 10_000_00,
                        'frequency': 'one_off',
                        'account_id': 2,
                    },
                )
            ],
        )
    )
    assert extra.loans[1][-1] < base.loans[1][-1] - 9_000_00
    assert extra.accounts[2][-1] == base.accounts[2][-1] - 10_000_00


def test_an_extra_repayment_with_no_account_to_come_from_is_not_made() -> None:
    loan = spec(balance_cents=400_000_00, balance_date=date(2026, 10, 1), account_id=None)
    inp = base_input(loans=[loan], days=60)
    extra = {'loan_id': 1, 'date': '2026-10-20', 'amount_cents': 10_000_00, 'account_id': None}
    after = run(apply_scenario(inp, [('extra_repayment', extra)]))
    before = run(inp)
    assert after.loans == before.loans and after.accounts == before.accounts


def test_scenario_rate_and_pay_changes_take_over_in_date_order() -> None:
    # Scenarios compared together (D69): a later change takes over from its
    # date, whichever scenario came first.
    loan = spec(balance_cents=400_000_00, balance_date=date(2026, 10, 1), account_id=1)
    pay = [
        Flow(date(2026, 10, 2), 1, 2_000_00, 'pay', 'Salary', 1),
        Flow(date(2026, 10, 30), 1, 2_000_00, 'pay', 'Salary', 1),
    ]
    inp = base_input(loans=[loan], flows=pay, days=60)
    rise = ('rate_change', {'loan_id': 1, 'from_date': '2026-10-10', 'rate': '7'})
    fall = ('rate_change', {'loan_id': 1, 'from_date': '2026-11-01', 'rate': '5'})
    rates = [(date(2026, 1, 15), Decimal('6')), (date(2026, 10, 10), Decimal('7'))]
    rates.append((date(2026, 11, 1), Decimal('5')))
    assert apply_scenario(inp, [rise, fall]).loans[0].rates == rates
    assert apply_scenario(inp, [fall, rise]).loans[0].rates == rates
    # A new net pay from 1 Oct, then $300 less from 15 Oct.
    new_net = ('income_change', {'from_date': '2026-10-01', 'new_net_cents': 2_500_00})
    cut = ('income_change', {'from_date': '2026-10-15', 'delta_cents': -300_00})
    for changes in ([new_net, cut], [cut, new_net]):
        flows = apply_scenario(inp, changes).flows
        assert [f.amount_cents for f in flows if f.kind == 'pay'] == [2_500_00, 2_200_00]


def test_scenario_pay_rise_by_a_percentage() -> None:
    # D79: a percentage of each payday from its date, after a new net and
    # before a change by, whichever scenario it came from.
    pay = [
        Flow(date(2026, 10, 2), 1, 2_000_00, 'pay', 'Salary', 1),
        Flow(date(2026, 10, 16), 1, 1_234_56, 'pay', 'Salary', 1),
        Flow(date(2026, 10, 30), 1, 2_000_00, 'pay', 'Salary', 1),
        Flow(date(2026, 10, 9), 2, 500_00, 'pay', 'Tutoring', 2),
    ]
    inp = base_input(flows=pay, days=60)

    def salary(changes: list[tuple[str, dict[str, object]]]) -> list[int]:
        flows = apply_scenario(inp, changes).flows
        return [f.amount_cents for f in flows if f.ref == 1]

    rise = ('income_change', {'from_date': '2026-10-10', 'pay_schedule_id': 1, 'percent': '3.5'})
    # 3.5% of $1,234.56 is $43.2096, so $1,277.77.
    assert salary([rise]) == [2_000_00, 1_277_77, 2_070_00]
    new_net = ('income_change', {'from_date': '2026-10-01', 'new_net_cents': 2_500_00})
    cut = ('income_change', {'from_date': '2026-10-20', 'delta_cents': -300_00})
    for changes in ([new_net, rise, cut], [cut, rise, new_net]):
        assert salary(changes) == [2_500_00, 2_587_50, 2_287_50]
    both = {'from_date': '2026-10-01', 'percent': '-10', 'delta_cents': 50_00}
    assert salary([('income_change', both)]) == [1_850_00, 1_161_10, 1_850_00]
    # One schedule chosen leaves the other alone; none chosen is every payday.
    assert [f.amount_cents for f in apply_scenario(inp, [rise]).flows][3] == 500_00
    every = apply_scenario(inp, [('income_change', {'from_date': '2026-10-01', 'percent': '10'})])
    assert [f.amount_cents for f in every.flows] == [2_200_00, 1_358_02, 2_200_00, 550_00]
    assert [f.amount_cents for f in inp.flows] == [2_000_00, 1_234_56, 2_000_00, 500_00]
    with pytest.raises(ScenarioError):
        apply_scenario(inp, [('income_change', {'from_date': '2026-10-01', 'percent': 'lots'})])


# ------------------------------------------------------------------------ tax


@pytest.fixture
def fy() -> tax.TaxYear:
    return tax.load_year('2026-27')


def test_fy_bounds() -> None:
    assert tax.fy_label(date(2026, 10, 1)) == '2026-27'
    assert tax.fy_label(date(2027, 6, 30)) == '2026-27'
    assert tax.fy_label(date(2027, 7, 1)) == '2027-28'
    assert tax.fy_bounds(date(2026, 10, 1)) == (date(2026, 7, 1), date(2027, 6, 30))


@pytest.mark.parametrize(
    ('income', 'expected'),
    [
        (18_200, 0),
        (45_000, 4_020_00),  # (45,000 - 18,200) x 15 %
        (100_000, 20_520_00),  # 4,020 + 55,000 x 30 %
        (135_000, 31_020_00),
        (190_000, 51_370_00),  # 31,020 + 55,000 x 37 %
        (250_000, 78_370_00),  # 51,370 + 60,000 x 45 %
    ],
)
def test_income_tax_2026_27(fy: tax.TaxYear, income: int, expected: int) -> None:
    assert tax.income_tax(fy, income * 100) == expected


def test_the_low_income_tax_offset_comes_off_income_tax_only(fy: tax.TaxYear) -> None:
    # 40,000: 3,270 income tax less 575 offset, plus 800 Medicare (D89).
    est = tax.estimate(fy, 40_000_00)
    assert (est.income_tax_cents, est.offset_cents, est.medicare_cents) == (
        3_270_00,
        575_00,
        800_00,
    )
    assert est.total_cents == 3_270_00 - 575_00 + 800_00
    # Never more than the income tax, and never off the levy.
    low = tax.estimate(fy, 20_000_00)
    assert (low.income_tax_cents, low.offset_cents, low.total_cents) == (270_00, 270_00, 0)
    assert tax.estimate(fy, 70_000_00).offset_cents == 0
    # Year to date is a share of the year's, offset included.
    year = tax.position(fy, 40_000_00, 0, 0)
    half = tax.share_of(year, 20_000_00, 0)
    assert half.total.offset_cents == 287_50
    assert half.total.total_cents == round_div(est.total_cents, 2)


def test_lito_and_medicare(fy: tax.TaxYear) -> None:
    assert tax.lito(fy, 30_000_00) == 700_00
    assert tax.lito(fy, 40_000_00) == 575_00  # 700 - 2,500 x 5 %
    assert tax.lito(fy, 50_000_00) == 250_00  # 325 - 5,000 x 1.5 %
    assert tax.lito(fy, 70_000_00) == 0
    assert tax.medicare(fy, 20_000_00) == 0
    assert tax.medicare(fy, 28_011_00) == 0
    assert tax.medicare(fy, 30_000_00) == 198_90  # (30,000 - 28,011) x 10 %
    assert tax.medicare(fy, 40_000_00) == 800_00  # over $35,013: the full 2 %
    assert tax.medicare(fy, 100_000_00) == 2_000_00


def test_position_takes_deductions_off_income(fy: tax.TaxYear) -> None:
    # Income 100,000 with tax withheld as if there were no deductions; 10,000 deducted.
    no_deductions = tax.estimate(fy, 100_000_00)
    pos = tax.position(fy, 100_000_00, no_deductions.total_cents, 10_000_00)
    assert pos.total.taxable_cents == 90_000_00
    # The 10,000 was taxed at 30 % + 2 % Medicare: 3,200 back.
    assert pos.owing_cents == -3_200_00
    # Deductions beyond income leave nothing taxable, not a negative.
    assert tax.position(fy, 5_000_00, 0, 9_000_00).total.taxable_cents == 0


def test_missing_year_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(tax.TaxConfigError):
        tax.load_year('2031-32', tmp_path)


def test_interest_accrued_before_the_balance_date_is_charged_next() -> None:
    # Balance known on 1 Oct; the last charge was 15 Sep. 16 Sep to 1 Oct is
    # 16 days of interest the balance does not include yet.
    s = spec(balance_cents=400_000_00, balance_date=date(2026, 10, 1))
    assert L.last_charge(s, date(2026, 10, 1)) == date(2026, 9, 15)
    assert L.cents(L.accrued_at_balance_date(s, 0)) == 1_052_05  # 16 x 400,000 x 6 % / 365
    assert L.cents(L.accrued_at_balance_date(s, 400_000_00)) == 0
    # On a charge day the balance already includes the charge.
    on_charge = spec(balance_cents=400_000_00, balance_date=date(2026, 9, 15))
    assert L.accrued_at_balance_date(on_charge, 0) == 0
    # Before settlement nothing has accrued.
    assert L.accrued_at_balance_date(spec(balance_date=date(2026, 1, 1)), 0) == 0


def test_payoff_counts_repayments_since_an_old_balance_date() -> None:
    s = spec(balance_cents=490_000_00, balance_date=date(2026, 3, 1))
    from_balance_date = L.project_payoff(s, s.balance_date, lambda _d: 0)
    from_today = L.project_payoff(s, date(2026, 10, 1), lambda _d: 0)
    # Same loan, same payoff: the months since the balance date are stepped,
    # not skipped.
    assert from_today.paid_off == from_balance_date.paid_off
    # Interest from today leaves out what was charged before it.
    assert from_today.total_interest < from_balance_date.total_interest


def test_year_to_date_is_a_share_of_the_years_tax(fy: tax.TaxYear) -> None:
    year = tax.position(fy, 100_000_00, 20_000_00, 4_000_00)
    ytd = tax.share_of(year, 25_000_00, 5_000_00)
    # A quarter of the income: a quarter of the deductions and of the tax.
    assert ytd.deductions_cents == 1_000_00
    assert ytd.total.total_cents == round(year.total.total_cents / 4)
    assert ytd.total.taxable_cents == 24_000_00
    assert ytd.withheld_cents == 5_000_00
    # Not the tax on $25,000 alone, which the tax-free threshold nearly clears.
    assert ytd.total.total_cents > tax.estimate(fy, 24_000_00).total_cents
    empty = tax.share_of(tax.position(fy, 0, 0, 0), 0, 0)
    assert empty.total.total_cents == 0


def test_gross_and_tax_for_an_expected_pay() -> None:
    f = tax.PayFigures
    # The schedule's own figures.
    assert tax.gross_and_tax(3_000_00, f(4_000_00, 1_000_00, 3_000_00), None) == (
        4_000_00,
        1_000_00,
        True,
    )
    # A gross alone: what is not net was withheld.
    assert tax.gross_and_tax(3_000_00, f(4_000_00, None, 3_000_00), None)[:2] == (
        4_000_00,
        1_000_00,
    )
    # A varying pay scales both to the net expected.
    assert tax.gross_and_tax(1_500_00, f(4_000_00, 1_000_00, 3_000_00, True), None)[:2] == (
        2_000_00,
        500_00,
    )
    # Nothing on the schedule: in proportion to that job's payslips.
    assert tax.gross_and_tax(3_000_00, f(None, None, 3_000_00), (8_000_00, 2_000_00, 6_000_00))[
        :2
    ] == (4_000_00, 1_000_00)
    # Nothing at all: nothing withheld.
    assert tax.gross_and_tax(4_500_00, f(None, None, 4_500_00), None) == (4_500_00, 0, False)
