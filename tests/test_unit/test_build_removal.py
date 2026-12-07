import asyncio
import logging

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.crud import build as build_crud
from alws.crud.build import create_build
from alws.crud.repository import remove_repos_from_pulp
from alws.dramatiq.user import _perform_user_removal
from alws.schemas.build_schema import BuildCreate
from alws.utils.pulp_client import PulpClient
from tests.constants import ADMIN_USER_ID

pytestmark = pytest.mark.anyio

RPM_REPO = '/pulp/api/v3/repositories/rpm/rpm/{}/'
FILE_REPO = '/pulp/api/v3/repositories/file/file/{}/'
REMOVED_USER_ID = 100


def _repos(count: int) -> list:
    repos = [
        {
            'name': f'AlmaLinux-9-x86_64-1-{i}-br',
            'pulp_href': RPM_REPO.format(i),
        }
        for i in range(count)
    ]
    repos.append(
        {'name': 'build-1-build_log', 'pulp_href': FILE_REPO.format('log')}
    )
    return repos


async def test_remove_repos_from_pulp(monkeypatch, caplog):
    repos = _repos(12)
    failing = repos[3]['pulp_href']
    deleted = []
    running = 0
    max_running = 0

    async def get_distros(self, include_fields=None, name=None):
        repo = next(r for r in repos if f"{r['name']}-distro" == name)
        return [
            {'pulp_href': f'{name}-href', 'repository': repo['pulp_href']},
            # same name, but serves something else or nothing
            {'pulp_href': f'{name}-other', 'repository': '/another/repo/'},
            {'pulp_href': f'{name}-orphan', 'repository': None},
        ]

    async def delete_by_href(self, href, wait_for_result=False):
        nonlocal running, max_running
        # the Pulp tasks are not waited for
        assert not wait_for_result
        running += 1
        max_running = max(max_running, running)
        await asyncio.sleep(0.01)
        running -= 1
        if href == failing:
            raise RuntimeError('Pulp is down')
        deleted.append(href)
        return {'task': f'/pulp/api/v3/tasks/{len(deleted)}/'}

    monkeypatch.setattr(PulpClient, 'get_rpm_distros', get_distros)
    monkeypatch.setattr(PulpClient, 'get_file_distros', get_distros)
    monkeypatch.setattr(PulpClient, 'delete_by_href', delete_by_href)

    with caplog.at_level(logging.INFO):
        failed = await remove_repos_from_pulp(repos, concurrency=5)

    assert failed == 1
    assert max_running == 5
    messages = [record.getMessage() for record in caplog.records]
    for repo in repos:
        distro = f"{repo['name']}-distro-href"
        assert distro in deleted
        if repo['pulp_href'] != failing:
            # checked and sent before Pulp can unset its repository
            assert deleted.index(distro) < deleted.index(repo['pulp_href'])
        for kept in ('other', 'orphan'):
            href = f"{repo['name']}-distro-{kept}"
            assert href not in deleted
            assert any(
                message.startswith(f"Keep distribution {repo['name']}-distro")
                and href in message
                for message in messages
            )
    assert failing not in deleted
    assert len(deleted) == 2 * len(repos) - 1
    assert any(
        message.startswith('Pulp task /pulp/api/v3/tasks/')
        and message.endswith(f" removes {repos[0]['pulp_href']}")
        for message in messages
    )
    assert any(failing in message for message in messages)


@pytest.fixture
async def user_to_remove(async_session: AsyncSession):
    await async_session.execute(
        insert(models.User).values(
            id=REMOVED_USER_ID,
            username='to-remove',
            email='to-remove@almalinux.com',
            is_superuser=False,
            is_verified=True,
        )
    )
    await async_session.commit()
    yield REMOVED_USER_ID
    await async_session.execute(
        update(models.Build)
        .where(models.Build.owner_id == REMOVED_USER_ID)
        .values(owner_id=ADMIN_USER_ID)
    )
    await async_session.execute(
        models.User.__table__.delete().where(models.User.id == REMOVED_USER_ID)
    )
    await async_session.commit()


async def _builds_of(
    session: AsyncSession,
    payload: dict,
    user_id: int,
    count: int,
) -> list:
    build_ids = []
    for _ in range(count):
        build = await create_build(
            session,
            BuildCreate(**payload),
            user_id=ADMIN_USER_ID,
        )
        build_ids.append(build.id)
    await session.execute(
        update(models.Build)
        .where(models.Build.id.in_(build_ids))
        .values(owner_id=user_id)
    )
    await session.commit()
    return build_ids


async def _left(session: AsyncSession, user_id: int, build_ids: list):
    await session.close()
    users = (
        await session.execute(
            select(models.User.id).where(models.User.id == user_id)
        )
    ).all()
    builds = (
        await session.execute(
            select(models.Build.id).where(models.Build.id.in_(build_ids))
        )
    ).all()
    return len(users), len(builds)


async def test_user_removal_keeps_everything_for_a_product_build(
    async_session: AsyncSession,
    base_platform,
    base_product,
    build_payload: dict,
    user_to_remove: int,
    monkeypatch,
    caplog,
):
    build_ids = await _builds_of(
        async_session, build_payload, user_to_remove, 3
    )
    await async_session.execute(
        insert(models.ProductBuilds).values(
            product_id=base_product.id,
            build_id=build_ids[-1],
        )
    )
    await async_session.commit()
    queued = []
    monkeypatch.setattr(
        build_crud,
        'queue_pulp_repos_removal',
        lambda build_id, repos: queued.append(build_id),
    )

    with caplog.at_level(logging.ERROR):
        await _perform_user_removal(user_to_remove)

    assert await _left(async_session, user_to_remove, build_ids) == (1, 3)
    assert not queued
    assert any(
        f'builds {build_ids[-1]} are released or belong to products'
        in record.getMessage()
        for record in caplog.records
    )
    await async_session.execute(
        models.ProductBuilds.delete().where(
            models.ProductBuilds.c.build_id == build_ids[-1]
        )
    )
    await async_session.commit()


async def test_user_removal(
    async_session: AsyncSession,
    base_platform,
    base_product,
    build_payload: dict,
    user_to_remove: int,
    monkeypatch,
):
    build_ids = await _builds_of(
        async_session, build_payload, user_to_remove, 2
    )
    queued = []
    monkeypatch.setattr(
        build_crud,
        'queue_pulp_repos_removal',
        lambda build_id, repos: queued.append(build_id),
    )

    await _perform_user_removal(user_to_remove)

    assert await _left(async_session, user_to_remove, build_ids) == (0, 0)
    assert sorted(queued) == sorted(build_ids)
