import time

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws import models
from alws.app import app
from alws.auth import AuthRoutes
from alws.auth.backend import CookieBackend
from alws.auth.transport import (
    CSRF_HEADER,
    CSRF_HEADER_VALUE,
    SESSION_COOKIE_NAME,
)
from alws.constants import ReleaseStatus
from alws.crud.teams import create_team, get_team_role_name
from alws.perms.roles import Manager, Observer, ProductMaintainer
from alws.routers.products import _check_product_create
from alws.schemas.product_schema import ProductCreate
from alws.schemas.team_schema import TeamCreate
from tests.constants import ADMIN_USER_ID, CUSTOM_USER_ID
from tests.mock_classes import BaseAsyncTestCase
from tests.test_api.test_permissions import set_user_role

UNVERIFIED_USER_ID = 9001
OUTSIDER_USER_ID = 9002


async def get_or_create_user(
    session: AsyncSession,
    user_id: int,
    is_verified: bool = True,
) -> models.User:
    user = (
        (
            await session.execute(
                select(models.User).where(models.User.id == user_id)
            )
        )
        .unique()
        .scalars()
        .first()
    )
    if user is None:
        user = models.User(
            id=user_id,
            username=f'perm_user_{user_id}',
            email=f'perm_user_{user_id}@example.com',
            is_verified=is_verified,
            is_superuser=False,
        )
        session.add(user)
        await session.commit()
    return user


async def get_or_create_team(session: AsyncSession, name: str) -> int:
    team = (
        (
            await session.execute(
                select(models.Team).where(models.Team.name == name)
            )
        )
        .scalars()
        .first()
    )
    if team is None:
        team = await create_team(
            session, TeamCreate(team_name=name, user_id=ADMIN_USER_ID)
        )
        await session.commit()
    return team.id


class TestReleaseCommitPermission(BaseAsyncTestCase):
    """
    A user who can't release must not leave a release in progress for good:
    the worker refuses it, but nothing resets the status.
    """

    user_id = CUSTOM_USER_ID

    async def test_foreign_release_stays_scheduled(
        self,
        async_session: AsyncSession,
        base_product: models.Product,
        base_platform: models.Platform,
    ):
        release = models.Release(
            build_ids=[],
            platform_id=base_platform.id,
            product_id=base_product.id,
            team_id=base_product.team_id,
            owner_id=ADMIN_USER_ID,
            status=ReleaseStatus.SCHEDULED,
        )
        async_session.add(release)
        await async_session.commit()
        release_id = release.id
        try:
            for action in ('commit', 'revert'):
                response = await self.make_request(
                    'post', f'/api/v1/releases/{release_id}/{action}/'
                )
                assert (
                    response.status_code == self.status_codes.HTTP_403_FORBIDDEN
                ), f'{action}:\n{response.text}'
            async_session.expire_all()
            status = (
                await async_session.execute(
                    select(models.Release.status).where(
                        models.Release.id == release_id
                    )
                )
            ).scalar_one()
            assert status == ReleaseStatus.SCHEDULED
        finally:
            await async_session.execute(
                delete(models.Release).where(models.Release.id == release_id)
            )
            await async_session.commit()

    async def test_missing_release(self):
        response = await self.make_request(
            'post', '/api/v1/releases/987654/commit/'
        )
        assert (
            response.status_code == self.status_codes.HTTP_404_NOT_FOUND
        ), response.text


class TestProductCreatePermission(BaseAsyncTestCase):
    user_id = CUSTOM_USER_ID

    @staticmethod
    def payload(name: str, owner_id: int) -> ProductCreate:
        return ProductCreate(
            name=name,
            owner_id=owner_id,
            title=name,
            description='',
            platforms=[],
            is_community=True,
        )

    async def test_owner_is_the_caller(self, async_session: AsyncSession):
        user = await get_or_create_user(async_session, CUSTOM_USER_ID)
        payload = self.payload('perm-fresh-product', ADMIN_USER_ID)
        await _check_product_create(async_session, payload, user)
        assert payload.owner_id == CUSTOM_USER_ID

    async def test_superuser_creates_for_others(
        self, async_session: AsyncSession
    ):
        admin = await get_or_create_user(async_session, ADMIN_USER_ID)
        payload = self.payload('perm-fresh-product', CUSTOM_USER_ID)
        await _check_product_create(async_session, payload, admin)
        assert payload.owner_id == CUSTOM_USER_ID

    async def test_cannot_join_a_foreign_team(
        self, async_session: AsyncSession
    ):
        await get_or_create_team(async_session, 'perm-taken_team')
        response = await self.make_request(
            'post',
            '/api/v1/products/',
            json=self.payload('perm-taken', CUSTOM_USER_ID).model_dump(),
        )
        assert (
            response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        ), response.text
        assert not (
            (
                await async_session.execute(
                    select(models.Product).where(
                        models.Product.name == 'perm-taken'
                    )
                )
            )
            .scalars()
            .first()
        )


class TestTeamCreatePermission(BaseAsyncTestCase):
    user_id = CUSTOM_USER_ID

    async def test_owner_is_the_caller(self, async_session: AsyncSession):
        response = await self.make_request(
            'post',
            '/api/v1/teams/create/',
            json={'team_name': 'perm-own-team', 'user_id': ADMIN_USER_ID},
        )
        assert response.is_success, response.text
        owner_id = (
            await async_session.execute(
                select(models.Team.owner_id).where(
                    models.Team.name == 'perm-own-team'
                )
            )
        ).scalar_one()
        assert owner_id == CUSTOM_USER_ID


class TestTeamlessRoles(BaseAsyncTestCase):
    """
    Assigning roles is checked team by team: roles of no team
    and unknown ids must not slip through.
    """

    user_id = CUSTOM_USER_ID

    async def test_only_superuser_assigns_them(
        self, async_session: AsyncSession
    ):
        role = (
            (
                await async_session.execute(
                    select(models.UserRole).where(
                        models.UserRole.name == 'perm_teamless_role'
                    )
                )
            )
            .scalars()
            .first()
        )
        if role is None:
            role = models.UserRole(name='perm_teamless_role')
            async_session.add(role)
            await async_session.commit()
        for roles_ids in ([role.id], [987654]):
            for action in ('add', 'remove'):
                response = await self.make_request(
                    'patch',
                    f'/api/v1/users/{CUSTOM_USER_ID}/roles/{action}',
                    json=roles_ids,
                )
                assert not response.is_success, response.text
                assert 'superuser' in response.text, response.text
        user = (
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
        )
        assert role.id not in {r.id for r in user.roles}


class TestUserMembershipsVisibility(BaseAsyncTestCase):
    """
    Roles and teams of a user are visible to the user, superusers,
    and those who share a team with the user.
    """

    user_id = CUSTOM_USER_ID

    async def test_visibility(self, async_session: AsyncSession):
        await get_or_create_user(async_session, OUTSIDER_USER_ID)
        for kind in ('roles', 'teams'):
            response = await self.make_request(
                'get', f'/api/v1/users/{OUTSIDER_USER_ID}/{kind}'
            )
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), f'{kind}:\n{response.text}'
            response = await self.make_request(
                'get', f'/api/v1/users/{CUSTOM_USER_ID}/{kind}'
            )
            assert response.is_success, f'own {kind}:\n{response.text}'

        team_name = 'perm-shared-team'
        await get_or_create_team(async_session, team_name)
        observer = get_team_role_name(team_name, Observer.name)
        await set_user_role(async_session, observer, grant=True)
        await set_user_role(
            async_session, observer, grant=True, user_id=OUTSIDER_USER_ID
        )
        try:
            for kind in ('roles', 'teams'):
                response = await self.make_request(
                    'get', f'/api/v1/users/{OUTSIDER_USER_ID}/{kind}'
                )
                assert response.is_success, f'{kind}:\n{response.text}'
        finally:
            await set_user_role(async_session, observer, grant=False)
            await set_user_role(
                async_session, observer, grant=False, user_id=OUTSIDER_USER_ID
            )


class TestTestRepositoryCreate(BaseAsyncTestCase):
    user_id = CUSTOM_USER_ID

    @pytest.mark.parametrize(
        'role_name, allowed',
        [
            (None, False),
            ('observer', False),
            ('contributor', True),
            ('manager', True),
            ('product_maintainer', True),
            ('signer', True),
        ],
    )
    async def test_only_team_workers_create(
        self,
        async_session: AsyncSession,
        role_name,
        allowed: bool,
    ):
        team_name = 'perm-test-repo-team'
        team_id = await get_or_create_team(async_session, team_name)
        repo_name = f'perm-test-repo-{role_name}'
        payload = {
            'name': repo_name,
            'url': f'https://example.com/{repo_name}/',
            'tests_dir': 'tests/',
            'tests_prefix': 'perm_',
            'team_id': team_id,
        }
        team_role = role_name and get_team_role_name(team_name, role_name)
        if team_role:
            await set_user_role(async_session, team_role, grant=True)
        try:
            response = await self.make_request(
                'post', '/api/v1/test_repositories/create/', json=payload
            )
        finally:
            if team_role:
                await set_user_role(async_session, team_role, grant=False)
        if allowed:
            assert response.is_success, response.text
        else:
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), response.text

    async def test_unknown_team(self):
        response = await self.make_request(
            'post',
            '/api/v1/test_repositories/create/',
            json={
                'name': 'perm-no-team-repo',
                'url': 'https://example.com/perm-no-team-repo/',
                'tests_dir': 'tests/',
                'tests_prefix': 'perm_',
                'team_id': 987654,
            },
        )
        assert (
            response.status_code == self.status_codes.HTTP_400_BAD_REQUEST
        ), response.text


class TestLoginCookie(BaseAsyncTestCase):
    """
    The 'albs' cookie only hands the token to old frontends after an OAuth
    login: requests a browser sends with it on its own authenticate nobody.
    """

    user_id = CUSTOM_USER_ID

    def test_cookie_is_not_an_api_credential(self):
        assert CookieBackend not in AuthRoutes.authenticator.backends
        assert CookieBackend.transport.cookie_max_age <= 300

    async def test_cookie_alone_is_rejected(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://localhost:8080',
            cookies={'albs': self.token},
            headers={CSRF_HEADER: CSRF_HEADER_VALUE},
        ) as client:
            response = await client.post(
                '/api/v1/teams/create/',
                json={'team_name': 'perm-cookie-team', 'user_id': 2},
            )
        assert response.status_code == 401, response.text


class TestSessionCookie(BaseAsyncTestCase):
    """
    The frontend session lives in an HttpOnly cookie that scripts on the
    page can't read. Requests that change state need the CSRF header along
    with it, so another site can't make the browser send them.
    """

    user_id = CUSTOM_USER_ID

    def session_client(self, **kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://localhost:8080',
            cookies={SESSION_COOKIE_NAME: self.token},
            **kwargs,
        )

    async def test_oauth_login_sets_the_session_cookie(self):
        response = await CookieBackend.transport.get_login_response(self.token)
        assert response.status_code == 302
        cookies = {
            header.split('=', 1)[0]: header.lower()
            for header in response.headers.getlist('set-cookie')
        }
        session = cookies[SESSION_COOKIE_NAME]
        assert 'httponly' in session
        assert 'samesite=strict' in session
        assert 'path=/api/v1' in session
        # the handoff cookie old frontends read stays short-lived
        assert 'max-age=300' in cookies['albs']

    async def test_session_needs_the_csrf_header(self):
        async with self.session_client() as client:
            response = await client.get('/api/v1/auth/session/')
        # some reads change state too: the cookie alone authenticates nobody
        assert response.status_code == 401, response.text

        async with self.session_client(
            headers={CSRF_HEADER: CSRF_HEADER_VALUE}
        ) as client:
            response = await client.get('/api/v1/auth/session/')
        assert response.is_success, response.text
        session = response.json()
        assert session['user_id'] == CUSTOM_USER_ID
        assert session['expires_at'] > time.time()

    async def test_stale_header_token_beside_the_session(self):
        async with self.session_client(
            headers={
                CSRF_HEADER: CSRF_HEADER_VALUE,
                'Authorization': 'Bearer stale.token.value',
            }
        ) as client:
            response = await client.get('/api/v1/auth/session/')
        assert response.is_success, response.text
        assert response.json()['expires_at'] > time.time()

    async def test_writes_need_the_csrf_header(
        self, async_session: AsyncSession
    ):
        payload = {'team_name': 'perm-session-team', 'user_id': 2}
        async with self.session_client() as client:
            response = await client.post('/api/v1/teams/create/', json=payload)
        assert response.status_code == 401, response.text

        async with self.session_client(
            headers={CSRF_HEADER: CSRF_HEADER_VALUE}
        ) as client:
            response = await client.post('/api/v1/teams/create/', json=payload)
        assert response.is_success, response.text

    async def test_no_credentials(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://localhost:8080',
        ) as client:
            response = await client.get('/api/v1/auth/session/')
        assert response.status_code == 401, response.text

    async def test_logout_clears_the_cookie(self):
        async with self.session_client() as client:
            response = await client.post('/api/v1/auth/session/logout/')
            assert response.status_code == 403, response.text
            response = await client.post(
                '/api/v1/auth/session/logout/',
                headers={CSRF_HEADER: CSRF_HEADER_VALUE},
            )
        assert response.status_code == 204, response.text
        cleared = [
            header.lower()
            for header in response.headers.get_list('set-cookie')
            if header.startswith(f'{SESSION_COOKIE_NAME}=')
        ]
        assert cleared and 'max-age=0' in cleared[0]


class TestAssociateNeedsVerification(BaseAsyncTestCase):
    user_id = UNVERIFIED_USER_ID

    @pytest.mark.parametrize('provider', ['github', 'almalinux'])
    async def test_unverified_user_cannot_associate(
        self, async_session: AsyncSession, provider: str
    ):
        await get_or_create_user(
            async_session, UNVERIFIED_USER_ID, is_verified=False
        )
        response = await self.make_request(
            'get', f'/api/v1/auth/associate/{provider}/authorize'
        )
        assert (
            response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        ), response.text


class TestNonCommunityProductCreate(BaseAsyncTestCase):
    """
    Releases of a product that is not a community one go to the platform's
    production repositories, so only a superuser may create one.
    """

    user_id = CUSTOM_USER_ID

    async def test_user_cannot_create(self, async_session: AsyncSession):
        payload = TestProductCreatePermission.payload(
            'perm-not-community', CUSTOM_USER_ID
        ).model_dump()
        payload['is_community'] = False
        response = await self.make_request(
            'post', '/api/v1/products/', json=payload
        )
        assert (
            response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        ), response.text
        assert not (
            (
                await async_session.execute(
                    select(models.Product).where(
                        models.Product.name == 'perm-not-community'
                    )
                )
            )
            .scalars()
            .first()
        )

    async def test_superuser_passes_the_check(
        self, async_session: AsyncSession
    ):
        admin = await get_or_create_user(async_session, ADMIN_USER_ID)
        payload = TestProductCreatePermission.payload(
            'perm-not-community', CUSTOM_USER_ID
        )
        payload.is_community = False
        await _check_product_create(async_session, payload, admin)


class TestAddBuildToProductPermission(BaseAsyncTestCase):
    """
    Adding a build to a product releases it to the product repositories:
    the caller needs the right to release the build, not only to update
    the product.
    """

    user_id = CUSTOM_USER_ID

    @staticmethod
    async def team_name(session: AsyncSession, model, obj_id: int) -> str:
        return (
            await session.execute(
                select(models.Team.name)
                .join(model, model.team_id == models.Team.id)
                .where(model.id == obj_id)
            )
        ).scalar_one()

    async def test_build_needs_release_right(
        self,
        async_session: AsyncSession,
        regular_build: models.Build,
        user_product: models.Product,
    ):
        product_team = await self.team_name(
            async_session, models.Product, user_product.id
        )
        build_team = await self.team_name(
            async_session, models.Build, regular_build.id
        )
        assert product_team != build_team
        manager = get_team_role_name(product_team, Manager.name)
        maintainer = get_team_role_name(build_team, ProductMaintainer.name)
        add = f'/api/v1/products/add/{regular_build.id}/{user_product.name}/'
        remove = (
            f'/api/v1/products/remove/{regular_build.id}/{user_product.name}/'
        )
        await set_user_role(async_session, manager, grant=True)
        try:
            response = await self.make_request('post', add)
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), response.text

            # Removing a build only changes the product: the build isn't
            # part of it, which is reported, but the request isn't denied
            response = await self.make_request('post', remove)
            assert (
                response.status_code == self.status_codes.HTTP_400_BAD_REQUEST
            ), response.text
            assert 'not part of the product' in response.text

            await set_user_role(async_session, maintainer, grant=True)
            response = await self.make_request('post', add)
            assert response.is_success, response.text
        finally:
            await set_user_role(async_session, maintainer, grant=False)
            await set_user_role(async_session, manager, grant=False)

    async def test_product_needs_update_right(
        self,
        regular_build: models.Build,
        user_product: models.Product,
    ):
        for action in ('add', 'remove'):
            response = await self.make_request(
                'post',
                f'/api/v1/products/{action}/{regular_build.id}'
                f'/{user_product.name}/',
            )
            assert (
                response.status_code == self.status_codes.HTTP_403_FORBIDDEN
            ), f'{action}:\n{response.text}'

    async def test_missing_build_or_product_is_not_found(
        self,
        async_session: AsyncSession,
        regular_build: models.Build,
        user_product: models.Product,
    ):
        product_team = await self.team_name(
            async_session, models.Product, user_product.id
        )
        manager = get_team_role_name(product_team, Manager.name)
        missing_build_id = 999999
        await set_user_role(async_session, manager, grant=True)
        try:
            for action in ('add', 'remove'):
                for build_id, product in (
                    (missing_build_id, user_product.name),
                    (regular_build.id, 'missing-product'),
                ):
                    response = await self.make_request(
                        'post',
                        f'/api/v1/products/{action}/{build_id}/{product}/',
                    )
                    assert (
                        response.status_code
                        == self.status_codes.HTTP_404_NOT_FOUND
                    ), f'{action} {build_id} {product}:\n{response.text}'
        finally:
            await set_user_role(async_session, manager, grant=False)
