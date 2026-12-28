"""The edge cases every Fenici app is checked against (STANDARDS.md section
10, D95): text that is empty, long, emoji or right to left; passwords of
spaces; the same thing made twice; a person removed and made again; dates
near midnight and at a month end in FISCUS_TIMEZONE; and an edit from a stale
page on another device."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from sqlalchemy import func, select

from fiscus import forms
from fiscus.config import load_settings
from fiscus.models import (
    Account,
    AuthSession,
    Bill,
    BudgetGroup,
    BudgetSpend,
    Category,
    Goal,
    Loan,
    PaySchedule,
    Scenario,
    User,
    WebAuthnCredential,
)
from fiscus.services import bills as bill_service
from fiscus.services.users import create_user
from tests.conftest import CsrfClient, Env
from tests.test_bills import create_bill, make_account
from tests.test_paydays import weekly
from tests.test_signin import sign_in

LONG = 'x' * 121


def flash(resp: httpx2.Response) -> str:
    return unquote(resp.headers.get('set-cookie', ''))


def count(env: Env, model: Any, user: User) -> int:
    with env.db() as db:
        q = select(func.count()).select_from(model).where(model.user_id == user.id)
        return int(db.execute(q).scalar_one())


def version(env: Env, model: Any, ident: int) -> str:
    with env.db() as db:
        row = db.get(model, ident)
        assert row is not None
        return str(row.version)


def made(resp: httpx2.Response) -> int:
    assert resp.status_code == 303, resp.text
    return int(resp.headers['location'].rsplit('/', 1)[1])


# ---------------------------------------------------------------- input


def test_text_is_trimmed_and_refused_when_empty_or_too_long() -> None:
    assert forms.text('  Rent  ', 'Name') == 'Rent'
    with pytest.raises(forms.FormError, match='Name is required'):
        forms.text(' \t ', 'Name')
    with pytest.raises(forms.FormError, match='keep it to 80 characters or fewer'):
        forms.text('x' * 81, 'Name', 80)
    assert forms.text('x' * 80, 'Name', 80) == 'x' * 80
    assert forms.note('   ', 'Note') == ''
    assert forms.note(None, 'Note') == ''
    with pytest.raises(forms.FormError, match='Note: keep it to 120'):
        forms.note(LONG, 'Note')


def test_too_long_text_is_refused_with_a_plain_message(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    bill = {'name': LONG, 'amount': '10', 'frequency': 'monthly', 'next_due': '2026-10-15'}
    resp = a.post('/bills', data=bill)
    assert resp.status_code == 400 and 'Name: keep it to 120 characters or fewer' in resp.text
    assert count(env, Bill, alex) == 0
    resp = a.post('/budget/groups', data={'name': 'y' * 81})
    assert 'keep it to 80 characters' in flash(resp)
    assert count(env, BudgetGroup, alex) == 0


def test_a_long_spend_note_is_refused_and_nothing_is_taken_off(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    assert a.post('/budget', data={'new_category': 'Groceries', 'amount': '400'}).status_code == 303
    with env.db() as db:
        cid = db.execute(
            select(Category.id).where(Category.user_id == alex.id, Category.name == 'Groceries')
        ).scalar_one()
    resp = a.post('/budget/spend', data={'category_id': str(cid), 'amount': '20', 'note': LONG})
    assert 'Note: keep it to 120 characters or fewer' in flash(resp)
    assert count(env, BudgetSpend, alex) == 0
    ok = a.post(
        '/budget/spend', data={'category_id': str(cid), 'amount': '20', 'note': '  Coles  '}
    )
    assert ok.status_code == 303
    with env.db() as db:
        assert db.execute(select(BudgetSpend.note)).scalar_one() == 'Coles'


def test_emoji_and_right_to_left_names_save_and_show(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    for name in ('🏠 Home 🏡', 'حساب التوفير', '日本の旅行'):
        acct = make_account(a, name)
        page = a.get(f'/accounts/{acct}').text
        assert f'<h1 dir="auto">{name}</h1>' in page
    listed = a.get('/accounts').text
    assert 'dir="auto">حساب التوفير</a>' in listed
    with env.db() as db:
        names = set(db.execute(select(Account.name).where(Account.user_id == alex.id)).scalars())
    assert names == {'🏠 Home 🏡', 'حساب التوفير', '日本の旅行'}
    # Fields people type into follow the text's own direction too.
    assert 'name="name" required maxlength="80"' in a.get('/accounts/new').text
    assert 'dir="auto"' in a.get('/accounts/new').text


def test_a_password_of_spaces_is_refused_and_spaces_inside_are_kept(env: Env) -> None:
    sam = env.user('sam')
    client = env.login(sam)
    spaces = ' ' * 12
    resp = client.post('/settings/password', data={'password': spaces, 'again': spaces})
    assert resp.status_code == 400 and 'A password cannot be only spaces.' in resp.text
    padded = '  open sesame  '
    resp = client.post('/settings/password', data={'password': padded, 'again': padded})
    assert resp.status_code == 303
    # As typed: never trimmed, so the trimmed one is wrong.
    assert sign_in(env.client(), 'sam', 'open sesame').status_code == 400
    assert sign_in(env.client(), 'sam', padded).status_code == 303


# ------------------------------------------------------- the same twice


@pytest.mark.parametrize(
    ('model', 'path', 'fields'),
    [
        (Account, '/accounts', {'type': 'transaction', 'opening_balance': '0'}),
        (Goal, '/buckets', {}),
        (BudgetGroup, '/budget/groups', {}),
        (Scenario, '/scenarios', {}),
        (
            Loan,
            '/loans',
            {
                'principal': '500000',
                'start_date': '2024-01-01',
                'initial_rate': '6',
                'balance': '480000',
                'balance_date': '2026-10-01',
            },
        ),
    ],
)
def test_the_same_name_twice_makes_one(
    env: Env, model: Any, path: str, fields: dict[str, str]
) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    first = a.post(path, data={'name': 'Holiday', **fields})
    assert first.status_code == 303
    again = a.post(path, data={'name': '  holiday ', **fields})
    assert again.status_code in (303, 400)
    text = again.text + flash(again)
    assert 'You already have' in text and 'with that name' in text
    assert count(env, model, alex) == 1
    # Someone else may use the same name.
    blake = env.user('blake')
    assert env.login(blake).post(path, data={'name': 'Holiday', **fields}).status_code == 303
    assert count(env, model, blake) == 1


def test_a_pay_schedule_name_twice_makes_one(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    acct = make_account(a)
    weekly(a, acct, 'Acme')
    resp = a.post(
        '/pay/schedules',
        data={'name': 'ACME', 'frequency': 'weekly', 'anchor_date': '2026-09-03', 'net': '500'},
    )
    assert 'You already have a pay schedule with that name' in flash(resp)
    assert count(env, PaySchedule, alex) == 1


def test_renaming_into_a_name_already_used_is_refused(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)
    make_account(a, 'Everyday')
    other = make_account(a, 'Savings')
    resp = a.post(
        f'/accounts/{other}', data={'name': 'everyday', 'type': 'savings', 'opening_balance': '0'}
    )
    assert resp.status_code == 400 and 'You already have an account with that name' in resp.text
    for name in ('Bills', 'Living'):
        a.post('/budget/groups', data={'name': name})
    with env.db() as db:
        living = db.execute(select(BudgetGroup).where(BudgetGroup.name == 'Living')).scalar_one()
    resp = a.post(f'/budget/groups/{living.id}', data={'name': 'BILLS'})
    assert 'You already have a group with that name' in flash(resp)
    with env.db() as db:
        assert db.get(BudgetGroup, living.id).name == 'Living'  # type: ignore[union-attr]


def test_a_person_removed_and_made_again_starts_empty(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fiscus import cli

    alex = env.user('alex', admin=True)
    blake = env.user('blake')
    old = env.login(blake)
    make_account(old, 'Blake everyday')
    create_bill(old, name='Blake power')
    for k, v in {
        'FISCUS_DATA_DIR': str(env.data_dir),
        'FISCUS_ORIGIN': 'https://fiscus.test',
        'FISCUS_BASE_URL': 'https://fiscus.test',
    }.items():
        monkeypatch.setenv(k, v)
    assert cli.main(['remove-user', 'blake', '--yes']) == 0
    with env.db() as db:
        again = create_user(db, env.clock, 'blake', 'Blake')
        db.commit()
    assert count(env, AuthSession, again) == 0
    assert count(env, WebAuthnCredential, again) == 0
    # The old sign-in is gone, whatever id the new person got.
    assert old.get('/accounts').status_code in (303, 401)
    fresh = env.login(again)
    page = fresh.get('/accounts').text + fresh.get('/bills').text
    assert 'Blake everyday' not in page and 'Blake power' not in page
    assert count(env, Account, again) == 0 and count(env, Bill, again) == 0
    assert count(env, Account, alex) == 0


# ----------------------------------------------------------------- time


def test_the_zone_comes_from_fiscus_timezone_then_tz_then_perth(tmp_path: Path) -> None:
    base = {'FISCUS_DATA_DIR': str(tmp_path)}
    assert load_settings(base).timezone == 'Australia/Perth'
    assert load_settings({**base, 'TZ': 'Australia/Sydney'}).timezone == 'Australia/Sydney'
    assert (
        load_settings(
            {**base, 'TZ': 'Australia/Sydney', 'FISCUS_TIMEZONE': 'Australia/Darwin'}
        ).timezone
        == 'Australia/Darwin'
    )
    # Not a zone's name: never the server's own zone by accident.
    for tz in (':/etc/localtime', 'AEST-10', 'Nowhere/Here'):
        assert load_settings({**base, 'TZ': tz}).timezone == 'Australia/Perth'


def test_today_turns_at_midnight_in_perth_not_utc_and_a_month_end_bill_is_overdue(
    env: Env,
) -> None:
    alex = env.user('alex')
    bill = create_bill(env.login(alex), name='Rent', frequency='monthly', next_due='2026-10-31')
    # 23:59 on 31 October in Perth is 15:59 UTC.
    env.clock.set(datetime(2026, 10, 31, 15, 59, tzinfo=UTC))
    assert env.clock.today() == date(2026, 10, 31)
    with env.db() as db:
        user = db.get(User, alex.id)
        assert user is not None
        assert bill_service.overdue(db, user, env.clock.today()) == []
    # 00:30 on 1 November in Perth is still 31 October in UTC.
    env.clock.set(datetime(2026, 10, 31, 16, 30, tzinfo=UTC))
    assert env.clock.today() == date(2026, 11, 1)
    with env.db() as db:
        user = db.get(User, alex.id)
        assert user is not None
        late = bill_service.overdue(db, user, env.clock.today())
    assert [(o.bill.id, o.due) for o in late] == [(bill, date(2026, 10, 31))]
    assert 'was due 31 Oct' in env.login(alex).get('/bills').text


def test_times_are_shown_in_the_configured_zone(env: Env) -> None:
    """A passkey added at 16:30 UTC on 30 September was added on 1 October
    in Perth."""
    alex = env.user('alex')
    with env.db() as db:
        db.add(
            WebAuthnCredential(
                user_id=alex.id,
                credential_id=b'edge-case',
                public_key=b'key',
                sign_count=0,
                transports=[],
                name='Laptop',
                created_at=datetime(2026, 9, 30, 16, 30),
            )
        )
        db.commit()
    page = env.login(alex).get('/settings').text
    assert 'Added 1 Oct 2026' in page and 'Added 30 Sep 2026' not in page


# ----------------------------------------------------------- two devices


def bill_form(client: CsrfClient, bill: int) -> dict[str, str]:
    page = client.get(f'/bills/{bill}/edit').text
    version = page.split('name="version" value="', 1)[1].split('"', 1)[0]
    return {
        'name': 'Power',
        'amount': '100',
        'frequency': 'monthly',
        'next_due': '2026-10-15',
        'active': 'on',
        'version': version,
    }


def test_an_edit_from_a_stale_page_does_not_undo_the_other(env: Env) -> None:
    alex = env.user('alex')
    phone, laptop = env.login(alex), env.login(alex)
    bill = create_bill(phone, name='Power', amount='100', next_due='2026-10-15')
    on_phone, on_laptop = bill_form(phone, bill), bill_form(laptop, bill)
    assert phone.post(f'/bills/{bill}', data={**on_phone, 'amount': '150'}).status_code == 303
    resp = laptop.post(f'/bills/{bill}', data={**on_laptop, 'name': 'Electricity'})
    assert resp.status_code == 400 and forms.STALE in resp.text
    # Shown again as typed, still behind, so saving it again is refused too.
    assert 'value="Electricity"' in resp.text
    assert (
        laptop.post(f'/bills/{bill}', data={**on_laptop, 'name': 'Electricity'}).status_code == 400
    )
    with env.db() as db:
        row = db.get(Bill, bill)
        assert row is not None and (row.name, row.amount_cents) == ('Power', 150_00)
    # Reloaded, it saves.
    fresh = bill_form(laptop, bill)
    assert (
        laptop.post(
            f'/bills/{bill}', data={**fresh, 'name': 'Electricity', 'amount': '150'}
        ).status_code
        == 303
    )
    with env.db() as db:
        row = db.get(Bill, bill)
        assert row is not None and (row.name, row.amount_cents) == ('Electricity', 150_00)


def test_a_form_sending_no_version_still_saves(env: Env) -> None:
    """A page loaded before versions came in sends none, and is not checked."""
    a = env.login(env.user('alex'))
    bill = create_bill(a, name='Power')
    form = {k: v for k, v in bill_form(a, bill).items() if k != 'version'}
    assert a.post(f'/bills/{bill}', data={**form, 'name': 'Gas'}).status_code == 303


def test_stale_edits_of_accounts_buckets_pay_and_loans_are_refused(env: Env) -> None:
    alex = env.user('alex')
    a = env.login(alex)

    acct = make_account(a, 'Everyday')
    was = version(env, Account, acct)
    fields = {'type': 'transaction', 'opening_balance': '1000'}
    assert (
        a.post(f'/accounts/{acct}', data={'name': 'Daily', **fields, 'version': was}).status_code
        == 303
    )
    resp = a.post(f'/accounts/{acct}', data={'name': 'Old', **fields, 'version': was})
    assert resp.status_code == 400 and forms.STALE in resp.text

    goal = made(a.post('/buckets', data={'name': 'Japan'}))
    was = version(env, Goal, goal)
    assert (
        a.post(f'/buckets/{goal}', data={'name': 'Japan trip', 'version': was}).status_code == 303
    )
    resp = a.post(f'/buckets/{goal}', data={'name': 'Japan', 'version': was})
    assert forms.STALE in flash(resp)

    weekly(a, acct, 'Acme')
    with env.db() as db:
        ps = db.execute(select(PaySchedule.id)).scalar_one()
    pay = {'frequency': 'weekly', 'anchor_date': '2026-09-03', 'net': '500'}
    was = version(env, PaySchedule, ps)
    ok = a.post(f'/pay/schedules/{ps}', data={'name': 'Acme Pty', **pay, 'version': was})
    assert ok.status_code == 303
    resp = a.post(f'/pay/schedules/{ps}', data={'name': 'Acme', **pay, 'version': was})
    assert forms.STALE in flash(resp)

    terms = {
        'principal': '500000',
        'start_date': '2024-01-01',
        'initial_rate': '6',
        'balance': '480000',
        'balance_date': '2026-10-01',
    }
    loan = made(a.post('/loans', data={'name': 'Home', **terms}))
    was = version(env, Loan, loan)
    assert (
        a.post(f'/loans/{loan}', data={'name': 'House', **terms, 'version': was}).status_code == 303
    )
    resp = a.post(f'/loans/{loan}', data={'name': 'Home', **terms, 'version': was})
    assert resp.status_code == 400 and forms.STALE in resp.text

    with env.db() as db:
        assert db.get(Account, acct).name == 'Daily'  # type: ignore[union-attr]
        assert db.get(Goal, goal).name == 'Japan trip'  # type: ignore[union-attr]
        assert db.get(PaySchedule, ps).name == 'Acme Pty'  # type: ignore[union-attr]
        assert db.get(Loan, loan).name == 'House'  # type: ignore[union-attr]


def test_changing_the_password_ends_the_other_sessions(env: Env) -> None:
    sam = env.user('sam')
    here = env.login(sam)
    there = env.login(sam)
    pw = 'correct horse battery'
    assert here.post('/settings/password', data={'password': pw, 'again': pw}).status_code == 303
    assert here.get('/settings').status_code == 200
    assert there.get('/settings').status_code != 200
