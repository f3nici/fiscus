"""unique names and edit versions

Each person's accounts, buckets, budget groups, pay schedules, loans and
scenarios get names unique ignoring case, held by a unique index on
(user_id, lower(name)) (STANDARDS.md section 10, D95). Names that already
clash are kept and told apart, never deleted: the oldest row keeps its name
and each later one gets " (2)", " (3)" and so on, cut to fit 80 characters.
Categories keep their own rules: unique as typed, matched ignoring case, and
names from before that differ only in case still work.

Accounts, bills, buckets, pay schedules and loans get a version, bumped on
every change, so a save from a page loaded before another change is refused.
Existing rows start at 1. Columns are added, not rebuilt, so foreign keys do
not matter here, and a downgrade drops them with SQLite's own DROP COLUMN.

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-28 12:00:00
"""

from collections.abc import Sequence
from string import ascii_lowercase, ascii_uppercase

import sqlalchemy as sa
from alembic import op

revision: str = '0043'
down_revision: str | None = '0042'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAMED = ('accounts', 'goals', 'budget_groups', 'pay_schedules', 'loans', 'scenarios')
VERSIONED = ('accounts', 'bills', 'goals', 'pay_schedules', 'loans')
MAX_NAME = 80

# SQLite's lower() folds A to Z only, so clashes are found the same way.
_FOLD = str.maketrans(ascii_uppercase, ascii_lowercase)


def _fold(name: str) -> str:
    return name.translate(_FOLD)


def _untangle(conn: sa.Connection, table: str) -> None:
    rows = conn.execute(sa.text(f'SELECT id, user_id, name FROM {table} ORDER BY id')).all()  # noqa: S608
    taken: dict[int, set[str]] = {}
    for _id, user_id, name in rows:
        taken.setdefault(user_id, set()).add(_fold(name))
    seen: set[tuple[int, str]] = set()
    for row_id, user_id, name in rows:
        key = (user_id, _fold(name))
        if key not in seen:
            seen.add(key)
            continue
        n = 2
        while True:
            suffix = f' ({n})'
            candidate = name[: MAX_NAME - len(suffix)].rstrip() + suffix
            if _fold(candidate) not in taken[user_id]:
                break
            n += 1
        conn.execute(
            sa.text(f'UPDATE {table} SET name = :n WHERE id = :id'),  # noqa: S608
            {'n': candidate, 'id': row_id},
        )
        taken[user_id].add(_fold(candidate))
        seen.add((user_id, _fold(candidate)))


def upgrade() -> None:
    conn = op.get_bind()
    for table in NAMED:
        _untangle(conn, table)
        op.create_index(
            f'uq_{table}_user_name', table, ['user_id', sa.text('lower(name)')], unique=True
        )
    for table in VERSIONED:
        op.add_column(
            table, sa.Column('version', sa.Integer(), nullable=False, server_default='1')
        )


def downgrade() -> None:
    for table in VERSIONED:
        op.execute(f'ALTER TABLE {table} DROP COLUMN version')
    for table in NAMED:
        op.drop_index(f'uq_{table}_user_name', table_name=table)
