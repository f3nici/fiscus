"""End to end in a real Chromium: passkeys through the browser's WebAuthn,
the service worker's cache, the offline screen, and a clean console.

Uses Chrome's virtual authenticator (DevTools protocol), so the page runs the
same navigator.credentials code a phone does. Skipped when no Chromium is
available; CI installs one.
"""

from __future__ import annotations

import os
import shutil
import socket
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from sqlalchemy import text

from fiscus.app import create_app
from fiscus.services import auth as auth_service
from fiscus.services.budget_import import template_csv
from fiscus.services.users import create_user
from tests.conftest import settings_for
from tests.test_paydays import simple_slip
from tests.test_payslip_pdf import payslip_pdf

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip('playwright.sync_api')


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


@pytest.fixture
def server(tmp_path: Path, migrated_template: Path) -> Iterator[tuple[str, Any]]:
    port = free_port()
    base = f'http://localhost:{port}'
    data = tmp_path / 'data'
    data.mkdir()
    shutil.copy(migrated_template, data / 'fiscus.db')
    settings = settings_for(
        data, FISCUS_ORIGIN=base, FISCUS_BASE_URL=base, FISCUS_RP_ID='localhost'
    )
    app = create_app(settings, migrate=False)
    config = uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning')
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield base, app.state.ctx
    srv.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def browser() -> Iterator[Any]:
    exe = os.environ.get('CHROMIUM_PATH')
    if exe is None:
        default = Path('/opt/pw-browsers/chromium-1194/chrome-linux/chrome')
        exe = str(default) if default.exists() else None
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        except Exception as exc:  # pragma: no cover - environment without a browser
            pytest.skip(f'no Chromium: {exc}')
        yield b
        b.close()


def test_passkey_signup_browse_and_offline(server: tuple[str, Any], browser: Any) -> None:
    base, ctx = server
    with ctx.sessions() as db:
        link = auth_service.ensure_bootstrap(db, ctx.settings, ctx.clock)
        db.commit()
    assert link is not None

    context = browser.new_context(viewport={'width': 390, 'height': 844})
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))

    cdp = context.new_cdp_session(page)
    cdp.send('WebAuthn.enable')
    cdp.send(
        'WebAuthn.addVirtualAuthenticator',
        {
            'options': {
                'protocol': 'ctap2',
                'transport': 'internal',
                'hasResidentKey': True,
                'hasUserVerification': True,
                'isUserVerified': True,
                'automaticPresenceSimulation': True,
            }
        },
    )

    # Register the first admin through the real page.
    page.goto(f'{base}/setup/{link.token}')
    page.fill('#username', 'alex')
    page.fill('#display_name', 'Alex')
    page.click('[data-passkey-go]')
    page.wait_for_url(f'{base}/')
    assert "G'day, Alex" in page.content()

    # Sign out and back in, usernameless. The login page starts a conditional
    # (autofill) request on load, and the virtual authenticator answers it
    # without a click, which is the whole flow working end to end.
    page.goto(f'{base}/more')
    page.click('main form[action="/auth/logout"] button')
    page.wait_for_url(f'{base}/')
    assert "G'day, Alex" in page.content()

    # Add an account and walk the main screens.
    page.goto(f'{base}/accounts/new')
    page.fill('#name', 'Everyday')
    page.fill('#balance', '2500')
    page.click('main button[type=submit]')
    page.wait_for_url(f'{base}/accounts/*')
    for path in [
        '/calendar',
        '/forecast',
        '/budget',
        '/bills/new',
        '/settings',
        '/tax',
        '/bills/import',
        '/buckets',
    ]:
        page.goto(f'{base}{path}')
        page.wait_for_load_state('networkidle')
    page.goto(f'{base}/pay')
    # Forms open in sheets from their buttons (D84).
    page.click('button[data-open="schedule-sheet"]')
    page.check('input[name=varies]')
    page.fill('#ps-net', '450')
    page.click('form[action="/pay/schedules"] button[type=submit]')
    page.wait_for_url(f'{base}/pay')
    assert 'varies' in page.content()
    page.wait_for_selector('ul.list .title:has-text("Salary")')
    # A payslip PDF fills in the payslip form, then it is added.
    page.set_input_files(
        '#slip-file',
        files=[{'name': 'slip.pdf', 'mimeType': 'application/pdf', 'buffer': payslip_pdf()}],
    )
    page.click('.fab')
    page.click('#slip-read button[type=submit]')
    page.wait_for_selector('#slip-read-note')
    assert page.input_value('#slip-gross') == '803.85'
    assert page.input_value('#slip-net') == '618.85'
    page.click('#slip-form button[type=submit]')
    page.wait_for_url(f'{base}/pay')
    page.wait_for_selector('[data-flash]:has-text("Payslip saved")', state='attached')
    # Today's payday asks for its payslip; several PDFs go through a review.
    page.wait_for_selector('#put-in')
    page.set_input_files(
        '#slip-file',
        files=[
            {
                'name': f'{day}.pdf',
                'mimeType': 'application/pdf',
                'buffer': simple_slip(f'{day}/09/2026', '650.00', '150.00', '500.00'),
            }
            for day in ('10', '17')
        ],
    )
    page.click('.fab')
    page.click('#slip-read button[type=submit]')
    page.wait_for_selector('#bulk-form')
    page.uncheck('#bulk-form input[name=include] >> nth=1')
    page.click('#bulk-form button[type=submit]')
    page.wait_for_url(f'{base}/pay')
    page.wait_for_selector('[data-flash]:has-text("1 payslip saved")', state='attached')
    page.click('#put-in form[action$="/no-pay"] button')
    page.wait_for_selector('td:has-text("no pay")')

    # The weekly routine: a budget line, money taken off it, balances typed in.
    page.goto(f'{base}/budget')
    page.click('button[data-open="add-line-sheet"]')
    page.fill('#new_category', 'Fuel')
    page.fill('#add_amount', '200')
    page.click('form:has(#add_amount) button[type=submit]')
    page.click('.fab')
    page.fill('#spend_amount', '65.50')
    page.fill('#spend_note', 'Ampol')
    assert page.input_value('#spend_account') != '0'
    page.click('form[action="/budget/spend"] button[type=submit]')
    # The entry is listed in its line's Edit panel, to remove a mistake.
    page.wait_for_selector('[id^="spent-"] li:has-text("Ampol")', state='attached')
    assert '$134.50' in page.content()
    # It came off the account it was paid from (D49).
    page.wait_for_selector(
        '[data-flash]:has-text("$65.50 off Fuel. Everyday is now")', state='attached'
    )
    assert '· Everyday' in (page.text_content('[id^="spent-"]') or '')
    assert 'Taken off this budget month' not in page.content()
    # Something paid once a year is saved up a month at a time.
    page.click('button[data-open="add-line-sheet"]')
    page.fill('#new_category', 'Car rego')
    page.fill('#add_amount', '900')
    page.select_option('#add_cycle', '12')
    page.click('form:has(#add_amount) button[type=submit]')
    page.wait_for_selector('text=Saving up $900.00 every year')
    # Importing: the amount is per How often, and changing it keeps the yearly cost.
    page.click('#budget-more summary')
    page.click('button[data-open="import-sheet"]')
    page.set_input_files(
        'input[name=file]',
        files=[{'name': 'b.csv', 'mimeType': 'text/csv', 'buffer': template_csv().encode()}],
    )
    page.click('#import button[type=submit]')
    page.wait_for_url(f'{base}/budget/import/*')
    rates = 'tr:has(input[value="Council rates"])'
    amount = f'{rates} input[name^=amount_]'
    assert page.input_value(amount) == '2960.00'
    assert '$246.67 a month' in page.inner_text(rates)
    page.select_option(f'{rates} select', '2')
    assert page.input_value(amount) == '493.33'
    assert '$246.67 a month' in page.inner_text(rates)
    page.select_option(f'{rates} select', '1')
    assert page.input_value(amount) == '246.67'
    page.select_option(f'{rates} select', '12')
    assert page.input_value(amount) == '2960.00'
    # Weekly lines start as a month's worth; a typed amount becomes the base.
    groceries = 'tr:has(input[value="Groceries"])'
    amount = f'{groceries} input[name^=amount_]'
    assert page.input_value(amount) == '1040.00'
    page.select_option(f'{groceries} select', '3')
    assert page.input_value(amount) == '3120.00'
    page.fill(amount, '600')
    page.select_option(f'{groceries} select', '1')
    assert page.input_value(amount) == '200.00'
    page.check('input[name=mode][value=clear]')
    page.click('form[action$="/apply"] button[type=submit]')
    page.wait_for_url(f'{base}/budget')
    page.wait_for_selector(
        '[data-flash]:has-text("Old budget cleared (2 lines)")', state='attached'
    )
    # Car rego came back from the file at its own amount, not the old $900.
    table = page.inner_text('#lines table')
    assert 'Saving up $1,109.00 every year' in table and '$900.00' not in table
    page.goto(f'{base}/accounts')
    page.click('button[data-open="balances-sheet"]')
    page.fill('input[name^=balance_]', '2400')
    page.click('form[action="/accounts/balances"] button[type=submit]')
    page.wait_for_selector('tfoot th:has-text("$2,400.00")')

    # A goal inside the account, put into from the goal.
    page.goto(f'{base}/buckets')
    page.click('button[data-open="bucket-sheet"]')
    page.fill('#bucket_name', 'Japan trip')
    page.select_option('#bucket_account', label='Everyday')
    page.fill('#bucket_target', '1200')
    page.fill('#bucket_date', '2027-09-30')
    page.click('#new-bucket button[type=submit]')
    page.wait_for_url(f'{base}/buckets/*')
    page.click('button[data-open="move-sheet"]')
    page.fill('#move_amount', '100')
    page.click('form[action$="/move"] button[type=submit]')
    page.wait_for_selector('[data-flash], .toast', state='attached')
    page.click('button[data-open="bucket-edit-sheet"]')
    page.check('form[action^="/buckets/"]:has(#holds) input[name=is_tax]')
    page.click('form[action^="/buckets/"]:has(#holds) button[type=submit]')
    page.wait_for_selector('h1 .pill:has-text("Tax")')
    page.goto(f'{base}/tax')
    assert 'in your Japan trip bucket' in page.inner_text('main')
    # Saved from a budget line: Put aside spends it and fills the goal at once.
    page.go_back()
    page.click('button[data-open="bucket-edit-sheet"]')
    page.check('form:has(#holds) label.check:has-text("Car rego") input')
    page.click('form[action^="/buckets/"]:has(#holds) button[type=submit]')
    page.wait_for_selector('h1 .pill:has-text("Tax")')
    page.goto(f'{base}/budget')
    page.fill('.put-aside input[name=amount]', '50')
    page.click('.put-aside button[type=submit]')
    # Listed in the line's Edit panel, which is closed.
    page.wait_for_selector('main [id^="spent-"] li:has-text("Into Japan trip")', state='attached')
    # A group with a line in it, then the line moved up within the budget.
    page.click('button[data-open="add-group-sheet"]')
    page.fill('#group_name', 'Bills')
    page.click('form[action="/budget/groups"] button[type=submit]')
    page.wait_for_selector('tr.group-head:has-text("Bills")')
    row = page.locator('tr:has(.put-aside)')
    row.locator('button:has-text("Edit")').click()
    row.locator('select[name=group_id]').select_option(label='Bills')
    row.locator('form[action="/budget"] button[type=submit]').click()
    page.wait_for_selector('tr.group-head:has-text("Bills") + tr:has-text("Car rego")')
    page.click('button[data-open="add-group-sheet"]')
    page.fill('#group_name', 'Fun')
    page.click('form[action="/budget/groups"] button[type=submit]')
    page.wait_for_selector(
        'tbody:has(tr.group-head:has-text("Bills")) ~ tbody:has(tr.group-head:has-text("Fun"))'
    )
    # On a phone the arrows are in a group's or line's panel (D83).
    page.locator('tr.group-head:has-text("Fun") button[data-open^="group-sheet-"]').click()
    page.locator('tr.group-head:has-text("Fun") button:has-text("Up the list")').click()
    page.wait_for_selector(
        'tbody:has(tr.group-head:has-text("Fun")) ~ tbody:has(tr.group-head:has-text("Bills"))'
    )
    # Folded, Bills shows only its totals; opened again, its line is back.
    page.click('button[aria-label="Hide the lines in Bills"]')
    page.wait_for_selector('tbody.folded tr.group-head:has-text("1 line, hidden")')
    assert page.locator('tr:has(.put-aside)').count() == 0
    page.click('button[aria-label="Show the lines in Bills"]')
    page.wait_for_selector('tr.group-head:has-text("Bills") + tr:has-text("Car rego")')
    page.click('button[data-open="add-line-sheet"]')
    page.fill('#new_category', 'Insurance')
    page.fill('#add_amount', '40')
    page.select_option('#add_group', label='Bills')
    page.click('#add-line button[type=submit]')
    page.wait_for_selector('tr:has-text("Car rego") + tr:has-text("Insurance")')
    # A line renamed from its Edit form.
    row = page.locator('tr:has(.put-aside)')
    rid = row.get_attribute('id')
    top_js = f"document.getElementById('{rid}').getBoundingClientRect().top"

    def stays(js: str, want: float) -> None:
        # Polled from here: the page's CSP refuses wait_for_function's eval.
        got = page.evaluate(js)
        for _ in range(30):
            if abs(got - want) < 2:
                return
            page.wait_for_timeout(100)
            got = page.evaluate(js)
        raise AssertionError((got, want))

    def settled(js: str) -> float:
        # Where it ends up once the page has put it back, after the swap.
        last = page.evaluate(js)
        for _ in range(30):
            page.wait_for_timeout(100)
            now = page.evaluate(js)
            if abs(now - last) < 0.5:
                return float(now)
            last = now
        raise AssertionError('still moving')

    row.locator('button:has-text("Edit")').click()
    page.evaluate(f"document.getElementById('{rid}').scrollIntoView({{block: 'center'}})")
    before = page.evaluate(top_js)
    row.locator('input[name=name]').fill('Car registration')
    row.locator('form[action="/budget"] button[type=submit]').click()
    page.wait_for_selector(
        '[data-flash]:has-text("Car rego renamed to Car registration")', state='attached'
    )
    page.wait_for_selector('tr.group-head:has-text("Bills") + tr:has-text("Car registration")')
    # The save comes back to the line it changed, left where it was on screen.
    assert page.url.endswith(f'#{rid}')
    stays(top_js, before)
    # Moving a line keeps it where it was too.
    # Up, so there is page above to scroll into; at the foot of the page a
    # line moved down can only go down.
    row.locator('button:has-text("Edit")').click()
    row.locator('button:has-text("Down the list")').click()
    page.wait_for_selector('tr:has-text("Insurance") + tr:has-text("Car registration")')
    row.locator('button:has-text("Edit")').click()
    up = row.locator('button:has-text("Up the list")')
    up.scroll_into_view_if_needed()
    before = settled(top_js)
    up.click()
    page.wait_for_selector('tr:has-text("Car registration") + tr:has-text("Insurance")')
    stays(top_js, before)
    # An entry taken off the wrong line opens in its line's panel to be moved
    # (D72). Fuel's budget went with the import; its entry keeps it listed.
    fuel = page.locator('tr:has(input[name=name][value="Fuel"])')
    fuel.locator('button:has-text("Set")').click()
    fuel.locator('.spent-list summary:has-text("Ampol")').click()
    fuel.locator('select[id^="spend-cat-"]').select_option(label='Groceries')
    fuel.locator('form[action^="/budget/spend/"]:not([action$="/delete"]) button').click()
    page.wait_for_selector(
        '[data-flash]:has-text("$65.50 moved from Fuel to Groceries")', state='attached'
    )
    groceries = 'tr:has(input[name=name][value="Groceries"])'
    page.wait_for_selector(f'{groceries} [id^="spent-"] li:has-text("Ampol")', state='attached')
    assert page.locator('tr:has(input[name=name][value="Fuel"])').count() == 0
    page.goto(f'{base}/accounts')
    assert 'Unallocated $2,250.00' in page.inner_text('main table')

    # Narrow screen: nothing scrolls sideways, the page or a table in it.
    for path in [
        '/',
        '/budget',
        '/bills',
        '/accounts',
        '/calendar',
        '/forecast',
        '/pay',
        '/buckets',
    ]:
        page.goto(f'{base}{path}')
        wide = page.evaluate("""() => {
            const out = [];
            if (document.documentElement.scrollWidth > innerWidth) out.push('page');
            for (const el of document.querySelectorAll('.table-wrap'))
                if (el.scrollWidth > el.clientWidth + 1) out.push(el.innerText.slice(0, 40));
            return out;
        }""")
        assert not wide, (path, wide)

    # No months ahead card (D97); a month to come has the estimate where Free
    # in accounts now is.
    page.goto(f'{base}/budget')
    assert page.locator('#ahead').count() == 0
    page.click('a[aria-label="Next budget month"]')
    page.wait_for_selector('.stat:has-text("Free at month end") .pill-estimate')

    # Narrow screen: the calendar opens on the month, as it does on a wide one.
    page.goto(f'{base}/calendar')
    page.wait_for_selector('#cal[data-view="month"]')
    page.wait_for_timeout(300)
    assert page.get_attribute('#cal', 'data-view') == 'month'
    # Today stays on one line beside the title, down to a 360px phone.
    for width in (390, 360):
        page.set_viewport_size({'width': width, 'height': 844})
        today_btn = page.locator('.vuecal__today-btn span.default').bounding_box()
        assert today_btn is not None and today_btn['height'] < 40, (width, today_btn)
        bar = page.locator('.vuecal__title-bar').bounding_box()
        assert bar is not None and bar['height'] <= 56, (width, bar)
    page.set_viewport_size({'width': 390, 'height': 844})
    # The forecast chart drew, with the trend and Free to spend (less the $150
    # the Japan trip goal keeps aside and what is still budgeted).
    page.goto(f'{base}/forecast')
    page.wait_for_selector('.uplot')
    legend = page.inner_text('.u-legend').lower()
    assert 'free to spend' in legend and 'free to spend trend' in legend, legend
    # A line turned off in the legend stays off after a reload (D50).
    trend_row = '.u-legend tr.u-series:has(.u-label:text-is("Trend"))'
    assert 'u-off' not in (page.get_attribute(trend_row, 'class') or '')
    with page.expect_response(lambda r: r.url.endswith('/forecast/lines') and r.status == 204):
        page.click(f'{trend_row} th')
    page.reload()
    page.wait_for_selector('.uplot')
    assert 'u-off' in (page.get_attribute(trend_row, 'class') or '')
    # And after a boosted (htmx) navigation, which drops <script> tags.
    page.goto(f'{base}/')
    page.click('main a[href="/forecast"]')
    page.wait_for_selector('.uplot')

    # The service worker is active and has cached the shell and nothing else.
    page.goto(f'{base}/')
    page.evaluate('navigator.serviceWorker.ready.then(() => true)')
    # Polled from here: the page's CSP refuses wait_for_function's eval.
    for _ in range(100):
        if page.evaluate('navigator.serviceWorker.controller !== null'):
            break
        page.wait_for_timeout(100)
    else:
        raise AssertionError('no service worker controller')
    cached = page.evaluate("""async () => {
        const out = [];
        for (const name of await caches.keys()) {
            const c = await caches.open(name);
            for (const req of await c.keys()) out.push(new URL(req.url).pathname);
        }
        return out;
    }""")
    assert cached, 'the service worker cached nothing'
    assert all(p == '/offline' or p.startswith('/static/') for p in cached), cached

    # Browse a few data pages, then check again: still nothing but the shell.
    for path in ['/accounts', '/calendar', '/forecast']:
        page.goto(f'{base}{path}')
    cached_after = page.evaluate("""async () => {
        const out = [];
        for (const name of await caches.keys()) {
            const c = await caches.open(name);
            for (const req of await c.keys()) out.push(new URL(req.url).pathname);
        }
        return out;
    }""")
    assert sorted(cached_after) == sorted(cached)

    # Offline: the offline screen, never yesterday's figures.
    context.set_offline(True)
    page.goto(f'{base}/accounts')
    assert page.locator('#offline-screen').is_visible()
    assert 'Everyday' not in page.content() and '2,500' not in page.content()
    context.set_offline(False)

    benign = ('favicon', 'Failed to load resource: net::ERR_INTERNET_DISCONNECTED')
    real = [e for e in errors if not any(b in e for b in benign)]
    assert real == [], real
    context.close()


def test_menu_tabs_and_slides(server: tuple[str, Any], browser: Any) -> None:
    """The menu slides in from the right, a tapped tab lights up before its
    page comes, and the page slides the way along the tabs it went (D67)."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))

    def poll(js: str) -> None:
        # Polled from here: the page's CSP refuses wait_for_function's eval.
        for _ in range(50):
            if page.evaluate(js):
                return
            page.wait_for_timeout(50)
        raise AssertionError(js)

    page.goto(f'{base}/')
    tabs = page.eval_on_selector_all('.bottom-nav a', 'els => els.map(a => a.textContent.trim())')
    assert tabs == ['Home', 'Calendar', 'Budget', 'Bills', 'Accounts']
    # No blue box where a finger lands.
    assert (
        page.evaluate('getComputedStyle(document.documentElement).webkitTapHighlightColor')
        == 'rgba(0, 0, 0, 0)'
    )
    # Count the slides: htmx starts a view transition for each.
    page.evaluate("""() => {
        window.slides = 0;
        const start = document.startViewTransition.bind(document);
        document.startViewTransition = (cb) => { window.slides += 1; return start(cb); };
    }""")

    # The menu opens over the page and Escape slides it away.
    page.tap('[data-drawer-open]')
    poll("document.getElementById('drawer').open")
    assert page.get_attribute('[data-drawer-open]', 'aria-expanded') == 'true'
    assert page.evaluate("document.documentElement.classList.contains('drawer-open')")
    page.keyboard.press('Escape')
    poll("!document.getElementById('drawer').open")
    assert page.get_attribute('[data-drawer-open]', 'aria-expanded') == 'false'

    # A swipe to the right closes it too.
    page.tap('[data-drawer-open]')
    poll("document.getElementById('drawer').open")
    page.wait_for_timeout(350)
    cdp = context.new_cdp_session(page)
    for kind, x in (('touchStart', 120), ('touchMove', 150), ('touchMove', 260), ('touchEnd', 0)):
        points = [] if kind == 'touchEnd' else [{'x': x, 'y': 400}]
        cdp.send('Input.dispatchTouchEvent', {'type': kind, 'touchPoints': points})
    poll("!document.getElementById('drawer').open")
    assert page.url == f'{base}/'

    # A screen picked from the menu: the menu goes, the page slides in.
    page.tap('[data-drawer-open]')
    poll("document.getElementById('drawer').open")
    page.tap('#drawer a[href="/tax"]')
    page.wait_for_url(f'{base}/tax')
    poll("!document.getElementById('drawer').open")
    assert page.get_attribute('html', 'data-nav-dir') == 'forward'
    assert not page.evaluate("document.documentElement.classList.contains('drawer-open')")
    assert page.evaluate('window.slides') == 1

    # The tab lights up and the bar runs while its page is on the way.
    held: list[Any] = []
    page.route(f'{base}/budget', lambda route: held.append(route))
    page.tap('.bottom-nav a[href="/budget"]')
    page.wait_for_selector('.nav-progress', state='attached')
    assert page.get_attribute('.bottom-nav a[href="/budget"]', 'aria-current') == 'page'
    assert page.url == f'{base}/tax'
    held[0].continue_()
    page.wait_for_url(f'{base}/budget')
    page.wait_for_selector('.nav-progress', state='detached')
    page.unroute(f'{base}/budget')
    # Budget is right of Home on the tabs: back is from the left.
    page.tap('.bottom-nav a[href="/"]')
    page.wait_for_url(f'{base}/')
    poll("document.documentElement.getAttribute('data-nav-dir') === 'back'")
    # Further into a screen is forward, out of it back.
    page.tap('.bottom-nav a[href="/bills"]')
    page.wait_for_url(f'{base}/bills')
    page.click('main a[href="/bills/new"]')
    page.wait_for_url(f'{base}/bills/new')
    assert page.get_attribute('html', 'data-nav-dir') == 'forward'
    assert page.evaluate('window.slides') == 5

    # A save comes back without a slide.
    page.goto(f'{base}/settings')
    page.evaluate("""() => {
        window.slides = 0;
        const start = document.startViewTransition.bind(document);
        document.startViewTransition = (cb) => { window.slides += 1; return start(cb); };
    }""")
    page.click('button[aria-label="Move Accounts earlier"]')
    page.wait_for_selector('[data-flash]:has-text("Tabs saved")', state='attached')
    tabs = page.eval_on_selector_all('.bottom-nav a', 'els => els.map(a => a.textContent.trim())')
    assert tabs == ['Home', 'Calendar', 'Budget', 'Accounts', 'Bills']
    assert page.evaluate('window.slides') == 0
    # Nor for anyone who asked for less motion.
    page.emulate_media(reduced_motion='reduce')
    page.tap('.bottom-nav a[href="/calendar"]')
    page.wait_for_url(f'{base}/calendar')
    assert page.evaluate('window.slides') == 0
    page.emulate_media(reduced_motion='no-preference')

    # A link to a place on another screen slides in and lands there.
    page.goto(f'{base}/')
    page.tap('[data-drawer-open]')
    poll("document.getElementById('drawer').open")
    page.tap('#drawer a[href="/settings#tabs"]')
    page.wait_for_url(f'{base}/settings#tabs')
    poll("Math.abs(document.getElementById('tabs').getBoundingClientRect().top) < 150")

    # One loan opens straight into it: a 204 on to the loan still slides.
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)
    made = page.request.post(
        f'{base}/loans',
        form={
            'name': 'Home',
            'principal': '500000',
            'start_date': '2024-01-15',
            'term_years': '30',
            'repayment_frequency': 'monthly',
            'initial_rate': '6',
            'balance': '480000',
            'balance_date': '2026-09-01',
        },
        headers={'X-CSRF-Token': csrf},
        max_redirects=0,
    )
    assert made.status == 303
    page.goto(f'{base}/')
    page.evaluate("""() => {
        window.slides = 0;
        const start = document.startViewTransition.bind(document);
        document.startViewTransition = (cb) => { window.slides += 1; return start(cb); };
    }""")
    page.tap('[data-drawer-open]')
    poll("document.getElementById('drawer').open")
    page.tap('#drawer a[href="/loans"]')
    page.wait_for_url(f'{base}/loans/*')
    assert page.evaluate('window.slides') == 1
    assert page.get_attribute('html', 'data-nav-dir') == 'forward'

    assert errors == [], errors
    context.close()


def test_scenarios_ticked_together(server: tuple[str, Any], browser: Any) -> None:
    """The forecast's scenarios are a list to tick: each tick redraws the
    forecast with every one ticked laid over it, and the list stays open for
    the next (D69)."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))

    def poll(js: str) -> None:
        # Polled from here: the page's CSP refuses wait_for_function's eval.
        for _ in range(50):
            if page.evaluate(js):
                return
            page.wait_for_timeout(50)
        raise AssertionError(js)

    page.goto(f'{base}/')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)

    def post(path: str, form: dict[str, str]) -> str:
        resp = page.request.post(
            f'{base}{path}', form=form, headers={'X-CSRF-Token': csrf}, max_redirects=0
        )
        assert resp.status == 303, (path, resp.status)
        return str(resp.headers['location'])

    acct = post('/accounts', {'name': 'Everyday', 'type': 'transaction', 'opening_balance': '2500'})
    acct_id = acct.rsplit('/', 1)[1]
    # Long enough that the two together would run off a phone's legend.
    rent = 'Room for rent to a friend from work, weekly'
    for name, kind, amount in ((rent, 'new_income', '250'), ('Gym', 'new_bill', '30')):
        sc = post('/scenarios', {'name': name})
        post(
            f'{sc}/adjustments',
            {
                'kind': kind,
                'name': name,
                'amount': amount,
                'frequency': 'weekly',
                'start_date': '2026-10-05',
                'account_id': acct_id,
            },
        )

    # As a phone has it: innerWidth grows to fit a page too wide.
    fits = 'document.documentElement.scrollWidth <= document.documentElement.clientWidth'
    page.goto(f'{base}/forecast')
    page.wait_for_selector('.uplot')
    assert page.inner_text('.pick-label') == 'No scenario'
    page.tap('#scenario-pick summary')
    poll("document.getElementById('scenario-pick').open")
    # Open on a phone, it stays on the screen and nothing scrolls sideways.
    box = page.locator('.pick-panel').bounding_box()
    assert box is not None and box['x'] >= 0 and box['x'] + box['width'] <= 390, box
    assert page.evaluate(fits)

    for ticked, label in ((rent, rent), ('Gym', f'Gym + {rent}')):
        with page.expect_response(lambda r: '/forecast?' in r.url):
            page.tap(f'.pick-panel label:has-text("{ticked}")')
        page.wait_for_selector(f'.pick-label:text-is("{label}")')
        poll("document.getElementById('scenario-pick').open")
        assert page.evaluate("document.activeElement.name === 'scenario_id'")
        page.wait_for_selector(f'.u-legend .u-label:text-is("{label}")')
        assert page.evaluate(fits), label
    assert page.url.count('scenario_id=') == 2

    # A tap outside closes it, as does Escape.
    page.tap('h1')
    poll("!document.getElementById('scenario-pick').open")
    page.tap('#scenario-pick summary')
    poll("document.getElementById('scenario-pick').open")
    page.focus('.pick-panel input')
    page.keyboard.press('Escape')
    poll("!document.getElementById('scenario-pick').open")
    assert page.evaluate("document.activeElement.tagName === 'SUMMARY'")

    # Unticking one leaves the other.
    page.tap('#scenario-pick summary')
    with page.expect_response(lambda r: '/forecast?' in r.url):
        page.tap(f'.pick-panel label:has-text("{rent}")')
    page.wait_for_selector('.pick-label:text-is("Gym")')

    assert errors == [], errors
    context.close()


def test_irregular_pay_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """Irregular pay (D74): set up on the Pay page, a payment put in from its
    button with gross and tax left blank, and the budget expecting a typical
    month, on a phone with nothing scrolling sideways and a clean console."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    fits = 'document.documentElement.scrollWidth <= document.documentElement.clientWidth'
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/pay')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)
    resp = page.request.post(
        f'{base}/accounts',
        form={'name': 'Everyday', 'type': 'transaction', 'opening_balance': '2500'},
        headers={'X-CSRF-Token': csrf},
        max_redirects=0,
    )
    assert resp.status == 303
    # A one-off from before, to put on it.
    resp = page.request.post(
        f'{base}/payslips',
        form={
            'date': '2026-09-14',
            'gross': '800',
            'tax_withheld': '0',
            'net': '800',
            'source': 'Fenici Design',
            'payday': '',
        },
        headers={'X-CSRF-Token': csrf},
        max_redirects=0,
    )
    assert resp.status == 303

    page.goto(f'{base}/pay')
    page.click('button[data-open="schedule-sheet"]')
    page.fill('#ps-name', 'Fenici Design')
    page.select_option('#ps-freq', 'irregular')
    page.fill('#ps-anchor', '2026-07-01')
    page.fill('#ps-net', '4000')
    page.click('#ps-net >> xpath=ancestor::form//button[@type="submit"]')
    page.wait_for_selector('text=Irregular · a typical month')
    assert page.evaluate(fits)
    if shots:
        page.screenshot(path=f'{shots}/pay.png', full_page=True)

    page.click('#take-one-offs summary')
    page.click('#take-one-offs button[type=submit]')
    page.wait_for_selector(
        '[data-flash]:has-text("1 one-off put on Fenici Design")', state='attached'
    )

    page.click('a:has-text("Add a payment")')
    page.wait_for_selector('#slip-sheet-title:has-text("Payslip for Fenici Design")')
    assert page.input_value('#slip-source') == 'Fenici Design'
    page.fill('#slip-net', '1500')
    page.click('#slip-form button[type=submit]')
    page.wait_for_selector(
        '[data-flash]:has-text("Payment of Fenici Design saved")', state='attached'
    )
    assert page.evaluate(fits)

    page.goto(f'{base}/budget')
    # What irregular pay gives the month is behind Expected to earn's question mark.
    page.wait_for_selector('text=Fenici Design: $1,500.00 in, a typical month is', state='attached')
    assert page.evaluate(fits)
    if shots:
        page.screenshot(path=f'{shots}/budget.png')

    # A scenario changes it by the month (D78).
    page.goto(f'{base}/scenarios')
    page.fill('input[name=name]', 'Quiet year')
    page.click('input[name=name] >> xpath=ancestor::form//button[@type="submit"]')
    page.wait_for_selector('h1:has-text("Quiet year")')
    page.select_option('#kind', 'income_change')
    hint = page.locator('p:has-text("Irregular pay changes by the month")')
    assert hint.is_visible() and 'Fenici Design expects' in hint.inner_text()
    page.select_option('#s-pay', label='Fenici Design')
    page.fill('#s-delta', '-1000')
    assert page.evaluate(fits)
    if shots:
        page.locator('#kind >> xpath=ancestor::form').screenshot(path=f'{shots}/change.png')
    page.click('#kind >> xpath=ancestor::form//button[@type="submit"]')
    page.wait_for_selector('text=change -$1,000.00 a month')
    # And a rise by a percentage (D79).
    page.select_option('#kind', 'income_change')
    page.select_option('#s-pay', label='Fenici Design')
    page.fill('#s-pct', '3.5')
    page.click('#kind >> xpath=ancestor::form//button[@type="submit"]')
    page.wait_for_selector('text=change +3.5%')
    assert page.evaluate(fits)
    if shots:
        page.screenshot(path=f'{shots}/scenario.png', full_page=True)
    page.click('a:has-text("Compare with base")')
    page.wait_for_selector('p:has-text(\'With "Quiet year":\')')
    assert page.evaluate(fits)
    assert errors == [], errors
    context.close()


def test_pay_paused_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """Pay paused (D87): a holiday set from the row's Pause, changed from its
    note, and a job on hold resumed, on a phone with a clean console."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    today = ctx.clock.today()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    fits = 'document.documentElement.scrollWidth <= document.documentElement.clientWidth'
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/pay')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)
    for name in ('Salary', 'Cafe shifts'):
        resp = page.request.post(
            f'{base}/pay/schedules',
            form={
                'name': name,
                'frequency': 'weekly',
                'anchor_date': today.isoformat(),
                'net': '900',
            },
            headers={'X-CSRF-Token': csrf},
            max_redirects=0,
        )
        assert resp.status == 303

    page.goto(f'{base}/pay')
    page.click('li:has-text("Salary") a.pause')
    page.wait_for_selector('#pause-sheet-title:has-text("Pause Salary")')
    first, last = today + timedelta(days=14), today + timedelta(days=27)
    page.fill('#pause-from', first.isoformat())
    page.fill('#pause-until', last.isoformat())
    assert page.evaluate(fits)
    if shots:
        page.screenshot(path=f'{shots}/pause.png')
    page.click('#pause-form button[type=submit]')
    page.wait_for_selector('[data-flash]:has-text("Salary paused from")', state='attached')
    note = page.locator('li:has-text("Salary") a.pause-note')
    assert note.inner_text() == f'paused {first.day} {first:%b} to {last.day} {last:%b}'

    # Changed from its note: the sheet lists it, and Change fills the form.
    note.click()
    page.wait_for_selector('#pauses')
    page.click('#pauses a:has-text("Change")')
    page.wait_for_selector('#pause-sheet button[type=submit]:has-text("Save pause")')
    assert page.input_value('#pause-until') == last.isoformat()
    later = last + timedelta(days=7)
    page.fill('#pause-until', later.isoformat())
    page.click('#pause-form button[type=submit]')
    page.wait_for_selector('[data-flash]:has-text("Salary paused from")', state='attached')
    assert f'to {later.day} {later:%b}' in note.inner_text()

    # The cafe on hold from today, until it is resumed.
    page.click('li:has-text("Cafe shifts") a.pause')
    page.wait_for_selector('#pause-sheet-title:has-text("Pause Cafe shifts")')
    page.click('#pause-form button[type=submit]')
    page.wait_for_selector('[data-flash]:has-text("until you resume it")', state='attached')
    # The schedule's row, not the payslip asked for beside it.
    cafe = page.locator('li:has-text("Weekly"):has-text("Cafe shifts")')
    assert f'on hold since {today.day} {today:%b}' in cafe.inner_text()
    assert 'next none' in cafe.inner_text()
    assert page.evaluate(fits)
    if shots:
        page.screenshot(path=f'{shots}/paused.png', full_page=True)
    cafe.locator('button:has-text("Resume")').click()
    page.wait_for_selector('[data-flash]:has-text("Cafe shifts resumed")', state='attached')
    assert 'on hold' not in cafe.inner_text()
    # Today's payday is asked for again.
    assert page.locator('#put-in li:has-text("Cafe shifts")').count() == 1
    assert errors == [], errors
    context.close()


def test_pay_kept_out_of_the_budget_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """Pay that all goes to tax or savings, kept out of the budget (D88):
    ticked in its sheet, marked on its row, left out of Expected to earn and
    named in its note, on a phone with a clean console."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    today = ctx.clock.today()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    fits = 'document.documentElement.scrollWidth <= document.documentElement.clientWidth'
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/pay')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)
    # Monthly from today: one payday each in this budget month.
    for name, net in (('Salary', '4000'), ('Tutoring', '1200')):
        resp = page.request.post(
            f'{base}/pay/schedules',
            form={
                'name': name,
                'frequency': 'monthly',
                'anchor_date': today.isoformat(),
                'net': net,
            },
            headers={'X-CSRF-Token': csrf},
            max_redirects=0,
        )
        assert resp.status == 303
    earn = page.locator('.stat:has-text("Expected to earn") .value')
    page.goto(f'{base}/budget')
    assert earn.inner_text() == '$5,200.00'

    page.goto(f'{base}/pay')
    row = page.locator('li:has-text("Monthly"):has-text("Tutoring")')
    row.locator('a:has-text("Edit")').click()
    box = page.locator('#schedule-sheet input[name="out_of_budget"]')
    box.wait_for(state='visible')
    assert not box.is_checked()
    box.check()
    if shots:
        page.screenshot(path=f'{shots}/kept-out-form.png')
    page.click('#schedule-sheet button[type=submit]:has-text("Save")')
    page.wait_for_selector('[data-flash]:has-text("Pay schedule saved")', state='attached')
    assert 'not in the budget' in row.inner_text()
    assert (
        'not in the budget'
        not in page.locator('li:has-text("Monthly"):has-text("Salary")').inner_text()
    )
    assert page.evaluate(fits)

    page.goto(f'{base}/budget')
    assert earn.inner_text() == '$4,000.00'
    page.tap('button[popovertarget="help-earn"]')
    note = page.locator('#help-earn')
    note.wait_for(state='visible')
    assert 'Left out, as it all goes to tax or savings: Tutoring.' in note.inner_text()
    assert page.evaluate(fits)
    if shots:
        page.wait_for_timeout(300)  # once it has faded in
        page.screenshot(path=f'{shots}/kept-out-budget.png')
    assert errors == [], errors
    context.close()


def test_bas_payment_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """A BAS payment (D75) put in on the Tax page out of the tax goal, on a
    phone, with nothing scrolling sideways and a clean console."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    fits = 'document.documentElement.scrollWidth <= document.documentElement.clientWidth'
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/tax')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)

    def post(path: str, form: dict[str, str]) -> str:
        resp = page.request.post(
            f'{base}{path}', form=form, headers={'X-CSRF-Token': csrf}, max_redirects=0
        )
        assert resp.status == 303, (path, resp.status)
        return str(resp.headers['location'])

    acct = post('/accounts', {'name': 'ANZ', 'type': 'offset', 'opening_balance': '9000'})
    acct_id = acct.rsplit('/', 1)[1]
    post(
        '/buckets',
        {
            'name': 'FFC Tax',
            'account_id': acct_id,
            'keep_aside': 'true',
            'is_tax': 'true',
            'saved': '2500',
        },
    )

    page.goto(f'{base}/tax')
    page.click('button[data-open="bas-sheet"]')
    # How paying from the bucket works sits behind the question mark (D83).
    page.tap('button[popovertarget="help-bas-from"]')
    page.locator('#help-bas-from').wait_for(state='visible')
    page.keyboard.press('Escape')
    page.locator('#help-bas-from').wait_for(state='hidden')
    page.fill('#bas-amount', '850')
    page.click('#bas-form button[type=submit]')
    page.wait_for_selector('[data-flash]:has-text("$850.00 paid with your BAS")', state='attached')
    page.wait_for_selector('#bas .list li:has-text("out of FFC Tax")')
    assert page.evaluate(fits)
    if shots:
        page.locator('#bas').screenshot(path=f'{shots}/bas.png')
    page.goto(f'{base}/buckets')
    assert '$1,650.00' in page.content()
    assert errors == [], errors
    context.close()


def test_buckets_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """Links from before buckets (D86) open their sheets, the notes sit
    behind question marks, and an Edit form left open across another move
    does not undo it."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))

    page.goto(f'{base}/buckets#new-goal')
    page.wait_for_selector('#new-bucket', state='visible')
    page.tap('button[popovertarget="help-bucket-target"]')
    note = page.locator('#help-bucket-target')
    note.wait_for(state='visible')
    box = note.bounding_box()
    assert box is not None and box['x'] >= 0 and box['x'] + box['width'] <= 390
    page.keyboard.press('Escape')
    note.wait_for(state='hidden')

    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)

    def post(path: str, form: dict[str, str]) -> str:
        resp = page.request.post(
            f'{base}{path}', form=form, headers={'X-CSRF-Token': csrf}, max_redirects=0
        )
        assert resp.status == 303, (path, resp.status)
        return str(resp.headers['location'])

    trip = post('/buckets', {'name': 'Trip', 'saved': '300'})
    page.goto(f'{base}{trip}#goal-edit')
    page.wait_for_selector('#bucket-edit', state='visible')
    # $100 more goes in from another tab; this form still shows $300.
    post(f'{trip}/move', {'amount': '100'})
    page.fill('#bucket-edit #name', 'Japan trip')
    page.click('#bucket-edit button[type=submit]')
    page.wait_for_selector('[data-flash]:has-text("Japan trip saved")', state='attached')
    assert '$400.00' in page.locator('.kpis').inner_text()

    page.click('button[data-open="move-sheet"]')
    page.tap('button[popovertarget="help-move"]')
    page.locator('#help-move').wait_for(state='visible')
    assert 'nothing moves between accounts' in page.locator('#help-move').inner_text()
    if shots := os.environ.get('FISCUS_SHOTS'):
        page.keyboard.press('Escape')
        page.locator('#help-move').wait_for(state='hidden')
        page.wait_for_timeout(300)
        page.screenshot(path=f'{shots}/bucket-move.png')
    assert errors == [], errors
    context.close()


def test_hide_amounts_and_history_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """Hide amounts blurs every figure and stays for the device across pages
    and reloads (D80); budget history draws its bars and fits a phone (D81)."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    fits = 'document.documentElement.scrollWidth <= document.documentElement.clientWidth'
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/budget')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)

    def post(path: str, form: dict[str, str]) -> None:
        resp = page.request.post(
            f'{base}{path}', form=form, headers={'X-CSRF-Token': csrf}, max_redirects=0
        )
        assert resp.status == 303, (path, resp.status)

    post('/accounts', {'name': 'Everyday', 'type': 'transaction', 'opening_balance': '4200'})
    post('/budget', {'new_category': 'Groceries', 'amount': '600'})
    post('/budget', {'new_category': 'Fuel', 'amount': '200'})
    page.goto(f'{base}/budget')
    cats = {
        o.inner_text(): o.get_attribute('value')
        for o in page.locator('#spend_category option').all()
    }
    today = ctx.clock.today()
    for back, amount, line in (
        (95, '182.40', 'Groceries'),
        (60, '164.15', 'Groceries'),
        (40, '71.30', 'Fuel'),
        (25, '140.00', 'Groceries'),
        (1, '68.90', 'Fuel'),
    ):
        day = today - timedelta(days=back)
        post(
            '/budget/spend',
            {'category_id': cats[line], 'amount': amount, 'on': day.isoformat(), 'account_id': '0'},
        )
    post(
        '/payslips',
        {
            'date': (today - timedelta(days=30)).isoformat(),
            'gross': '5200',
            'tax_withheld': '1100',
            'net': '4100',
        },
    )

    page.goto(f'{base}/budget/history')
    assert page.locator('svg.bars rect').count() >= 4
    assert page.locator('#by-line svg.spark').count() == 2
    # From the first month with figures, at least six.
    assert page.locator('.bar-labels span').count() == 6
    assert page.evaluate(fits)
    if shots:
        page.locator('#in-out').screenshot(path=f'{shots}/history.png')

    # Hidden: every figure wrapped and blurred, the switch pressed.
    page.goto(f'{base}/')
    assert page.locator('.amt').count() > 3
    page.click('.topbar .amounts-btn')
    page.wait_for_selector('html.hide-amounts')
    assert page.get_attribute('.topbar .amounts-btn', 'aria-pressed') == 'true'
    blur = page.eval_on_selector('.stat .value .amt', 'e => getComputedStyle(e).filter')
    assert blur.startswith('blur('), blur
    assert any(c['name'] == 'fiscus_hide_amounts' for c in context.cookies())
    if shots:
        page.screenshot(path=f'{shots}/hidden.png')
    # Along to another screen and back in from the server: still hidden.
    page.click('.bottom-nav a[href="/budget"]')
    page.wait_for_selector('#lines')
    page.wait_for_selector('#lines .amt', state='attached')
    assert page.evaluate("document.documentElement.classList.contains('hide-amounts')")
    page.reload()
    assert page.evaluate("document.documentElement.classList.contains('hide-amounts')")
    assert page.get_attribute('.topbar .amounts-btn', 'aria-pressed') == 'true'
    # Shown again.
    page.click('.topbar .amounts-btn')
    page.wait_for_selector('html:not(.hide-amounts)', state='attached')
    assert not any(c['name'] == 'fiscus_hide_amounts' for c in context.cookies())
    # Once it has faded back in; polled from here, as the CSP refuses
    # wait_for_function's eval.
    filt = "getComputedStyle(document.querySelector('#lines .amt')).filter"
    for _ in range(30):
        if page.evaluate(filt) == 'none':
            break
        page.wait_for_timeout(50)
    assert page.evaluate(filt) == 'none'
    assert page.evaluate(fits)
    assert errors == [], errors
    context.close()


def test_help_notes_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """What only explains a figure sits behind a question mark (D83): tapped,
    its note opens over the page, within the screen; Escape or a tap outside
    closes it. The page's main action floats over the tabs."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/budget')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)
    for form in ({'name': 'Everyday', 'type': 'transaction', 'opening_balance': '2500'},):
        resp = page.request.post(
            f'{base}/accounts', form=form, headers={'X-CSRF-Token': csrf}, max_redirects=0
        )
        assert resp.status == 303
    resp = page.request.post(
        f'{base}/budget',
        form={'new_category': 'Groceries', 'amount': '600'},
        headers={'X-CSRF-Token': csrf},
        max_redirects=0,
    )
    assert resp.status == 303

    page.goto(f'{base}/budget')
    note = page.locator('#help-to-spend')
    assert not note.is_visible()
    page.tap('button[popovertarget="help-to-spend"]')
    note.wait_for(state='visible')
    box = note.bounding_box()
    assert box is not None and box['x'] >= 0 and box['x'] + box['width'] <= 390
    assert 'What is left in your budgets' in note.inner_text()
    if shots:
        page.wait_for_timeout(300)  # once it has faded in
        page.screenshot(path=f'{shots}/help.png')
    page.keyboard.press('Escape')
    note.wait_for(state='hidden')
    # A link to a form in a sheet opens the sheet (D84).
    assert not page.locator('#add-line').is_visible()
    page.goto(f'{base}/budget#add-line')
    page.wait_for_selector('#add-line', state='visible')

    # The dashboard's main action floats above the tabs on a phone.
    page.goto(f'{base}/')
    fab = page.locator('.fab')
    tabs = page.locator('.bottom-nav').bounding_box()
    spot = fab.bounding_box()
    assert spot is not None and tabs is not None
    assert spot['y'] + spot['height'] <= tabs['y']
    assert errors == [], errors
    context.close()


def test_long_lists_search_on_a_phone(server: tuple[str, Any], browser: Any) -> None:
    """A list of eight choices or more opens with a search box (D85): typing
    narrows it, a tap chooses, and the form posts the choice as before. The
    category used most is first."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context(
        viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True
    )
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    shots = os.environ.get('FISCUS_SHOTS')

    page.goto(f'{base}/budget')
    csrf = next(c['value'] for c in context.cookies() if c['name'] == ctx.settings.csrf_cookie)

    def post(path: str, form: dict[str, str]) -> None:
        resp = page.request.post(
            f'{base}{path}', form=form, headers={'X-CSRF-Token': csrf}, max_redirects=0
        )
        assert resp.status == 303, (path, resp.status)

    names = ['Groceries', 'Fuel', 'Dining out', 'Coffee', 'Gifts', 'Pets', 'Clothes', 'Fun', 'Kids']
    for name in names:
        post('/budget', {'new_category': name, 'amount': '100'})
    page.goto(f'{base}/budget')
    cats = {
        o.inner_text(): o.get_attribute('value')
        for o in page.locator('#spend_category option').all()
    }
    for _ in range(2):
        post('/budget/spend', {'category_id': cats['Coffee'], 'amount': '5', 'account_id': '0'})

    page.goto(f'{base}/budget')
    page.click('.fab')
    field = page.locator('#spend .picker-btn')
    assert field.inner_text() == 'Coffee'  # used most, so first
    field.click()
    picker = page.locator('dialog.picker')
    picker.wait_for(state='visible')
    assert picker.locator('.picker-group').first.inner_text() == 'Most used'
    page.fill('dialog.picker .picker-search', 'din')
    shown = picker.locator('.picker-option:not(.hidden)')
    assert shown.count() == 1 and shown.inner_text() == 'Dining out'
    if shots:
        page.wait_for_timeout(300)  # once it has slid in
        page.screenshot(path=f'{shots}/picker.png')
    shown.click()
    picker.wait_for(state='hidden')
    assert field.inner_text() == 'Dining out'
    assert page.input_value('#spend_category') == cats['Dining out']
    page.fill('#spend_amount', '12.50')
    page.click('#spend button[type=submit]')
    page.wait_for_selector('[data-flash]:has-text("$12.50 off Dining out")', state='attached')
    assert errors == [], errors
    context.close()


def test_confirming_before_passkeys_change(server: tuple[str, Any], browser: Any) -> None:
    """A session that has not proved a passkey lately confirms with one before
    it adds or revokes one (D90), through the browser's WebAuthn."""
    base, ctx = server
    with ctx.sessions() as db:
        link = auth_service.ensure_bootstrap(db, ctx.settings, ctx.clock)
        db.commit()
    assert link is not None
    context = browser.new_context(viewport={'width': 390, 'height': 844})
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    cdp = context.new_cdp_session(page)
    cdp.send('WebAuthn.enable')
    cdp.send(
        'WebAuthn.addVirtualAuthenticator',
        {
            'options': {
                'protocol': 'ctap2',
                'transport': 'internal',
                'hasResidentKey': True,
                'hasUserVerification': True,
                'isUserVerified': True,
                'automaticPresenceSimulation': True,
            }
        },
    )
    page.goto(f'{base}/setup/{link.token}')
    page.fill('#username', 'alex')
    page.fill('#display_name', 'Alex')
    page.click('[data-passkey-go]')
    page.wait_for_url(f'{base}/')
    # As a session left signed in for a while.
    with ctx.sessions() as db:
        db.execute(text('UPDATE sessions SET verified_at = NULL'))
        db.commit()
    page.goto(f'{base}/settings')
    assert page.locator('[data-passkey-register]').count() == 0
    page.click('[data-passkey-confirm] [data-passkey-go]')
    page.wait_for_selector('[data-passkey-register] [data-passkey-go]')
    assert page.url == f'{base}/settings#passkeys'
    assert page.locator('[data-passkey-confirm]').count() == 0
    assert errors == [], errors
    # The ten minutes run out with the page open: Add passkey loads it again,
    # asking to confirm, rather than leaving a button that cannot work.
    with ctx.sessions() as db:
        db.execute(text('UPDATE sessions SET verified_at = NULL'))
        db.commit()
    page.click('[data-passkey-register] [data-passkey-go]')
    page.wait_for_selector('[data-passkey-confirm] [data-passkey-go]')
    assert page.locator('[data-passkey-register]').count() == 0
    context.close()
    # Only the refused request, which the browser logs itself.
    assert all('403' in e for e in errors), errors


def test_a_save_goes_once_and_says_when_it_fails(server: tuple[str, Any], browser: Any) -> None:
    """STANDARDS.md section 10 (D95): a form sent back with its error shows
    it, a double click on Save makes one bill, and a save with the connection
    gone says so and keeps what was typed, never leaving for the offline
    screen."""
    base, ctx = server
    with ctx.sessions() as db:
        alex = create_user(db, ctx.clock, 'alex', 'Alex', is_admin=True)
        token = auth_service.start_session(
            db, ctx.settings, ctx.clock, alex, 'test', '127.0.0.1', 'pytest'
        )
        db.commit()
    context = browser.new_context()
    context.add_cookies([{'name': ctx.settings.session_cookie, 'value': token, 'url': base}])
    page = context.new_page()
    errors: list[str] = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    save = 'form.card button[type=submit]'

    page.goto(f'{base}/bills/new')
    page.fill('#name', 'Water')
    page.fill('#amount', '0')
    page.fill('#next_due', '2026-12-15')
    page.click(save)
    page.wait_for_selector('.alert-error:has-text("Amount: enter more than zero")')
    assert page.input_value('#name') == 'Water'

    page.fill('#amount', '80')
    # The second click comes before the first save has answered.
    page.evaluate(
        "() => { const b = document.querySelector('form.card button[type=submit]');"
        ' b.click(); b.click(); }'
    )
    page.wait_for_selector('[data-flash]:has-text("Bill saved")', state='attached')
    page.wait_for_timeout(300)
    with ctx.sessions() as db:
        assert db.execute(text("SELECT count(*) FROM bills WHERE name = 'Water'")).scalar() == 1

    page.goto(f'{base}/bills/new')
    page.fill('#name', 'Gas')
    page.fill('#amount', '50')
    page.fill('#next_due', '2026-12-20')
    context.set_offline(True)
    page.click(save)
    page.wait_for_selector('.toast:has-text("could not be reached")')
    assert page.url.endswith('/bills/new') and page.input_value('#name') == 'Gas'
    assert not page.locator(save).is_disabled()
    context.set_offline(False)
    with ctx.sessions() as db:
        assert db.execute(text("SELECT count(*) FROM bills WHERE name = 'Gas'")).scalar() == 0

    # The browser's and htmx's own notes on the 400 and the dropped save.
    benign = ('status of 400', 'ERR_INTERNET_DISCONNECTED', 'htmx:sendError', 'htmx:afterRequest')
    real = [e for e in errors if not any(b in e for b in benign)]
    assert real == [], real
    context.close()
