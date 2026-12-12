"""Pay kept out of the budget, as it all goes to tax or savings (D88)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, select, text

from fiscus.db import alembic_config
from fiscus.models import PaySchedule
from fiscus.services import budgeting, calendar_events, forecasting, history, taxes
from tests.conftest import CsrfClient, Env
from tests.test_bills import make_account
from tests.test_irregular_pay import irregular, me, payment
from tests.test_paydays import put_in, weekly

TODAY = date(2026, 10, 1)  # a Thursday, the test clock's default
KEEP_OUT = {'out_of_budget': 'on'}


def sid_of(env: Env, name: str) -> int:
    with env.db() as db:
        return int(db.execute(select(PaySchedule.id).where(PaySchedule.name == name)).scalar_one())


def in_budget(env: Env, name: str) -> bool:
    with env.db() as db:
        return bool(
            db.execute(select(PaySchedule.in_budget).where(PaySchedule.name == name)).scalar_one()
        )


def resave(client: CsrfClient, sid: int, acct: int, **extra: str) -> None:
    resp = client.post(
        f'/pay/schedules/{sid}',
        data={
            'name': 'Uni',
            'frequency': 'weekly',
            'anchor_date': '2026-09-03',
            'net': '500',
            'gross': '650',
            'tax_withheld': '150',
            'account_id': str(acct),
            **extra,
        },
    )
    assert resp.status_code == 303, resp.text


def test_pay_kept_out_leaves_the_budget_and_nothing_else(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    weekly(a, acct)
    weekly(a, acct, 'Uni', **KEEP_OUT)
    uni = sid_of(env, 'Uni')
    assert in_budget(env, 'Acme') and not in_budget(env, 'Uni')
    with env.db() as db:
        user = me(db, alex)
        # December: five Thursdays from Acme alone.
        start, end = budgeting.period_starting_in(db, user, date(2026, 12, 1))
        assert budgeting.expected_pay(db, user, start, end, TODAY) == 5 * 500_00
        assert [ps.name for ps in budgeting.kept_out(db, user, start, end)] == ['Uni']
        # The forecast still puts it in its account, the calendar still shows
        # it and the tax estimate still counts it.
        flows = forecasting.build_input(db, user, TODAY, 3).flows
        assert any(f.kind == 'pay' and f.ref == uni for f in flows)
        dec = calendar_events.events(db, user, start, end, TODAY)
        assert len([e for e in dec if e.kind == 'pay']) == 10
        income = taxes.view(db, user, TODAY).projected.income_cents

    page = a.get('/budget?month=2026-12').text
    assert 'Left out, as it all goes to tax or savings: Uni.' in page
    assert '$2,500.00' in page
    pay_page = a.get('/pay').text
    assert pay_page.count('not in the budget') == 1
    edit = a.get(f'/pay?edit={uni}').text
    assert 'name="out_of_budget" checked' in edit
    assert 'name="out_of_budget" checked' not in a.get(f'/pay?edit={sid_of(env, "Acme")}').text

    # Saved again without the tick, it counts again; the tax is as it was.
    resave(a, uni, acct)
    assert in_budget(env, 'Uni')
    with env.db() as db:
        user = me(db, alex)
        assert budgeting.expected_pay(db, user, start, end, TODAY) == 10 * 500_00
        assert budgeting.kept_out(db, user, start, end) == []
        assert taxes.view(db, user, TODAY).projected.income_cents == income
    assert 'Left out, as it all goes' not in a.get('/budget?month=2026-12').text
    assert 'not in the budget' not in a.get('/pay').text


def test_a_payslip_on_pay_kept_out_counts_nothing_in_the_budget(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    weekly(a, acct, 'Uni', **KEEP_OUT)
    put_in(a, '2026-10-08', '480', schedule=str(sid_of(env, 'Uni')))
    with env.db() as db:
        user = me(db, alex)
        start, end = budgeting.period(db, user, TODAY)
        assert budgeting.expected_pay(db, user, start, end, TODAY) == 0
    # Only kept out, so the budget does not ask for pay to be set up.
    page = a.get('/budget').text
    assert 'No pay counted.' in page and 'Add your pay' not in page


def test_irregular_and_quarterly_pay_kept_out_count_nothing(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    sid = irregular(a, acct, **KEEP_OUT)
    payment(a, sid, '2026-10-01', '1200')
    a.post(
        '/pay/schedules',
        data={
            'name': 'Bonus',
            'frequency': 'quarterly',
            'anchor_date': '2026-07-15',
            'net': '3000',
            'account_id': str(acct),
            **KEEP_OUT,
        },
    )
    with env.db() as db:
        user = me(db, alex)
        start, end = budgeting.period(db, user, TODAY)
        assert budgeting.irregular_pay(db, user, start, end, TODAY) == []
        assert budgeting.spread_pay(db, user, start, end, TODAY) == 0
        assert budgeting.expected_pay(db, user, start, end, TODAY) == 0
        assert [ps.name for ps in budgeting.kept_out(db, user, start, end)] == [
            'Bonus',
            'Fenici Design',
        ]
        # The forecast still spreads irregular pay into its account.
        flows = forecasting.build_input(db, user, TODAY, 3).flows
        assert any(f.kind == 'irregular' and f.ref == sid for f in flows)


def test_the_history_leaves_out_payslips_on_pay_kept_out(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    weekly(a, acct)
    weekly(a, acct, 'Uni', **KEEP_OUT)
    put_in(a, '2026-09-24', '500', schedule=str(sid_of(env, 'Acme')))
    put_in(a, '2026-09-24', '470', schedule=str(sid_of(env, 'Uni')))
    a.post(
        '/payslips', data={'date': '2026-09-25', 'gross': '90', 'tax_withheld': '0', 'net': '90'}
    )
    with env.db() as db:
        h = history.history(db, me(db, alex), TODAY)
    september = next(m for m in h.months if m.start == date(2026, 9, 1))
    # Acme's payslip and the one-off; Uni's is kept out.
    assert september.in_cents == 590_00


def test_every_pay_schedule_starts_in_the_budget(tmp_path: Path) -> None:
    """0040 (D88) adds whether pay counts in the budget, on for every
    schedule; going back drops it and keeps the payslips on their pay."""
    url = f'sqlite:///{tmp_path / "fiscus.db"}'
    cfg = alembic_config(url)
    command.upgrade(cfg, '0039')
    engine = create_engine(url)
    with engine.begin() as c:
        c.execute(
            text(
                'INSERT INTO users (id, username, display_name, is_admin, is_active,'
                " user_handle, data_version, created_at) VALUES (1, 'alex', 'Alex', 1, 1, :h,"
                " 0, '2026-01-01')"
            ),
            {'h': bytes([1]) * 64},
        )
        c.execute(
            text(
                'INSERT INTO pay_schedules (id, user_id, name, frequency, anchor_date,'
                " net_cents, varies, match_text, seasonal) VALUES (1, 1, 'Acme', 'weekly',"
                " '2026-09-03', 50000, 0, '', 0)"
            )
        )
        c.execute(
            text(
                'INSERT INTO payslips (id, user_id, date, gross_cents, tax_withheld_cents,'
                " net_cents, source, schedule_id, payday) VALUES (1, 1, '2026-09-03', 65000,"
                " 15000, 50000, 'Acme', 1, '2026-09-03')"
            )
        )
    command.upgrade(cfg, '0040')
    with engine.connect() as c:
        assert c.execute(text('SELECT in_budget FROM pay_schedules')).scalar_one() == 1
    command.downgrade(cfg, '0039')
    cols = {col['name'] for col in inspect(engine).get_columns('pay_schedules')}
    assert 'in_budget' not in cols
    with engine.connect() as c:
        assert c.execute(text('SELECT schedule_id FROM payslips')).scalar_one() == 1
    engine.dispose()
