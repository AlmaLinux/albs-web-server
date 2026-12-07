"""
Read-only report of what the permission checks allow each user.

For every active and verified user it shows:

- service, errata_admin, platform_admin: whether the user passes the
  system-wide checks;
- build_teams: in how many teams the user can cancel, restart and remove
  other people's builds;
- test_repositories: how many test repositories the user can edit;
- product_teams: how many existing teams a new product of the user may
  join (a product joins the team named after it when that team exists);
- test_repo_teams: for how many teams the user can create test
  repositories (as owner, or with a team role other than observer);
- visible_users: whose roles and teams the user can see, other than the
  user's own (those sharing a team with the user).

Superusers pass everything and are only counted.

The summary on stderr also counts what was done before the checks existed
and would be refused now: products and test repositories in a team their
owner cannot manage or work in, and roles of no team that users hold
(only a superuser can assign or remove those now).

The output carries numeric user IDs, flags and counts only: no emails,
usernames, tokens or other personal data, so it can be shared as is.
The database is opened in a read-only transaction.

    python scripts/permissions_impact_report.py > report.csv
    python scripts/permissions_impact_report.py --user-id 3063
"""

import argparse
import asyncio
import contextlib
import csv
import os
import sys

from fastapi_sqla import open_async_session
from sqlalchemy import text
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

from alws import models
from alws.dependencies import get_async_db_key
from alws.perms import actions
from alws.perms.authorization import can_perform, has_team_action
from alws.perms.dependencies import get_default_team
from alws.crud.test_repository import can_create_test_repository
from alws.crud.user import get_related_team_ids
from alws.perms.roles import SYSTEM_ROLES
from alws.utils.fastapi_sqla_setup import setup_all

COLUMNS = (
    'user_id',
    'service',
    'errata_admin',
    'platform_admin',
    'build_teams',
    'test_repositories',
    'product_teams',
    'test_repo_teams',
    'visible_users',
)
# boolean columns: the summary gives how many users pass them
FLAG_COLUMNS = ('service', 'errata_admin', 'platform_admin')
# count columns: the summary gives how many users have none
COUNT_COLUMNS = COLUMNS[4:]


def parse_args():
    parser = argparse.ArgumentParser(
        'permissions_impact_report',
        description=(
            'Read-only report of the system-wide permissions of every user, '
            'without personal data'
        ),
    )
    parser.add_argument(
        '-u',
        '--user-id',
        action='append',
        type=int,
        dest='user_ids',
        help='Report only these user IDs (can be repeated)',
    )
    return parser.parse_args()


async def main() -> int:
    # Only the CSV goes to stdout: logs (which name the database host)
    # and everything else printed along the way go to stderr
    report = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        return await write_report(report)


async def write_report(report) -> int:
    arguments = parse_args()
    await setup_all()
    async with open_async_session(key=get_async_db_key()) as db:
        await db.execute(text('SET TRANSACTION READ ONLY'))

        default_team = await get_default_team(db)
        if default_team is None:
            print('No team owns the default product', file=sys.stderr)
            return 1
        system_role_names = {
            f'{default_team.name}_{role.name}' for role in SYSTEM_ROLES
        }
        existing = {role.name for role in default_team.roles}
        if not system_role_names <= existing:
            print(
                'The system-wide roles are missing in the team '
                f'"{default_team.name}": apply the migration first, nobody '
                'but superusers passes these checks until then',
                file=sys.stderr,
            )

        query = (
            select(models.User)
            .where(
                models.User.is_active.is_(True),
                models.User.is_verified.is_(True),
            )
            .options(
                selectinload(models.User.roles).selectinload(
                    models.UserRole.actions
                )
            )
            .order_by(models.User.id)
        )
        if arguments.user_ids:
            query = query.where(models.User.id.in_(arguments.user_ids))
        users = (await db.execute(query)).unique().scalars().all()
        teams = (
            (
                await db.execute(
                    select(models.Team).options(
                        selectinload(models.Team.owner),
                        selectinload(models.Team.roles).selectinload(
                            models.UserRole.actions
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        teams_by_id = {team.id: team for team in teams}
        # Anyone's roles and teams can be asked for, active or not
        all_user_ids = (
            (await db.execute(select(models.User.id))).scalars().all()
        )
        related_teams = {
            user_id: await get_related_team_ids(db, user_id)
            for user_id in all_user_ids
        }
        test_repositories = (
            (
                await db.execute(
                    select(models.TestRepository).options(
                        selectinload(models.TestRepository.owner),
                        selectinload(models.TestRepository.roles),
                        selectinload(models.TestRepository.team).selectinload(
                            models.Team.roles
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )

        writer = csv.writer(report)
        writer.writerow(COLUMNS)
        superusers = 0
        totals = dict.fromkeys(FLAG_COLUMNS, 0)
        users_with_none = dict.fromkeys(COUNT_COLUMNS, 0)
        for user in users:
            if user.is_superuser:
                superusers += 1
                continue
            row = {
                'user_id': user.id,
                'service': has_team_action(
                    default_team, user, actions.ActAsService.name
                ),
                'errata_admin': has_team_action(
                    default_team, user, actions.ManageErrata.name
                ),
                'platform_admin': has_team_action(
                    default_team, user, actions.ManagePlatforms.name
                ),
                'build_teams': sum(
                    has_team_action(team, user, actions.CreateBuild.name)
                    for team in teams
                ),
                'test_repositories': sum(
                    can_perform(repo, user, actions.UpdateTest.name)
                    for repo in test_repositories
                ),
                'product_teams': sum(
                    can_perform(team, user, actions.UpdateTeam.name)
                    for team in teams
                ),
                'test_repo_teams': sum(
                    can_create_test_repository(team, user) for team in teams
                ),
                'visible_users': sum(
                    bool(related_teams[user.id] & team_ids)
                    for user_id, team_ids in related_teams.items()
                    if user_id != user.id
                ),
            }
            for column in totals:
                totals[column] += row[column]
            for column in users_with_none:
                users_with_none[column] += not row[column]
            writer.writerow(
                int(row[c]) if isinstance(row[c], bool) else row[c]
                for c in COLUMNS
            )

        print(
            f'active verified users: {len(users)}, '
            f'superusers (pass every check): {superusers}, '
            + ', '.join(f'{k}: {v}' for k, v in totals.items()),
            file=sys.stderr,
        )
        print(
            'users with none of: '
            + ', '.join(f'{k}: {v}' for k, v in users_with_none.items()),
            file=sys.stderr,
        )
        print(
            'made before the checks, refused now: '
            + ', '.join(
                f'{k}: {v}'
                for k, v in (
                    await count_refused_now(db, teams_by_id, test_repositories)
                ).items()
            ),
            file=sys.stderr,
        )
    return 0


async def count_refused_now(db, teams_by_id, test_repositories) -> dict:
    """
    Counts what exists already and the new checks would refuse to make
    again: it shows whether those checks get in someone's way.
    """
    owners = {
        user.id: user
        for user in (
            (
                await db.execute(
                    select(models.User).options(
                        selectinload(models.User.roles).selectinload(
                            models.UserRole.actions
                        )
                    )
                )
            )
            .unique()
            .scalars()
            .all()
        )
    }

    def owner_of(obj):
        return owners.get(obj.owner_id)

    products = (await db.execute(select(models.Product))).scalars().all()
    foreign_team_products = 0
    for product in products:
        owner, team = owner_of(product), teams_by_id.get(product.team_id)
        if owner is None or team is None or owner.is_superuser:
            continue
        if not can_perform(team, owner, actions.UpdateTeam.name):
            foreign_team_products += 1

    foreign_team_test_repositories = 0
    for repo in test_repositories:
        owner = owner_of(repo)
        if owner is None or repo.team is None:
            continue
        if not can_create_test_repository(repo.team, owner):
            foreign_team_test_repositories += 1

    team_role_ids = set(
        (await db.execute(select(models.TeamRoleMapping.c.role_id)))
        .scalars()
        .all()
    )
    teamless_roles = {
        role.id
        for role in (await db.execute(select(models.UserRole))).scalars().all()
        if role.id not in team_role_ids
    }
    holders = (
        (
            await db.execute(
                select(models.UserRoleMapping.c.user_id)
                .where(models.UserRoleMapping.c.role_id.in_(teamless_roles))
                .distinct()
            )
        )
        .scalars()
        .all()
        if teamless_roles
        else []
    )
    return {
        'products in a team their owner cannot manage': foreign_team_products,
        'test repositories in a team their owner does not work in': (
            foreign_team_test_repositories
        ),
        'roles of no team': len(teamless_roles),
        'users holding them': len(holders),
    }


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
