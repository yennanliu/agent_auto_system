"""API tokens + audit fields (MCP server, PR 1).

Adds the ``apitoken`` table, ``job.source`` (ui | api) and ``run.trigger`` /
``run.api_token_id``. Existing rows get ``source="ui"`` / ``trigger="manual"``.
See doc/mcp-server-design.md §4.5, §4.7, §5.

Revision ID: 0002_api_tokens
Revises: 0001_baseline
Create Date: 2026-12-04 10:26:46.474178
"""

import sqlalchemy as sa
import sqlmodel  # noqa: F401 — autogenerate renders str fields as sqlmodel.sql.sqltypes.AutoString
from alembic import op

revision = '0002_api_tokens'
down_revision = '0001_baseline'
branch_labels = None
depends_on = None

FK_NAME = 'fk_run_api_token_id_apitoken'


def upgrade() -> None:
    op.create_table('apitoken',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('name', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('token_hash', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('prefix', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('scopes', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('last_used_at', sa.DateTime(), nullable=True),
    sa.Column('expires_at', sa.DateTime(), nullable=True),
    sa.Column('revoked_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('apitoken', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_apitoken_token_hash'), ['token_hash'], unique=True)
        batch_op.create_index(batch_op.f('ix_apitoken_user_id'), ['user_id'], unique=False)

    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.add_column(sa.Column('source', sqlmodel.sql.sqltypes.AutoString(), server_default='ui', nullable=False))

    with op.batch_alter_table('run', schema=None) as batch_op:
        batch_op.add_column(sa.Column('trigger', sqlmodel.sql.sqltypes.AutoString(), server_default='manual', nullable=False))
        batch_op.add_column(sa.Column('api_token_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(FK_NAME, 'apitoken', ['api_token_id'], ['id'])



def downgrade() -> None:
    with op.batch_alter_table('run', schema=None) as batch_op:
        batch_op.drop_constraint(FK_NAME, type_='foreignkey')
        batch_op.drop_column('api_token_id')
        batch_op.drop_column('trigger')

    with op.batch_alter_table('job', schema=None) as batch_op:
        batch_op.drop_column('source')

    with op.batch_alter_table('apitoken', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_apitoken_user_id'))
        batch_op.drop_index(batch_op.f('ix_apitoken_token_hash'))

    op.drop_table('apitoken')
