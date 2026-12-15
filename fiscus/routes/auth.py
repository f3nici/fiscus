"""Sign in and out: a passkey, or a password and, when turned on, an
authenticator code (D94)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from fiscus.models import User
from fiscus.security.passwords import MAX_LENGTH
from fiscus.services import audit
from fiscus.services import auth as svc
from fiscus.web import (
    DB,
    RateLimited,
    client_ip,
    ctx,
    local_path,
    optional_user,
    redirect,
    render,
)

router = APIRouter()


def limit(request: Request, bucket: str, key: str) -> None:
    wait = ctx(request).limiter.hit(bucket, key)
    if wait is not None:
        raise RateLimited(wait)


def safe_next(target: str | None) -> str:
    return local_path(target)


def set_session_cookie(request: Request, response: Response, token: str) -> None:
    s = ctx(request).settings
    response.set_cookie(
        s.session_cookie,
        token,
        max_age=s.session_absolute_days * 86400,
        httponly=True,
        secure=s.cookie_secure,
        samesite='lax',
        path='/',
    )


@router.get('/login')
def login_page(
    request: Request, next: str = '/', user: User | None = Depends(optional_user)
) -> Response:
    if user is not None:
        return redirect(safe_next(next))
    return _login(request, safe_next(next))


def _login(
    request: Request, next_path: str, error: str = '', username: str = '', status: int = 200
) -> Response:
    return render(
        request,
        'login.html',
        {
            'next': next_path,
            'passkeys_allowed': ctx(request).settings.passkeys_allowed,
            'error': error,
            'username': username,
        },
        status_code=status,
    )


def _signed_in(request: Request, db: Session, user: User, method: str, next_path: str) -> Response:
    c = ctx(request)
    # Only a passkey counts as proving it is the person for passkey changes (D90).
    token = svc.start_session(
        db,
        c.settings,
        c.clock,
        user,
        method,
        client_ip(request),
        request.headers.get('user-agent', ''),
        verified=False,
    )
    resp = redirect(next_path)
    set_session_cookie(request, resp, token)
    return resp


@router.post('/auth/password')
def password_sign_in(
    request: Request,
    username: str = Form(''),
    password: str = Form(''),
    next: str = Form('/'),
    db: Session = DB,
) -> Response:
    ip = client_ip(request)
    limit(request, 'login_ip', ip)
    name = username.strip().lower()[:64]
    if name:
        limit(request, 'login_user', name)
    c = ctx(request)
    target = safe_next(next)
    user = svc.password_sign_in(db, c.clock, name, password[:MAX_LENGTH])
    if user is None:
        audit.record(db, c.clock, 'login.failed', ip=ip, method='password')
        return _login(request, target, svc.BAD_SIGN_IN, name, 400)
    if user.totp_on:
        handle = svc.start_code_step(db, c.clock, user, target)
        return render(request, 'login_code.html', {'handle': handle})
    return _signed_in(request, db, user, 'password', target)


@router.post('/auth/code')
def code_sign_in(
    request: Request,
    handle: str = Form(''),
    code: str = Form(''),
    recovery_code: str = Form(''),
    db: Session = DB,
) -> Response:
    ip = client_ip(request)
    limit(request, 'login_ip', ip)
    c = ctx(request)
    step = svc.code_step(db, c.clock, handle[:64])
    user = db.get(User, step.user_id) if step is not None and step.user_id else None
    if step is None or user is None or not user.is_active:
        return _login(request, '/', 'That sign-in took too long. Start again.', status=400)
    limit(request, 'code_user', str(user.id))
    recovery = bool(recovery_code.strip())
    entered = (recovery_code if recovery else code).strip()[:64]
    if not svc.check_code(db, c.clock, user, entered, recovery=recovery):
        tries = int(step.data.get('tries', 0)) + 1
        audit.record(db, c.clock, 'login.failed', actor_id=user.id, ip=ip, method='code')
        if tries >= svc.CODE_TRIES:
            db.delete(step)
            return _login(request, '/', 'Too many wrong codes. Start again.', status=400)
        step.data = {**step.data, 'tries': tries}
        return render(
            request,
            'login_code.html',
            {'handle': step.handle, 'error': svc.WRONG_CODE, 'recovery': recovery},
            status_code=400,
        )
    target = safe_next(str(step.data.get('next') or '/'))
    db.delete(step)
    return _signed_in(request, db, user, 'password+code', target)


@router.post('/auth/passkey/options')
async def passkey_options(request: Request, db: Session = DB) -> JSONResponse:
    body: dict[str, Any] = await _json(request)
    limit(request, 'login_ip', client_ip(request))
    username = str(body.get('username') or '').strip().lower() or None
    if username:
        limit(request, 'login_user', username)
    c = ctx(request)
    return JSONResponse(svc.authentication_options(db, c.settings, c.clock, username))


@router.post('/auth/passkey/verify')
async def passkey_verify(request: Request, db: Session = DB) -> Response:
    body = await _json(request)
    ip = client_ip(request)
    limit(request, 'login_ip', ip)
    c = ctx(request)
    try:
        user, _cred = svc.finish_authentication(
            db, c.settings, c.clock, str(body.get('handle', '')), body.get('credential') or {}
        )
    except svc.AuthError as exc:
        audit.record(db, c.clock, 'login.failed', ip=ip, method='passkey', reason=str(exc))
        db.commit()
        return JSONResponse({'error': str(exc)}, status_code=400)
    token = svc.start_session(
        db, c.settings, c.clock, user, 'passkey', ip, request.headers.get('user-agent', '')
    )
    resp = JSONResponse({'ok': True, 'redirect': safe_next(str(body.get('next') or '/'))})
    set_session_cookie(request, resp, token)
    return resp


@router.post('/auth/logout')
def logout(request: Request, db: Session = DB) -> Response:
    c = ctx(request)
    found = getattr(request.state, 'auth_session', None)
    if found is None:
        from fiscus.web import load_session

        loaded = load_session(request, db)
        found = loaded[0] if loaded else None
    if found is not None:
        audit.record(db, c.clock, 'logout', actor_id=found.user_id, ip=client_ip(request))
        db.delete(found)
    resp = redirect('/login')
    # With the attributes it was set with: a __Host- cookie deleted without
    # Secure is ignored by the browser.
    resp.delete_cookie(
        c.settings.session_cookie,
        path='/',
        secure=c.settings.cookie_secure,
        httponly=True,
        samesite='lax',
    )
    return resp


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        return {}
    return body if isinstance(body, dict) else {}
