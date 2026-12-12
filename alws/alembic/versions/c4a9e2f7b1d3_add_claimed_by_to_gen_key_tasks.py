"""Add claimed_by to gen_key_tasks

Records on key generation tasks which service token took the task, as
build, sign and test tasks already do.

Revision ID: c4a9e2f7b1d3
Revises: b7e3c1d4f2a9
Create Date: 2026-12-11 18:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'c4a9e2f7b1d3'
down_revision = 'b7e3c1d4f2a9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'gen_key_tasks',
        sa.Column('claimed_by', sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_column('gen_key_tasks', 'claimed_by')
