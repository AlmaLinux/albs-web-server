"""Add service tokens

Adds the service_tokens table, which lists the tokens issued to build
nodes, sign nodes and the test system so that each of them can be
revoked, and records on build, sign and test tasks which token took
the task.

Revision ID: b7e3c1d4f2a9
Revises: a41f7c2e9d06
Create Date: 2026-12-11 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'b7e3c1d4f2a9'
down_revision = 'a41f7c2e9d06'
branch_labels = None
depends_on = None


TASK_TABLES = ('build_tasks', 'sign_tasks', 'test_tasks')


def upgrade():
    op.create_table(
        'service_tokens',
        sa.Column('id', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.Column('revoked_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ['user_id'],
            ['users.id'],
            ondelete='cascade',
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        op.f('ix_service_tokens_user_id'),
        'service_tokens',
        ['user_id'],
        unique=False,
    )
    for table in TASK_TABLES:
        op.add_column(table, sa.Column('claimed_by', sa.Text(), nullable=True))


def downgrade():
    for table in TASK_TABLES:
        op.drop_column(table, 'claimed_by')
    op.drop_index(
        op.f('ix_service_tokens_user_id'),
        table_name='service_tokens',
    )
    op.drop_table('service_tokens')
