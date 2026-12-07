"""Add system-wide roles

Adds the manage_errata, manage_platforms and act_as_service actions and
gives every existing team the errata_admin, platform_admin and service
roles that hold them. New teams get these roles on creation, see
alws.crud.teams.create_team_roles().

Nobody is assigned the new roles here: the accounts of build nodes,
sign nodes and the test system need the service role of the default
product team, and the people managing errata and platforms need
errata_admin and platform_admin there.

Revision ID: a41f7c2e9d06
Revises: 3b8d2f6a1c47
Create Date: 2026-12-08 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'a41f7c2e9d06'
down_revision = '3b8d2f6a1c47'
branch_labels = None
depends_on = None


# role name -> (action name, action description)
ROLES = {
    'errata_admin': (
        'manage_errata',
        'Ability to create, update and release errata',
    ),
    'platform_admin': (
        'manage_platforms',
        'Ability to manage platforms, platform flavors, sign keys '
        'and repository exporters',
    ),
    'service': (
        'act_as_service',
        'Ability to take and complete build, sign and test tasks '
        'as a build node, a sign node or a test system',
    ),
}


def upgrade():
    bind = op.get_bind()
    for role, (action, description) in ROLES.items():
        suffix = f'_{role}'
        bind.execute(
            sa.text(
                'INSERT INTO user_actions (name, description) '
                'SELECT :action, :description WHERE NOT EXISTS ('
                '    SELECT 1 FROM user_actions WHERE name = :action'
                ')'
            ),
            {'action': action, 'description': description},
        )
        bind.execute(
            sa.text(
                'INSERT INTO user_roles (name) '
                'SELECT t.name || :suffix FROM teams t WHERE NOT EXISTS ('
                '    SELECT 1 FROM user_roles r '
                '    WHERE r.name = t.name || :suffix'
                ')'
            ),
            {'suffix': suffix},
        )
        bind.execute(
            sa.text(
                'INSERT INTO action_role_mapping (action_id, role_id) '
                'SELECT a.id, r.id FROM user_actions a, teams t '
                'JOIN user_roles r ON r.name = t.name || :suffix '
                'WHERE a.name = :action AND NOT EXISTS ('
                '    SELECT 1 FROM action_role_mapping m '
                '    WHERE m.action_id = a.id AND m.role_id = r.id'
                ')'
            ),
            {'suffix': suffix, 'action': action},
        )
        bind.execute(
            sa.text(
                'INSERT INTO team_role_mapping (team_id, role_id) '
                'SELECT t.id, r.id FROM teams t '
                'JOIN user_roles r ON r.name = t.name || :suffix '
                'WHERE NOT EXISTS ('
                '    SELECT 1 FROM team_role_mapping m '
                '    WHERE m.team_id = t.id AND m.role_id = r.id'
                ')'
            ),
            {'suffix': suffix},
        )


def downgrade():
    bind = op.get_bind()
    for role, (action, _) in ROLES.items():
        # the mappings of a role to users, teams and actions
        # are removed by the cascades of their foreign keys
        bind.execute(
            sa.text(
                'DELETE FROM user_roles r USING teams t '
                'WHERE r.name = t.name || :suffix'
            ),
            {'suffix': f'_{role}'},
        )
        bind.execute(
            sa.text('DELETE FROM user_actions WHERE name = :action'),
            {'action': action},
        )
