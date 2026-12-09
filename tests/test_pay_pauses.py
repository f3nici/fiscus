"""Pay paused for a holiday, or while a job is on hold (D87)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from alembic import command
from sqlalchemy import create_engine, inspect, select, text

from fiscus.db import alembic_config
from fiscus.domain.forecast import ForecastInput, IrregularSpread, apply_scenario
from fiscus.domain.pay import (
    Pause,
    expected_pay,
    open_days,
    overlap,
    same_month_per_payday,
    same_month_totals,
    spread,
    spread_by_month,
    typical_month,
)
from fiscus.models import PayPause, PaySchedule
from fiscus.money import round_div
from fiscus.services import budgeting, calendar_events, forecasting, pay, taxes
from tests.conftest import CsrfClient, Env
from tests.test_bills import make_account
from tests.test_irregular_pay import irregular, me, payment
from tests.test_paydays import put_in, schedule_id, weekly

TODAY = date(2026, 10, 1)  # a Thursday, the test clock's default
HOLIDAY = Pause(date(2026, 12, 20), date(2027, 1, 5))


def flash(resp: Any) -> str:
    return unquote(resp.headers['set-cookie'])


def pause(client: CsrfClient, sid: int, start: str, end: str = '') -> Any:
    return client.post(f'/pay/schedules/{sid}/pauses', data={'start_date': start, 'end_date': end})


def rows(env: Env) -> list[PayPause]:
    with env.db() as db:
        found = db.execute(select(PayPause).order_by(PayPause.start_date)).scalars().all()
        db.expunge_all()
        return list(found)


# ------------------------------------------------------------------ domain


def test_a_pause_covers_its_days_and_one_with_no_end_runs_on() -> None:
    assert HOLIDAY.covers(date(2026, 12, 20)) and HOLIDAY.covers(date(2027, 1, 5))
    assert not HOLIDAY.covers(date(2026, 12, 19)) and not HOLIDAY.covers(date(2027, 1, 6))
    hold = Pause(date(2027, 2, 1))
    assert hold.covers(date(2099, 1, 1)) and not hold.covers(date(2027, 1, 31))
    assert open_days(date(2026, 12, 1), date(2026, 12, 31), [HOLIDAY]) == 19
    # Two pauses overlap when they share a day.
    assert overlap([HOLIDAY], date(2027, 1, 5), date(2027, 1, 9)) == HOLIDAY
    assert overlap([HOLIDAY], date(2027, 1, 6), None) is None
    assert overlap([hold], date(2030, 1, 1), date(2030, 1, 2)) == hold
    assert overlap([hold, HOLIDAY], date(2026, 1, 1), None) == hold


def test_a_paused_payday_is_left_out_of_the_average() -> None:
    anchor = date(2026, 7, 2)  # Thursdays
    weeks = [anchor + timedelta(weeks=n) for n in range(13)]
    # Thirteen weeks: $600 a week but for two weeks away, paid nothing.
    away = Pause(date(2026, 8, 10), date(2026, 8, 23))
    paid = [(d, 600_00) for d in weeks if not away.covers(d)]
    assert len(paid) == 11
    today = date(2026, 10, 1)
    # Unpaused, the two weeks off count as nothing paid (D23).
    assert expected_pay(anchor, 'weekly', paid, today, 1_00) < 600_00
    assert expected_pay(anchor, 'weekly', paid, today, 1_00, [away]) == 600_00


def test_irregular_pay_brings_in_nothing_on_a_paused_day() -> None:
    days = spread(3650_00, date(2026, 12, 1), date(2027, 1, 31), [HOLIDAY])
    assert len(days) == 62 - 17 and not any(HOLIDAY.covers(d) for d, _c in days)
    assert {c for _d, c in days} == {120_00}
    by_month = spread_by_month(
        {12: 3100_00}, 1_00, date(2026, 12, 1), date(2026, 12, 31), [HOLIDAY]
    )
    assert sum(c for _d, c in by_month) == 1900_00
    # Its typical month is over the days it was not paused: a business shut
    # for a month earns the same a month the rest of the year.
    start = date(2026, 7, 1)
    shut = Pause(date(2026, 8, 1), date(2026, 8, 31))
    paid = [(date(2026, 7, 15), 3000_00), (date(2026, 9, 15), 3000_00)]
    assert typical_month(start, paid, date(2026, 9, 30), 1_00, [shut]) == round_div(
        6000_00 * 365, 61 * 12
    )
    # Paused for all but a day, it is still a month at least.
    long = Pause(date(2026, 7, 2), date(2026, 9, 29))
    assert typical_month(start, paid, date(2026, 9, 30), 1_00, [long]) == 6000_00


def test_the_same_month_last_year_leaves_out_its_paused_days() -> None:
    today = date(2026, 10, 1)
    # Weekly from 2 Oct 2025; last December four Thursdays, two of them away.
    anchor = date(2025, 10, 2)
    dec = [date(2025, 12, d) for d in (4, 11, 18, 25)]
    away = Pause(date(2025, 12, 15), date(2025, 12, 28))
    paid = [(d, 0 if away.covers(d) else 500_00) for d in dec] + [(date(2025, 10, 2), 500_00)]
    assert same_month_per_payday(anchor, 'weekly', paid, today)[12] == 250_00
    assert same_month_per_payday(anchor, 'weekly', paid, today, None, [away])[12] == 500_00
    # Irregular pay: a month paused in part is its other days at that rate,
    # one paused throughout is left out.
    began = date(2025, 9, 1)
    takings = [(date(2025, 12, 5), 1700_00), (date(2025, 11, 10), 900_00)]
    half = Pause(date(2025, 12, 18), date(2025, 12, 31))
    shut = Pause(date(2025, 11, 1), date(2025, 11, 30))
    months = same_month_totals(began, takings, today, [half, shut])
    assert months[12] == 3100_00 and 11 not in months
    assert same_month_totals(began, takings, today)[11] == 900_00


def test_a_scenario_pay_change_leaves_paused_days_with_nothing() -> None:
    first, last = TODAY + timedelta(days=1), date(2027, 3, 31)
    studio = IrregularSpread(7, 1, 'Studio', first, last, (HOLIDAY,))
    inp = ForecastInput(
        today=TODAY,
        days=(last - TODAY).days,
        balances={1: 0},
        account_names={1: 'Everyday'},
        account_types={1: 'transaction'},
        irregular=[studio],
    )
    change = {'from_date': '2026-11-01', 'pay_schedule_id': 7, 'new_net_cents': 3650_00}
    out = apply_scenario(inp, [('income_change', change)])
    days = [f.date for f in out.flows if f.ref == 7]
    assert days and not any(HOLIDAY.covers(d) for d in days)
    assert date(2026, 12, 19) in days and date(2027, 1, 6) in days


# ---------------------------------------------------------- paydays paused


def test_a_holiday_takes_its_paydays_out_of_everything(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    weekly(a, acct)
    sid = schedule_id(env)
    with env.db() as db:
        user = me(db, alex)
        before = taxes.view(db, user, TODAY).projected.income_cents
    resp = pause(a, sid, '2026-12-20', '2027-01-05')
    assert resp.status_code == 303
    assert 'Acme paused from 20 Dec 2026 to 5 Jan 2027' in flash(resp)
    # Thursdays: 24 and 31 December fall in it; 17 December and 7 January do not.
    gone = {date(2026, 12, 24), date(2026, 12, 31)}
    with env.db() as db:
        user = me(db, alex)
        days = [i.when for i in pay.items(db, user, TODAY, date(2027, 1, 31), TODAY)]
        assert not gone & set(days)
        assert {date(2026, 12, 17), date(2027, 1, 7)} <= set(days)
        flows = forecasting.build_input(db, user, TODAY, 12).flows
        assert not gone & {f.date for f in flows if f.kind == 'pay'}
        dec = calendar_events.events(db, user, date(2026, 12, 1), date(2026, 12, 31), TODAY)
        assert sorted(e.date.day for e in dec if e.kind == 'pay') == [3, 10, 17]
        start, end = budgeting.period_starting_in(db, user, date(2026, 12, 1))
        assert budgeting.expected_pay(db, user, start, end, TODAY) == 3 * 500_00
        assert taxes.view(db, user, TODAY).projected.income_cents == before - 2 * 650_00
    page = a.get('/pay').text
    assert 'paused 20 Dec to 5 Jan' in page and f'href="/pay?pause={sid}"' in page
    assert 'next 1 Oct 2026' in page and '>Resume<' not in page


def test_pay_on_hold_is_not_asked_for_and_resumes_from_today(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    weekly(a, make_account(a))
    sid = schedule_id(env)
    # On hold since 17 September, with no end yet.
    pause(a, sid, '2026-09-17')
    with env.db() as db:
        user = me(db, alex)
        asked = [o.payday.day for o in pay.to_put_in(db, user, TODAY)]
        assert asked == [10, 3]
        # Nothing for the reminders either, and nothing ahead.
        assert pay.open_paydays(db, user, date(2026, 9, 17), date(2027, 9, 30)) == []
        flows = forecasting.build_input(db, user, TODAY, 12).flows
        assert [f for f in flows if f.kind == 'pay'] == []
    page = a.get('/pay').text
    assert 'on hold since 17 Sep' in page and 'next none' in page
    assert f'/pay/pauses/{rows(env)[0].id}/resume' in page and '>Pause<' not in page

    resp = a.post(f'/pay/pauses/{rows(env)[0].id}/resume')
    assert 'Acme resumed from today' in flash(resp)
    [kept] = rows(env)
    assert (kept.start_date, kept.end_date) == (date(2026, 9, 17), date(2026, 9, 30))
    with env.db() as db:
        user = me(db, alex)
        # Today's payday is expected again; the paused ones stay paused.
        assert [o.payday.day for o in pay.to_put_in(db, user, TODAY)] == [1, 10, 3]
        assert date(2026, 10, 8) in {
            i.when for i in pay.items(db, user, TODAY, date(2026, 10, 8), TODAY)
        }
    assert 'next 1 Oct 2026' in a.get('/pay').text
    # Not paused today: nothing to resume.
    resp = a.post(f'/pay/pauses/{kept.id}/resume')
    assert 'Acme is not paused today' in flash(resp)

    # One that began today and is resumed is gone.
    pause(a, sid, '2026-10-01')
    today_one = rows(env)[-1]
    a.post(f'/pay/pauses/{today_one.id}/resume')
    assert [r.id for r in rows(env)] == [kept.id]


def test_pauses_never_overlap_and_can_be_changed_or_removed(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    weekly(a, make_account(a))
    sid = schedule_id(env)
    pause(a, sid, '2026-12-20', '2027-01-05')
    resp = pause(a, sid, '2027-01-01', '2027-01-10')
    assert resp.headers['location'] == f'/pay?pause={sid}'
    assert 'Acme is already paused from 20 Dec 2026 to 5 Jan 2027' in flash(resp)
    assert 'Until is before the start' in flash(pause(a, sid, '2027-03-02', '2027-03-01'))
    pause(a, sid, '2027-02-01')
    assert 'until you resume it' in flash(pause(a, sid, '2027-05-01', '2027-05-02'))
    holiday, hold = rows(env)
    assert hold.end_date is None

    sheet = a.get(f'/pay?pause={sid}').text
    assert 'Pause Acme' in sheet and 'id="pauses"' in sheet
    assert '20 Dec 2026 to 5 Jan 2027' in sheet and 'From 1 Feb 2027' in sheet

    assert f'action="/pay/schedules/{sid}/pauses"' in sheet
    change = a.get(f'/pay?pause={sid}&change={holiday.id}').text
    assert f'action="/pay/pauses/{holiday.id}"' in change
    assert 'value="2026-12-20"' in change and 'value="2027-01-05"' in change

    resp = a.post(
        f'/pay/pauses/{holiday.id}', data={'start_date': '2026-12-20', 'end_date': '2027-02-01'}
    )
    assert resp.headers['location'] == f'/pay?pause={sid}&change={holiday.id}'
    assert 'already paused from 1 Feb 2027, until you resume it' in flash(resp)
    a.post(f'/pay/pauses/{holiday.id}', data={'start_date': '2026-12-20', 'end_date': '2027-01-10'})
    assert rows(env)[0].end_date == date(2027, 1, 10)

    resp = a.post(f'/pay/pauses/{holiday.id}/delete')
    assert 'Pause removed' in flash(resp)
    with env.db() as db:
        days = {i.when for i in pay.items(db, me(db, alex), TODAY, date(2027, 1, 31), TODAY)}
        assert date(2026, 12, 24) in days
    # Within one year, the year once.
    pause(a, sid, '2027-01-12', '2027-01-19')
    assert '12 Jan to 19 Jan 2027' in a.get(f'/pay?pause={sid}').text
    # Deleting the pay deletes its pauses.
    a.post(f'/pay/schedules/{sid}/delete')
    assert rows(env) == []


def test_a_payday_with_a_payslip_still_counts_when_paused(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    weekly(a, make_account(a))
    sid = schedule_id(env)
    put_in(a, '2026-09-24', '520', schedule=str(sid))
    pause(a, sid, '2026-09-20', '2026-09-30')
    with env.db() as db:
        user = me(db, alex)
        found = pay.items(db, user, date(2026, 9, 1), date(2026, 9, 30), TODAY)
        assert [(i.when.day, i.net_cents) for i in found] == [
            (3, 500_00),
            (10, 500_00),
            (17, 500_00),
            (24, 520_00),
        ]
        assert found[-1].schedule is not None


def test_a_varying_pay_expects_what_it_did_before_a_holiday(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    weekly(a, make_account(a), varies='on')
    sid = schedule_id(env)
    for day in ('2026-09-03', '2026-09-10', '2026-09-24'):
        put_in(a, day, '600', schedule=str(sid))
    with env.db() as db:
        ps = db.get(PaySchedule, sid)
        assert ps is not None
        # A week off counts as nothing paid, unless it was paused.
        assert pay.net_per_pay(db, me(db, alex), ps, TODAY) == 450_00
    pause(a, sid, '2026-09-14', '2026-09-20')
    with env.db() as db:
        ps = db.get(PaySchedule, sid)
        assert ps is not None
        assert pay.net_per_pay(db, me(db, alex), ps, TODAY) == 600_00


# ------------------------------------------------------- spread pay paused


def test_irregular_pay_paused_expects_nothing_then(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    sid = irregular(a, acct)
    pause(a, sid, '2026-11-01', '2026-11-30')
    pause(a, sid, '2026-10-17', '2026-10-31')
    with env.db() as db:
        user = me(db, alex)
        flows = [f for f in forecasting.build_input(db, user, TODAY, 3).flows if f.ref == sid]
        days = {f.date for f in flows}
        assert date(2026, 10, 16) in days and date(2026, 12, 1) in days
        assert not any(date(2026, 10, 17) <= d <= date(2026, 11, 30) for d in days)
        oct_start, oct_end = budgeting.period_starting_in(db, user, date(2026, 10, 1))
        [october] = budgeting.irregular_pay(db, user, oct_start, oct_end, TODAY)
        assert october.expected_cents == round_div(4000_00 * 16, 31)
        nov_start, nov_end = budgeting.period_starting_in(db, user, date(2026, 11, 1))
        # Paused all month: nothing expected, nothing to show.
        assert budgeting.irregular_pay(db, user, nov_start, nov_end, TODAY) == []
    # A payment that comes anyway still counts.
    payment(a, sid, '2026-11-10', '300')
    with env.db() as db:
        user = me(db, alex)
        [november] = budgeting.irregular_pay(db, user, nov_start, nov_end, TODAY)
        assert november.expected_cents == 300_00 and november.closed
    assert 'paused 17 Oct to 31 Oct' in a.get('/pay').text


def test_irregular_pay_on_hold_shows_as_such(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    sid = irregular(a, make_account(a))
    pause(a, sid, '2026-09-01')
    page = a.get('/pay').text
    assert 'on hold since 1 Sep' in page and 'class="num muted">~$4,000.00' in page
    with env.db() as db:
        user = me(db, alex)
        assert [f for f in forecasting.build_input(db, user, TODAY, 12).flows if f.ref == sid] == []
        assert taxes.view(db, user, TODAY).projected.income_cents == 0


def test_quarterly_pay_spread_over_the_budget_loses_its_paused_days(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    a.post(
        '/pay/schedules',
        data={
            'name': 'Bonus',
            'frequency': 'quarterly',
            'anchor_date': '2026-07-15',
            'net': '3000',
            'account_id': str(make_account(a)),
        },
    )
    sid = schedule_id(env)
    pause(a, sid, '2026-11-01', '2026-11-15')
    pause(a, sid, '2026-12-01', '2026-12-31')
    with env.db() as db:
        user = me(db, alex)
        months = {}
        for m in (10, 11, 12):
            start, end = budgeting.period_starting_in(db, user, date(2026, m, 1))
            months[m] = budgeting.spread_pay(db, user, start, end, TODAY)
    assert months == {10: 1000_00, 11: 500_00, 12: 0}


# --------------------------------------------------------------- migration


def test_pauses_come_and_go_with_their_migration(tmp_path: Path) -> None:
    """0039 (D87) adds pay pauses, none to start with; going back drops them."""
    url = f'sqlite:///{tmp_path / "fiscus.db"}'
    cfg = alembic_config(url)
    command.upgrade(cfg, '0038')
    engine = create_engine(url)
    assert 'pay_pauses' not in inspect(engine).get_table_names()
    command.upgrade(cfg, '0039')
    with engine.connect() as c:
        assert c.execute(text('SELECT count(*) FROM pay_pauses')).scalar_one() == 0
    command.downgrade(cfg, '0038')
    assert 'pay_pauses' not in inspect(engine).get_table_names()
    engine.dispose()


def test_a_pause_is_its_owners_alone(env: Env) -> None:
    alex, blake = env.user('alex'), env.user('blake')
    a, b = env.login(alex), env.login(blake)
    weekly(a, make_account(a))
    sid = schedule_id(env)
    # B cannot pause A's pay, nor see it paused.
    assert pause(b, sid, '2026-12-20').status_code == 404
    pause(a, sid, '2026-12-20')
    assert 'on hold from 20 Dec' not in b.get('/pay').text
    with env.db() as db:
        assert pay.pauses(db, me(db, blake)) == {}
        assert pay.pauses(db, me(db, alex)) == {sid: (Pause(date(2026, 12, 20)),)}
