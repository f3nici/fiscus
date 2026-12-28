"""Request plumbing: the app context, dependencies, CSRF and rendering."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from jinja2.runtime import Context
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fiscus import __version__, nav
from fiscus.clock import Clock, utcnow_naive
from fiscus.config import Settings
from fiscus.domain import arrange
from fiscus.models import AuthSession, User, UserSettings
from fiscus.money import fmt, fmt_plain, fmt_short
from fiscus.security.ratelimit import RateLimiter
from fiscus.security.tokens import new_token, same, token_hash
from fiscus.services import users

TEMPLATE_DIR = Path(__file__).parent / 'templates'
UNSAFE = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})
SLIDE_EVERY = timedelta(minutes=5)


@dataclass
class AppContext:
    settings: Settings
    engine: Engine
    sessions: sessionmaker[Session]
    clock: Clock
    limiter: RateLimiter
    templates: Jinja2Templates
    tax_dir: Path


@dataclass(frozen=True)
class UserView:
    """What templates see of the signed-in user. Survives a rolled-back session."""

    id: int
    username: str
    display_name: str
    is_admin: bool
    tabs: tuple[str, ...] = nav.DEFAULT_TABS
    theme: str = 'auto'


THEMES = ('auto', 'light', 'dark')


def user_view(user: User, prefs: UserSettings | None = None) -> UserView:
    theme = prefs.theme if prefs is not None and prefs.theme in THEMES else 'auto'
    return UserView(
        user.id,
        user.username,
        user.display_name,
        user.is_admin,
        nav.stored(prefs.tabs) if prefs is not None else nav.DEFAULT_TABS,
        theme,
    )


class LoginRequired(Exception):
    pass


# The most a request may send. Uploads are 10 MB a file; forty payslips at
# once are rarely more than a few. A form is read before the route checks who
# is signed in, so the limits below keep a stranger from filling memory or
# disk: only someone signed in sends files, and anything else is a form or a
# passkey's JSON, a few kilobytes at most.
MAX_BODY = 64 * 1024 * 1024
MAX_FORM = 1024 * 1024
# Signing in and setup links are open to anyone, and take far less.
MAX_SIGN_IN = 64 * 1024
SIGN_IN_PATHS = ('/auth/', '/setup/')


def _size(limit: int) -> str:
    return f'{limit // 2**20} MB' if limit >= 2**20 else f'{limit // 2**10} KB'


class BodyTooLarge(HTTPException):
    def __init__(self, limit: int = MAX_BODY) -> None:
        super().__init__(
            status_code=413, detail=f'That is more than {_size(limit)} to send at once.'
        )


def body_limit(path: str, content_type: str, signed_in: bool) -> int:
    """The most a request may send: files only from someone signed in."""
    if path.startswith(SIGN_IN_PATHS):
        return MAX_SIGN_IN
    if content_type.startswith('multipart/form-data') and signed_in:
        return MAX_BODY
    return MAX_FORM


class LimitBody:
    """Refuses a request body over its limit (`body_limit`): at the first
    read when its Content-Length says so, else once that much has streamed
    in. Raised as the body is read, so the answer is the usual error page."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        headers = dict(scope['headers'])
        declared = headers.get(b'content-length', b'')
        ctype = headers.get(b'content-type', b'').decode('latin-1').lower()
        path = scope.get('path', '')
        uploading = ctype.startswith('multipart/form-data') and not path.startswith(SIGN_IN_PATHS)
        signed_in = uploading and await run_in_threadpool(_signed_in, HTTPConnection(scope))
        limit = body_limit(path, ctype, signed_in)
        seen = 0

        async def limited() -> Message:
            nonlocal seen
            if declared.isdigit() and int(declared) > limit:
                raise BodyTooLarge(limit)
            message = await receive()
            if message['type'] == 'http.request':
                seen += len(message.get('body', b''))
                if seen > limit:
                    raise BodyTooLarge(limit)
            return message

        await self.app(scope, limited, send)


def _signed_in(conn: HTTPConnection) -> bool:
    """Whether the request carries a live session, read without a lock."""
    c: AppContext = conn.app.state.ctx
    token = conn.cookies.get(c.settings.session_cookie)
    if not token:
        return False
    now = utcnow_naive(c.clock)
    with c.sessions() as db:
        found = db.execute(
            select(AuthSession.id).where(
                AuthSession.token_hash == token_hash(token),
                AuthSession.expires_at > now,
                AuthSession.absolute_expires_at > now,
            )
        ).first()
    return found is not None


class RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(retry_after)
        self.retry_after = retry_after


def ctx(request: Request) -> AppContext:
    c: AppContext = request.app.state.ctx
    return c


async def read_body(request: Request) -> None:
    """The whole body of an unsafe request, read before `get_db` takes the
    write lock: one still arriving (a slow phone, or a stranger trickling it to
    the sign-in routes) would otherwise hold the lock and every write waits.
    Cached on the request, so the route reads it again for free."""
    if request.method not in UNSAFE:
        return
    ctype = request.headers.get('content-type', '')
    if ctype.startswith(('application/x-www-form-urlencoded', 'multipart/form-data')):
        await request.form()
    else:
        await request.body()


def get_db(request: Request, _body: None = Depends(read_body)) -> Iterator[Session]:
    db = ctx(request).sessions()
    try:
        if request.method in UNSAFE:
            # Take the write lock before reading, so what a request checks
            # (the last passkey, a payment already marked) still holds when it
            # writes. pysqlite would only begin at the first write (D59).
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# Every route takes the database through this. Scoped to the function, so the
# commit runs before the response goes out and a failed commit is the error
# page, not a success redirect over nothing saved (D59).
DB = Depends(get_db, scope='function')


def client_ip(request: Request) -> str:
    # uvicorn rewrites request.client from X-Forwarded-For only when the
    # immediate peer is in FISCUS_TRUSTED_PROXIES, so this is safe to trust.
    return request.client.host if request.client else ''


def load_session(request: Request, db: Session) -> tuple[AuthSession, User] | None:
    c = ctx(request)
    token = request.cookies.get(c.settings.session_cookie)
    if not token:
        return None
    row = db.execute(
        select(AuthSession).where(AuthSession.token_hash == token_hash(token))
    ).scalar_one_or_none()
    if row is None:
        return None
    now = utcnow_naive(c.clock)
    if row.expires_at <= now or row.absolute_expires_at <= now:
        db.delete(row)
        return None
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        db.delete(row)
        return None
    if now - row.last_seen_at >= SLIDE_EVERY:
        row.last_seen_at = now
        row.expires_at = min(
            now + timedelta(days=c.settings.session_idle_days), row.absolute_expires_at
        )
    return row, user


def optional_user(request: Request, db: Session = DB) -> User | None:
    cached: User | None = getattr(request.state, 'user', None)
    if cached is not None:
        return cached
    found = load_session(request, db)
    if found is None:
        return None
    request.state.user = found[1]
    request.state.user_view = user_view(found[1], users.stored_settings(db, found[1].id))
    request.state.auth_session = found[0]
    return found[1]


def current_user(user: User | None = Depends(optional_user)) -> User:
    if user is None:
        raise LoginRequired
    return user


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=404)
    return user


# ---------------------------------------------------------------------- CSRF


def _origin_ok(request: Request, settings: Settings) -> bool:
    origin = request.headers.get('origin')
    if origin:
        return origin.rstrip('/') == settings.origin
    referer = request.headers.get('referer')
    if referer:
        parts = urlsplit(referer)
        return f'{parts.scheme}://{parts.netloc}' == settings.origin
    # Neither header: a non-browser client. The token check below still applies.
    return True


async def csrf_guard(request: Request) -> None:
    if request.method not in UNSAFE:
        return
    settings = ctx(request).settings
    if not _origin_ok(request, settings):
        raise HTTPException(status_code=403, detail='Cross-origin request refused')
    expected = request.cookies.get(settings.csrf_cookie, '')
    if not expected:
        # Refused before a body is read for the token.
        raise HTTPException(status_code=403, detail='Your form expired. Reload and try again.')
    sent = request.headers.get('x-csrf-token', '')
    if not sent:
        ctype = request.headers.get('content-type', '')
        if ctype.startswith(('application/x-www-form-urlencoded', 'multipart/form-data')):
            form = await request.form()
            value = form.get('csrf_token')
            sent = value if isinstance(value, str) else ''
    if not sent or not same(expected, sent):
        raise HTTPException(status_code=403, detail='Your form expired. Reload and try again.')


def ensure_csrf_cookie(request: Request) -> str:
    settings = ctx(request).settings
    existing = request.cookies.get(settings.csrf_cookie)
    if existing and len(existing) >= 32:
        request.state.csrf = existing
        request.state.csrf_new = False
        return existing
    token = new_token()
    request.state.csrf = token
    request.state.csrf_new = True
    return token


# ---------------------------------------------------------------- rendering


def _date_fmt(d: date | None, style: str = 'short') -> str:
    if d is None:
        return ''
    if style == 'long':
        return f'{d.strftime("%A")} {d.day} {d.strftime("%B %Y")}'
    if style == 'month':
        return d.strftime('%B %Y')
    if style == 'dm':
        return f'{d.day} {d.strftime("%b")}'
    return f'{d.day} {d.strftime("%b %Y")}'


@pass_context
def _local(context: Context, when: datetime | None, time: bool = False) -> str:
    """A stored instant (naive UTC) as the day, and time if asked, in
    FISCUS_TIMEZONE: never the server's own zone (STANDARDS.md section 10)."""
    if when is None:
        return ''
    settings = context.get('settings')
    aware = when.replace(tzinfo=UTC) if when.tzinfo is None else when
    local = aware.astimezone(settings.tz) if isinstance(settings, Settings) else aware
    out = f'{local.day} {local.strftime("%b %Y")}'
    return f'{out} {local.strftime("%H:%M")}' if time else out


def make_templates() -> Jinja2Templates:
    t = Jinja2Templates(directory=str(TEMPLATE_DIR))
    env = t.env
    env.filters['money'] = fmt
    env.filters['money_signed'] = lambda c: fmt(c, sign=True)
    env.filters['money_plain'] = fmt_plain
    env.filters['money_short'] = fmt_short
    env.filters['d'] = _date_fmt
    env.filters['local'] = _local
    env.filters['tojson_attr'] = lambda v: json.dumps(v, separators=(',', ':'))
    env.globals['version'] = __version__
    env.globals['screens'] = nav.SCREENS
    env.globals['by_use'] = arrange.by_use
    return t


# Hide amounts (D80) is kept for the device, not the person, in a cookie the
# page's script sets and the server reads (`Settings.hide_amounts_cookie`), so
# a page comes already hidden.


def render(
    request: Request,
    template: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    c = ctx(request)
    user: UserView | None = getattr(request.state, 'user_view', None)
    data: dict[str, Any] = {
        'request': request,
        'user': user,
        'tabs': nav.screens(user.tabs if user else nav.DEFAULT_TABS),
        'csrf_token': getattr(request.state, 'csrf', ''),
        'today': c.clock.today(),
        'settings': c.settings,
        'flash': unquote(request.cookies.get(c.settings.flash_cookie, '')),
        'path': request.url.path,
        'is_htmx': request.headers.get('hx-request') == 'true',
        'hide_amounts': request.cookies.get(c.settings.hide_amounts_cookie) == '1',
    }
    data.update(context or {})
    resp = c.templates.TemplateResponse(
        request, template, data, status_code=status_code, headers=headers
    )
    if data['flash']:
        resp.delete_cookie(c.settings.flash_cookie, path='/', secure=c.settings.cookie_secure)
    return resp


def local_path(target: object, fallback: str = '/') -> str:
    """`target` when it is a path on this site, else `fallback`. Never another
    origin: no `//host`, no backslashes a browser might read as slashes, and no
    control characters, which browsers drop (so `/<tab>/host` is `//host`)."""
    if not isinstance(target, str) or not target.startswith('/'):
        return fallback
    if '\\' in target or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        return fallback
    parts = urlsplit(target)
    if target.startswith('//') or parts.scheme or parts.netloc:
        return fallback
    return target


def redirect(url: str, *, flash: str | None = None, request: Request | None = None) -> Response:
    if request is not None and request.headers.get('hx-request') == 'true':
        resp: Response = Response(status_code=204, headers={'HX-Location': url})
    else:
        resp = RedirectResponse(url, status_code=303)
    if flash:
        settings = ctx(request).settings if request is not None else None
        resp.set_cookie(
            settings.flash_cookie if settings else 'fiscus_flash',
            quote(flash[:300]),
            max_age=60,
            path='/',
            httponly=True,
            samesite='lax',
            secure=settings.cookie_secure if settings else False,
        )
    return resp
