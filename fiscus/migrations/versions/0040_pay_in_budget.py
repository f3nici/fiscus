"""pay in budget

Pay that all goes to tax or savings can be left out of the budget's expected
pay (D88). Every pay schedule starts counted.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-12 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0040'
down_revision: str | None = '0039'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'pay_schedules',
        sa.Column('in_budget', sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    # Dropping a column rebuilds the table, and payslips and pay_pauses point
    # at it: only with foreign keys off, as Alembic's connection has them, or
    # every payslip would lose its pay and every pause would go.
    if op.get_bind().execute(sa.text('PRAGMA foreign_keys')).scalar():
        raise RuntimeError(
            'Rebuilding pay_schedules with foreign keys on would unlink every payslip'
            ' that points at it'
        )
    with op.batch_alter_table('pay_schedules') as batch:
        batch.drop_column('in_budget')
