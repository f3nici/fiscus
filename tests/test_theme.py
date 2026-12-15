"""Auto, Light or Dark (STANDARDS.md section 3), per person and before paint."""

from __future__ import annotations

from fiscus.models import UserSettings
from tests.conftest import Env


def test_auto_is_the_default_and_the_choice_is_kept(env: Env) -> None:
    sam = env.user('sam')
    client = env.login(sam)
    page = client.get('/settings').text
    assert 'data-theme-pref="auto"' in page
    assert '<script src="/static/js/theme.js"></script>' in page
    assert 'aria-pressed="true">Auto</button>' in page

    resp = client.post('/settings/theme', data={'theme': 'dark'})
    assert resp.status_code == 303
    page = client.get('/').text
    assert 'data-theme-pref="dark"' in page
    with env.db() as db:
        assert db.get(UserSettings, sam.id).theme == 'dark'  # type: ignore[union-attr]

    # Anything else is Auto.
    client.post('/settings/theme', data={'theme': 'purple'})
    assert 'data-theme-pref="auto"' in client.get('/').text


def test_each_person_has_their_own(env: Env) -> None:
    alex = env.login(env.user('alex'))
    sam = env.login(env.user('sam'))
    alex.post('/settings/theme', data={'theme': 'light'})
    assert 'data-theme-pref="light"' in alex.get('/').text
    assert 'data-theme-pref="auto"' in sam.get('/').text


def test_the_sign_in_and_offline_pages_follow_the_device_choice(env: Env) -> None:
    """No one is signed in there, so theme.js uses what this device last had."""
    client = env.client()
    for path in ('/login', '/offline'):
        page = client.get(path).text
        assert '<script src="/static/js/theme.js"></script>' in page
        assert 'data-theme-pref' not in page
        # Before the stylesheet, so nothing paints in the wrong colours.
        assert page.index('theme.js') < page.index('app.css')


def test_the_theme_script_is_served_and_cached_for_offline(env: Env) -> None:
    client = env.client()
    resp = client.get('/static/js/theme.js')
    assert resp.status_code == 200 and 'data-theme' in resp.text
    assert '/static/js/theme.js' in client.get('/sw.js').text
