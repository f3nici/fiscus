"""Personal settings: passkeys, password and authenticator code, where you are
signed in, appearance, forecast preferences, ntfy and, for the admin, backups."""

from __future__ import annotations

import shutil
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from fiscus import nav
from fiscus.clock import utcnow_naive
from fiscus.forms import FormError, note
from fiscus.models import Account, AuthSession, User, WebAuthnCredential
from fiscus.money import MoneyError, parse_cents
from fiscus.routes.auth import _json, limit
from fiscus.security import passwords, totp
from fiscus.services import audit, backup, ntfy
from fiscus.services import auth as svc
from fiscus.services.access import in_range, owned
from fiscus.services.users import passkey_count, settings_for
from fiscus.web import (
    DB,
    THEMES,
    admin_user,
    client_ip,
    ctx,
    current_user,
    local_path,
    redirect,
    render,
)

router = APIRouter()

# What a user agent says, first match wins: Android says Linux too, and
# Chrome says Safari.
_SYSTEMS = (
    ('iPhone', 'iPhone'),
    ('iPad', 'iPad'),
    ('Android', 'Android'),
    ('Macintosh', 'Mac'),
    ('Windows', 'Windows'),
    ('CrOS', 'ChromeOS'),
    ('Linux', 'Linux'),
)
_BROWSERS = (
    ('Edg', 'Edge'),
    ('Firefox/', 'Firefox'),
    ('FxiOS', 'Firefox'),
    ('CriOS', 'Chrome'),
    ('Chrome/', 'Chrome'),
    ('Safari/', 'Safari'),
)


def device(user_agent: str) -> str:
    """'Safari on iPhone', from a user agent, for the list of sessions."""
    system = next((name for key, name in _SYSTEMS if key in user_agent), 'a device')
    browser = next((name for key, name in _BROWSERS if key in user_agent), 'A browser')
    return f'{browser} on {system}'


@dataclass(frozen=True)
class SignedIn:
    session: AuthSession
    device: str
    current: bool


def _page(
    request: Request,
    db: Session,
    user: User,
    extra: dict[str, object] | None = None,
    status_code: int = 200,
) -> Response:
    creds = (
        db.execute(
            select(WebAuthnCredential)
            .where(WebAuthnCredential.user_id == user.id)
            .order_by(WebAuthnCredential.created_at)
        )
        .scalars()
        .all()
    )
    accounts = db.execute(owned(Account, user).order_by(Account.name)).scalars().all()
    prefs = settings_for(db, user)
    c = ctx(request)
    here = getattr(request.state, 'auth_session', None)
    # Expired ones wait for the hourly housekeeping, signed in nowhere.
    sessions = [
        SignedIn(s, device(s.user_agent), here is not None and s.id == here.id)
        for s in db.execute(
            select(AuthSession)
            .where(AuthSession.user_id == user.id, AuthSession.expires_at > utcnow_naive(c.clock))
            .order_by(AuthSession.last_seen_at.desc())
        ).scalars()
    ]
    return render(
        request,
        'settings.html',
        {
            'creds': creds,
            'sessions': sessions,
            'backups': backup.list_backups(c.settings) if user.is_admin else [],
            'retention': c.settings.backup_retention_days,
            'prefs': prefs,
            'tab_editor': nav.editor(nav.stored(prefs.tabs)),
            'accounts': accounts,
            'recovered': request.query_params.get('recovered') == '1',
            'passkeys_allowed': c.settings.passkeys_allowed,
            'confirmed': _confirmed(request),
            'has_password': user.password_hash is not None,
            'code_on': user.totp_on,
            'code_pending': user.totp_secret is not None and not user.totp_on,
            'code_key': totp.grouped(user.totp_secret or ''),
            'code_uri': totp.otpauth_uri(user.totp_secret, user.username, c.settings.rp_name)
            if user.totp_secret
            else '',
            'recovery_left': len(user.totp_recovery or []),
            **(extra or {}),
        },
        status_code=status_code,
    )


@router.get('/settings')
def settings_page(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    return _page(request, db, user)


def _confirmed(request: Request) -> bool:
    """Whether this session proved a passkey lately (D90)."""
    here = getattr(request.state, 'auth_session', None)
    return svc.confirmed(here, utcnow_naive(ctx(request).clock))


CONFIRM_FIRST = 'Confirm it is you with a passkey first'


@router.post('/settings/passkeys/confirm/options')
async def confirm_options(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    """Ask for one of this person's passkeys before one is added or revoked:
    a signed-in phone picked up by someone else should not be enough (D90)."""
    limit(request, 'login_ip', client_ip(request))
    c = ctx(request)
    return JSONResponse(svc.authentication_options(db, c.settings, c.clock, user.username))


@router.post('/settings/passkeys/confirm/verify')
async def confirm_verify(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    body = await _json(request)
    ip = client_ip(request)
    limit(request, 'login_ip', ip)
    c = ctx(request)
    try:
        who, _cred = svc.finish_authentication(
            db, c.settings, c.clock, str(body.get('handle', '')), body.get('credential') or {}
        )
    except svc.AuthError as exc:
        audit.record(
            db, c.clock, 'login.failed', actor_id=user.id, ip=ip, method='confirm', reason=str(exc)
        )
        db.commit()
        return JSONResponse({'error': str(exc)}, status_code=400)
    here = getattr(request.state, 'auth_session', None)
    if who.id != user.id or here is None:
        return JSONResponse({'error': 'That passkey is not one of yours.'}, status_code=400)
    here.verified_at = utcnow_naive(c.clock)
    audit.record(db, c.clock, 'session.confirmed', actor_id=user.id, ip=ip)
    return JSONResponse({'ok': True, 'redirect': '/settings#passkeys'})


@router.post('/settings/passkeys/options')
async def add_passkey_options(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    limit(request, 'register_ip', client_ip(request))
    if not _confirmed(request):
        # The challenge is only ever given out confirmed, so the verify that
        # spends it needs no check of its own.
        return JSONResponse({'error': CONFIRM_FIRST, 'confirm': True}, status_code=403)
    c = ctx(request)
    return JSONResponse(
        svc.registration_options(
            db,
            c.settings,
            c.clock,
            user=user,
            username=user.username,
            display_name=user.display_name,
            user_handle=user.user_handle,
            link=None,
        )
    )


@router.post('/settings/passkeys/verify')
async def add_passkey_verify(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    body = await _json(request)
    c = ctx(request)
    try:
        challenge, verified = svc.finish_registration(
            db,
            c.settings,
            c.clock,
            str(body.get('handle', '')),
            body.get('credential') or {},
            str(body.get('name') or ''),
        )
    except svc.AuthError as exc:
        return JSONResponse({'error': str(exc)}, status_code=400)
    if challenge.user_id != user.id or challenge.setup_link_id is not None:
        return JSONResponse({'error': 'That sign-in attempt expired. Try again.'}, status_code=400)
    transports = (body.get('credential') or {}).get('response', {}).get('transports') or []
    cred = svc.save_credential(db, c.clock, user, verified, str(body.get('name') or ''), transports)
    audit.record(
        db,
        c.clock,
        'passkey.registered',
        actor_id=user.id,
        ip=client_ip(request),
        via='settings',
        name=cred.name,
    )
    return JSONResponse({'ok': True, 'redirect': '/settings'})


def _own_cred(db: Session, user: User, cred_id: int) -> WebAuthnCredential | None:
    cred = db.get(WebAuthnCredential, cred_id) if in_range(cred_id) else None
    return cred if cred is not None and cred.user_id == user.id else None


@router.post('/settings/passkeys/{cred_id}/rename')
def rename_passkey(
    cred_id: int,
    request: Request,
    name: str = Form(...),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    c = ctx(request)
    cred = _own_cred(db, user, cred_id)
    if cred is None:
        return _page(request, db, user, {'error': 'Passkey not found'}, 404)
    try:
        clean = note(name, 'Passkey name', 80)
    except FormError as exc:
        return _page(request, db, user, {'error': str(exc)}, 400)
    old, cred.name = cred.name, clean or 'Passkey'
    audit.record(
        db,
        c.clock,
        'passkey.renamed',
        actor_id=user.id,
        ip=client_ip(request),
        old=old,
        new=cred.name,
    )
    return redirect('/settings', flash='Passkey renamed', request=request)


@router.post('/settings/passkeys/{cred_id}/revoke')
def revoke_passkey(
    cred_id: int,
    request: Request,
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    c = ctx(request)
    cred = _own_cred(db, user, cred_id)
    if cred is None:
        return _page(request, db, user, {'error': 'Passkey not found'}, 404)
    if not _confirmed(request):
        return redirect(
            '/settings#passkeys', flash=f'{CONFIRM_FIRST}, then revoke it', request=request
        )
    if passkey_count(db, user) <= 1:
        return _page(
            request,
            db,
            user,
            {
                'error': 'That is your last passkey and you have no other way to sign in. '
                'Add another passkey first.'
            },
            400,
        )
    db.delete(cred)
    # Whatever it signed in elsewhere goes with it; this session stays (D56).
    ended = svc.end_sessions(db, user, keep=getattr(request.state, 'auth_session', None))
    audit.record(
        db,
        c.clock,
        'passkey.revoked',
        actor_id=user.id,
        ip=client_ip(request),
        name=cred.name,
        sessions_ended=ended,
    )
    return redirect('/settings', flash='Passkey revoked' + _signed_out(ended), request=request)


def _signed_out(ended: int) -> str:
    if not ended:
        return ''
    return f'. Signed out {ended} other session{"" if ended == 1 else "s"}'


@router.post('/settings/sessions/end-others')
def end_other_sessions(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    """Sign out everywhere but here, for a device lost while signed in (D56)."""
    c = ctx(request)
    ended = svc.end_sessions(db, user, keep=getattr(request.state, 'auth_session', None))
    audit.record(
        db, c.clock, 'sessions.ended', actor_id=user.id, ip=client_ip(request), count=ended
    )
    flash = 'Signed out everywhere else' if ended else 'No other sessions to sign out'
    return redirect('/settings#sessions', flash=flash, request=request)


@router.post('/settings/forecast')
def forecast_prefs(
    request: Request,
    low_balance: str = Form('0'),
    forecast_months: int = Form(12),
    spending_account_id: int = Form(0),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    prefs = settings_for(db, user)
    try:
        prefs.low_balance_cents = parse_cents(low_balance)
    except MoneyError as exc:
        return _page(request, db, user, {'error': str(exc)}, 400)
    prefs.forecast_months = min(24, max(1, forecast_months))
    if spending_account_id and in_range(spending_account_id):
        acct = db.get(Account, spending_account_id)
        prefs.spending_account_id = acct.id if acct and acct.user_id == user.id else None
    else:
        prefs.spending_account_id = None
    return redirect('/settings', flash='Forecast settings saved', request=request)


@router.post('/settings/tabs')
def tabs_prefs(
    request: Request,
    change: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    prefs = settings_for(db, user)
    try:
        keys = nav.changed(nav.stored(prefs.tabs), change)
    except nav.TabsError as exc:
        return _page(request, db, user, {'tabs_error': str(exc)}, 400)
    prefs.tabs = nav.dump(keys)
    return redirect('/settings#tabs', flash='Tabs saved', request=request)


@router.post('/settings/ntfy')
def ntfy_prefs(
    request: Request,
    enabled: bool = Form(False),
    url: str = Form(''),
    topic: str = Form(''),
    token: str = Form(''),
    bill_days: int = Form(3),
    hour: int = Form(8),
    bills_due: bool = Form(False),
    overdue: bool = Form(False),
    low_balance: bool = Form(False),
    payslips: bool = Form(False),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    prefs = settings_for(db, user)
    had_token = bool(prefs.ntfy_token)
    url, topic = ntfy.normalise(url, topic)
    if enabled or url:
        try:
            ntfy.validate_target(url, topic)
        except ntfy.NtfyError as exc:
            return _page(request, db, user, {'ntfy_error': str(exc)}, 400)
    # A token is for the server it was made on: a new server, unless a token
    # for it comes with it, gets none rather than the old one.
    moved = url != prefs.ntfy_url
    prefs.ntfy_enabled = enabled
    prefs.ntfy_url = url
    prefs.ntfy_topic = topic
    if token.strip():
        prefs.ntfy_token = token.strip()
    elif moved:
        prefs.ntfy_token = ''
    flash = 'Reminder settings saved'
    if moved and not token.strip() and had_token:
        flash += '. The access token was for the old server, so it was cleared'
    prefs.ntfy_bill_days = min(30, max(0, bill_days))
    prefs.ntfy_hour = min(23, max(0, hour))
    prefs.ntfy_bills_due = bills_due
    prefs.ntfy_overdue = overdue
    prefs.ntfy_low_balance = low_balance
    prefs.ntfy_payslips = payslips
    return redirect('/settings', flash=flash, request=request)


@router.post('/settings/ntfy/clear-token')
def ntfy_clear_token(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    settings_for(db, user).ntfy_token = ''
    return redirect('/settings', flash='ntfy token removed', request=request)


@router.post('/settings/ntfy/test')
def ntfy_test(request: Request, user: User = Depends(current_user), db: Session = DB) -> Response:
    prefs = settings_for(db, user)
    try:
        ntfy.send(prefs, 'Fiscus test', 'Reminders from Fiscus will arrive here.')
    except ntfy.NtfyError as exc:
        return _page(request, db, user, {'ntfy_error': str(exc)}, 400)
    return redirect('/settings', flash='Test notification sent', request=request)


# Backups: the whole database, so the admin's only (others get a 404).


@router.post('/settings/backups/run')
def run_backup(request: Request, admin: User = Depends(admin_user), db: Session = DB) -> Response:
    c = ctx(request)
    path = backup.nightly(c.settings, c.engine, c.clock)
    audit.record(
        db, c.clock, 'backup.created', actor_id=admin.id, ip=client_ip(request), file=path.name
    )
    return redirect('/settings#backups', flash=f'Backup written: {path.name}', request=request)


@router.post('/settings/backups/download')
def download_backup(
    request: Request, admin: User = Depends(admin_user), db: Session = DB
) -> Response:
    c = ctx(request)
    path = backup.snapshot_to_temp(c.settings, c.engine, c.clock)
    audit.record(db, c.clock, 'backup.downloaded', actor_id=admin.id, ip=client_ip(request))
    db.commit()
    return FileResponse(
        path,
        media_type='application/vnd.sqlite3',
        filename=path.name,
        background=BackgroundTask(shutil.rmtree, path.parent, ignore_errors=True),
    )


@router.post('/amounts')
def toggle_amounts(
    request: Request,
    back: str = Form('/'),
    user: User = Depends(current_user),
) -> Response:
    """Hide amounts or show them again on this device (D80). The page's script
    does this itself; this is for when it has not run."""
    settings = ctx(request).settings
    name = settings.hide_amounts_cookie
    hide = request.cookies.get(name) != '1'
    resp = redirect(local_path(back), request=request)
    if hide:
        resp.set_cookie(
            name,
            '1',
            max_age=365 * 24 * 3600,
            path='/',
            samesite='lax',
            secure=settings.cookie_secure,
        )
    else:
        resp.delete_cookie(name, path='/', secure=settings.cookie_secure)
    return resp


@router.post('/settings/theme')
def theme_pref(
    request: Request,
    theme: str = Form('auto'),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    """Auto, Light or Dark, for this person on every device (STANDARDS.md 3)."""
    prefs = settings_for(db, user)
    prefs.theme = theme if theme in THEMES else 'auto'
    return redirect('/settings#appearance', flash='Appearance saved', request=request)


# ------------------------------------------- password and authenticator (D94)
# Every change here asks for a passkey proved in the last ten minutes, as
# passkey changes do (D90), so a device left signed in is not enough.


def _confirm_first(request: Request, anchor: str, what: str) -> Response:
    return redirect(f'/settings#{anchor}', flash=f'{CONFIRM_FIRST}, then {what}', request=request)


@router.post('/settings/password')
def set_password(
    request: Request,
    password: str = Form(''),
    again: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    if not _confirmed(request):
        return _confirm_first(request, 'password', 'set a password')
    try:
        new = passwords.check_new(password, again)
    except passwords.PasswordError as exc:
        return _page(request, db, user, {'password_error': str(exc)}, 400)
    had = user.password_hash is not None
    svc.set_password(db, user, new)
    # Anywhere else signed in with the old one signs in again (D56).
    ended = svc.end_sessions(db, user, keep=getattr(request.state, 'auth_session', None))
    c = ctx(request)
    audit.record(
        db,
        c.clock,
        'password.changed' if had else 'password.set',
        actor_id=user.id,
        ip=client_ip(request),
        sessions_ended=ended,
    )
    flash = ('Password changed' if had else 'Password set') + _signed_out(ended)
    return redirect('/settings#password', flash=flash, request=request)


@router.post('/settings/password/remove')
def remove_password(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    if not _confirmed(request):
        return _confirm_first(request, 'password', 'remove your password')
    if user.password_hash is None:
        return redirect('/settings#password', request=request)
    user.password_hash = None
    ended = svc.end_sessions(db, user, keep=getattr(request.state, 'auth_session', None))
    audit.record(
        db,
        ctx(request).clock,
        'password.removed',
        actor_id=user.id,
        ip=client_ip(request),
        sessions_ended=ended,
    )
    return redirect(
        '/settings#password', flash='Password removed' + _signed_out(ended), request=request
    )


@router.post('/settings/code/start')
def start_code(request: Request, user: User = Depends(current_user), db: Session = DB) -> Response:
    if not _confirmed(request):
        return _confirm_first(request, 'code', 'set up an authenticator')
    if user.totp_on:
        return redirect('/settings#code', request=request)
    svc.begin_totp(user)
    return redirect('/settings#code', request=request)


@router.post('/settings/code/enable')
def enable_code(
    request: Request,
    code: str = Form(''),
    user: User = Depends(current_user),
    db: Session = DB,
) -> Response:
    limit(request, 'code_user', str(user.id))
    if not _confirmed(request):
        return _confirm_first(request, 'code', 'set up an authenticator')
    c = ctx(request)
    codes = svc.enable_totp(c.clock, user, code.strip()[:16])
    if codes is None:
        return _page(request, db, user, {'code_error': svc.WRONG_CODE}, 400)
    audit.record(db, c.clock, 'totp.enabled', actor_id=user.id, ip=client_ip(request))
    return _page(request, db, user, {'recovery_codes': codes, 'flash': 'Authenticator code on'})


@router.post('/settings/code/recovery')
def new_recovery_codes(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    if not _confirmed(request):
        return _confirm_first(request, 'code', 'make new recovery codes')
    if not user.totp_on:
        return redirect('/settings#code', request=request)
    codes = svc.new_recovery(user)
    audit.record(db, ctx(request).clock, 'totp.recovery_new', actor_id=user.id)
    return _page(request, db, user, {'recovery_codes': codes, 'flash': 'New recovery codes'})


@router.post('/settings/code/disable')
def disable_code(
    request: Request, user: User = Depends(current_user), db: Session = DB
) -> Response:
    if not _confirmed(request):
        return _confirm_first(request, 'code', 'turn the authenticator code off')
    was_on = user.totp_on
    svc.disable_totp(user)
    if was_on:
        audit.record(
            db, ctx(request).clock, 'totp.disabled', actor_id=user.id, ip=client_ip(request)
        )
    flash = 'Authenticator code off' if was_on else 'Setup cancelled'
    return redirect('/settings#code', flash=flash, request=request)
