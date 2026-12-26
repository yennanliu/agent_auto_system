"""Applications read model (issue #208, phase 1).

Adds the ``application`` table: one row per job per channel, derived from run
results and the per-site ledger files by ``src/jobapply/tracker.py``. Additive —
no existing table changes.

Revision ID: 0003_applications
Revises: 0002_api_tokens
Create Date: 2026-12-26 09:00:49.117164
"""

import sqlalchemy as sa
import sqlmodel  # noqa: F401 — autogenerate renders str fields as sqlmodel.sql.sqltypes.AutoString
from alembic import op

revision = '0003_applications'
down_revision = '0002_api_tokens'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('application',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('channel', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('posting_key', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('company', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('title', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('location', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('url', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('ext_ref', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('status', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('reason', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('run_id', sa.Integer(), nullable=True),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('applied_at', sa.DateTime(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['run.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('application', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_application_channel'), ['channel'], unique=False)
        batch_op.create_index(batch_op.f('ix_application_ext_ref'), ['ext_ref'], unique=False)
        batch_op.create_index(batch_op.f('ix_application_posting_key'), ['posting_key'], unique=False)
        batch_op.create_index(batch_op.f('ix_application_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_application_updated_at'), ['updated_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_application_user_id'), ['user_id'], unique=False)



def downgrade() -> None:
    with op.batch_alter_table('application', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_application_user_id'))
        batch_op.drop_index(batch_op.f('ix_application_updated_at'))
        batch_op.drop_index(batch_op.f('ix_application_status'))
        batch_op.drop_index(batch_op.f('ix_application_posting_key'))
        batch_op.drop_index(batch_op.f('ix_application_ext_ref'))
        batch_op.drop_index(batch_op.f('ix_application_channel'))

    op.drop_table('application')
