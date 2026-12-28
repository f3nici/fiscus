"""Names a person gives their things, unique to them ignoring case (D95).

A unique index on (user_id, lower(name)) holds it (migration 0043); this asks
first, so the person reads a plain message instead of an error page. An
unsafe request holds SQLite's write lock from its start (D59), so a second
tab or a double click waits and then finds the first one's name taken.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from fiscus.models import User
from fiscus.services.access import owned


def taken(db: Session, model: type[Any], user: User, name: str, besides: Any = None) -> bool:
    """Whether `user` has another `model` row called `name`, ignoring case."""
    q = owned(model, user).where(func.lower(model.name) == func.lower(name.strip()))
    if besides is not None:
        q = q.where(model.id != besides.id)
    return db.execute(q.limit(1)).first() is not None


def message(thing: str, *, archived: bool = False) -> str:
    text = f'You already have {thing} with that name'
    return text + '. Archived ones count too' if archived else text
