"""User A's finances are invisible and untouchable to user B.

One of everything is created for A. Then B tries every read and every write
route with A's ids. Each must be a 404 (never a 403, so ids cannot be probed)
and A's rows must come out exactly as they went in.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select, text

from fiscus.models import (
    Account,
    Bill,
    BudgetGroup,
    BudgetSpend,
    Category,
    Goal,
    GoalMove,
    Loan,
    LoanRate,
    LoanRepayment,
    Owned,
    PayPause,
    PaySchedule,
    Payslip,
    RecurringTransfer,
    Scenario,
    ScenarioAdjustment,
    TaxPayment,
    User,
)
from tests.conftest import CsrfClient, Env
from tests.test_bills import ANZ_SEPT, add_transactions, create_bill, make_account

OWNED_TABLES = [
    'accounts',
    'account_balances',
    'transactions',
    'categories',
    'imports',
    'bills',
    'bill_payments',
    'pay_schedules',
    'pay_pauses',
    'payslips',
    'loans',
    'loan_rates',
    'loan_repayments',
    'budgets',
    'budget_spends',
    'budget_groups',
    'tax_deductions',
    'tax_payments',
    'goals',
    'goal_moves',
    'scenarios',
    'scenario_adjustments',
    'recurring_transfers',
    'user_settings',
]


def test_every_owned_table_is_checksummed() -> None:
    """A new owned table joins the scenario checksum, or this fails."""
    tables = {m.__tablename__ for m in Owned.__subclasses__()}  # type: ignore[attr-defined]
    assert tables <= set(OWNED_TABLES), tables - set(OWNED_TABLES)


def snapshot(env: Env) -> str:
    """A digest of every finance table, to prove nothing moved."""
    out = {}
    with env.db() as db:
        for table in OWNED_TABLES:
            rows = db.execute(text(f'SELECT * FROM {table} ORDER BY 1')).all()  # noqa: S608
            out[table] = [list(map(str, r)) for r in rows]
    return hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()


@dataclass
class Ids:
    account: int
    category: int
    bill: int
    schedule: int
    payslip: int
    loan: int
    rate: int
    staged: str  # a bill import file, uploaded and not yet applied
    scenario: int
    adjustment: int
    transfer: int
    spend: int
    goal: int
    goal_move: int
    group: int
    tax_payment: int
    pause: int


@pytest.fixture
def seeded(env: Env) -> tuple[CsrfClient, CsrfClient, Ids, User, User]:
    alex, blake = env.user('alex'), env.user('blake')
    a, b = env.login(alex), env.login(blake)
    acct = make_account(a)
    savings = make_account(a, 'Savings', 'savings')
    add_transactions(a, acct, ANZ_SEPT)
    bill = create_bill(a, account_id=str(acct))
    a.post(
        '/pay/schedules',
        data={
            'name': 'Acme wages',
            'frequency': 'fortnightly',
            'anchor_date': '2026-10-02',
            'net': '2500',
            'account_id': str(acct),
        },
    )
    a.post(
        '/payslips',
        data={'date': '2026-09-18', 'gross': '3500', 'tax_withheld': '800', 'net': '2700'},
    )
    resp = a.post(
        '/loans',
        data={
            'name': 'Kingsley St mortgage',
            'principal': '500000',
            'start_date': '2024-01-15',
            'term_years': '30',
            'initial_rate': '6.1',
            'balance': '480000',
            'balance_date': '2026-10-01',
            'repayment_account_id': str(acct),
        },
    )
    assert resp.status_code == 303
    # A repayment marked paid, for B to try to undo.
    loan_id = resp.headers['location'].rsplit('/', 1)[1]
    assert a.post(f'/loans/{loan_id}/repayments/2026-09-15/paid').status_code == 303
    with env.db() as db:
        assert db.execute(select(LoanRepayment.id)).scalar_one()
    rates = (
        b'name,amount,frequency,category,due_date\n'
        b'Stirling council rates,520,quarterly,Housing,2026-11-15\n'
    )
    resp = a.post('/bills/import', files={'file': ('r.csv', rates, 'text/csv')})
    staged = resp.headers['location'].rsplit('/', 1)[1]
    a.post(
        f'/bills/import/{staged}/apply',
        data={
            'map_name': '0',
            'map_amount': '1',
            'map_frequency': '2',
            'map_category': '3',
            'map_due_date': '4',
        },
    )
    resp = a.post('/bills/import', files={'file': ('r.csv', rates, 'text/csv')})
    staged = resp.headers['location'].rsplit('/', 1)[1]
    resp = a.post('/scenarios', data={'name': 'What if'})
    scenario = int(resp.headers['location'].rsplit('/', 1)[1])
    a.post(
        f'/scenarios/{scenario}/adjustments',
        data={'kind': 'one_off', 'date': '2026-11-01', 'account_id': str(acct), 'amount': '100'},
    )
    a.post(
        '/transfers',
        data={
            'name': 'Tax',
            'from_account_id': str(acct),
            'to_account_id': str(savings),
            'amount': '100',
            'frequency': 'monthly',
            'anchor_date': '2026-10-15',
        },
    )
    with env.db() as db:
        cat = db.execute(select(Category).where(Category.user_id == alex.id)).scalars().first()
        assert cat is not None
        a.post('/budget', data={'category_id': str(cat.id), 'amount': '300'})
        a.post(
            '/budget/spend', data={'category_id': str(cat.id), 'amount': '42', 'note': 'Bunnings'}
        )
        a.post(
            '/buckets',
            data={
                'name': 'Hokkaido trip',
                'account_id': str(savings),
                'target': '6000',
                'target_date': '2027-03-15',
                'saved': '1000',
                'keep_aside': 'true',
            },
        )

        a.post('/budget/groups', data={'name': 'Bills'})
        # A holiday for A's pay, for B to try to change.
        sid = db.execute(select(PaySchedule.id).where(PaySchedule.user_id == alex.id)).scalar()
        a.post(
            f'/pay/schedules/{sid}/pauses',
            data={'start_date': '2026-12-20', 'end_date': '2027-01-05'},
        )
        a.post(
            '/tax/payments',
            data={'amount': '250', 'quarter': '2026-07-01', 'paid_from': f'account:{acct}'},
        )

        def one(model: Any) -> int:
            found = db.execute(select(model.id).where(model.user_id == alex.id)).scalars().first()
            assert found is not None
            return int(found)

        ids = Ids(
            account=acct,
            category=cat.id,
            bill=bill,
            schedule=one(PaySchedule),
            payslip=one(Payslip),
            loan=one(Loan),
            rate=one(LoanRate),
            staged=staged,
            scenario=scenario,
            adjustment=one(ScenarioAdjustment),
            transfer=one(RecurringTransfer),
            spend=one(BudgetSpend),
            goal=one(Goal),
            goal_move=one(GoalMove),
            group=one(BudgetGroup),
            tax_payment=one(TaxPayment),
            pause=one(PayPause),
        )
    return a, b, ids, alex, blake


READS = [
    '/accounts/{account}',
    '/accounts/{account}/edit',
    '/bills/{bill}',
    '/bills/{bill}/edit',
    '/bills/{bill}/occurrence/2026-10-15',
    '/loans/{loan}',
    '/loans/{loan}/edit',
    '/scenarios/{scenario}',
    '/forecast?scenario_id={scenario}',
    '/forecast?scenario_id=0&scenario_id={scenario}',
    '/pay?edit={schedule}',
    '/pay?slip={payslip}',
    '/pay?payday={schedule}:2026-10-02',
    '/pay?payday=pay:{schedule}',
    '/pay?pause={schedule}',
    '/pay?pause={schedule}&change={pause}',
    '/bills/import/{staged}',
    '/buckets/{goal}',
    '/tax?payment={tax_payment}',
]

WRITES: list[tuple[str, dict[str, Any]]] = [
    ('/accounts/{account}', {'name': 'pwned', 'type': 'transaction'}),
    ('/accounts/{account}/delete', {}),
    ('/categories/{category}', {'name': 'pwned'}),
    ('/categories/{category}/delete', {}),
    (
        '/bills/{bill}',
        {'name': 'x', 'amount': '1', 'frequency': 'monthly', 'next_due': '2026-10-01'},
    ),
    ('/bills/{bill}/delete', {}),
    ('/bills/{bill}/occurrence/2026-10-15/paid', {}),
    ('/bills/{bill}/occurrence/2026-10-15/unpaid', {}),
    (
        '/pay/schedules/{schedule}',
        {'name': 'x', 'frequency': 'weekly', 'anchor_date': '2026-10-01', 'net': '1'},
    ),
    ('/pay/schedules/{schedule}/delete', {}),
    ('/payslips/{payslip}/delete', {}),
    ('/payslips/{payslip}', {'date': '2026-10-02', 'gross': '1', 'tax_withheld': '0', 'net': '1'}),
    (
        '/payslips',
        {
            'date': '2026-10-02',
            'gross': '1',
            'tax_withheld': '0',
            'net': '1',
            'payday': '{schedule}:2026-10-02',
        },
    ),
    ('/pay/schedules/{schedule}/no-pay', {'payday': '2026-10-02'}),
    ('/pay/schedules/{schedule}/pauses', {'start_date': '2026-10-01'}),
    ('/pay/pauses/{pause}', {'start_date': '2026-10-01'}),
    ('/pay/pauses/{pause}/resume', {}),
    ('/pay/pauses/{pause}/delete', {}),
    ('/pay/payments', {'schedule_id': '{schedule}', 'slip_id': '{payslip}'}),
    ('/payslips', {'date': '2026-10-02', 'net': '1', 'payday': 'pay:{schedule}'}),
    (
        '/loans/{loan}',
        {
            'name': 'x',
            'principal': '1',
            'start_date': '2026-01-01',
            'balance': '1',
            'balance_date': '2026-01-01',
        },
    ),
    ('/loans/{loan}/rates', {'effective_date': '2026-10-01', 'new_rate': '1'}),
    ('/loans/{loan}/rates/{rate}/delete', {}),
    ('/loans/{loan}/offsets', {'account_id': '{account}'}),
    ('/loans/{loan}/repayments/2026-09-15/paid', {}),
    ('/loans/{loan}/repayments/2026-09-15/unpaid', {}),
    ('/loans/{loan}/delete', {}),
    ('/bills/import/{staged}/apply', {}),
    ('/scenarios/{scenario}/delete', {}),
    ('/scenarios/{scenario}/adjustments', {'kind': 'one_off'}),
    ('/scenarios/{scenario}/adjustments/{adjustment}/delete', {}),
    ('/transfers/{transfer}/delete', {}),
    ('/budget', {'category_id': '{category}', 'amount': '1'}),
    ('/budget/spend', {'category_id': '{category}', 'amount': '1'}),
    ('/forecast/lines', {'key': 'account:{account}', 'shown': 'false'}),
    ('/budget/spend/{spend}', {'category_id': '{category}', 'amount': '1'}),
    ('/budget/spend/{spend}/delete', {}),
    ('/budget/{category}/remove', {}),
    ('/budget/{category}/move', {'direction': 'up'}),
    ('/budget/{category}/saved', {'saved': '1'}),
    ('/budget/groups/{group}', {'name': 'pwned'}),
    ('/budget/groups/{group}/move', {'direction': 'up'}),
    ('/budget/groups/{group}/fold', {'collapsed': 'true'}),
    ('/budget/groups/{group}/delete', {}),
    ('/budget', {'category_id': '0', 'new_category': 'x', 'amount': '1', 'group_id': '{group}'}),
    ('/accounts/{account}/balance', {'balance': '1'}),
    ('/buckets/{goal}', {'name': 'pwned'}),
    ('/buckets/{goal}/move', {'amount': '1'}),
    ('/buckets/{goal}/moves/{goal_move}/delete', {}),
    ('/buckets/{goal}/done', {}),
    ('/buckets/{goal}/delete', {}),
    ('/buckets', {'name': 'x', 'account_id': '{account}'}),
    ('/buckets', {'name': 'x', 'category_id': '{category}'}),
    ('/tax/payments/{tax_payment}', {'amount': '1', 'quarter': '2026-07-01'}),
    ('/tax/payments/{tax_payment}/delete', {}),
    (
        '/tax/payments',
        {'amount': '1', 'quarter': '2026-07-01', 'paid_from': 'account:{account}'},
    ),
    ('/loans/{loan}/offsets/{account}/unlink', {}),
    # B's own new rows pointing at A's.
    ('/accounts', {'name': 'x', 'type': 'offset', 'loan_id': '{loan}'}),
    (
        '/loans',
        {
            'name': 'x',
            'principal': '500000',
            'start_date': '2024-01-15',
            'initial_rate': '6',
            'balance': '480000',
            'balance_date': '2026-09-01',
            'repayment_account_id': '{account}',
        },
    ),
    (
        '/pay/schedules',
        {
            'name': 'x',
            'frequency': 'weekly',
            'anchor_date': '2026-10-01',
            'net': '100',
            'account_id': '{account}',
        },
    ),
]


def fill(template: str, ids: Ids) -> str:
    return template.format(**ids.__dict__)


def test_b_cannot_read_a(seeded: tuple[CsrfClient, CsrfClient, Ids, User, User]) -> None:
    a, b, ids, *_ = seeded
    for path in READS:
        url = fill(path, ids)
        assert a.get(url).status_code == 200, f'owner could not read {url}'
        assert b.get(url).status_code == 404, f'{url} leaked to another user'


def test_b_cannot_write_a(env: Env, seeded: tuple[CsrfClient, CsrfClient, Ids, User, User]) -> None:
    _a, b, ids, *_ = seeded
    before = snapshot(env)
    for path, data in WRITES:
        url = fill(path, ids)
        form = {k: fill(v, ids) if isinstance(v, str) else v for k, v in data.items()}
        resp = b.post(url, data=form)
        assert resp.status_code == 404, f'POST {url} answered {resp.status_code}'
    # The bulk balance form only reads B's own accounts: A's id is ignored.
    b.post('/accounts/balances', data={f'balance_{ids.account}': '1'})
    assert snapshot(env) == before


def test_b_lists_show_none_of_a(seeded: tuple[CsrfClient, CsrfClient, Ids, User, User]) -> None:
    a, b, ids, _alex, _blake = seeded
    pages = [
        '/',
        '/accounts',
        '/bills',
        '/pay',
        '/calendar?view=agenda',
        '/loans',
        '/forecast',
        '/scenarios',
        '/budget',
        '/budget/history',
        f'/bills?category={ids.category}',
        '/tax',
        '/categories',
        '/buckets',
    ]
    markers = [
        'Everyday',
        'COFFEE',
        'Electricity',
        'Acme wages',
        'Kingsley St',
        'What if',
        'Stirling council',
        'Bunnings',
        'Hokkaido',
        '$2,500',
    ]
    for page in pages:
        # A's one loan opens straight into it.
        assert a.get(page, follow_redirects=True).status_code == 200
        body = b.get(page).text
        for m in markers:
            assert m not in body, f"{m!r} from A appears on B's {page}"


def test_b_cannot_add_a_to_their_rows(
    env: Env, seeded: tuple[CsrfClient, CsrfClient, Ids, User, User]
) -> None:
    """B referencing A's account or category from B's own forms is refused too."""
    _a, b, ids, _alex, blake = seeded
    b_acct = make_account(b, 'B account')
    assert (
        b.post(
            '/bills',
            data={
                'name': 'x',
                'amount': '10',
                'frequency': 'monthly',
                'next_due': '2026-10-01',
                'account_id': str(ids.account),
            },
        ).status_code
        == 404
    )
    assert (
        b.post(
            '/transfers',
            data={
                'name': 't',
                'from_account_id': str(b_acct),
                'to_account_id': str(ids.account),
                'amount': '1',
                'frequency': 'monthly',
                'anchor_date': '2026-10-01',
            },
        ).status_code
        == 404
    )
    assert (
        b.post(
            '/payslips',
            data={
                'date': '2026-11-01',
                'gross': '10',
                'tax_withheld': '0',
                'net': '10',
                'account_id': str(ids.account),
            },
        ).status_code
        == 404
    )
    with env.db() as db:
        b_cat = (
            db.execute(select(Category.id).where(Category.user_id == blake.id)).scalars().first()
        )
    assert (
        b.post(
            '/budget/spend',
            data={'category_id': str(b_cat), 'amount': '1', 'account_id': str(ids.account)},
        ).status_code
        == 404
    )
    with env.db() as db:
        assert db.execute(select(Bill).where(Bill.user_id == blake.id)).first() is None
        assert (
            db.execute(select(BudgetSpend).where(BudgetSpend.user_id == blake.id)).first() is None
        )
    # Nor can B move an entry of B's own onto A's line or A's account.
    b.post('/budget', data={'category_id': str(b_cat), 'amount': '50'})
    b.post('/budget/spend', data={'category_id': str(b_cat), 'amount': '1'})
    with env.db() as db:
        b_spend = db.execute(select(BudgetSpend.id).where(BudgetSpend.user_id == blake.id)).scalar()
    for onto in ({'category_id': str(ids.category)}, {'account_id': str(ids.account)}):
        form = {'category_id': str(b_cat), 'amount': '2', **onto}
        assert b.post(f'/budget/spend/{b_spend}', data=form).status_code == 404
    with env.db() as db:
        row = db.get(BudgetSpend, b_spend)
        assert row is not None and (row.category_id, row.amount_cents) == (b_cat, 100)


def test_forecast_and_tax_use_only_own_data(
    seeded: tuple[CsrfClient, CsrfClient, Ids, User, User],
) -> None:
    _a, b, *_ = seeded
    forecast = b.get('/forecast').text
    assert '2,500' not in forecast
    tax_page = b.get('/tax').text
    assert '$3,500.00' not in tax_page and '$800.00' not in tax_page


def test_account_ids_are_not_enumerable_by_status(
    seeded: tuple[CsrfClient, CsrfClient, Ids, User, User],
) -> None:
    _a, b, ids, *_ = seeded
    assert (
        b.get(f'/accounts/{ids.account}').status_code
        == b.get('/accounts/999999').status_code
        == 404
    )


def test_scenarios_never_change_real_data(
    env: Env, seeded: tuple[CsrfClient, CsrfClient, Ids, User, User]
) -> None:
    a, _b, ids, *_ = seeded
    a.post(
        f'/scenarios/{ids.scenario}/adjustments',
        data={
            'kind': 'rate_change',
            'loan_id': str(ids.loan),
            'from_date': '2026-10-01',
            'rate': '9',
        },
    )
    a.post(
        f'/scenarios/{ids.scenario}/adjustments',
        data={
            'kind': 'new_bill',
            'name': 'Boat',
            'amount': '500',
            'frequency': 'monthly',
            'start_date': '2026-10-05',
            'account_id': str(ids.account),
        },
    )
    a.post(
        f'/scenarios/{ids.scenario}/adjustments',
        data={
            'kind': 'new_income',
            'name': 'Second job',
            'amount': '900',
            'frequency': 'fortnightly',
            'start_date': '2026-10-09',
            'account_id': str(ids.account),
        },
    )
    before = snapshot(env)
    base = a.get('/forecast').text
    compared = a.get(f'/forecast?scenario_id={ids.scenario}').text
    assert snapshot(env) == before
    assert 'What if' in compared
    assert base != compared
    with env.db() as db:
        assert db.execute(select(Bill).where(Bill.name == 'Boat')).first() is None
        loan = db.get(Loan, ids.loan)
        assert loan is not None and [r.rate for r in loan.rates] == ['6.1']


def test_adjustment_from_another_scenario_cannot_be_deleted_through_mine(
    env: Env, seeded: tuple[CsrfClient, CsrfClient, Ids, User, User]
) -> None:
    a, _b, ids, *_ = seeded
    other = int(a.post('/scenarios', data={'name': 'Other'}).headers['location'].rsplit('/', 1)[1])
    a.post(f'/scenarios/{other}/adjustments/{ids.adjustment}/delete')
    with env.db() as db:
        sc = db.get(Scenario, ids.scenario)
        assert sc is not None and len(sc.adjustments) == 1
        assert db.get(Account, ids.account) is not None


def own_rows(env: Env, user_id: int) -> str:
    """A digest of one person's rows in every owned table."""
    out = {}
    with env.db() as db:
        for table in OWNED_TABLES:
            rows = db.execute(
                text(f'SELECT * FROM {table} WHERE user_id = :u ORDER BY 1'),  # noqa: S608
                {'u': user_id},
            ).all()
            out[table] = [list(map(str, r)) for r in rows]
    return hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()


def test_removing_a_person_takes_only_their_rows(
    env: Env,
    seeded: tuple[CsrfClient, CsrfClient, Ids, User, User],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The remove-user command clears out someone else, and nothing of the person
    who keeps Fiscus (D52)."""
    from fiscus import cli

    _a, b, _ids, alex, blake = seeded
    b_acct = make_account(b, 'B account')
    create_bill(b, name='B power', account_id=str(b_acct))
    with env.db() as db:
        stored = db.get(User, alex.id)
        assert stored is not None
        stored.is_admin = True
        db.commit()
    before = own_rows(env, alex.id)
    for k, v in {
        'FISCUS_DATA_DIR': str(env.data_dir),
        'FISCUS_ORIGIN': 'https://fiscus.test',
        'FISCUS_BASE_URL': 'https://fiscus.test',
    }.items():
        monkeypatch.setenv(k, v)
    # The only admin, an unknown name and a wrong confirmation remove nothing.
    assert cli.main(['remove-user', 'alex', '--yes']) == 1
    assert cli.main(['remove-user', 'nobody', '--yes']) == 1
    monkeypatch.setattr('builtins.input', lambda _prompt: 'alex')
    assert cli.main(['remove-user', 'blake']) == 1
    monkeypatch.setattr('builtins.input', lambda _prompt: 'blake')
    assert cli.main(['remove-user', 'blake']) == 0
    assert 'Removed blake' in capsys.readouterr().out
    with env.db() as db:
        assert db.get(User, blake.id) is None
        for table in OWNED_TABLES:
            left = db.execute(
                text(f'SELECT count(*) FROM {table} WHERE user_id = :u'),  # noqa: S608
                {'u': blake.id},
            ).scalar_one()
            assert left == 0, table
        assert (
            db.execute(
                text("SELECT count(*) FROM audit_log WHERE action = 'user.removed'")
            ).scalar_one()
            == 1
        )
    assert own_rows(env, alex.id) == before
    # The one left cannot be removed.
    assert cli.main(['remove-user', 'alex', '--yes']) == 1
