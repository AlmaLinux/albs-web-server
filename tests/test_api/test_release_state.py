import asyncio
import datetime
import typing

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.constants import ReleaseStatus
from alws.crud import release as r_crud
from alws.release_planner import AlmaLinuxReleasePlanner
from tests.constants import ADMIN_USER_ID, CUSTOM_USER_ID
from tests.mock_classes import BaseAsyncTestCase


@pytest.fixture
async def make_release(
    async_session: AsyncSession,
    base_product: models.Product,
    base_platform: models.Platform,
) -> typing.AsyncIterator[typing.Callable]:
    release_ids = []

    async def make(
        status: ReleaseStatus,
        started_at: typing.Optional[datetime.datetime] = None,
        owner_id: int = ADMIN_USER_ID,
        build_ids: typing.Sequence[int] = (),
        build_task_ids: typing.Sequence[int] = (),
    ) -> int:
        plan = {'packages': [], 'repositories': [], 'modules': []}
        release = models.Release(
            build_ids=list(build_ids),
            build_task_ids=list(build_task_ids),
            plan=plan,
            platform_id=base_platform.id,
            product_id=base_product.id,
            team_id=base_product.team_id,
            owner_id=owner_id,
            status=status,
            started_at=started_at,
        )
        async_session.add(release)
        await async_session.commit()
        release_ids.append(release.id)
        return release.id

    yield make
    await async_session.execute(
        delete(models.Release).where(models.Release.id.in_(release_ids))
    )
    await async_session.commit()


async def get_release(
    session: AsyncSession,
    release_id: int,
) -> models.Release:
    session.expire_all()
    return (
        await session.execute(
            select(models.Release).where(models.Release.id == release_id)
        )
    ).scalar_one()


def ago(**kwargs) -> datetime.datetime:
    return datetime.datetime.utcnow() - datetime.timedelta(**kwargs)


class TestReleaseState(BaseAsyncTestCase):
    @pytest.mark.parametrize(
        'action, status',
        [
            ('commit', ReleaseStatus.COMPLETED),
            ('revert', ReleaseStatus.SCHEDULED),
            ('revert', ReleaseStatus.REVERTED),
        ],
    )
    async def test_wrong_status_conflicts(
        self,
        async_session: AsyncSession,
        make_release,
        action: str,
        status: ReleaseStatus,
    ):
        release_id = await make_release(status)
        response = await self.make_request(
            'post', f'/api/v1/releases/{release_id}/{action}/'
        )
        assert (
            response.status_code == self.status_codes.HTTP_409_CONFLICT
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.status == status
        assert release.started_at is None

    async def test_release_in_progress_conflicts(
        self,
        async_session: AsyncSession,
        make_release,
    ):
        started_at = ago(minutes=5)
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=started_at,
        )
        for action in ('commit', 'revert'):
            response = await self.make_request(
                'post', f'/api/v1/releases/{release_id}/{action}/'
            )
            assert (
                response.status_code == self.status_codes.HTTP_409_CONFLICT
            ), f'{action}:\n{response.text}'
        response = await self.make_request(
            'put',
            f'/api/v1/releases/{release_id}/',
            json={'plan': {'packages': [], 'repositories': []}},
        )
        assert (
            response.status_code == self.status_codes.HTTP_409_CONFLICT
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.IN_PROGRESS
        assert release.started_at == started_at

    async def test_completed_release_cannot_be_changed(
        self,
        make_release,
    ):
        release_id = await make_release(ReleaseStatus.COMPLETED)
        response = await self.make_request(
            'put',
            f'/api/v1/releases/{release_id}/',
            json={'plan': {'packages': [], 'repositories': []}},
        )
        assert (
            response.status_code == self.status_codes.HTTP_409_CONFLICT
        ), response.text

    @pytest.mark.parametrize('started_at', [None, ago(hours=4)])
    async def test_stale_release_can_be_committed(
        self,
        async_session: AsyncSession,
        make_release,
        started_at,
    ):
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=started_at,
        )
        response = await self.make_request(
            'post', f'/api/v1/releases/{release_id}/commit/'
        )
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.IN_PROGRESS
        assert release.started_at > ago(minutes=1)


class TestReleaseClaim(BaseAsyncTestCase):
    async def test_task_of_older_claim_does_nothing(
        self,
        async_session: AsyncSession,
        make_release,
    ):
        started_at = ago(minutes=1)
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=started_at,
        )
        old_claim = ago(hours=4).isoformat()
        assert (
            await r_crud.commit_release(
                async_session, release_id, ADMIN_USER_ID, old_claim
            )
            == []
        )
        await r_crud.revert_release(
            async_session, release_id, ADMIN_USER_ID, old_claim
        )
        await r_crud.mark_release_failed(
            async_session, release_id, old_claim, 'stopped'
        )
        await async_session.commit()
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.IN_PROGRESS
        assert release.started_at == started_at
        assert 'last_log' not in release.plan

    async def test_stopped_task_fails_its_release(
        self,
        async_session: AsyncSession,
        make_release,
    ):
        started_at = ago(minutes=1)
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=started_at,
        )
        await r_crud.mark_release_failed(
            async_session, release_id, started_at.isoformat(), 'stopped'
        )
        await async_session.commit()
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.FAILED
        assert release.plan['last_log'] == 'stopped'

    async def test_failed_send_frees_the_release(
        self,
        async_session: AsyncSession,
        make_release,
        monkeypatch,
    ):
        def send(*args, **kwargs):
            raise RuntimeError('broker is down')

        monkeypatch.setattr(
            'alws.routers.releases.execute_release_plan.send', send
        )
        release_id = await make_release(ReleaseStatus.SCHEDULED)
        with pytest.raises(RuntimeError):
            await self.make_request(
                'post', f'/api/v1/releases/{release_id}/commit/'
            )
        release = await get_release(async_session, release_id)
        # the release is as it was, so it can be committed again at once
        assert release.status == ReleaseStatus.SCHEDULED
        assert release.started_at is None


class TestReleaseUpdateBuilds(BaseAsyncTestCase):
    """
    A release may only get builds its user can release, as when it is
    created.
    """

    user_id = CUSTOM_USER_ID

    async def test_build_needs_release_right(
        self,
        async_session: AsyncSession,
        make_release,
        regular_build: models.Build,
    ):
        release_id = await make_release(
            ReleaseStatus.SCHEDULED,
            owner_id=CUSTOM_USER_ID,
        )
        response = await self.make_request(
            'put',
            f'/api/v1/releases/{release_id}/',
            json={'builds': [regular_build.id]},
        )
        assert (
            response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.build_ids == []
        assert release.plan == {
            'packages': [],
            'repositories': [],
            'modules': [],
        }



class TestReleaseUpdatePlan(BaseAsyncTestCase):
    @pytest.mark.parametrize(
        'sent_plan',
        [{}, {'last_log': 'x'}, {'errata': []}],
    )
    async def test_plan_without_packages_leaves_the_plan(
        self,
        async_session: AsyncSession,
        make_release,
        sent_plan,
    ):
        release_id = await make_release(ReleaseStatus.SCHEDULED)
        plan = {
            'packages': [],
            'repositories': [{'id': 1, 'name': 'repo', 'arch': 'x86_64'}],
            'modules': [],
            'errata': [],
        }
        await async_session.execute(
            update(models.Release)
            .where(models.Release.id == release_id)
            .values(plan=plan)
        )
        await async_session.commit()
        response = await self.make_request(
            'put',
            f'/api/v1/releases/{release_id}/',
            json={'plan': sent_plan},
        )
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.plan == plan

    async def test_plan_keeps_what_it_leaves_out(
        self,
        async_session: AsyncSession,
        make_release,
        monkeypatch,
    ):
        async def update_release_plan(self, plan, release):
            return plan

        monkeypatch.setattr(
            AlmaLinuxReleasePlanner,
            'update_release_plan',
            update_release_plan,
        )
        release_id = await make_release(ReleaseStatus.SCHEDULED)
        repositories = [{'id': 1, 'name': 'repo', 'arch': 'x86_64'}]
        await async_session.execute(
            update(models.Release)
            .where(models.Release.id == release_id)
            .values(plan={
                'packages': [],
                'repositories': repositories,
                'modules': [],
                'errata': [],
            })
        )
        await async_session.commit()
        response = await self.make_request(
            'put',
            f'/api/v1/releases/{release_id}/',
            json={'plan': {'packages': []}},
        )
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.plan['repositories'] == repositories


class TestReleaseTaskClaim(BaseAsyncTestCase):
    async def test_task_restamps_its_claim(
        self,
        async_session: AsyncSession,
        make_release,
    ):
        # the task waited in the queue for longer than a task may run
        claimed_at = ago(hours=5)
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=claimed_at,
        )
        claim_holder = {}
        await r_crud.commit_release(
            async_session,
            release_id,
            ADMIN_USER_ID,
            claimed_at.isoformat(),
            claim_holder,
        )
        await async_session.commit()
        release = await get_release(async_session, release_id)
        # the plan is empty, so the commit fails, but the release counts
        # from the start of the task
        assert release.status == ReleaseStatus.FAILED
        assert release.started_at > ago(minutes=1)
        assert claim_holder["claim"] == release.started_at.isoformat()

    async def test_stopped_task_fails_release_by_its_new_claim(
        self,
        async_session: AsyncSession,
        make_release,
    ):
        claimed_at = ago(minutes=10)
        started_at = ago(minutes=1)
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=started_at,
        )
        await r_crud.mark_release_failed(
            async_session,
            release_id,
            claimed_at.isoformat(),
            'stopped',
            {'claim': started_at.isoformat()},
        )
        await async_session.commit()
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.FAILED


class TestOldTaskFailure(BaseAsyncTestCase):
    async def test_task_without_claim_fails_only_its_release(
        self,
        async_session: AsyncSession,
        make_release,
    ):
        # a newer task took the release over from a task queued before
        # claims were passed
        release_id = await make_release(
            ReleaseStatus.IN_PROGRESS,
            started_at=ago(minutes=1),
        )
        await r_crud.mark_release_failed(
            async_session,
            release_id,
            None,
            'stopped',
            {'claim': ago(hours=5).isoformat()},
        )
        await async_session.commit()
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.IN_PROGRESS


class TestReleaseLockedByTask(BaseAsyncTestCase):
    @pytest.mark.parametrize('action', ['commit', 'revert', 'update'])
    async def test_release_a_task_holds_conflicts_at_once(
        self,
        async_session: AsyncSession,
        make_release,
        action: str,
    ):
        release_id = await make_release(ReleaseStatus.FAILED)
        # a running task holds the release locked
        await async_session.execute(
            select(models.Release.id)
            .where(models.Release.id == release_id)
            .with_for_update()
        )
        try:
            if action == 'update':
                request = self.make_request(
                    'put',
                    f'/api/v1/releases/{release_id}/',
                    json={'plan': {'packages': [], 'repositories': []}},
                )
            else:
                request = self.make_request(
                    'post', f'/api/v1/releases/{release_id}/{action}/'
                )
            task = asyncio.ensure_future(request)
            # the request must not wait for the lock
            done, _ = await asyncio.wait({task}, timeout=10)
        finally:
            # the request is never cancelled while it waits, or its session
            # would be left holding the lock once it gets it
            await async_session.rollback()
        response = await task
        assert done, 'the request waited for the lock'
        assert (
            response.status_code == self.status_codes.HTTP_409_CONFLICT
        ), response.text
        release = await get_release(async_session, release_id)
        assert release.status == ReleaseStatus.FAILED


@pytest.fixture
async def build_with_artifacts(
    async_session: AsyncSession,
    regular_build: models.Build,
    base_platform: models.Platform,
) -> typing.AsyncIterator[typing.Tuple[int, typing.Dict[int, str]]]:
    """
    Gives the build two tasks with an RPM each, returns the build ID and
    the href of the RPM of each task.
    """
    ref = models.BuildTaskRef(
        url='https://git.almalinux.org/rpms/chan.git',
        git_ref='c8',
        ref_type=4,
    )
    tasks = [
        models.BuildTask(
            build_id=regular_build.id,
            platform_id=base_platform.id,
            ref=ref,
            status=2,
            index=index,
            arch=arch,
            mock_options={},
        )
        for index, arch in enumerate(('x86_64', 'aarch64'))
    ]
    async_session.add_all(tasks)
    await async_session.flush()
    hrefs = {
        task.id: f'/pulp/api/v3/content/rpm/packages/task-{task.id}/'
        for task in tasks
    }
    artifacts = [
        models.BuildTaskArtifact(
            build_task_id=task_id,
            name=f'chan-{task_id}.rpm',
            type='rpm',
            href=href,
        )
        for task_id, href in hrefs.items()
    ]
    async_session.add_all(artifacts)
    await async_session.commit()
    artifact_ids = [artifact.id for artifact in artifacts]
    ref_id = ref.id
    yield regular_build.id, hrefs
    await async_session.execute(
        delete(models.BuildTaskArtifact).where(
            models.BuildTaskArtifact.id.in_(artifact_ids)
        )
    )
    await async_session.execute(
        delete(models.BuildTask).where(
            models.BuildTask.id.in_(list(hrefs))
        )
    )
    await async_session.execute(
        delete(models.BuildTaskRef).where(models.BuildTaskRef.id == ref_id)
    )
    await async_session.commit()


class TestReleaseTasks(BaseAsyncTestCase):
    async def test_new_builds_without_tasks_get_all_their_tasks(
        self,
        async_session: AsyncSession,
        make_release,
        build_with_artifacts,
        monkeypatch,
    ):
        build_id, hrefs = build_with_artifacts
        planned = {}

        async def get_release_plan(self, **kwargs):
            planned.update(kwargs)
            return {'packages': [], 'repositories': [], 'modules': []}

        monkeypatch.setattr(
            AlmaLinuxReleasePlanner,
            'get_release_plan',
            get_release_plan,
        )
        # a release of other tasks
        release_id = await make_release(
            ReleaseStatus.SCHEDULED,
            build_task_ids=[999999],
        )
        response = await self.make_request(
            'put',
            f'/api/v1/releases/{release_id}/',
            json={'builds': [build_id]},
        )
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        release = await get_release(async_session, release_id)
        assert sorted(release.build_task_ids) == sorted(hrefs)
        assert sorted(planned['build_tasks']) == sorted(hrefs)

    async def test_release_finds_its_packages_by_its_tasks(
        self,
        async_session: AsyncSession,
        make_release,
        build_with_artifacts,
    ):
        build_id, hrefs = build_with_artifacts
        first_task, _ = hrefs
        release_id = await make_release(
            ReleaseStatus.COMPLETED,
            build_ids=[build_id],
            build_task_ids=[first_task],
        )
        # a later release of the build is the one the build points to
        await async_session.execute(
            update(models.Build)
            .where(models.Build.id == build_id)
            .values(release_id=None, released=True)
        )
        await async_session.commit()
        release = await get_release(async_session, release_id)
        planner = AlmaLinuxReleasePlanner(async_session)
        own = await planner.get_release_artifact_hrefs(
            release,
            own_tasks_only=True,
        )
        assert own == {hrefs[first_task]}
        assert await planner.get_errata_hrefs_to_reset(
            release, list(hrefs.values())
        ) == [hrefs[first_task]]
