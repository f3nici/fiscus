"""pay pauses

A pay schedule can be paused: a holiday, a job on hold (D87). Its paydays, or
irregular pay's days, in a pause expect nothing. No schedule starts paused.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-09 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0039'
down_revision: str | None = '0038'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'pay_pauses',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False
        ),
        sa.Column(
            'schedule_id',
            sa.Integer(),
            sa.ForeignKey('pay_schedules.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('start_date', sa.Date(), nullable=False),
        sa.Column('end_date', sa.Date(), nullable=True),
    )
    op.create_index('ix_pay_pauses_user_id', 'pay_pauses', ['user_id'])
    op.create_index('ix_pay_pauses_schedule_id', 'pay_pauses', ['schedule_id'])


def downgrade() -> None:
    op.drop_index('ix_pay_pauses_schedule_id', table_name='pay_pauses')
    op.drop_index('ix_pay_pauses_user_id', table_name='pay_pauses')
    op.drop_table('pay_pauses')
