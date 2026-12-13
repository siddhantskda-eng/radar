"""job role change links

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-13 16:24:48.796396
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0006'
down_revision: str | None = '0005'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('job_role', schema=None) as batch_op:
        batch_op.add_column(sa.Column('change_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('closed_change_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_job_role_change_id'), ['change_id'], unique=False)
        batch_op.create_index(
            batch_op.f('ix_job_role_closed_change_id'), ['closed_change_id'], unique=False
        )
        batch_op.create_foreign_key(
            'fk_job_role_change_id', 'change', ['change_id'], ['id'], ondelete='SET NULL'
        )
        batch_op.create_foreign_key(
            'fk_job_role_closed_change_id', 'change', ['closed_change_id'], ['id'],
            ondelete='SET NULL',
        )


def downgrade() -> None:
    with op.batch_alter_table('job_role', schema=None) as batch_op:
        batch_op.drop_constraint('fk_job_role_closed_change_id', type_='foreignkey')
        batch_op.drop_constraint('fk_job_role_change_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_job_role_closed_change_id'))
        batch_op.drop_index(batch_op.f('ix_job_role_change_id'))
        batch_op.drop_column('closed_change_id')
        batch_op.drop_column('change_id')
