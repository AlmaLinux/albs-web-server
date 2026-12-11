from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from tests.mock_classes import BaseAsyncTestCase


class TestSignTasksListing(BaseAsyncTestCase):
    async def test_sign_tasks_require_build_id(self):
        self.headers = {}
        response = await self.make_request("get", "/api/v1/sign-tasks/")
        message = f"Unfiltered sign task list was served:\n{response.text}"
        assert (
            response.status_code
            == self.status_codes.HTTP_422_UNPROCESSABLE_ENTITY
        ), message

    async def test_sign_tasks_of_one_build(
        self,
        async_session: AsyncSession,
        sign_key: models.SignKey,
    ):
        builds = [models.Build(mock_options={}) for _ in range(2)]
        async_session.add_all(builds)
        await async_session.flush()
        tasks = [
            models.SignTask(build_id=build.id, sign_key_id=sign_key.id)
            for build in builds
        ]
        async_session.add_all(tasks)
        await async_session.commit()
        try:
            self.headers = {}
            response = await self.make_request(
                "get",
                f"/api/v1/sign-tasks/?build_id={builds[0].id}",
            )
            message = f"Cannot retrieve sign tasks:\n{response.text}"
            assert (
                response.status_code == self.status_codes.HTTP_200_OK
            ), message
            assert [task["id"] for task in response.json()] == [tasks[0].id]
        finally:
            await async_session.execute(
                delete(models.SignTask).where(
                    models.SignTask.id.in_([task.id for task in tasks])
                )
            )
            await async_session.commit()
