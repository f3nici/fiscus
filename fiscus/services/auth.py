"""Sessions, setup links, bootstrap, the WebAuthn ceremonies, and the optional
password and authenticator code (D94)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url, parse_authentication_credential_json
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from fiscus.clock import Clock, utcnow_naive
from fiscus.config import Settings
from fiscus.models import (
    AppState,
    AuthChallenge,
    AuthSession,
    SetupLink,
    User,
    WebAuthnCredential,
)
from fiscus.security import passwords, totp
from fiscus.security.tokens import new_token, token_hash
from fiscus.services import audit
from fiscus.services.users import create_user

log = logging.getLogger('fiscus.auth')
CHALLENGE_TTL = timedelta(minutes=5)


class AuthError(Exception):
    """Fails a ceremony with a message safe to show."""


# ------------------------------------------------------------------ sessions


def start_session(
    db: Session,
    settings: Settings,
    clock: Clock,
    user: User,
    method: str,
    ip: str,
    ua: str,
    *,
    verified: bool = True,
) -> str:
    token = new_token()
    now = utcnow_naive(clock)
    db.add(
        AuthSession(
            token_hash=token_hash(token),
            user_id=user.id,
            created_at=now,
            last_seen_at=now,
            expires_at=now + timedelta(days=settings.session_idle_days),
            absolute_expires_at=now + timedelta(days=settings.session_absolute_days),
            method=method,
            ip=ip[:64],
            user_agent=ua[:255],
            # A passkey proves it is the person (D90); a password does not.
            verified_at=now if verified else None,
        )
    )
    audit.record(db, clock, 'login', actor_id=user.id, ip=ip, method=method)
    return token


# How long a passkey proved lets a session add or revoke one (D90).
CONFIRMED_FOR = timedelta(minutes=10)


def confirmed(session: AuthSession | None, now: datetime) -> bool:
    """Whether `session` proved a passkey recently enough to change them: a
    session left signed in on a device someone else picks up has not."""
    return (
        session is not None
        and session.verified_at is not None
        and now - session.verified_at < CONFIRMED_FOR
    )


def end_sessions(db: Session, user: User, *, keep: AuthSession | None = None) -> int:
    """Sign `user` out everywhere but the session `keep` (D56). Returns how many ended."""
    q = select(AuthSession).where(AuthSession.user_id == user.id)
    if keep is not None:
        q = q.where(AuthSession.id != keep.id)
    rows = list(db.execute(q).scalars())
    for row in rows:
        db.delete(row)
    db.flush()
    return len(rows)


# --------------------------------------------------------------- setup links


@dataclass(frozen=True)
class IssuedLink:
    token: str
    url: str
    expires_at: datetime


def issue_link(
    db: Session,
    settings: Settings,
    clock: Clock,
    purpose: str,
    user: User | None,
    created_by: User | None,
    hours: int | None = None,
) -> IssuedLink:
    now = utcnow_naive(clock)
    if user is not None:
        # One live link per person: a new one revokes the old.
        db.execute(
            update(SetupLink)
            .where(
                SetupLink.user_id == user.id,
                SetupLink.used_at.is_(None),
                SetupLink.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
    token = new_token()
    ttl = hours if hours is not None else settings.setup_link_hours
    expires = now + timedelta(hours=ttl)
    db.add(
        SetupLink(
            token_hash=token_hash(token),
            purpose=purpose,
            user_id=user.id if user else None,
            created_by=created_by.id if created_by else None,
            created_at=now,
            expires_at=expires,
        )
    )
    audit.record(
        db,
        clock,
        f'setup_link.{purpose}',
        actor_id=created_by.id if created_by else None,
        subject_id=user.id if user else None,
        expires=expires.isoformat(),
    )
    return IssuedLink(token, f'{settings.base_url}/setup/{token}', expires)


def find_link(db: Session, clock: Clock, token: str) -> SetupLink | None:
    link = db.execute(
        select(SetupLink).where(SetupLink.token_hash == token_hash(token))
    ).scalar_one_or_none()
    if link is None or link.used_at or link.revoked_at:
        return None
    if link.expires_at <= utcnow_naive(clock):
        return None
    if link.purpose != 'bootstrap':
        user = db.get(User, link.user_id) if link.user_id else None
        if user is None or not user.is_active:
            return None
    elif db.scalar(select(func.count()).select_from(User)):
        return None
    return link


def ensure_bootstrap(db: Session, settings: Settings, clock: Clock) -> IssuedLink | None:
    """With no users at all, mint a fresh bootstrap link and log it."""
    if db.scalar(select(func.count()).select_from(User)):
        db.execute(delete(SetupLink).where(SetupLink.purpose == 'bootstrap'))
        return None
    db.execute(delete(SetupLink).where(SetupLink.purpose == 'bootstrap'))
    link = issue_link(db, settings, clock, 'bootstrap', None, None, settings.bootstrap_hours)
    db.merge(AppState(key='bootstrap_issued', value=link.expires_at.isoformat()))
    return link


# ------------------------------------------------------------------ webauthn


def _require_passkeys(settings: Settings) -> None:
    if not settings.passkeys_allowed:
        raise HTTPException(
            status_code=503,
            detail='Passkeys need HTTPS. Set FISCUS_ORIGIN to your https:// address.',
        )


def _store_challenge(
    db: Session,
    clock: Clock,
    purpose: str,
    challenge: bytes,
    *,
    user_id: int | None = None,
    link_id: int | None = None,
    data: dict[str, Any] | None = None,
) -> str:
    now = utcnow_naive(clock)
    db.execute(delete(AuthChallenge).where(AuthChallenge.expires_at <= now))
    handle = new_token(24)
    db.add(
        AuthChallenge(
            handle=handle,
            purpose=purpose,
            challenge=challenge,
            user_id=user_id,
            setup_link_id=link_id,
            data=data or {},
            expires_at=now + CHALLENGE_TTL,
        )
    )
    return handle


def _take_challenge(db: Session, clock: Clock, handle: str, purpose: str) -> AuthChallenge:
    row = db.execute(
        select(AuthChallenge).where(AuthChallenge.handle == handle)
    ).scalar_one_or_none()
    if row is None or row.purpose != purpose:
        raise AuthError('That sign-in attempt expired. Try again.')
    db.delete(row)  # single use, whatever happens next
    if row.expires_at <= utcnow_naive(clock):
        raise AuthError('That sign-in attempt expired. Try again.')
    return row


def _transports(raw: list[str]) -> list[AuthenticatorTransport]:
    out = []
    for t in raw:
        try:
            out.append(AuthenticatorTransport(t))
        except ValueError:
            continue
    return out


def registration_options(
    db: Session,
    settings: Settings,
    clock: Clock,
    *,
    user: User | None,
    username: str,
    display_name: str,
    user_handle: bytes,
    link: SetupLink | None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _require_passkeys(settings)
    exclude = []
    if user is not None:
        exclude = [
            PublicKeyCredentialDescriptor(id=c.credential_id, transports=_transports(c.transports))
            for c in user.credentials
        ]
    opts = generate_registration_options(
        rp_id=settings.rp_id,
        rp_name=settings.rp_name,
        user_name=username,
        user_id=user_handle,
        user_display_name=display_name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            # The passkey is the only factor (D52): it must check who holds it (D60).
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=exclude,
        timeout=120000,
    )
    payload = dict(data or {})
    payload['user_handle'] = bytes_to_base64url(user_handle)
    handle = _store_challenge(
        db,
        clock,
        'register',
        opts.challenge,
        user_id=user.id if user else None,
        link_id=link.id if link else None,
        data=payload,
    )
    return {'handle': handle, 'options': json.loads(options_to_json(opts))}


def finish_registration(
    db: Session,
    settings: Settings,
    clock: Clock,
    handle: str,
    credential: dict[str, Any],
    name: str,
) -> tuple[AuthChallenge, Any]:
    _require_passkeys(settings)
    challenge = _take_challenge(db, clock, handle, 'register')
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=challenge.challenge,
            expected_rp_id=settings.rp_id,
            expected_origin=settings.origin,
            require_user_verification=True,
        )
    except (InvalidRegistrationResponse, ValueError, KeyError, TypeError) as exc:
        log.info('passkey registration refused: %s', exc)
        raise AuthError('That passkey could not be verified.') from exc
    if db.execute(
        select(WebAuthnCredential).where(WebAuthnCredential.credential_id == verified.credential_id)
    ).scalar_one_or_none():
        raise AuthError('That passkey is already registered.')
    return challenge, verified


def save_credential(
    db: Session,
    clock: Clock,
    user: User,
    verified: Any,
    name: str,
    transports: list[str],
) -> WebAuthnCredential:
    cred = WebAuthnCredential(
        user_id=user.id,
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        transports=[t for t in transports if isinstance(t, str)][:6],
        name=(name.strip() or 'Passkey')[:80],
        backed_up=bool(verified.credential_backed_up),
        created_at=utcnow_naive(clock),
    )
    db.add(cred)
    return cred


# app_state key of the secret that decoy passkey ids are made with.
DECOY_KEY = 'decoy_credential_key'


def _decoy(db: Session, username: str) -> PublicKeyCredentialDescriptor:
    """A passkey id for a username with none: made from the name and a key
    kept here, so asking twice gives the same id, as for a real one, and the
    answer does not tell whether the username exists."""
    row = db.get(AppState, DECOY_KEY)
    if row is None:
        row = AppState(key=DECOY_KEY, value=secrets.token_hex(32))
        db.add(row)
        db.flush()
    made = hmac.new(bytes.fromhex(row.value), username.encode(), hashlib.sha256).digest()
    return PublicKeyCredentialDescriptor(
        id=made, transports=[AuthenticatorTransport.HYBRID, AuthenticatorTransport.INTERNAL]
    )


def authentication_options(
    db: Session, settings: Settings, clock: Clock, username: str | None
) -> dict[str, Any]:
    _require_passkeys(settings)
    allow: list[PublicKeyCredentialDescriptor] = []
    if username:
        name = username.strip().lower()
        user = db.execute(select(User).where(User.username == name)).scalar_one_or_none()
        if user is not None and user.is_active:
            allow = [
                PublicKeyCredentialDescriptor(
                    id=c.credential_id, transports=_transports(c.transports)
                )
                for c in user.credentials
            ]
        if not allow:
            # Unknown or credential-less: answer as if it had a passkey.
            allow = [_decoy(db, name)]
    opts = generate_authentication_options(
        rp_id=settings.rp_id,
        allow_credentials=allow,
        user_verification=UserVerificationRequirement.REQUIRED,
        timeout=120000,
    )
    handle = _store_challenge(db, clock, 'login', opts.challenge)
    return {'handle': handle, 'options': json.loads(options_to_json(opts))}


def finish_authentication(
    db: Session, settings: Settings, clock: Clock, handle: str, credential: dict[str, Any]
) -> tuple[User, WebAuthnCredential]:
    _require_passkeys(settings)
    challenge = _take_challenge(db, clock, handle, 'login')
    try:
        parsed = parse_authentication_credential_json(json.dumps(credential))
    except Exception as exc:
        raise AuthError('That passkey response was malformed.') from exc
    cred = db.execute(
        select(WebAuthnCredential).where(WebAuthnCredential.credential_id == parsed.raw_id)
    ).scalar_one_or_none()
    if cred is None:
        raise AuthError('That passkey is not registered here.')
    user = db.get(User, cred.user_id)
    if user is None or not user.is_active:
        raise AuthError('That account is disabled.')
    handle_bytes = parsed.response.user_handle
    if handle_bytes and handle_bytes != user.user_handle:
        raise AuthError('That passkey does not belong to this account.')
    try:
        verified = verify_authentication_response(
            credential=parsed,
            expected_challenge=challenge.challenge,
            expected_rp_id=settings.rp_id,
            expected_origin=settings.origin,
            credential_public_key=cred.public_key,
            credential_current_sign_count=cred.sign_count,
            require_user_verification=True,
        )
    except (InvalidAuthenticationResponse, ValueError) as exc:
        log.info('passkey sign-in refused for user %s: %s', user.id, exc)
        raise AuthError('That passkey could not be verified.') from exc
    cred.sign_count = verified.new_sign_count
    cred.last_used_at = utcnow_naive(clock)
    cred.backed_up = bool(verified.credential_backed_up)
    return user, cred


def complete_setup(
    db: Session,
    settings: Settings,
    clock: Clock,
    link_token: str,
    handle: str,
    credential: dict[str, Any],
    name: str,
    ip: str,
) -> tuple[User, SetupLink]:
    """Register the first passkey from a setup link (bootstrap, onboard or recovery)."""
    link = find_link(db, clock, link_token)
    if link is None:
        raise AuthError('This setup link has expired or was already used.')
    challenge, verified = finish_registration(db, settings, clock, handle, credential, name)
    if challenge.setup_link_id != link.id:
        raise AuthError('That sign-in attempt expired. Try again.')
    transports = credential.get('response', {}).get('transports') or []
    if link.purpose == 'bootstrap':
        username = str(challenge.data.get('username', ''))
        display = str(challenge.data.get('display_name', ''))
        from webauthn.helpers import base64url_to_bytes

        user = create_user(
            db,
            clock,
            username,
            display,
            is_admin=True,
            user_handle=base64url_to_bytes(challenge.data['user_handle']),
        )
        db.flush()
        audit.record(db, clock, 'user.bootstrap', actor_id=user.id, ip=ip)
    else:
        found = db.get(User, link.user_id)
        if found is None:
            raise AuthError('This setup link has expired or was already used.')
        user = found
        # A recovery link is for a lost device, which may still be signed in.
        ended = end_sessions(db, user)
        if ended:
            audit.record(
                db, clock, 'sessions.ended', actor_id=user.id, ip=ip, via=link.purpose, count=ended
            )
    cred = save_credential(db, clock, user, verified, name, transports)
    link.used_at = utcnow_naive(clock)
    db.flush()
    audit.record(
        db,
        clock,
        'passkey.registered',
        actor_id=user.id,
        ip=ip,
        via=link.purpose,
        name=cred.name,
    )
    return user, link


# ------------------------------------------------- password and code (D94)

BAD_SIGN_IN = 'That username or password is wrong.'
WRONG_CODE = 'That code is wrong. Try the newest one.'
# Wrong codes one password check allows before it has to be done again.
CODE_TRIES = 5


def password_sign_in(db: Session, clock: Clock, username: str, password: str) -> User | None:
    """The user whose password this is, or None. Unknown names, people with
    no password and wrong passwords all cost one hash and answer the same."""
    name = username.strip().lower()
    user = (
        db.execute(select(User).where(User.username == name)).scalar_one_or_none() if name else None
    )
    stored = user.password_hash if user is not None and user.is_active else None
    if not passwords.verify(password, stored) or user is None:
        return None
    if stored is not None and passwords.needs_rehash(stored):
        user.password_hash = passwords.hash_password(password)
    return user


def start_code_step(db: Session, clock: Clock, user: User, next_path: str) -> str:
    """After a right password, a handle for the authenticator code step."""
    return _store_challenge(
        db,
        clock,
        'code',
        secrets.token_bytes(32),
        user_id=user.id,
        data={'next': next_path, 'tries': 0},
    )


def code_step(db: Session, clock: Clock, handle: str) -> AuthChallenge | None:
    row = db.execute(
        select(AuthChallenge).where(AuthChallenge.handle == handle)
    ).scalar_one_or_none()
    if row is None or row.purpose != 'code' or row.expires_at <= utcnow_naive(clock):
        return None
    return row


def check_code(db: Session, clock: Clock, user: User, code: str, *, recovery: bool) -> bool:
    """An authenticator code, or one recovery code (used up), for `user`."""
    if not user.totp_on or user.totp_secret is None:
        return False
    if recovery:
        left = totp.use_recovery(code, list(user.totp_recovery or []))
        if left is None:
            return False
        user.totp_recovery = left
        audit.record(db, clock, 'totp.recovery_used', actor_id=user.id, left=len(left))
        return True
    step = totp.match(user.totp_secret, code, clock.now(), user.totp_last_step)
    if step is None:
        return False
    user.totp_last_step = step
    return True


def set_password(db: Session, user: User, password: str) -> None:
    user.password_hash = passwords.hash_password(password)


def begin_totp(user: User) -> str:
    """A new secret, not asked for until a code from it turns it on."""
    user.totp_secret = totp.new_secret()
    user.totp_enabled_at = None
    user.totp_last_step = None
    user.totp_recovery = None
    return user.totp_secret


def enable_totp(clock: Clock, user: User, code: str) -> list[str] | None:
    """Turn the code on with a first right code; the recovery codes, shown once."""
    if user.totp_secret is None or user.totp_on:
        return None
    step = totp.match(user.totp_secret, code, clock.now(), None)
    if step is None:
        return None
    user.totp_enabled_at = utcnow_naive(clock)
    user.totp_last_step = step
    return new_recovery(user)


def new_recovery(user: User) -> list[str]:
    codes = totp.new_recovery_codes()
    user.totp_recovery = [totp.hash_recovery(c) for c in codes]
    return codes


def disable_totp(user: User) -> None:
    user.totp_secret = None
    user.totp_enabled_at = None
    user.totp_last_step = None
    user.totp_recovery = None
