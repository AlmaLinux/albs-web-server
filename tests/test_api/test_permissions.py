import csv
import io
import logging
import re
import sys

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws import models
from alws.config import settings
from alws.crud import user as user_crud
from alws.crud.sign_task import can_use_key_for_sync_sign
from alws.crud.teams import create_team, get_team_role_name
from alws.perms.dependencies import is_service_websocket
from alws.perms.enforcement import RequestPathMiddleware, deny
from alws.perms.roles import ErrataAdmin, PlatformAdmin, Service
from alws.schemas.team_schema import TeamCreate
from scripts import permissions_impact_report
from tests.constants import ADMIN_USER_ID, CUSTOM_USER_ID
from tests.mock_classes import BaseAsyncTestCase

OTHER_TEAM = 'permissions_other'

# Endpoints for build nodes, sign nodes and the test system
SERVICE_ENDPOINTS = [
    ('post', '/api/v1/build_node/ping'),
    ('post', '/api/v1/build_node/build_done'),
    ('post', '/api/v1/build_node/get_task'),
    ('post', '/api/v1/sign-tasks/get_sign_task/'),
    ('post', '/api/v1/sign-tasks/1/complete/'),
    ('post', '/api/v1/sign-tasks/community/get_gen_sign_key_task/'),
    ('post', '/api/v1/sign-tasks/community/1/complete/'),
    ('post', '/api/v1/tests/1/result/'),
    ('get', '/api/v1/tests/get_test_tasks/'),
]

PLATFORM_ADMIN_ENDPOINTS = [
    ('post', '/api/v1/platforms/'),
    ('put', '/api/v1/platforms/'),
    ('patch', '/api/v1/platforms/1/add-repositories'),
    ('patch', '/api/v1/platforms/1/remove-repositories'),
    ('post', '/api/v1/platform_flavors/'),
    ('patch', '/api/v1/platform_flavors/'),
    ('post', '/api/v1/sign-keys/new/'),
    ('put', '/api/v1/sign-keys/1/'),
    # alws.routers.exporters is guarded too, but the app doesn't mount it
    ('post', '/api/v1/repositories/exports/'),
]

ERRATA_ADMIN_ENDPOINTS = [
    ('post', '/api/v1/errata/new/'),
    ('post', '/api/v1/errata/'),
    ('post', '/api/v1/errata/update/'),
    ('post', '/api/v1/errata/update_references/'),
    ('post', '/api/v1/errata/update_package_status/'),
    ('post', '/api/v1/errata/release_new_record/ALSA-1/?platform_id=1'),
    ('post', '/api/v1/errata/release_record/ALSA-1/?platform_id=1'),
    ('post', '/api/v1/errata/bulk_release_new_records/'),
    ('post', '/api/v1/errata/bulk_release_records/'),
    ('post', '/api/v1/errata/reset-matched-packages?record_id=1&platform_id=1'),
    ('post', '/api/v1/errata/reset-matched-packages-multiple?issued_date=1'),
]


class FakeWebSocket:
    def __init__(self, token: str = ''):
        self.headers = {}
        if token:
            self.headers['authorization'] = f'Bearer {token}'


async def set_user_role(
    session: AsyncSession,
    role_name: str,
    grant: bool,
    user_id: int = CUSTOM_USER_ID,
):
    user = (
        (
            await session.execute(
                select(models.User)
                .where(models.User.id == user_id)
                .options(selectinload(models.User.roles))
            )
        )
        .scalars()
        .first()
    )
    role = (
        (
            await session.execute(
                select(models.UserRole).where(models.UserRole.name == role_name)
            )
        )
        .scalars()
        .one()
    )
    if grant and role not in user.roles:
        user.roles.append(role)
    if not grant and role in user.roles:
        user.roles.remove(role)
    await session.commit()


class TestSystemPermissions(BaseAsyncTestCase):
    """
    A verified user without a system-wide role must not reach the endpoints
    of the nodes and of the errata and platform management.
    """

    user_id = CUSTOM_USER_ID

    @pytest.mark.parametrize(
        'method, endpoint',
        SERVICE_ENDPOINTS + PLATFORM_ADMIN_ENDPOINTS + ERRATA_ADMIN_ENDPOINTS,
    )
    async def test_forbidden_without_role(self, method: str, endpoint: str):
        response = await self.make_request(method, endpoint, json={})
        assert (
            response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        ), f'{method} {endpoint} is open to any user:\n{response.text}'

    async def test_flavors_list_stays_readable(self):
        response = await self.make_request('get', '/api/v1/platform_flavors/')
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text

    async def test_sync_sign_forbidden_without_key_access(self):
        response = await self.make_request(
            'post',
            '/api/v1/sign-tasks/sync_sign_task/',
            json={'content': 'test', 'pgp_keyid': '0123456789ABCDEF'},
        )
        assert (
            response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        ), response.text

    async def test_sync_sign_needs_service_token_when_required(
        self,
        monkeypatch,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        # A service account may have content signed with any key, but
        # once tokens with an ID are required, not with one without
        team = (
            (
                await async_session.execute(
                    select(models.Team).where(
                        models.Team.id == base_product.team_id
                    )
                )
            )
            .scalars()
            .one()
        )
        role_name = get_team_role_name(team.name, Service.name)
        await set_user_role(async_session, role_name, grant=True)
        keyid = '0123456789ABCDEF'
        try:
            user = await async_session.get(models.User, CUSTOM_USER_ID)
            assert await can_use_key_for_sync_sign(async_session, user, keyid)
            monkeypatch.setattr(settings, 'service_token_required', True)
            assert not await can_use_key_for_sync_sign(
                async_session, user, keyid
            )
            response = await self.make_request(
                'post',
                '/api/v1/sign-tasks/sync_sign_task/',
                json={'content': 'test', 'pgp_keyid': keyid},
            )
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), response.text
        finally:
            await set_user_role(async_session, role_name, grant=False)

    async def test_foreign_build_is_protected(
        self,
        regular_build: models.Build,
        start_build,
    ):
        assert regular_build.owner_id == ADMIN_USER_ID
        for method, endpoint in (
            ('patch', f'/api/v1/builds/{regular_build.id}/cancel'),
            ('patch', f'/api/v1/builds/{regular_build.id}/restart-failed'),
            (
                'patch',
                f'/api/v1/builds/{regular_build.id}/parallel-restart-failed',
            ),
            ('delete', f'/api/v1/builds/{regular_build.id}/remove'),
            ('put', f'/api/v1/tests/build/{regular_build.id}/restart'),
            ('put', f'/api/v1/tests/build/{regular_build.id}/cancel'),
        ):
            response = await self.make_request(method, endpoint)
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), f'{method} {endpoint} is open to any user:\n{response.text}'

    async def test_role_of_another_team_gives_nothing(
        self,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        await create_team(
            async_session,
            TeamCreate(team_name=OTHER_TEAM, user_id=ADMIN_USER_ID),
        )
        await async_session.commit()
        for role in (Service, PlatformAdmin, ErrataAdmin):
            await set_user_role(
                async_session,
                get_team_role_name(OTHER_TEAM, role.name),
                grant=True,
            )
        try:
            for method, endpoint in (
                SERVICE_ENDPOINTS[0],
                PLATFORM_ADMIN_ENDPOINTS[0],
                ERRATA_ADMIN_ENDPOINTS[0],
            ):
                response = await self.make_request(method, endpoint, json={})
                assert (
                    response.status_code == self.status_codes.HTTP_403_FORBIDDEN
                ), f'{method} {endpoint}:\n{response.text}'
            assert not await is_service_websocket(FakeWebSocket(self.token))
        finally:
            for role in (Service, PlatformAdmin, ErrataAdmin):
                await set_user_role(
                    async_session,
                    get_team_role_name(OTHER_TEAM, role.name),
                    grant=False,
                )

    @pytest.mark.parametrize(
        'role, method, endpoint, payload',
        [
            (Service, 'post', '/api/v1/build_node/ping', {'active_tasks': []}),
            (Service, 'get', '/api/v1/tests/get_test_tasks/', None),
            (PlatformAdmin, 'post', '/api/v1/repositories/exports/', []),
            (
                ErrataAdmin,
                'post',
                '/api/v1/errata/bulk_release_records/',
                ['ALSA-0000:0000'],
            ),
        ],
    )
    async def test_default_team_role_grants_access(
        self,
        async_session: AsyncSession,
        base_product: models.Product,
        role,
        method: str,
        endpoint: str,
        payload,
    ):
        team = (
            (
                await async_session.execute(
                    select(models.Team).where(
                        models.Team.id == base_product.team_id
                    )
                )
            )
            .scalars()
            .one()
        )
        role_name = get_team_role_name(team.name, role.name)
        await set_user_role(async_session, role_name, grant=True)
        try:
            response = await self.make_request(method, endpoint, json=payload)
            assert (
                response.status_code != self.status_codes.HTTP_403_FORBIDDEN
            ), f'{role_name} does not open {method} {endpoint}'
            # a role opens only its own group of endpoints
            other_endpoints = {
                Service.name: PLATFORM_ADMIN_ENDPOINTS,
                PlatformAdmin.name: ERRATA_ADMIN_ENDPOINTS,
                ErrataAdmin.name: SERVICE_ENDPOINTS,
            }[role.name]
            method, endpoint = other_endpoints[0]
            response = await self.make_request(method, endpoint, json={})
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), f'{role_name} opens {method} {endpoint}:\n{response.text}'
        finally:
            await set_user_role(async_session, role_name, grant=False)

    async def test_websocket_authentication(
        self,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        assert not await is_service_websocket(FakeWebSocket())
        assert not await is_service_websocket(FakeWebSocket('not-a-token'))
        assert not await is_service_websocket(FakeWebSocket(self.token))
        team = (
            (
                await async_session.execute(
                    select(models.Team).where(
                        models.Team.id == base_product.team_id
                    )
                )
            )
            .scalars()
            .one()
        )
        role_name = get_team_role_name(team.name, Service.name)
        await set_user_role(async_session, role_name, grant=True)
        try:
            assert await is_service_websocket(FakeWebSocket(self.token))
        finally:
            await set_user_role(async_session, role_name, grant=False)
        assert not await is_service_websocket(FakeWebSocket(self.token))


class TestSystemRolesAssignment(BaseAsyncTestCase):
    """
    A manager of the default team must not be able to grant the
    system-wide roles, not even to themselves.
    """

    user_id = CUSTOM_USER_ID

    async def test_manager_cannot_assign_system_roles(
        self,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        team = (
            (
                await async_session.execute(
                    select(models.Team).where(
                        models.Team.id == base_product.team_id
                    )
                )
            )
            .scalars()
            .one()
        )
        role_ids = {
            role.name: role.id
            for role in (
                (
                    await async_session.execute(
                        select(models.UserRole).where(
                            models.UserRole.name.like(f'{team.name}\\_%')
                        )
                    )
                )
                .scalars()
                .all()
            )
        }
        team_name = team.name
        manager = get_team_role_name(team.name, 'manager')
        observer = get_team_role_name(team.name, 'observer')
        await set_user_role(async_session, manager, grant=True)
        try:
            for role in (Service, ErrataAdmin, PlatformAdmin):
                role_id = role_ids[get_team_role_name(team.name, role.name)]
                for action in ('add', 'remove'):
                    response = await self.make_request(
                        'patch',
                        f'/api/v1/users/{CUSTOM_USER_ID}/roles/{action}',
                        json=[role_id],
                    )
                    assert (
                        not response.is_success
                    ), f'manager can {action} {role.name}:\n{response.text}'
                    assert 'superuser' in response.text, response.text
            # the usual team roles are still the manager's to hand out
            response = await self.make_request(
                'patch',
                f'/api/v1/users/{CUSTOM_USER_ID}/roles/add',
                json=[role_ids[observer]],
            )
            assert response.is_success, response.text
        finally:
            await set_user_role(async_session, observer, grant=False)
            await set_user_role(async_session, manager, grant=False)
        async_session.expire_all()
        roles = {
            role.name
            for role in (
                (
                    await async_session.execute(
                        select(models.User)
                        .where(models.User.id == CUSTOM_USER_ID)
                        .options(selectinload(models.User.roles))
                    )
                )
                .unique()
                .scalars()
                .one()
            ).roles
        }
        assert not roles & {
            get_team_role_name(team_name, role.name)
            for role in (Service, ErrataAdmin, PlatformAdmin)
        }


class TestSuperuserKeepsAccess(BaseAsyncTestCase):
    async def test_superuser_is_a_service(self):
        response = await self.make_request(
            'post',
            '/api/v1/build_node/ping',
            json={'active_tasks': []},
        )
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        assert await is_service_websocket(FakeWebSocket(self.token))


class TestReportOnlyMode(BaseAsyncTestCase):
    """
    With enforcement off the new checks let the request through and log
    only the user ID, the check and the request line.
    """

    user_id = CUSTOM_USER_ID

    async def test_denial_is_logged_not_enforced(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, 'permissions_enforce', False)
        with caplog.at_level(logging.WARNING, logger='alws.permissions'):
            response = await self.make_request(
                'post',
                '/api/v1/build_node/ping',
                json={'active_tasks': []},
            )
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        records = [
            r.getMessage()
            for r in caplog.records
            if r.name == 'alws.permissions'
        ]
        assert records == [
            'permission check would deny: check=act_as_service '
            f'user_id={CUSTOM_USER_ID} request=POST /api/v1/build_node/ping'
        ]

    async def test_logged_path_is_escaped(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, 'permissions_enforce', False)

        async def app(scope, receive, send):
            deny('', check='test', user_id=1)

        middleware = RequestPathMiddleware(app)
        with caplog.at_level(logging.WARNING, logger='alws.permissions'):
            await middleware(
                {
                    'type': 'http',
                    'method': 'GET',
                    'path': '/api/v1/x\nforged line\\',
                },
                None,
                None,
            )
        records = [
            r.getMessage()
            for r in caplog.records
            if r.name == 'alws.permissions'
        ]
        assert records == [
            'permission check would deny: check=test user_id=1 '
            'request=GET /api/v1/x\\nforged line\\\\'
        ]

    async def test_role_assignment_stays_enforced(
        self,
        monkeypatch,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        monkeypatch.setattr(settings, 'permissions_enforce', False)
        team = (
            (
                await async_session.execute(
                    select(models.Team).where(
                        models.Team.id == base_product.team_id
                    )
                )
            )
            .scalars()
            .one()
        )
        team_name = team.name
        manager = get_team_role_name(team_name, 'manager')
        service_id = (
            await async_session.execute(
                select(models.UserRole.id).where(
                    models.UserRole.name
                    == get_team_role_name(team_name, Service.name)
                )
            )
        ).scalar_one()
        await set_user_role(async_session, manager, grant=True)
        try:
            response = await self.make_request(
                'patch',
                f'/api/v1/users/{CUSTOM_USER_ID}/roles/add',
                json=[service_id],
            )
            assert not response.is_success, response.text
        finally:
            await set_user_role(async_session, manager, grant=False)

    async def test_enforced_by_default(self):
        assert settings.permissions_enforce is True


class TestImpactReport(BaseAsyncTestCase):
    async def test_report_has_no_personal_data(
        self,
        monkeypatch,
        capsys,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        monkeypatch.setattr(sys, 'argv', ['permissions_impact_report'])
        assert await permissions_impact_report.main() == 0
        out, err = capsys.readouterr()
        rows = list(csv.reader(io.StringIO(out)))
        assert rows[0] == list(permissions_impact_report.COLUMNS)
        # the admin is a superuser and only counted, user1 is reported
        assert [row[0] for row in rows[1:]] == [str(CUSTOM_USER_ID)]
        assert rows[1][1:4] == ['0', '0', '0']
        users = (
            (await async_session.execute(select(models.User)))
            .unique()
            .scalars()
            .all()
        )
        # past the header every cell is a number, and the summary line
        # mentions no user by name or email
        assert all(cell.isdigit() for row in rows[1:] for cell in row)
        assert '@' not in out + err
        for user in users:
            assert not re.search(rf'\b{re.escape(user.username)}\b', err)
        assert 'superusers (pass every check): 1' in err

    async def test_report_for_one_user(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys,
            'argv',
            ['permissions_impact_report', '--user-id', str(ADMIN_USER_ID)],
        )
        setup_all = permissions_impact_report.setup_all

        async def noisy_setup_all():
            # like the engine startup logs, which name the database host
            print('engine startup')
            await setup_all()

        monkeypatch.setattr(
            permissions_impact_report, 'setup_all', noisy_setup_all
        )
        assert await permissions_impact_report.main() == 0
        out, err = capsys.readouterr()
        # stdout carries the CSV only
        assert 'engine startup' in err
        # a superuser has no row of its own
        assert out.strip().splitlines() == [
            ','.join(permissions_impact_report.COLUMNS)
        ]

    async def test_new_checks_are_reported(
        self,
        monkeypatch,
        capsys,
        async_session: AsyncSession,
        base_product: models.Product,
    ):
        team_name = 'report_team'
        team = await create_team(
            async_session,
            TeamCreate(team_name=team_name, user_id=ADMIN_USER_ID),
        )
        await async_session.commit()
        team_id = team.id
        teammate = models.User(
            id=9101,
            username='report_teammate',
            email='report_teammate@example.com',
            is_verified=True,
            is_superuser=False,
        )
        teamless_role = models.UserRole(name='report_teamless_role')
        async_session.add_all([teammate, teamless_role])
        await async_session.commit()
        await set_user_role(
            async_session,
            get_team_role_name(team_name, 'observer'),
            grant=True,
            user_id=teammate.id,
        )
        # made before the checks: a test repository in a team its owner
        # doesn't work in, and a role of no team held by a user
        repo = models.TestRepository(
            name='report-tests',
            url='https://example.com/report-tests.git',
            tests_dir='tests/',
            owner_id=CUSTOM_USER_ID,
            team_id=team_id,
        )
        async_session.add(repo)
        await async_session.commit()
        await set_user_role(async_session, 'report_teamless_role', grant=True)

        async def run_report():
            monkeypatch.setattr(
                sys,
                'argv',
                ['permissions_impact_report', '--user-id', str(CUSTOM_USER_ID)],
            )
            assert await permissions_impact_report.main() == 0
            out, err = capsys.readouterr()
            header, row = list(csv.reader(io.StringIO(out)))
            summary = {
                label.strip(): int(value)
                for label, value in re.findall(r'([^,:]+): (\d+)', err)
            }
            return dict(zip(header, map(int, row))), summary

        async def visible_by_endpoint_rule() -> int:
            viewer = await user_crud.get_user(
                async_session, user_id=CUSTOM_USER_ID
            )
            user_ids = (
                (await async_session.execute(select(models.User.id)))
                .scalars()
                .all()
            )
            return sum([
                await user_crud.can_view_user_memberships(
                    async_session, viewer, user_id
                )
                for user_id in user_ids
                if user_id != CUSTOM_USER_ID
            ])

        contributor = get_team_role_name(team_name, 'contributor')
        try:
            before, summary_before = await run_report()
            assert before['visible_users'] == await visible_by_endpoint_rule()
            assert (
                summary_before[
                    'test repositories in a team their owner does not work in'
                ]
                >= 1
            )
            assert summary_before['roles of no team'] >= 1
            assert summary_before['users holding them'] >= 1

            await set_user_role(async_session, contributor, grant=True)
            after, summary_after = await run_report()
            assert after['test_repo_teams'] == before['test_repo_teams'] + 1
            # the teammate and the team owner are now in a shared team
            assert after['visible_users'] > before['visible_users']
            assert after['visible_users'] == await visible_by_endpoint_rule()
            label = 'test repositories in a team their owner does not work in'
            assert summary_after[label] == summary_before[label] - 1
            # a contributor doesn't manage the team
            assert after['product_teams'] == before['product_teams']

            manager = get_team_role_name(team_name, 'manager')
            await set_user_role(async_session, manager, grant=True)
            managed, _ = await run_report()
            assert managed['product_teams'] == before['product_teams'] + 1
            await set_user_role(async_session, manager, grant=False)
        finally:
            await set_user_role(async_session, contributor, grant=False)
            await set_user_role(
                async_session, 'report_teamless_role', grant=False
            )


async def create_legacy_test_repository(session: AsyncSession) -> int:
    """A test repository made before owners and teams, with neither."""
    repo = models.TestRepository(
        name='legacy-tests',
        url='https://example.com/legacy-tests.git',
        tests_dir='tests',
    )
    session.add(repo)
    await session.commit()
    return repo.id


async def remove_test_repository(session: AsyncSession, repository_id: int):
    repo = await session.get(models.TestRepository, repository_id)
    await session.delete(repo)
    await session.commit()


class TestLegacyTestRepository(BaseAsyncTestCase):
    user_id = CUSTOM_USER_ID

    async def test_denied_not_crashing(self, async_session: AsyncSession):
        repo_id = await create_legacy_test_repository(async_session)
        try:
            for method, endpoint, payload in (
                (
                    'post',
                    f'/api/v1/test_repositories/{repo_id}/packages/create/',
                    {
                        'package_name': 'bash',
                        'folder_name': 'bash',
                        'url': 'bash',
                    },
                ),
                (
                    'post',
                    f'/api/v1/test_repositories/{repo_id}/packages/bulk_remove/',
                    [1],
                ),
                ('patch', f'/api/v1/test_repositories/{repo_id}/', {}),
                (
                    'delete',
                    f'/api/v1/test_repositories/{repo_id}/remove/',
                    None,
                ),
            ):
                response = await self.make_request(
                    method, endpoint, json=payload
                )
                assert (
                    response.status_code == self.status_codes.HTTP_403_FORBIDDEN
                ), f'{method} {endpoint}:\n{response.text}'
        finally:
            await remove_test_repository(async_session, repo_id)


class TestLegacyTestRepositorySuperuser(BaseAsyncTestCase):
    async def test_superuser_can_edit(self, async_session: AsyncSession):
        repo_id = await create_legacy_test_repository(async_session)
        try:
            response = await self.make_request(
                'post',
                f'/api/v1/test_repositories/{repo_id}/packages/create/',
                json={
                    'package_name': 'bash',
                    'folder_name': 'bash',
                    'url': 'bash',
                },
            )
            assert response.is_success, response.text
        finally:
            await remove_test_repository(async_session, repo_id)
