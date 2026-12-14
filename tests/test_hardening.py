"""Bad input gets an answer, not a crash; redirects stay on this site."""

from __future__ import annotations

import io
import socket
import zipfile
import zlib
from typing import Any

import httpx
import pytest
from openpyxl import Workbook
from sqlalchemy import select

from fiscus.domain import bill_import
from fiscus.domain.uploads import MAX_BYTES, ImportError_, decode
from fiscus.forms import FormError, int_or, percent, rate
from fiscus.models import Goal, Loan, UserSettings
from fiscus.money import MoneyError, parse_cents
from fiscus.services import budget_import, ntfy, pdf_reader
from fiscus.web import local_path
from tests.conftest import ORIGIN, CsrfClient, Env
from tests.test_bills import count, create_bill, make_account
from tests.test_payslip_pdf import payslip_pdf


def test_money_refuses_exponents() -> None:
    with pytest.raises(MoneyError):
        parse_cents('1e3')
    with pytest.raises(MoneyError):
        parse_cents('2E-2')
    assert parse_cents('$1,000.00') == 100000


@pytest.mark.parametrize('value', ['NaN', 'sNaN', 'Infinity', '-inf', 'abc', ''])
def test_rates_refuse_non_numbers(value: str) -> None:
    with pytest.raises(FormError):
        rate(value, 'Rate')


def test_percentages() -> None:
    assert [percent(v, 'P') for v in ('3.5', ' 10% ', '-2.50', '0.0', '100')] == [
        '3.5',
        '10',
        '-2.5',
        '0',
        '100',
    ]
    for bad in ('NaN', 'Infinity', 'abc', '', '100.01', '-101'):
        with pytest.raises(FormError):
            percent(bad, 'P')


def test_int_or() -> None:
    assert int_or('12') == 12
    assert int_or(' 7 ') == 7
    assert int_or('abc') == 0
    assert int_or('²', 5) == 5
    assert int_or(None, 3) == 3


@pytest.mark.parametrize(
    ('target', 'expected'),
    [
        ('/budget?month=2026-10', '/budget?month=2026-10'),
        ('//example.com/x', '/fallback'),
        ('/\\example.com', '/fallback'),
        ('https://example.com', '/fallback'),
        (None, '/fallback'),
    ],
)
def test_local_path(target: str | None, expected: str) -> None:
    assert local_path(target, '/fallback') == expected


def test_odd_urls_are_not_found_or_ignored(env: Env) -> None:
    client = env.login(env.user('alex'))
    acct = make_account(client)
    bill = create_bill(client, account_id=str(acct))
    assert client.get(f'/bills/{bill}/occurrence/not-a-date').status_code == 404
    assert client.get('/pay?slip=abc').status_code == 200
    assert client.get('/pay?edit=abc').status_code == 200


def test_mark_paid_never_redirects_off_site(env: Env) -> None:
    client = env.login(env.user('alex'))
    acct = make_account(client)
    bill = create_bill(client, account_id=str(acct), next_due='2026-10-15')
    resp = client.post(f'/bills/{bill}/occurrence/2026-10-15/paid', data={'back': '//example.com'})
    assert resp.headers['location'] == f'/bills/{bill}'
    resp = client.post(f'/bills/{bill}/occurrence/2026-10-15/unpaid', data={'back': '/calendar'})
    assert resp.headers['location'] == '/calendar'


def test_bad_form_values_are_refused_politely(env: Env) -> None:
    alex = env.user('alex')
    client = env.login(alex)
    acct = make_account(client)
    savings = make_account(client, name='Savings', type_='savings')
    # A bill of infinity dollars.
    resp = client.post(
        '/bills',
        data={'name': 'Power', 'amount': 'inf', 'frequency': 'monthly', 'next_due': '2026-11-01'},
    )
    assert resp.status_code == 400
    # A loan rate that is not a number.
    loan = client.post(
        '/loans',
        data={
            'name': 'Home',
            'principal': '500000',
            'start_date': '2024-01-01',
            'initial_rate': '6',
            'balance': '480000',
            'balance_date': '2026-10-01',
        },
    )
    loan_id = int(loan.headers['location'].rsplit('/', 1)[1])
    resp = client.post(
        f'/loans/{loan_id}/rates', data={'effective_date': '2026-11-01', 'new_rate': 'NaN'}
    )
    assert resp.status_code in (303, 400)
    # A scenario naming an account that is not a number.
    sc = client.post('/scenarios', data={'name': 'What if'})
    sc_id = int(sc.headers['location'].rsplit('/', 1)[1])
    resp = client.post(
        f'/scenarios/{sc_id}/adjustments',
        data={'kind': 'one_off', 'account_id': 'x', 'amount': '1', 'date': '2026-12-01'},
    )
    assert resp.status_code == 404
    resp = client.post(
        f'/scenarios/{sc_id}/adjustments',
        data={
            'kind': 'rate_change',
            'loan_id': str(loan_id),
            'from_date': '2026-12-01',
            'rate': 'sNaN',
        },
    )
    assert resp.status_code == 303 and 'Change%20added' not in resp.headers.get('set-cookie', '')
    # End dates before the start.
    resp = client.post(
        '/pay/schedules',
        data={
            'name': 'Job',
            'frequency': 'weekly',
            'anchor_date': '2026-10-01',
            'net': '100',
            'end_date': '2026-01-01',
        },
    )
    assert 'before' in resp.headers.get('set-cookie', '')
    resp = client.post(
        '/transfers',
        data={
            'name': 'T',
            'from_account_id': str(acct),
            'to_account_id': str(savings),
            'amount': '1',
            'frequency': 'weekly',
            'anchor_date': '2026-10-10',
            'end_date': '2026-01-01',
        },
    )
    assert 'before' in resp.headers.get('set-cookie', '')


def test_bulk_payslip_review_survives_a_bad_date(env: Env) -> None:
    client = env.login(env.user('alex'))
    resp = client.post(
        '/payslips/bulk',
        data={
            'date': '2026-13-40',
            'source': 'Acme',
            'gross': '1',
            'tax_withheld': '0',
            'net': '1',
            'payday': '',
            'file_name': 'a.pdf',
            'include': '0',
        },
    )
    assert resp.status_code == 200
    assert 'enter a date' in resp.text


def test_a_crash_shows_a_page_not_a_dropped_connection(env: Env) -> None:
    def boom() -> None:
        raise RuntimeError('boom')

    env.app.add_api_route('/boom', boom)
    client = CsrfClient(env.app, base_url=ORIGIN, raise_server_exceptions=False)
    resp = client.get('/boom')
    assert resp.status_code == 500
    assert 'Something went wrong' in resp.text
    assert resp.headers['cache-control'] == 'no-store'
    assert "script-src 'self'" in resp.headers['content-security-policy']


def test_ntfy_goes_to_the_address_it_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def resolve(host: str, *_a: Any, **_k: Any) -> list[Any]:
        calls.append(host)
        # The second lookup would rebind to loopback; it must never happen.
        ip = '192.168.1.20' if len(calls) == 1 else '127.0.0.1'
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443))]

    sent: list[dict[str, Any]] = []

    def fake_post(_client: httpx.Client, url: str, **kw: Any) -> httpx.Response:
        sent.append({'url': url, **kw})
        return httpx.Response(200)

    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(httpx.Client, 'post', fake_post)
    prefs = UserSettings(ntfy_url='https://ntfy.home.lan', ntfy_topic='fiscus', ntfy_token='')
    ntfy.send(prefs, 'Title', 'Body')
    assert calls == ['ntfy.home.lan']
    assert sent[0]['url'] == 'https://192.168.1.20/fiscus'
    assert sent[0]['headers']['Host'] == 'ntfy.home.lan'
    assert sent[0]['extensions'] == {'sni_hostname': 'ntfy.home.lan'}


@pytest.mark.parametrize('target', ['/\t/evil.example', '/\n/evil.example', '/\r\n//evil'])
def test_local_path_refuses_control_characters(target: str) -> None:
    # Browsers drop tabs and newlines, so `/<tab>/host` would be `//host`.
    assert local_path(target, '/fallback') == '/fallback'


def test_an_id_too_big_for_the_database_is_not_found(env: Env) -> None:
    client = env.login(env.user('alex'))
    huge = '99999999999999999999'
    for path in (f'/buckets/{huge}', f'/bills/{huge}', f'/accounts/{huge}', f'/loans/{huge}'):
        assert client.get(path).status_code == 404, path
    assert client.get(f'/pay?slip={huge}').status_code == 404
    assert client.post(f'/bills/{huge}/occurrence/2026-10-15/paid').status_code == 404


def test_a_crash_answers_a_script_with_json(env: Env) -> None:
    def boom() -> None:
        raise RuntimeError('boom')

    env.app.add_api_route('/boom', boom, methods=['GET', 'POST'])
    client = CsrfClient(env.app, base_url=ORIGIN, raise_server_exceptions=False)
    resp = client.get('/boom', headers={'Accept': 'application/json'})
    assert resp.status_code == 500
    assert resp.json() == {'error': 'That did not work. Nothing was saved. Go back and try again.'}
    resp = client.post('/boom', json={})
    assert resp.status_code == 500 and 'error' in resp.json()
    for name in ('referrer-policy', 'permissions-policy', 'strict-transport-security'):
        assert name in resp.headers, name
    assert resp.headers['cache-control'] == 'no-store'


def _two_addresses(*_a: Any, **_k: Any) -> list[Any]:
    return [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('fd00::20', 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.168.1.20', 443)),
    ]


def test_ntfy_tries_the_next_address_it_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    def fake_post(_client: httpx.Client, url: str, **kw: Any) -> httpx.Response:
        urls.append(url)
        if '[' in url:
            raise httpx.ConnectError('unreachable')
        return httpx.Response(200)

    monkeypatch.setattr(socket, 'getaddrinfo', _two_addresses)
    monkeypatch.setattr(httpx.Client, 'post', fake_post)
    prefs = UserSettings(ntfy_url='https://ntfy.home.lan', ntfy_topic='fiscus', ntfy_token='')
    ntfy.send(prefs, 'Title', 'Body')
    assert urls == ['https://[fd00::20]/fiscus', 'https://192.168.1.20/fiscus']


def test_ntfy_says_so_when_no_address_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(_client: httpx.Client, url: str, **kw: Any) -> httpx.Response:
        raise httpx.ConnectError('unreachable')

    monkeypatch.setattr(socket, 'getaddrinfo', _two_addresses)
    monkeypatch.setattr(httpx.Client, 'post', fake_post)
    prefs = UserSettings(ntfy_url='https://ntfy.home.lan', ntfy_topic='fiscus', ntfy_token='')
    with pytest.raises(ntfy.NtfyError, match='Could not reach the ntfy server: ConnectError'):
        ntfy.send(prefs, 'Title', 'Body')


def test_a_negative_amount_already_saved_is_refused(env: Env) -> None:
    client = env.login(env.user('alex'))
    resp = client.post('/buckets', data={'name': 'Trip', 'target': '1000', 'saved': '-50'})
    assert resp.status_code == 303 and resp.headers['location'] == '/buckets'
    assert count(env, Goal) == 0


def test_oversized_and_binary_uploads_are_refused(env: Env) -> None:
    client = env.login(env.user('alex'))
    big = b'a' * (MAX_BYTES + 1)
    for path, back in (('/budget/import', '/budget'), ('/bills/import', '/bills/import')):
        resp = client.post(path, files={'file': ('x.csv', big, 'text/csv')})
        assert resp.status_code == 303 and resp.headers['location'] == back, path
        assert 'larger%20than%2010%20MB' in resp.headers['set-cookie']
    for path in ('/bills/import', '/budget/import'):
        resp = client.post(path, files={'file': ('x.csv', b'\x00\x01' * 10, 'text/csv')})
        page = client.get(resp.headers['location'], follow_redirects=True)
        assert 'The file is not text' in page.text, path
    with pytest.raises(ImportError_, match='larger than 10 MB'):
        decode(big)


def test_a_loan_repayment_cannot_be_negative(env: Env) -> None:
    client = env.login(env.user('alex'))
    fields = {
        'name': 'Home',
        'principal': '500000',
        'start_date': '2024-01-15',
        'term_years': '30',
        'repayment_frequency': 'monthly',
        'initial_rate': '6',
        'balance': '480000',
        'balance_date': '2026-09-01',
    }
    resp = client.post('/loans', data={**fields, 'repayment_override': '-100'})
    assert resp.status_code == 400 and 'cannot be negative' in resp.text
    assert client.post('/loans', data={**fields, 'repayment_override': '0'}).status_code == 303
    with env.db() as db:
        loan = db.execute(select(Loan)).scalar_one()
        assert loan.repayment_override_cents is None


def test_damaged_import_files_are_refused_not_crashed() -> None:
    # A quote never closed in a big file: one field past the csv module's limit.
    unclosed = b'name,amount,frequency\n"' + b'x' * 200_000 + b'",5,weekly\n'
    with pytest.raises(ImportError_, match='could not be read as CSV'):
        bill_import.parse_csv(unclosed)
    with pytest.raises(ImportError_, match='could not be read as CSV'):
        budget_import.read_sheets(unclosed, 'x.csv')
    with pytest.raises(ImportError_, match='nested too deeply'):
        bill_import.parse_json(b'[' * 200_000)


def test_a_bad_cell_in_a_spreadsheet_is_refused_not_crashed() -> None:
    wb = Workbook()
    wb.active.append(['Line', 'Amount'])
    wb.active.append(['Rent', 1])
    buf = io.BytesIO()
    wb.save(buf)
    # openpyxl reads a sheet's cells only as it walks them: a number that is
    # not one fails there, after the workbook opened.
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == 'xl/worksheets/sheet1.xml':
                data = data.replace(b'<v>1</v>', b'<v>abc</v>')
            dst.writestr(info, data)
    with pytest.raises(ImportError_, match='could not be read'):
        budget_import.read_sheets(out.getvalue(), 'x.xlsx')


@pytest.mark.parametrize('text', ['(-5)', '-5-', '+-5', '--5', '++5', '(5)-'])
def test_money_takes_one_sign(text: str) -> None:
    with pytest.raises(MoneyError):
        parse_cents(text, allow_negative=False)
    assert parse_cents('(5)') == parse_cents('5-') == parse_cents('-5') == -500
    assert parse_cents('+5') == 500


def test_money_checks_whole_numbers_too() -> None:
    assert parse_cents(5) == 500
    with pytest.raises(MoneyError, match='negative'):
        parse_cents(-5, allow_negative=False)
    with pytest.raises(MoneyError, match='too large'):
        parse_cents(10**15)


def _pdf_with_content(content: bytes) -> bytes:
    """A one-page PDF whose page content is one Flate stream."""
    objs = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R >>',
        b'<< /Length %d /Filter /FlateDecode >>\nstream\n' % len(content)
        + content
        + b'\nendstream',
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objs):
        offsets.append(len(out))
        out += b'%d 0 obj\n' % (i + 1) + obj + b'\nendobj\n'
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs) + 1)
    out += b''.join(b'%010d 00000 n \n' % o for o in offsets)
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF' % (len(objs) + 1, xref)
    return out


def test_a_pdf_that_inflates_to_gigabytes_fails_in_its_own_process(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1.5 GB of spaces squeezes to about 1.5 MB. pdfminer would inflate all of
    # it in the app's process; read in a child with a ceiling, it fails there.
    squeeze = zlib.compressobj(9)
    chunk = b' ' * 2**24
    bomb = b''.join(squeeze.compress(chunk) for _ in range(96)) + squeeze.flush()
    monkeypatch.setattr(pdf_reader, 'MAX_MEMORY', 512 * 2**20)
    pdf_reader.shutdown()
    try:
        with pytest.raises(ImportError_, match='too large or complex'):
            pdf_reader.read(_pdf_with_content(bomb))
        # The worker comes back for the next one.
        assert pdf_reader.read(payslip_pdf()).net_cents == 61885
    finally:
        pdf_reader.shutdown()
    client = env.login(env.user('alex'))
    resp = client.post(
        '/payslips/read', files={'file': ('slip.pdf', payslip_pdf(), 'application/pdf')}
    )
    assert resp.status_code == 200 and 'value="618.85"' in resp.text
