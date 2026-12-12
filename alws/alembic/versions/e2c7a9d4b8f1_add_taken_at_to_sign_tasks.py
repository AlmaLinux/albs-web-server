"""Add taken_at to sign_tasks

Records when a sign node took a sign task. Only tasks with it set are
handed out again when left in progress: tasks taken before it existed
may have a ts set when their result was reported, and must not be
signed a second time.

Revision ID: e2c7a9d4b8f1
Revises: d5b8f3a1c6e2
Create Date: 2026-12-12 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'e2c7a9d4b8f1'
down_revision = 'd5b8f3a1c6e2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'sign_tasks',
        sa.Column('taken_at', sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_column('sign_tasks', 'taken_at')
