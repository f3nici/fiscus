"""Budget lines grouped under headings and put in order by hand."""

from __future__ import annotations

import re
from urllib.parse import unquote

from sqlalchemy import select

from fiscus.domain import arrange
from fiscus.models import BudgetGroup, BudgetSpend, Category
from tests.conftest import Env


def test_moved_swaps_with_a_neighbour_and_stops_at_the_ends() -> None:
    assert arrange.moved([1, 2, 3], 2, -1) == [2, 1, 3]
    assert arrange.moved([1, 2, 3], 2, 1) == [1, 3, 2]
    assert arrange.moved([1, 2, 3], 1, -1) == [1, 2, 3]
    assert arrange.moved([1, 2, 3], 3, 1) == [1, 2, 3]
    assert arrange.moved([1, 2, 3], 9, 1) == [1, 2, 3]


def _order(page: str) -> list[str]:
    """Line and group names in the order the budget table shows them."""
    body = page[page.index('<tbody') : page.rindex('</tbody>')]
    return re.findall(
        r'id="(?:line|group)-(?:\d+|none)">\s*<t[dh]>\s*'
        r'(?:<form(?:(?!</form>).)*?<span class="caret"[^>]*>.</span>\s*)?([^<{\n]+?)\s*(?:<|\n)',
        body,
        re.S,
    )


def _cat(env: Env, name: str) -> int:
    with env.db() as db:
        return int(db.execute(select(Category.id).where(Category.name == name)).scalar_one())


def test_lines_are_grouped_and_put_in_order(env: Env) -> None:
    a = env.login(env.user('alex'))
    for name, amount in (('Groceries', '600'), ('Power', '200'), ('Water', '100'), ('Fun', '50')):
        a.post('/budget', data={'new_category': name, 'amount': amount})
    # With nothing moved, bigger budgets come first.
    assert _order(a.get('/budget').text) == ['Groceries', 'Power', 'Water', 'Fun']

    a.post(f'/budget/{_cat(env, "Fun")}/move', data={'direction': 'up'})
    assert _order(a.get('/budget').text) == ['Groceries', 'Power', 'Fun', 'Water']
    resp = a.post(f'/budget/{_cat(env, "Groceries")}/move', data={'direction': 'up'})
    assert resp.headers['location'].endswith(f'#line-{_cat(env, "Groceries")}')

    # A group, with Power and Water in it, shows first with its own totals.
    a.post('/budget/groups', data={'name': 'Utilities'})
    with env.db() as db:
        gid = db.execute(select(BudgetGroup.id)).scalar_one()
    for name, amount in (('Power', '200'), ('Water', '100')):
        a.post(
            '/budget',
            data={'category_id': str(_cat(env, name)), 'amount': amount, 'group_id': str(gid)},
        )
    page = a.get('/budget').text
    assert _order(page) == ['Utilities', 'Power', 'Water', 'Not in a group', 'Groceries', 'Fun']
    assert '$300.00' in page
    a.post(f'/budget/{_cat(env, "Water")}/move', data={'direction': 'up'})
    assert _order(a.get('/budget').text)[:3] == ['Utilities', 'Water', 'Power']

    # A second group, moved above the first; then renamed and removed.
    a.post('/budget/groups', data={'name': 'Fun stuff'})
    with env.db() as db:
        fun = db.execute(select(BudgetGroup.id).where(BudgetGroup.name == 'Fun stuff')).scalar()
    a.post(f'/budget/groups/{fun}/move', data={'direction': 'up'})
    assert _order(a.get('/budget').text)[0] == 'Fun stuff'
    a.post(f'/budget/groups/{gid}', data={'name': 'Bills'})
    a.post(f'/budget/groups/{gid}/delete')
    order = _order(a.get('/budget').text)
    assert 'Bills' not in order and {'Power', 'Water'} <= set(order)
    with env.db() as db:
        power = db.get(Category, _cat(env, 'Power'))
        assert power is not None and power.budget_group_id is None

    # Editing a line without a group choice leaves its group alone.
    a.post(
        '/budget',
        data={'category_id': str(_cat(env, 'Fun')), 'amount': '50', 'group_id': str(fun)},
    )
    a.post('/budget', data={'category_id': str(_cat(env, 'Fun')), 'amount': '60'})
    with env.db() as db:
        cat = db.get(Category, _cat(env, 'Fun'))
        assert cat is not None and cat.budget_group_id == fun


def test_a_group_folds_to_its_totals(env: Env) -> None:
    a = env.login(env.user('alex'))
    a.post('/budget', data={'new_category': 'Power', 'amount': '200'})
    a.post('/budget', data={'new_category': 'Fun', 'amount': '50'})
    a.post('/budget/groups', data={'name': 'Utilities'})
    with env.db() as db:
        gid = db.execute(select(BudgetGroup.id)).scalar_one()
    a.post(
        '/budget',
        data={'category_id': str(_cat(env, 'Power')), 'amount': '200', 'group_id': str(gid)},
    )

    resp = a.post(f'/budget/groups/{gid}/fold', data={'collapsed': 'true'})
    assert resp.headers['location'] == f'/budget#group-{gid}'
    page = a.get('/budget').text
    # The heading and its total stay; the line in it is gone.
    assert _order(page) == ['Utilities', 'Not in a group', 'Fun']
    assert '1 line, hidden' in page and '$200.00' in page
    assert 'Show every line' in page

    a.post(f'/budget/groups/{gid}/fold', data={'collapsed': 'false'})
    assert _order(a.get('/budget').text) == ['Utilities', 'Power', 'Not in a group', 'Fun']

    # All at once, and putting a line in a folded group opens it.
    a.post('/budget/groups/fold', data={'collapsed': 'true'})
    assert 'Power' not in _order(a.get('/budget').text)
    a.post(
        '/budget', data={'category_id': str(_cat(env, 'Fun')), 'amount': '50', 'group_id': str(gid)}
    )
    assert _order(a.get('/budget').text) == ['Utilities', 'Power', 'Fun']
    a.post('/budget/groups/fold', data={'collapsed': 'false'})
    with env.db() as db:
        assert db.get(BudgetGroup, gid).collapsed is False  # type: ignore[union-attr]


def test_spent_so_far_and_each_group_say_how_far_over(env: Env) -> None:
    """The lines over are added up: on Spent so far for the month, and on each
    group's heading for the lines under it, folded or not."""
    a = env.login(env.user('alex'))
    for name, amount in (('Power', '200'), ('Water', '100'), ('Fun', '50')):
        a.post('/budget', data={'new_category': name, 'amount': amount})
    a.post('/budget/groups', data={'name': 'Utilities'})
    with env.db() as db:
        gid = db.execute(select(BudgetGroup.id)).scalar_one()
    for name, amount in (('Power', '200'), ('Water', '100')):
        a.post(
            '/budget',
            data={'category_id': str(_cat(env, name)), 'amount': amount, 'group_id': str(gid)},
        )
    page = a.get('/budget').text
    assert ' over in ' not in page
    # Power 30 over and Water 15 under in Utilities; Fun 20 over on its own.
    for name, spent in (('Power', '230'), ('Water', '85'), ('Fun', '70')):
        a.post('/budget/spend', data={'category_id': str(_cat(env, name)), 'amount': spent})
    page = a.get('/budget').text
    assert '$50.00 over in all, across 2 categories' in page
    # Water being under does not hide what Power is over.
    assert '-$15.00' in page and '$30.00 over in 1 line' in page
    assert '$20.00 over in 1 line' in page
    a.post(f'/budget/groups/{gid}/fold', data={'collapsed': 'true'})
    assert '$30.00 over in 1 line' in a.get('/budget').text


def test_a_group_needs_a_name(env: Env) -> None:
    a = env.login(env.user('alex'))
    resp = a.post('/budget/groups', data={'name': '  '}, follow_redirects=True)
    with env.db() as db:
        assert db.execute(select(BudgetGroup)).first() is None
    assert resp.status_code == 200


def test_a_budget_line_can_be_renamed(env: Env) -> None:
    a = env.login(env.user('alex'))
    a.post('/budget', data={'new_category': 'Food shop', 'amount': '600'})
    a.post('/budget', data={'new_category': 'Petrol money', 'amount': '200'})
    cid = _cat(env, 'Food shop')

    resp = a.post(
        '/budget', data={'category_id': str(cid), 'name': ' Weekly shop ', 'amount': '650'}
    )
    assert resp.status_code == 303
    assert unquote(resp.cookies['__Host-fiscus-flash']).startswith(
        'Food shop renamed to Weekly shop.'
    )
    assert resp.headers['location'] == f'/budget#line-{cid}'
    page = a.get('/budget').text
    with env.db() as db:
        cat = db.get(Category, cid)
        assert cat is not None and cat.name == 'Weekly shop'
    assert '$650.00' in page

    # Only the case changed: still a rename of the same line.
    a.post('/budget', data={'category_id': str(cid), 'name': 'WEEKLY SHOP', 'amount': '650'})
    with env.db() as db:
        cat = db.get(Category, cid)
        assert cat is not None and cat.name == 'WEEKLY SHOP'

    # Another category's name, in any case, is refused and nothing changes.
    resp = a.post('/budget', data={'category_id': str(cid), 'name': 'petrol money', 'amount': '1'})
    assert unquote(resp.cookies['__Host-fiscus-flash']) == 'Petrol money is already a budget line'
    with env.db() as db:
        cat = db.get(Category, cid)
        assert cat is not None and cat.name == 'WEEKLY SHOP'
    assert '$650.00' in a.get('/budget').text

    # Without a name the line keeps its own.
    a.post('/budget', data={'category_id': str(cid), 'amount': '700'})
    with env.db() as db:
        cat = db.get(Category, cid)
        assert cat is not None and cat.name == 'WEEKLY SHOP'


def test_a_line_can_take_the_name_of_one_no_longer_in_the_budget(env: Env) -> None:
    a = env.login(env.user('alex'))
    a.post('/budget', data={'new_category': 'Groceries', 'amount': '600'})
    a.post('/budget', data={'new_category': 'Food', 'amount': '500'})
    old, new = _cat(env, 'Groceries'), _cat(env, 'Food')
    a.post('/budget/spend', data={'category_id': str(old), 'amount': '20'})
    a.post(f'/budget/{old}/remove')

    resp = a.post('/budget', data={'category_id': str(new), 'name': 'groceries', 'amount': '500'})
    assert unquote(resp.cookies['__Host-fiscus-flash']).startswith('Food renamed to groceries.')
    with env.db() as db:
        assert db.get(Category, new).name == 'groceries'  # type: ignore[union-attr]
        # The old one keeps its spending, under a name out of the way.
        assert db.get(Category, old).name == 'Groceries (old)'  # type: ignore[union-attr]

    # Again, and the next old name is numbered.
    a.post('/budget', data={'new_category': 'Fuel', 'amount': '100'})
    fuel = _cat(env, 'Fuel')
    a.post(f'/budget/{new}/remove')
    a.post('/budget', data={'category_id': str(fuel), 'name': 'Groceries', 'amount': '100'})
    with env.db() as db:
        assert db.get(Category, new).name == 'groceries (old 2)'  # type: ignore[union-attr]
        assert db.get(Category, fuel).name == 'Groceries'  # type: ignore[union-attr]


def test_each_save_comes_back_to_what_it_changed(env: Env) -> None:
    a = env.login(env.user('alex'))
    back = '/budget?month=2026-10'

    def goes(path: str, data: dict[str, str]) -> str:
        resp = a.post(path, data={'back': back, **data})
        assert resp.status_code == 303
        return str(resp.headers['location'])

    assert (
        goes('/budget', {'new_category': 'Fun', 'amount': '50'})
        == f'{back}#line-{_cat(env, "Fun")}'
    )
    fun = _cat(env, 'Fun')
    assert goes('/budget', {'amount': '50'}) == f'{back}#add-line'
    # A spend comes back to its line; one to put right opens its sheet again (D84).
    assert goes('/budget/spend', {'category_id': str(fun), 'amount': '5'}) == f'{back}#line-{fun}'
    assert goes('/budget/spend', {'category_id': str(fun), 'amount': 'x'}) == f'{back}#spend'
    with env.db() as db:
        spend = db.execute(select(BudgetSpend.id)).scalar_one()
    a.post('/budget', data={'new_category': 'Food', 'amount': '50'})
    food = _cat(env, 'Food')
    moved = {'category_id': str(food), 'amount': '5'}
    assert goes(f'/budget/spend/{spend}', moved) == f'{back}#line-{food}'
    assert goes(f'/budget/spend/{spend}', {**moved, 'amount': 'x'}) == f'{back}#line-{food}'
    assert goes(f'/budget/spend/{spend}/delete', {}) == f'{back}#line-{food}'
    assert goes('/budget/groups', {'name': 'Bills'}).startswith(f'{back}#group-')
    assert goes(f'/budget/{fun}/remove', {}) == f'{back}#lines'
    # A back address that already carries an anchor gets this one instead.
    resp = a.post(
        '/budget', data={'back': f'{back}#elsewhere', 'category_id': str(fun), 'amount': '9'}
    )
    assert resp.headers['location'] == f'{back}#line-{fun}'
    resp = a.post('/budget/start-day', data={'start_day': '15'})
    assert resp.headers['location'] == '/budget'
    resp = a.post('/budget/start-day', data={'start_day': '40'})
    assert resp.headers['location'] == '/budget#start-day'
    # From the dashboard, back to it.
    resp = a.post('/budget/spend', data={'back': '/', 'category_id': str(fun), 'amount': '2'})
    assert resp.headers['location'] == '/'
    resp = a.post('/budget/spend', data={'back': '/', 'category_id': str(fun), 'amount': 'x'})
    assert resp.headers['location'] == '/#spend'


def test_most_used_first() -> None:
    """The most used come first, at most `top` of them, then the rest as given
    (D85); never used is not most used."""

    class C:
        def __init__(self, id: int) -> None:
            self.id = id

    items = [C(1), C(2), C(3), C(4)]
    most, rest = arrange.by_use(items, {3: 5, 2: 9, 4: 0}, top=5)
    assert [x.id for x in most] == [2, 3] and [x.id for x in rest] == [1, 4]
    most, rest = arrange.by_use(items, {1: 1, 2: 2, 3: 3}, top=2)
    assert [x.id for x in most] == [3, 2] and [x.id for x in rest] == [1, 4]
    assert arrange.by_use(items, {}) == ([], items)


def test_categories_to_take_off_come_most_used_first(env: Env) -> None:
    a = env.login(env.user('alex'))
    for name in ('Groceries', 'Fuel', 'Dining out'):
        a.post('/budget', data={'new_category': name, 'amount': '100'})
    for name, times in (('Fuel', 3), ('Dining out', 1)):
        for _ in range(times):
            a.post('/budget/spend', data={'category_id': str(_cat(env, name)), 'amount': '5'})
    page = a.get('/budget').text
    sel = page[
        page.index('id="spend_category"') : page.index(
            '</select>', page.index('id="spend_category"')
        )
    ]
    most = sel[sel.index('label="Most used"') : sel.index('label="All categories"')]
    assert most.index('>Fuel<') < most.index('>Dining out<') and 'Groceries' not in most
    assert '>Groceries<' in sel[sel.index('label="All categories"') :]
    # The dashboard's sheet orders them the same way.
    dash = a.get('/').text
    assert 'label="Most used"><option value="' + str(_cat(env, 'Fuel')) in dash
