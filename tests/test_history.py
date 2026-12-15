"""Budget history (D81), day-to-day spending against last month (D80) and a
year of bills (D82)."""

from __future__ import annotations

from datetime import UTC, date, datetime

from fiscus.domain import history as H
from fiscus.models import User
from fiscus.services import history
from tests.conftest import CsrfClient, Env
from tests.test_bills import create_bill, make_account
from tests.test_features import cat_id
from tests.test_goals import _goal

MID_OCTOBER = datetime(2026, 10, 15, 2, 0, tzinfo=UTC)  # 10:00 on Thursday 15 October in Perth


def test_periods_are_budget_months_oldest_first() -> None:
    assert H.periods(date(2026, 10, 1), 1, 3) == [
        (date(2026, 8, 1), date(2026, 8, 31)),
        (date(2026, 9, 1), date(2026, 9, 30)),
        (date(2026, 10, 1), date(2026, 10, 31)),
    ]
    assert H.periods(date(2026, 10, 1), 15, 2) == [
        (date(2026, 8, 15), date(2026, 9, 14)),
        (date(2026, 9, 15), date(2026, 10, 14)),
    ]


def test_bucket_adds_up_by_month_and_key_and_drops_the_rest() -> None:
    months = H.periods(date(2026, 10, 1), 1, 2)
    got = H.bucket(
        months,
        [
            (date(2026, 9, 1), 'a', 100),
            (date(2026, 9, 30), 'a', 50),
            (date(2026, 10, 1), 'b', 7),
            (date(2026, 8, 31), 'a', 999),
            (date(2026, 11, 1), 'a', 999),
        ],
    )
    assert got == [{'a': 150}, {'b': 7}]


def test_same_point_stops_at_the_end_of_a_shorter_month() -> None:
    sep = (date(2026, 9, 1), date(2026, 9, 30))
    assert H.same_point(date(2026, 10, 1), date(2026, 10, 15), sep) == date(2026, 9, 15)
    assert H.same_point(date(2026, 10, 1), date(2026, 10, 31), sep) == date(2026, 9, 30)


def test_year_at_pace_and_bars() -> None:
    assert H.year_at_pace([100, 200]) == 1800
    assert H.year_at_pace([]) is None
    assert H.scaled([None, 0, 50, 100, -20]) == [None, 0, 50, 100, 0]
    assert H.scaled([None, 0]) == [None, 0]
    p = H.Pace(day=15, now_cents=100, then_cents=150, then_total_cents=200)
    assert (p.diff_cents, p.state) == (-50, 'less')
    assert H.Pace(1, 5, 5, 5).state == 'same' and H.Pace(1, 6, 5, 5).state == 'more'


def _spend(a: CsrfClient, category: int, amount: str, on: str) -> None:
    resp = a.post(
        '/budget/spend',
        data={'category_id': str(category), 'amount': amount, 'on': on, 'account_id': '0'},
    )
    assert resp.status_code == 303, resp.text


def _household(env: Env) -> tuple[CsrfClient, User, int, int]:
    alex = env.user('alex')
    a = env.login(alex)
    env.clock.set(MID_OCTOBER)
    groceries = cat_id(env, alex, 'Groceries')
    utilities = cat_id(env, alex, 'Utilities')
    a.post('/budget', data={'category_id': str(groceries), 'amount': '400'})
    for amount, on in (
        ('100', '2026-08-10'),
        ('150', '2026-09-05'),
        ('50', '2026-09-20'),
        ('80', '2026-10-03'),
        ('20', '2026-10-14'),
        ('5', '2026-10-16'),
    ):
        _spend(a, groceries, amount, on)
    phone = create_bill(
        a, name='Phone', amount='60', next_due='2026-09-10', category_id=str(utilities)
    )
    for due in ('2026-09-10', '2026-10-10'):
        assert a.post(f'/bills/{phone}/occurrence/{due}/paid').status_code == 303
    for on, net in (('2026-09-25', '2000'), ('2026-10-09', '2100')):
        a.post('/payslips', data={'date': on, 'gross': net, 'tax_withheld': '0', 'net': net})
    return a, alex, groceries, utilities


def test_history_adds_up_each_budget_month_and_paces_each_line(env: Env) -> None:
    a, alex, _groceries, _utilities = _household(env)
    with env.db() as db:
        user = db.get(User, alex.id)
        assert user is not None
        h = history.history(db, user, date(2026, 10, 15))
    assert len(h.months) == 12 and h.months[-1].start == date(2026, 10, 1)
    assert h.since == date(2026, 8, 10)
    figures = [(m.start.month, m.in_cents, m.out_cents) for m in h.recorded]
    # Out is spends, bills paid and repayments; the 16 October spend is in
    # its month already, as on the budget page.
    assert figures == [(8, 0, 100_00), (9, 2000_00, 260_00), (10, 2100_00, 165_00)]
    assert [m.under_way for m in h.recorded] == [False, False, True]
    assert h.average_in_cents == 1000_00 and h.average_out_cents == 180_00
    assert not h.months[0].recorded
    # Bars from the first month with figures (August), but never fewer than six.
    assert h.shown[0].start == date(2026, 5, 1) and len(h.bars) == 6
    assert h.average_left_cents == (-100_00 + 1740_00) // 2
    paced = {ln.name: (ln.year_cents, ln.month_cents) for ln in h.lines}
    # Groceries: $150 a month by hand over August and September. Utilities:
    # the phone bill, $60 twelve times a year.
    assert paced == {'Groceries': (1800_00, 150_00), 'Utilities': (720_00, 60_00)}
    assert [ln.name for ln in h.lines] == ['Groceries', 'Utilities']

    page = a.get('/budget/history').text
    assert 'Budget history' in page and 'October 2026' in page and 'So far' in page
    assert '$1,800.00' in page and '$720.00' in page and '$4,100.00' in page
    assert 'href="/budget?month=2026-09"' in page
    # A month before records began is left out of the table.
    assert 'href="/budget?month=2026-07"' not in page
    assert 'href="/budget/history"' in a.get('/budget').text


def test_day_to_day_spending_against_the_same_day_last_month(env: Env) -> None:
    a, alex, groceries, _utilities = _household(env)
    # Income and money put aside into a goal are not day-to-day spending.
    pay = a.post('/budget', data={'new_category': 'Side work', 'amount': '0'})
    assert pay.status_code == 303
    main = make_account(a, 'Main', 'transaction', '1000')
    goal = _goal(
        a, name='Groceries pot', account_id=str(main), category_id=str(groceries), keep_aside='true'
    )
    a.post(f'/buckets/{goal}/move', data={'amount': '30', 'as_spent': 'true'})
    with env.db() as db:
        user = db.get(User, alex.id)
        assert user is not None
        p = history.pace(db, user, date(2026, 10, 15))
    # 1 to 15 October: $80 and $20. 1 to 15 September: $150. All of September: $200.
    assert p == H.Pace(day=15, now_cents=100_00, then_cents=150_00, then_total_cents=200_00)
    assert 'Day-to-day spending $50.00 less than by this day last month' in a.get('/budget').text
    dash = a.get('/').text
    assert 'Day-to-day spending $100.00 so far' in dash and '$50.00 less' in dash
    page = a.get('/budget/history').text
    assert 'id="pace"' in page and 'Last month came to $200.00 in all' in page
    # A month gone by has no comparison of its own.
    assert 'Day-to-day' not in a.get('/budget?month=2026-09').text


def test_no_comparison_until_something_was_spent_before_this_budget_month(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    groceries = cat_id(env, alex, 'Groceries')
    a.post('/budget', data={'category_id': str(groceries), 'amount': '400'})
    page = a.get('/budget/history').text
    assert 'Nothing here yet' in page
    _spend(a, groceries, '25', '2026-10-01')
    with env.db() as db:
        user = db.get(User, alex.id)
        assert user is not None
        assert history.pace(db, user, date(2026, 10, 1)) is None
    page = a.get('/budget/history').text
    assert 'Day-to-day' not in page and 'A year at this pace shows once' in page
    assert 'Day-to-day' not in a.get('/').text


def test_history_follows_the_budget_month_start_day(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    a.post('/budget/start-day', data={'start_day': '15'})
    groceries = cat_id(env, alex, 'Groceries')
    _spend(a, groceries, '40', '2026-09-20')
    page = a.get('/budget/history').text
    assert '15 Sep to 14 Oct' in page and 'href="/budget?month=2026-09"' in page


def test_bills_show_what_they_come_to_in_a_year(env: Env) -> None:
    a = env.login(env.user('alex'))
    create_bill(a, name='Cleaner', amount='10', frequency='weekly', next_due='2026-10-08')
    create_bill(a, name='Rego', amount='900', frequency='yearly', next_due='2027-03-01')
    create_bill(a, name='Fridge', amount='1200', frequency='one_off', next_due='2026-11-01')
    page = a.get('/bills').text
    # 52 weeks of $10 exactly, not twelve rounded months; a one-off is not yearly.
    assert '$1,420.00</strong> a year' in page


def test_hide_amounts_without_the_script(env: Env) -> None:
    """The switch posts when the page's script has not run (D80): the cookie
    is set for the device and every page comes hidden until it is pressed again."""
    a = env.login(env.user('alex'))
    assert 'class="hide-amounts"' not in a.get('/').text
    resp = a.post('/amounts', data={'back': '/budget?month=2026-09'})
    assert resp.status_code == 303 and resp.headers['location'] == '/budget?month=2026-09'
    assert a.cookies.get('__Host-fiscus-hide-amounts') == '1'
    page = a.get('/bills').text
    assert '<html lang="en-AU" class="hide-amounts"' in page
    assert 'aria-pressed="true"' in page
    # Never sent off the site.
    resp = a.post('/amounts', data={'back': '//elsewhere.example/'})
    assert resp.headers['location'] == '/'
    assert a.cookies.get('__Host-fiscus-hide-amounts') is None
    assert 'aria-pressed="false"' in a.get('/').text
