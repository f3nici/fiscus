"""The optional password and authenticator code beside passkeys (D94), and the
CLI that resets a password."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from fiscus.models import AuditLog, AuthSession, User
from fiscus.security import passwords, totp
from fiscus.services import auth as auth_service
from tests.conftest import CsrfClient, Env

PASSWORD = 'correct horse battery'


def with_password(env: Env, username: str = 'sam') -> tuple[User, CsrfClient]:
    """A person who set a password in Settings, and their signed-in client."""
    user = env.user(username)
    client = env.login(user)
    resp = client.post('/settings/password', data={'password': PASSWORD, 'again': PASSWORD})
    assert resp.status_code == 303, resp.text
    return user, client


def sign_in(client: CsrfClient, username: str, password: str, next_path: str = '/') -> object:
    return client.post(
        '/auth/password', data={'username': username, 'password': password, 'next': next_path}
    )


def handle_of(page: str) -> str:
    found = re.search(r'name="handle" value="([^"]+)"', page)
    assert found is not None, page
    return found.group(1)


def turn_code_on(env: Env, client: CsrfClient, user: User) -> tuple[str, list[str]]:
    assert client.post('/settings/code/start').status_code == 303
    with env.db() as db:
        secret = db.get(User, user.id).totp_secret  # type: ignore[union-attr]
    assert secret
    now = totp.step_at(env.clock.now())
    resp = client.post('/settings/code/enable', data={'code': totp.code_at(secret, now)})
    assert resp.status_code == 200, resp.text
    codes = re.findall(r'<li>([0-9a-f]{4}(?:-[0-9a-f]{4}){4})</li>', resp.text)
    assert len(codes) == totp.RECOVERY_CODES
    # The next code is a new step, as it would be half a minute later.
    env.clock.set(env.clock.now() + timedelta(seconds=totp.STEP))
    return secret, codes


def signed_in(client: CsrfClient) -> bool:
    return client.get('/settings').status_code == 200


# ------------------------------------------------------------- password


def test_a_passkey_only_person_keeps_signing_in_as_before(env: Env) -> None:
    """Nobody has a password until they set one, so a password never works for
    them, and the answer is the same as for a wrong one or no such person."""
    env.user('sam')
    client = env.client()
    page = client.get('/login').text
    assert page.index('Sign in with a passkey') < page.index('or use your password')
    assert 'type="password"' in page and 'recovery-link' in page and 'reset-password' in page
    for name, pw in (('sam', 'x' * 12), ('nobody', 'x' * 12), ('', '')):
        resp = sign_in(client, name, pw)
        assert resp.status_code == 400
        assert 'That username or password is wrong.' in resp.text
        assert f'{env.ctx.settings.session_cookie}=' not in resp.headers.get('set-cookie', '')
    with env.db() as db:
        assert db.execute(select(User.password_hash)).scalar_one() is None


def test_set_a_password_then_sign_in_with_it(env: Env) -> None:
    user, _ = with_password(env)
    with env.db() as db:
        stored = db.get(User, user.id).password_hash  # type: ignore[union-attr]
    assert stored is not None and stored.startswith('scrypt$') and PASSWORD not in stored
    client = env.client()
    resp = sign_in(client, 'SAM ', PASSWORD, '/budget')
    assert resp.status_code == 303 and resp.headers['location'] == '/budget'
    assert signed_in(client)
    with env.db() as db:
        newest = db.execute(
            select(AuthSession).order_by(AuthSession.id.desc()).limit(1)
        ).scalar_one()
        # A password does not count as proving a passkey (D90).
        assert newest.method == 'password' and newest.verified_at is None
        actions = [a.action for a in db.execute(select(AuditLog)).scalars()]
    assert 'password.set' in actions


def test_a_wrong_password_is_the_same_as_no_such_person(env: Env) -> None:
    with_password(env)
    client = env.client()
    wrong = sign_in(client, 'sam', 'not the password')
    nobody = sign_in(client, 'nobody', PASSWORD)
    assert wrong.status_code == nobody.status_code == 400
    assert 'That username or password is wrong.' in wrong.text
    assert 'That username or password is wrong.' in nobody.text
    assert not signed_in(client)


def test_a_disabled_person_cannot_sign_in_with_a_password(env: Env) -> None:
    user, _ = with_password(env)
    with env.db() as db:
        db.get(User, user.id).is_active = False  # type: ignore[union-attr]
        db.commit()
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 400


def test_password_sign_in_is_rate_limited_by_username(env: Env) -> None:
    with_password(env)
    client = env.client()
    codes = [sign_in(client, 'sam', 'wrong one!!').status_code for _ in range(11)]
    assert codes[0] == 400 and codes[-1] == 429


def test_a_new_password_is_checked(env: Env) -> None:
    sam = env.login(env.user('sam'))
    resp = sam.post('/settings/password', data={'password': 'short', 'again': 'short'})
    assert resp.status_code == 400 and 'Use at least 10 characters.' in resp.text
    resp = sam.post('/settings/password', data={'password': PASSWORD, 'again': PASSWORD + 'x'})
    assert resp.status_code == 400 and 'The two passwords are not the same.' in resp.text


def test_changing_the_password_signs_out_other_devices(env: Env) -> None:
    _user, here = with_password(env)
    elsewhere = env.client()
    assert sign_in(elsewhere, 'sam', PASSWORD).status_code == 303
    resp = here.post(
        '/settings/password', data={'password': 'a new one here', 'again': 'a new one here'}
    )
    assert resp.status_code == 303
    assert signed_in(here) and not signed_in(elsewhere)
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 400
    assert sign_in(env.client(), 'sam', 'a new one here').status_code == 303


def test_removing_the_password(env: Env) -> None:
    _, client = with_password(env)
    assert 'Remove password' in client.get('/settings').text
    assert client.post('/settings/password/remove').status_code == 303
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 400
    assert 'None, passkeys only' in client.get('/settings').text


def test_password_and_code_changes_ask_for_a_passkey_first(env: Env) -> None:
    """A session signed in with a password, or one left signed in, confirms
    with a passkey before it changes how anyone signs in (D90)."""
    with_password(env)
    client = env.client()
    assert sign_in(client, 'sam', PASSWORD).status_code == 303
    page = client.get('/settings').text
    assert 'Confirm it is you under Passkeys first' in page
    for path, data in (
        ('/settings/password', {'password': 'another one!', 'again': 'another one!'}),
        ('/settings/password/remove', {}),
        ('/settings/code/start', {}),
        ('/settings/code/disable', {}),
    ):
        resp = client.post(path, data=data)
        assert resp.status_code == 303, path
        assert 'passkey' in resp.headers.get('set-cookie', '').lower(), path
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 303


def test_an_old_hash_is_rehashed_at_sign_in(env: Env) -> None:
    user, _ = with_password(env)
    weaker = passwords.LOG_N - 1
    with env.db() as db:
        u = db.get(User, user.id)
        assert u is not None
        salt = b'\1' * 16
        key = passwords._derive(PASSWORD, salt, weaker, passwords.R, passwords.P)
        u.password_hash = (
            f'scrypt${weaker}${passwords.R}${passwords.P}$'
            f'{passwords._b64(salt)}${passwords._b64(key)}'
        )
        db.commit()
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 303
    with env.db() as db:
        stored = db.get(User, user.id).password_hash  # type: ignore[union-attr]
    assert stored is not None and not passwords.needs_rehash(stored)


# ------------------------------------------------------- authenticator code


def test_totp_matches_rfc_6238() -> None:
    import base64
    from datetime import UTC, datetime

    secret = base64.b32encode(b'12345678901234567890').decode().rstrip('=')
    for when, code in ((59, '287082'), (1111111109, '081804'), (1234567890, '005924')):
        at = datetime.fromtimestamp(when, UTC)
        assert totp.code_at(secret, totp.step_at(at)) == code
        assert totp.match(secret, code, at, None) == totp.step_at(at)
        assert totp.match(secret, code, at, totp.step_at(at)) is None


def test_the_code_is_asked_after_the_password(env: Env) -> None:
    user, client = with_password(env)
    secret, _codes = turn_code_on(env, client, user)
    assert 'On · 10 recovery codes left' in client.get('/settings').text

    other = env.client()
    step = sign_in(other, 'sam', PASSWORD, '/bills')
    assert step.status_code == 200 and 'Enter your code' in step.text
    assert 'Use a recovery code' in step.text
    assert not signed_in(other)
    handle = handle_of(step.text)

    wrong = other.post('/auth/code', data={'handle': handle, 'code': '000000'})
    assert wrong.status_code == 400 and 'That code is wrong' in wrong.text
    code = totp.code_at(secret, totp.step_at(env.clock.now()))
    resp = other.post('/auth/code', data={'handle': handle, 'code': code})
    assert resp.status_code == 303 and resp.headers['location'] == '/bills'
    assert signed_in(other)

    # The same code cannot be used again, even within its half minute.
    again = env.client()
    handle = handle_of(sign_in(again, 'sam', PASSWORD).text)  # type: ignore[attr-defined]
    assert again.post('/auth/code', data={'handle': handle, 'code': code}).status_code == 400


def test_a_recovery_code_works_once(env: Env) -> None:
    user, client = with_password(env)
    _secret, codes = turn_code_on(env, client, user)
    first = env.client()
    handle = handle_of(sign_in(first, 'sam', PASSWORD).text)  # type: ignore[attr-defined]
    resp = first.post('/auth/code', data={'handle': handle, 'recovery_code': codes[0].upper()})
    assert resp.status_code == 303 and signed_in(first)
    second = env.client()
    handle = handle_of(sign_in(second, 'sam', PASSWORD).text)  # type: ignore[attr-defined]
    resp = second.post('/auth/code', data={'handle': handle, 'recovery_code': codes[0]})
    assert resp.status_code == 400 and not signed_in(second)
    assert '9 recovery codes left' in client.get('/settings').text


def test_five_wrong_codes_start_again(env: Env) -> None:
    user, client = with_password(env)
    turn_code_on(env, client, user)
    other = env.client()
    handle = handle_of(sign_in(other, 'sam', PASSWORD).text)  # type: ignore[attr-defined]
    for _ in range(auth_service.CODE_TRIES - 1):
        assert (
            other.post('/auth/code', data={'handle': handle, 'code': '000000'}).status_code == 400
        )
    last = other.post('/auth/code', data={'handle': handle, 'code': '000000'})
    assert 'Too many wrong codes' in last.text
    stale = other.post('/auth/code', data={'handle': handle, 'code': '000000'})
    assert 'Start again' in stale.text and not signed_in(other)


def test_the_code_step_expires(env: Env) -> None:
    user, client = with_password(env)
    secret, _ = turn_code_on(env, client, user)
    other = env.client()
    handle = handle_of(sign_in(other, 'sam', PASSWORD).text)  # type: ignore[attr-defined]
    env.clock.set(env.clock.now() + timedelta(minutes=6))
    code = totp.code_at(secret, totp.step_at(env.clock.now()))
    resp = other.post('/auth/code', data={'handle': handle, 'code': code})
    assert resp.status_code == 400 and not signed_in(other)


def test_a_passkey_does_not_ask_for_the_code(env: Env) -> None:
    """The code guards the password; a passkey already proves who holds it."""
    user, client = with_password(env)
    turn_code_on(env, client, user)
    assert signed_in(env.login(user))


def test_setting_up_the_code_takes_a_right_code(env: Env) -> None:
    user, client = with_password(env)
    assert client.post('/settings/code/start').status_code == 303
    page = client.get('/settings').text
    assert 'Being set up' in page and 'otpauth://totp/Fiscus' in page
    resp = client.post('/settings/code/enable', data={'code': '123456'})
    assert resp.status_code == 400 and 'That code is wrong' in resp.text
    with env.db() as db:
        assert not db.get(User, user.id).totp_on  # type: ignore[union-attr]
    # Not asked at sign-in until it is on.
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 303
    assert client.post('/settings/code/disable').status_code == 303
    assert 'Set up an authenticator' in client.get('/settings').text


def test_turning_the_code_off_and_new_recovery_codes(env: Env) -> None:
    user, client = with_password(env)
    _, codes = turn_code_on(env, client, user)
    fresh = client.post('/settings/code/recovery')
    assert fresh.status_code == 200
    new_codes = re.findall(r'<li>([0-9a-f]{4}(?:-[0-9a-f]{4}){4})</li>', fresh.text)
    assert len(new_codes) == 10 and not set(new_codes) & set(codes)
    assert client.post('/settings/code/disable').status_code == 303
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 303
    with env.db() as db:
        u = db.get(User, user.id)
        assert u is not None and u.totp_secret is None and u.totp_recovery is None


def test_codes_are_rate_limited_per_person(env: Env) -> None:
    user, client = with_password(env)
    turn_code_on(env, client, user)
    statuses = []
    for _ in range(3):
        c = env.client()
        handle = handle_of(sign_in(c, 'sam', PASSWORD).text)  # type: ignore[attr-defined]
        for _ in range(4):
            statuses.append(
                c.post('/auth/code', data={'handle': handle, 'code': '000000'}).status_code
            )
    assert statuses[0] == 400 and statuses[-1] == 429


# ------------------------------------------------------------------- cli


def test_cli_resets_a_password(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fiscus import cli

    user, client = with_password(env)
    turn_code_on(env, client, user)
    for k, v in {
        'FISCUS_DATA_DIR': str(env.data_dir),
        'FISCUS_BASE_URL': 'https://fiscus.test',
    }.items():
        monkeypatch.setenv(k, v)
    assert cli.main(['reset-password', 'nobody', '--generate']) == 1
    assert cli.main(['reset-password', 'sam', '--generate', '--no-code']) == 0
    out = capsys.readouterr().out
    found = re.search(r'New password for sam: (\S+)', out)
    assert found is not None
    assert not signed_in(client)
    assert sign_in(env.client(), 'sam', PASSWORD).status_code == 400
    # --no-code turned the code off, so the new password alone signs in.
    assert sign_in(env.client(), 'sam', found.group(1)).status_code == 303


def test_cli_asks_for_the_password_twice(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fiscus import cli

    env.user('sam')
    monkeypatch.setenv('FISCUS_DATA_DIR', str(env.data_dir))
    monkeypatch.setenv('FISCUS_BASE_URL', 'https://fiscus.test')
    answers = iter(['typed at the server', 'typed at the server', 'one', 'two'])
    monkeypatch.setattr('getpass.getpass', lambda _prompt='': next(answers))
    assert cli.main(['reset-password', 'sam']) == 0
    assert sign_in(env.client(), 'sam', 'typed at the server').status_code == 303
    assert cli.main(['reset-password', 'sam']) == 1
    assert 'not the same' in capsys.readouterr().err
