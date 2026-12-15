"""password, authenticator code and theme

An optional password and authenticator code beside passkeys (D94, superseding
the password half of D52), and the Auto, Light or Dark setting. Every new
users column is nullable, so a person keeps signing in with passkeys alone and
nothing is rewritten. Columns are added, not rebuilt, so foreign keys do not
matter here.

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-15 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0042'
down_revision: str | None = '0041'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('users', sa.Column('password_hash', sa.String(length=255), nullable=True))
    op.add_column('users', sa.Column('totp_secret', sa.String(length=64), nullable=True))
    op.add_column('users', sa.Column('totp_enabled_at', sa.DateTime(), nullable=True))
    op.add_column('users', sa.Column('totp_last_step', sa.Integer(), nullable=True))
    op.add_column('users', sa.Column('totp_recovery', sa.JSON(), nullable=True))
    op.add_column(
        'user_settings',
        sa.Column('theme', sa.String(length=8), nullable=False, server_default='auto'),
    )


def downgrade() -> None:
    with op.batch_alter_table('user_settings') as batch:
        batch.drop_column('theme')
    # users is pointed at by every owned table with ON DELETE CASCADE: a
    # rebuild runs only with foreign keys off, as Alembic's connection has them.
    if op.get_bind().execute(sa.text('PRAGMA foreign_keys')).scalar():
        raise RuntimeError(
            'Rebuilding users with foreign keys on would delete every row that points at it'
        )
    with op.batch_alter_table('users') as batch:
        for name in (
            'totp_recovery',
            'totp_last_step',
            'totp_enabled_at',
            'totp_secret',
            'password_hash',
        ):
            batch.drop_column(name)
