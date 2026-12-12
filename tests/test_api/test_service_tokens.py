import datetime
import typing
import uuid

import httpx
import jwt
from fastapi_sqla import open_async_session
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.app import app
from alws.auth.service_tokens import (
    issue_service_token,
    revoke_service_token,
)
from alws.config import settings
from alws.constants import GenKeyStatus, SignStatus
from alws.crud import sign_task as sign_task_crud
from alws.dependencies import get_async_db_key
from alws.utils import jwt_utils
from tests.constants import ADMIN_USER_ID
from tests.mock_classes import BaseAsyncTestCase


async def call(
    method: str,
    endpoint: str,
    token: str,
    json: typing.Any = None,
) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url='http://localhost:8080',
    ) as client:
        return await client.request(
            method,
            endpoint,
            json=json,
            headers={'Authorization': f'Bearer {token}'},
        )


async def new_token(session: AsyncSession, name: str) -> typing.Tuple[str, str]:
    user = await session.get(models.User, ADMIN_USER_ID)
    token = await issue_service_token(session, user, name, 3600)
    await session.commit()
    claims = jwt.decode(token, options={'verify_signature': False})
    return token, claims['jti']


class TestServiceTokens(BaseAsyncTestCase):
    async def test_revoked_token_is_refused(self, async_session: AsyncSession):
        token, token_id = await new_token(async_session, 'node-revoked')
        ping = {'active_tasks': []}
        response = await call('post', '/api/v1/build_node/ping', token, ping)
        assert response.status_code == 200, response.text

        await revoke_service_token(async_session, token_id)
        await async_session.commit()
        response = await call('post', '/api/v1/build_node/ping', token, ping)
        assert response.status_code == 401, response.text

    async def test_unknown_token_id_is_refused(self):
        token = jwt_utils.generate_JWT_token(
            str(ADMIN_USER_ID), settings.jwt_secret, 'HS256'
        )
        data = jwt.decode(token, options={'verify_signature': False})
        data['jti'] = str(uuid.uuid4())
        forged = jwt.encode(data, settings.jwt_secret, algorithm='HS256')
        response = await call(
            'post',
            '/api/v1/build_node/ping',
            forged,
            {'active_tasks': []},
        )
        assert response.status_code == 401, response.text

    async def test_token_without_id_refused_when_required(
        self,
        monkeypatch,
        async_session: AsyncSession,
    ):
        monkeypatch.setattr(settings, 'service_token_required', True)
        ping = {'active_tasks': []}
        response = await call(
            'post', '/api/v1/build_node/ping', self.token, ping
        )
        assert response.status_code == 403, response.text
        token, _ = await new_token(async_session, 'node-required')
        response = await call('post', '/api/v1/build_node/ping', token, ping)
        assert response.status_code == 200, response.text

    async def test_build_task_completed_only_by_its_node(
        self,
        async_session: AsyncSession,
        start_build,
    ):
        token_a, token_a_id = await new_token(async_session, 'node-a')
        token_b, _ = await new_token(async_session, 'node-b')
        response = await call(
            'post',
            '/api/v1/build_node/get_task',
            token_a,
            {'supported_arches': ['src', 'x86_64', 'i686', 'aarch64']},
        )
        assert response.status_code == 200, response.text
        task_id = response.json()['id']
        claimed_by = (
            await async_session.execute(
                select(models.BuildTask.claimed_by).where(
                    models.BuildTask.id == task_id
                )
            )
        ).scalar_one()
        assert claimed_by == token_a_id

        payload = {
            'task_id': task_id,
            'status': 'failed',
            'artifacts': [],
            'stats': {},
        }
        for token in (token_b, self.token):
            response = await call(
                'post', '/api/v1/build_node/build_done', token, payload
            )
            assert response.status_code == 403, response.text
        response = await call(
            'post', '/api/v1/build_node/build_done', token_a, payload
        )
        assert response.status_code == 200, response.text

    async def test_task_taken_without_token_id_stays_open(
        self,
        async_session: AsyncSession,
        start_build,
    ):
        # Tasks handed out before the nodes got their own tokens
        task = (
            (await async_session.execute(select(models.BuildTask)))
            .scalars()
            .first()
        )
        assert task.claimed_by is None
        response = await call(
            'post',
            '/api/v1/build_node/build_done',
            self.token,
            {
                'task_id': task.id,
                'status': 'failed',
                'artifacts': [],
                'stats': {},
            },
        )
        assert response.status_code == 200, response.text

    async def test_sign_task_completed_only_by_its_node(
        self,
        async_session: AsyncSession,
        regular_build: models.Build,
        sign_key: models.SignKey,
    ):
        token_a, token_a_id = await new_token(async_session, 'sign-a')
        token_b, _ = await new_token(async_session, 'sign-b')
        task = models.SignTask(
            build_id=regular_build.id,
            sign_key_id=sign_key.id,
            status=SignStatus.IN_PROGRESS,
            claimed_by=token_a_id,
        )
        async_session.add(task)
        await async_session.commit()
        payload = {'build_id': regular_build.id, 'success': False}
        endpoint = f'/api/v1/sign-tasks/{task.id}/complete/'
        try:
            response = await call('post', endpoint, token_b, payload)
            assert response.status_code == 403, response.text
            response = await call('post', endpoint, token_a, payload)
            assert response.status_code == 200, response.text
        finally:
            await async_session.execute(
                delete(models.SignTask).where(models.SignTask.id == task.id)
            )
            await async_session.commit()

    async def test_test_task_result_only_from_its_node(
        self,
        async_session: AsyncSession,
        build_done,
    ):
        token_a, token_a_id = await new_token(async_session, 'alts-a')
        token_b, _ = await new_token(async_session, 'alts-b')
        response = await call('get', '/api/v1/tests/get_test_tasks/', token_a)
        assert response.status_code == 200, response.text
        task_id = response.json()[0]['bs_task_id']
        claimed_by = (
            await async_session.execute(
                select(models.TestTask.claimed_by).where(
                    models.TestTask.id == task_id
                )
            )
        ).scalar_one()
        assert claimed_by == token_a_id

        payload = {'api_version': '1', 'result': {}}
        endpoint = f'/api/v1/tests/{task_id}/result/'
        response = await call('post', endpoint, token_b, payload)
        assert response.status_code == 403, response.text
        response = await call('post', endpoint, token_a, payload)
        assert response.status_code == 200, response.text

    async def test_ping_keeps_alive_only_own_tasks(
        self,
        async_session: AsyncSession,
        start_build,
    ):
        _, token_a_id = await new_token(async_session, 'ping-a')
        token_b, _ = await new_token(async_session, 'ping-b')
        task_id = (
            await async_session.execute(select(models.BuildTask.id).limit(1))
        ).scalar_one()
        await async_session.execute(
            update(models.BuildTask)
            .where(models.BuildTask.id == task_id)
            .values(claimed_by=token_a_id, ts=None)
        )
        await async_session.commit()
        response = await call(
            'post',
            '/api/v1/build_node/ping',
            token_b,
            {'active_tasks': [task_id]},
        )
        assert response.status_code == 200, response.text
        ts = (
            await async_session.execute(
                select(models.BuildTask.ts).where(
                    models.BuildTask.id == task_id
                )
            )
        ).scalar_one()
        assert ts is None

    async def test_gen_key_task_completed_only_by_its_node(
        self,
        monkeypatch,
        async_session: AsyncSession,
        user_product: models.Product,
    ):
        async def sign_key_repo(*args, **kwargs):
            return 'sign-key-repo', 'http://pulp/sign-key-repo/', '/repo/'

        async def get_files(*args, **kwargs):
            return [{'relative_path': 'key.asc'}]

        monkeypatch.setattr(
            'alws.crud.sign_task.create_product_sign_key_repo',
            sign_key_repo,
        )
        monkeypatch.setattr(
            'alws.crud.sign_task.PulpClient.get_files',
            get_files,
        )
        token_a, token_a_id = await new_token(async_session, 'gen-key-a')
        token_b, _ = await new_token(async_session, 'gen-key-b')
        task = models.GenKeyTask(
            product_id=user_product.id,
            status=GenKeyStatus.IN_PROGRESS,
            claimed_by=token_a_id,
        )
        async_session.add(task)
        await async_session.commit()
        keyid = uuid.uuid4().hex[:16].upper()
        payload = {
            'success': True,
            'sign_key_href': '/artifacts/key/',
            'key_name': 'gen-key-test',
            'key_id': keyid,
            'fingerprint': keyid * 2,
            'file_name': 'key.asc',
        }
        endpoint = f'/api/v1/sign-tasks/community/{task.id}/complete/'
        try:
            for token in (token_b, self.token):
                response = await call('post', endpoint, token, payload)
                assert response.status_code == 403, response.text
            response = await call('post', endpoint, token_a, payload)
            assert response.status_code == 200, response.text
            assert response.json()['keyid'] == keyid
            await async_session.refresh(task)
            assert task.status == GenKeyStatus.COMPLETED
        finally:
            sign_keys = (
                await async_session.execute(
                    select(models.SignKey).where(models.SignKey.keyid == keyid)
                )
            ).scalars()
            for sign_key in sign_keys:
                await async_session.delete(sign_key)
            await async_session.execute(
                delete(models.GenKeyTask).where(
                    models.GenKeyTask.id == task.id
                )
            )
            await async_session.commit()

    async def test_gen_key_task_handed_out_once(
        self,
        async_session: AsyncSession,
        user_product: models.Product,
    ):
        token_a, token_a_id = await new_token(async_session, 'gen-key-c')
        token_b, token_b_id = await new_token(async_session, 'gen-key-d')
        tasks = [
            models.GenKeyTask(
                product_id=user_product.id,
                status=GenKeyStatus.IDLE,
            )
            for _ in range(2)
        ]
        async_session.add_all(tasks)
        await async_session.commit()
        endpoint = '/api/v1/sign-tasks/community/get_gen_sign_key_task/'
        try:
            taken = {}
            for token, token_id in (
                (token_a, token_a_id),
                (token_b, token_b_id),
            ):
                response = await call('post', endpoint, token)
                assert response.status_code == 200, response.text
                task_id = response.json()['id']
                assert task_id not in taken
                taken[task_id] = token_id
            for task_id, token_id in taken.items():
                claimed_by = (
                    await async_session.execute(
                        select(models.GenKeyTask.claimed_by).where(
                            models.GenKeyTask.id == task_id
                        )
                    )
                ).scalar_one()
                assert claimed_by == token_id
        finally:
            await async_session.execute(
                delete(models.GenKeyTask).where(
                    models.GenKeyTask.id.in_([task.id for task in tasks])
                )
            )
            await async_session.commit()

    async def test_gen_key_task_locked_by_another_node_is_skipped(
        self,
        async_session: AsyncSession,
        user_product: models.Product,
    ):
        token, _ = await new_token(async_session, 'gen-key-e')
        tasks = [
            models.GenKeyTask(
                product_id=user_product.id,
                status=GenKeyStatus.IDLE,
            )
            for _ in range(2)
        ]
        async_session.add_all(tasks)
        await async_session.commit()
        endpoint = '/api/v1/sign-tasks/community/get_gen_sign_key_task/'
        try:
            # Another node is in the middle of taking the first idle task
            async with open_async_session(get_async_db_key()) as other:
                locked_id = (
                    await other.execute(
                        select(models.GenKeyTask.id)
                        .where(models.GenKeyTask.status == GenKeyStatus.IDLE)
                        .order_by(models.GenKeyTask.id.asc())
                        .with_for_update()
                        .limit(1)
                    )
                ).scalar_one()
                response = await call('post', endpoint, token)
                assert response.status_code == 200, response.text
                assert response.json()['id'] != locked_id
                await other.rollback()
        finally:
            await async_session.execute(
                delete(models.GenKeyTask).where(
                    models.GenKeyTask.id.in_([task.id for task in tasks])
                )
            )
            await async_session.commit()


class TestStaleSignTasks(BaseAsyncTestCase):
    """
    Sign nodes don't ping their tasks: a sign or key generation task taken
    and never completed has to be handed out again after a while.
    """

    async def test_stale_sign_task_is_requeued(
        self,
        async_session: AsyncSession,
        regular_build: models.Build,
        sign_key: models.SignKey,
    ):
        now = datetime.datetime.utcnow()
        timeout = datetime.timedelta(minutes=settings.sign_task_timeout_minutes)
        old = now - timeout - datetime.timedelta(minutes=1)
        # name: (ts, taken_at)
        times = {
            'stale': (old, old),
            'running': (now - timeout + datetime.timedelta(minutes=5),) * 2,
            'untimed': (None, None),
            # Taken before taken_at was recorded, with the ts set when its
            # result was reported: handing it out again would sign it twice
            'taken_before': (old, None),
        }
        tasks = {
            name: models.SignTask(
                build_id=regular_build.id,
                sign_key_id=sign_key.id,
                status=SignStatus.IN_PROGRESS,
                claimed_by=f'gone-{name}',
                ts=ts,
                taken_at=taken_at,
            )
            for name, (ts, taken_at) in times.items()
        }
        async_session.add_all(tasks.values())
        await async_session.commit()
        claimer = f'sign-node-{uuid.uuid4()}'
        try:
            await sign_task_crud.get_available_sign_task(
                async_session, [sign_key.keyid], claimed_by=claimer
            )
            await async_session.commit()
            async_session.expire_all()
            for name, task in tasks.items():
                await async_session.refresh(task)
            stale = tasks['stale']
            # Back in the queue and no longer bound to the token that took
            # it: either still waiting, or taken again by the caller
            assert stale.claimed_by in (None, claimer)
            if stale.claimed_by is None:
                assert stale.status == SignStatus.IDLE
                assert stale.taken_at is None
            for name in ('running', 'untimed', 'taken_before'):
                assert tasks[name].status == SignStatus.IN_PROGRESS, name
                assert tasks[name].claimed_by == f'gone-{name}', name
            claimed_ts, claimed_taken_at = (
                await async_session.execute(
                    select(models.SignTask.ts, models.SignTask.taken_at).where(
                        models.SignTask.claimed_by == claimer
                    )
                )
            ).one()
            assert claimed_ts >= now
            assert claimed_taken_at == claimed_ts
        finally:
            await async_session.execute(
                delete(models.SignTask).where(
                    models.SignTask.id.in_([t.id for t in tasks.values()])
                )
            )
            await async_session.execute(
                update(models.SignTask)
                .where(models.SignTask.claimed_by == claimer)
                .values(
                    status=SignStatus.IDLE,
                    claimed_by=None,
                    ts=None,
                    taken_at=None,
                )
            )
            await async_session.commit()

    async def test_stale_gen_key_task_is_handed_out_again(
        self,
        async_session: AsyncSession,
        user_product: models.Product,
    ):
        token_a, token_a_id = await new_token(async_session, 'gen-key-stale-a')
        token_b, token_b_id = await new_token(async_session, 'gen-key-stale-b')
        timeout = datetime.timedelta(
            minutes=settings.gen_key_task_timeout_minutes
        )
        task = models.GenKeyTask(
            product_id=user_product.id,
            status=GenKeyStatus.IN_PROGRESS,
            claimed_by=token_a_id,
            ts=(
                datetime.datetime.utcnow()
                - timeout
                - datetime.timedelta(minutes=1)
            ),
        )
        # Taken before ts was recorded for key generation tasks
        taken_before = models.GenKeyTask(
            product_id=user_product.id,
            status=GenKeyStatus.IN_PROGRESS,
        )
        # Park the tasks other tests left waiting, such as the one created
        # with the product, so that the poll below can only get this one
        waiting = (
            (
                await async_session.execute(
                    select(models.GenKeyTask.id).where(
                        models.GenKeyTask.status == GenKeyStatus.IDLE
                    )
                )
            )
            .scalars()
            .all()
        )
        await async_session.execute(
            update(models.GenKeyTask)
            .where(models.GenKeyTask.id.in_(waiting))
            .values(status=GenKeyStatus.FAILED)
        )
        async_session.add_all([task, taken_before])
        await async_session.commit()
        endpoint = '/api/v1/sign-tasks/community/get_gen_sign_key_task/'
        try:
            response = await call('post', endpoint, token_b)
            assert response.status_code == 200, response.text
            assert response.json().get('id') == task.id
            await async_session.refresh(task)
            assert task.status == GenKeyStatus.IN_PROGRESS
            assert task.claimed_by == token_b_id
            await async_session.refresh(taken_before)
            assert taken_before.status == GenKeyStatus.IN_PROGRESS
            assert taken_before.ts is None
            # Taken again just now: not handed out a third time
            response = await call('post', endpoint, token_a)
            assert response.status_code == 200, response.text
            assert response.json() == {}
            # The node that took it first can't complete it any more
            response = await call(
                'post',
                f'/api/v1/sign-tasks/community/{task.id}/complete/',
                token_a,
                {'success': False, 'error_message': 'late'},
            )
            assert response.status_code == 403, response.text
        finally:
            await async_session.execute(
                delete(models.GenKeyTask).where(
                    models.GenKeyTask.id.in_([task.id, taken_before.id])
                )
            )
            await async_session.execute(
                update(models.GenKeyTask)
                .where(models.GenKeyTask.id.in_(waiting))
                .values(status=GenKeyStatus.IDLE)
            )
            await async_session.commit()
