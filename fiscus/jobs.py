"""Background jobs, run inside the app's event loop.

Once a minute the loop checks what is due: the nightly backup at
FISCUS_BACKUP_HOUR local time, ntfy reminders at each user's chosen hour, and
housekeeping (expired challenges, sessions and abandoned uploads).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from sqlalchemy import delete, select

from fiscus.clock import utcnow_naive
from fiscus.models import AuthChallenge, AuthSession, Import, User
from fiscus.services import backup, reminders
from fiscus.web import AppContext

log = logging.getLogger('fiscus.jobs')


def _remove(path: Path) -> None:
    """Delete a file left behind; one that cannot be is logged and left."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning('could not remove %s: %s', path, exc)


def housekeeping(c: AppContext) -> None:
    now = utcnow_naive(c.clock)
    with c.sessions() as db:
        db.execute(delete(AuthChallenge).where(AuthChallenge.expires_at <= now))
        db.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
        # Bank statements staged by imports from before D37 that nobody
        # finished. The row names its file, a bare name in the upload folder.
        for imp in db.execute(select(Import).where(Import.stored_path != '')).scalars():
            name = imp.stored_path
            if Path(name).name == name and name not in ('.', '..'):
                _remove(c.settings.upload_dir / name)
            imp.stored_path = ''
        db.commit()
    # Budget and bill files staged for a preview nobody finished.
    cutoff = c.clock.now().timestamp() - 86400
    for pattern in ('budget-*', 'bills-*'):
        for f in c.settings.upload_dir.glob(pattern):
            if f.stat().st_mtime < cutoff:
                _remove(f)
    # Backup downloads remove their copy once sent; one cut short (a dropped
    # connection, a bad Range header) leaves it, a whole database, behind.
    stale = c.clock.now().timestamp() - 3600
    for folder in c.settings.data_dir.glob(f'{backup.DOWNLOAD_PREFIX}*'):
        if folder.is_dir() and folder.stat().st_mtime < stale:
            shutil.rmtree(folder, ignore_errors=True)


def run_reminders(c: AppContext) -> int:
    total = 0
    with c.sessions() as db:
        for user in db.execute(select(User).where(User.is_active.is_(True))).scalars():
            try:
                total += reminders.send_for_user(db, c.clock, user)
                db.commit()
            except Exception:
                db.rollback()
                log.exception('reminders failed for user %s', user.id)
    return total


def tick(c: AppContext, state: dict[str, str]) -> None:
    local = c.clock.local_now()
    hour_key = local.strftime('%Y-%m-%d %H')
    if state.get('hour') != hour_key:
        state['hour'] = hour_key
        # Housekeeping failing is no reason to skip reminders or the backup.
        try:
            housekeeping(c)
        except Exception:
            log.exception('housekeeping failed')
        run_reminders(c)
        if local.hour == c.settings.backup_hour and state.get('backup') != local.date().isoformat():
            path = backup.nightly(c.settings, c.engine, c.clock)
            state['backup'] = local.date().isoformat()
            log.info('nightly backup written to %s', path)


async def run_forever(c: AppContext) -> None:
    state: dict[str, str] = {}
    while True:
        try:
            await asyncio.to_thread(tick, c, state)
        except Exception:
            log.exception('background job failed')
        await asyncio.sleep(60)
