"""Add ts to gen_key_tasks

Records when a sign node took a key generation task, so that a task
taken and never completed can be handed out again, as sign tasks are.

Revision ID: d5b8f3a1c6e2
Revises: c4a9e2f7b1d3
Create Date: 2026-12-11 20:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'd5b8f3a1c6e2'
down_revision = 'c4a9e2f7b1d3'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'gen_key_tasks',
        sa.Column('ts', sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_column('gen_key_tasks', 'ts')
