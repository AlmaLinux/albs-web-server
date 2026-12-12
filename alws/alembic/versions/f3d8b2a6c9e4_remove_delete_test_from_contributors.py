"""Remove delete_test from the team contributor roles

Creating the first test repository of a team used to add the
update_test and delete_test actions to the contributor role of the
team. Roles are per team, so every contributor of such a team could
delete any of its test repositories. New repositories no longer change
the role; this takes delete_test away from the contributor roles that
got it. update_test stays, contributors have it by default.

Only the roles named <team name>_contributor after a team in the teams
table are changed: a role whose name merely ends with _contributor
keeps its actions, and so do the other roles of the teams, managers
keep delete_test. The owner of a test
repository can still delete it, and so can managers and superusers.

The downgrade does nothing: which roles had delete_test before isn't
recorded, and giving it back to every contributor role would widen
the roles of teams that never had it.

Revision ID: f3d8b2a6c9e4
Revises: e2c7a9d4b8f1
Create Date: 2026-12-12 14:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'f3d8b2a6c9e4'
down_revision = 'e2c7a9d4b8f1'
branch_labels = None
depends_on = None


def remove_delete_test_from_contributors(bind):
    bind.execute(
        sa.text(
            'DELETE FROM action_role_mapping m '
            'USING user_actions a, user_roles r, teams t '
            'WHERE m.action_id = a.id AND a.name = :action '
            'AND m.role_id = r.id AND r.name = t.name || :suffix'
        ),
        {'action': 'delete_test', 'suffix': '_contributor'},
    )


def upgrade():
    remove_delete_test_from_contributors(op.get_bind())


def downgrade():
    pass
