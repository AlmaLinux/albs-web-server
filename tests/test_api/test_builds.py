import logging

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.sql.expression import func

from alws import models
from alws.constants import BuildTaskStatus
from alws.crud.build import BUILDS_PER_PAGE
from alws.dramatiq import remove_build_pulp_repos
from alws.models import (
    BinaryRpm,
    Build,
    BuildRepo,
    BuildTask,
    BuildTaskArtifact,
    BuildTaskRef,
    BuildTaskRpmModuleMapping,
    Repository,
    RpmModule,
    SourceRpm,
)
from alws.utils.modularity import IndexWrapper
from alws.utils.pulp_client import PulpClient
from tests.constants import ADMIN_USER_ID, CUSTOM_USER_ID
from tests.mock_classes import BaseAsyncTestCase


class TestBuildsEndpoints(BaseAsyncTestCase):
    @pytest.mark.parametrize("task_ids", [[1, 2, 3], []])
    async def test_ping(self, task_ids):
        response = await self.make_request(
            "post",
            "/api/v1/build_node/ping",
            json={"active_tasks": task_ids},
        )
        message = f"Cannot ping tasks:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message

    async def test_mark_build_as_cancelled(
        self,
        regular_build: Build,
        start_build,
    ):
        response = await self.make_request(
            "patch",
            f"/api/v1/builds/{regular_build.id}/cancel",
        )
        message = f"Cannot cancel build:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        response = await self.make_request(
            "get",
            f"/api/v1/builds/{regular_build.id}/",
        )
        build = response.json()
        cancelled_tasks = [
            task
            for task in build["tasks"]
            if task["status"] == BuildTaskStatus.CANCELLED
            and task["error"] == "Build task cancelled by user"
        ]
        message = "Build doesn't contain cancelled tasks"
        assert cancelled_tasks, message

    async def test_create_modular_build(
        self,
        modular_build_payload,
    ):
        response = await self.make_request(
            "post",
            "/api/v1/builds/",
            json=modular_build_payload,
        )
        message = f"Cannot create modular build:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message

    @pytest.mark.parametrize(
        "mock_options",
        [
            {"definitions": {"foo": '1"""\nimport os\n"""'}},
            {"yum_exclude": ["foo;id"]},
        ],
    )
    async def test_create_build_with_unsafe_mock_options(
        self,
        build_payload,
        mock_options,
    ):
        for payload in (
            {**build_payload, "mock_options": mock_options},
            {
                **build_payload,
                "tasks": [
                    {**task, "mock_options": mock_options}
                    for task in build_payload["tasks"]
                ],
            },
        ):
            response = await self.make_request(
                "post",
                "/api/v1/builds/",
                json=payload,
            )
            assert (
                response.status_code
                == self.status_codes.HTTP_422_UNPROCESSABLE_ENTITY
            ), response.text

    async def test_create_modular_build_with_wrong_payload(
        self,
        nonvalid_modular_build_payload,
    ):
        response = await self.make_request(
            "post",
            "/api/v1/builds/",
            json=nonvalid_modular_build_payload,
        )
        assert response.status_code == self.status_codes.HTTP_400_BAD_REQUEST

    async def test_build_create_without_permissions(
        self,
        modular_build_payload,
    ):
        old_token = self.headers.pop("Authorization", None)
        token = BaseAsyncTestCase.generate_jwt_token(str(CUSTOM_USER_ID))
        response = await self.make_request(
            "post",
            "/api/v1/builds/",
            json=modular_build_payload,
            headers={
                "Authorization": f"Bearer {token}",
            },
        )
        assert response.status_code == self.status_codes.HTTP_403_FORBIDDEN
        self.headers["Authorization"] = old_token

    async def test_get_builds_per_page(
        self,
        regular_build: Build,
        start_build,
    ):
        response = await self.make_request(
            "get",
            "/api/v1/builds/?pageNumber=1",
        )
        message = f"Cannot get builds:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        payload = response.json()
        assert payload["current_page"] == 1
        assert payload["total_builds"] >= 1
        assert len(payload["builds"]) <= 10
        build_ids = [build["id"] for build in payload["builds"]]
        assert regular_build.id in build_ids
        message = "Builds are not sorted by id descending"
        assert build_ids == sorted(build_ids, reverse=True), message
        build = payload["builds"][build_ids.index(regular_build.id)]
        assert build["tasks"], "Build tasks are not loaded"
        assert build["owner"]["id"] == regular_build.owner_id

    async def test_get_builds_per_page_out_of_range(
        self,
        regular_build: Build,
        start_build,
    ):
        response = await self.make_request(
            "get",
            "/api/v1/builds/?pageNumber=1000",
        )
        message = f"Cannot get builds:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        payload = response.json()
        assert payload["builds"] == []
        assert payload["current_page"] == 1000
        message = "An out of range page must not affect the total"
        assert payload["total_builds"] >= 1, message

    @pytest.mark.parametrize(
        "query, expected",
        [
            ("project=chan", True),
            ("project=ch", True),
            ("project=definitely-not-a-project", False),
            # parts of the URL before the repository name
            ("project=rpm", False),
            ("project=rpms", False),
            ("project=git", False),
            ("project=almalinux", False),
            # the name is matched from its beginning
            ("project=han", False),
            ("ref=c8", True),
            ("ref=definitely-not-a-ref", False),
            ("build_task_arch=x86_64", True),
            ("build_task_arch=s390x", False),
            ("released=false", True),
            ("released=true", False),
            ("is_running=true", True),
            ("is_running=false", False),
        ],
    )
    async def test_get_builds_filters(
        self,
        regular_build: Build,
        start_build,
        query: str,
        expected: bool,
    ):
        response = await self.make_request(
            "get",
            f"/api/v1/builds/?pageNumber=1&{query}",
        )
        message = f"Cannot get builds by {query}:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        payload = response.json()
        found = regular_build.id in [
            build["id"] for build in payload["builds"]
        ]
        message = f"Build is {'missing from' if expected else 'in'} {query}"
        assert found is expected, message
        if expected:
            message = f"total_builds does not match the page for {query}"
            assert payload["total_builds"] >= len(payload["builds"]), message

    async def test_get_builds_by_created_by(
        self,
        regular_build: Build,
        start_build,
    ):
        for created_by, expected in ((ADMIN_USER_ID, True), (99999, False)):
            response = await self.make_request(
                "get",
                f"/api/v1/builds/?pageNumber=1&created_by={created_by}",
            )
            message = f"Cannot get builds by {created_by=}:\n{response.text}"
            assert response.status_code == self.status_codes.HTTP_200_OK, (
                message
            )
            payload = response.json()
            found = regular_build.id in [
                build["id"] for build in payload["builds"]
            ]
            assert found is expected, f"Unexpected result for {created_by=}"

    async def test_get_builds_by_platform_id(
        self,
        regular_build: Build,
        start_build,
    ):
        response = await self.make_request(
            "get",
            f"/api/v1/builds/{regular_build.id}/",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK
        platform_id = response.json()["tasks"][0]["platform"]["id"]

        for value, expected in ((platform_id, True), (99999, False)):
            response = await self.make_request(
                "get",
                f"/api/v1/builds/?pageNumber=1&platform_id={value}",
            )
            message = f"Cannot get builds by platform_id={value}"
            assert response.status_code == self.status_codes.HTTP_200_OK, (
                message
            )
            found = regular_build.id in [
                build["id"] for build in response.json()["builds"]
            ]
            assert found is expected, f"Unexpected result for {value=}"

    async def test_get_builds_by_signed(
        self,
        regular_build: Build,
        start_build,
    ):
        for signed, expected in (("false", True), ("true", False)):
            response = await self.make_request(
                "get",
                f"/api/v1/builds/?pageNumber=1&signed={signed}",
            )
            assert response.status_code == self.status_codes.HTTP_200_OK
            found = regular_build.id in [
                build["id"] for build in response.json()["builds"]
            ]
            assert found is expected, f"Unexpected result for {signed=}"

    async def test_get_builds_by_rpm_params(
        self,
        async_session: AsyncSession,
        build_done,
        regular_build: Build,
        monkeypatch,
    ):
        """
        The rpm_* filters resolve package hrefs in the Pulp database and then
        match them against build_artifacts, so the lookup answers with the
        hrefs that are really in the database.
        """
        hrefs = (
            (
                await async_session.execute(
                    select(BuildTaskArtifact.href)
                    .join(
                        BuildTask,
                        BuildTask.id == BuildTaskArtifact.build_task_id,
                    )
                    .where(
                        BuildTask.build_id == regular_build.id,
                        BuildTaskArtifact.type == "rpm",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert hrefs, "The build has no rpm artifacts to match against"

        asked = []

        async def get_rpm_package_hrefs(pulp_db, **params):
            asked.append(params)
            if params.get("name") == "chan":
                return hrefs
            return []

        monkeypatch.setattr(
            "alws.crud.build.get_rpm_package_hrefs", get_rpm_package_hrefs
        )

        for query, expected in (
            ("rpm_name=chan", True),
            ("rpm_name=nosuchpackage", False),
            ("rpm_name=chan&rpm_arch=x86_64&rpm_version=0.0.4", True),
        ):
            asked.clear()
            response = await self.make_request(
                "get",
                f"/api/v1/builds/?pageNumber=1&{query}",
            )
            message = f"Cannot get builds by {query}:\n{response.text}"
            assert response.status_code == self.status_codes.HTTP_200_OK, (
                message
            )
            found = regular_build.id in [
                build["id"] for build in response.json()["builds"]
            ]
            assert found is expected, f"Unexpected result for {query}"
            message = f"Pulp was asked {len(asked)} times for {query}"
            assert len(asked) == 1, message

    async def test_get_builds_does_not_query_pulp_without_rpm_params(
        self,
        regular_build: Build,
        start_build,
        monkeypatch,
    ):
        async def get_rpm_package_hrefs(pulp_db, **params):
            raise AssertionError("Pulp must not be queried without rpm_*")

        monkeypatch.setattr(
            "alws.crud.build.get_rpm_package_hrefs", get_rpm_package_hrefs
        )
        response = await self.make_request(
            "get",
            "/api/v1/builds/?pageNumber=1",
        )
        assert response.status_code == self.status_codes.HTTP_200_OK

    @pytest.mark.parametrize(
        "query",
        [
            "rpm_arch=x86_64",
            "rpm_epoch=0",
            "rpm_version=1.0&rpm_release=1.el9",
            "rpm_name=&rpm_arch=x86_64",
        ],
    )
    async def test_get_builds_rpm_params_require_rpm_name(
        self,
        query: str,
        monkeypatch,
    ):
        async def get_rpm_package_hrefs(pulp_db, **params):
            raise AssertionError("Pulp must not be queried without rpm_name")

        monkeypatch.setattr(
            "alws.crud.build.get_rpm_package_hrefs", get_rpm_package_hrefs
        )
        response = await self.make_request(
            "get",
            f"/api/v1/builds/?pageNumber=1&{query}",
        )
        assert response.status_code == self.status_codes.HTTP_400_BAD_REQUEST
        assert "rpm_name is required" in response.text

    async def test_get_builds_rpm_params_too_many_packages(
        self,
        monkeypatch,
    ):
        monkeypatch.setattr(
            "alws.crud.build.settings.builds_search_max_rpm_packages", 2
        )
        asked = []

        async def get_rpm_package_hrefs(pulp_db, limit=None, **params):
            asked.append(limit)
            return [f"/pulp/api/v3/content/rpm/packages/{i}/" for i in range(3)]

        monkeypatch.setattr(
            "alws.crud.build.get_rpm_package_hrefs", get_rpm_package_hrefs
        )
        response = await self.make_request(
            "get",
            "/api/v1/builds/?pageNumber=1&rpm_name=kernel",
        )
        assert response.status_code == self.status_codes.HTTP_400_BAD_REQUEST
        assert "More than 2 RPM packages match" in response.text
        # one more than the maximum, to know whether there are more
        assert asked == [3]

    async def test_get_builds_page_size(
        self,
        async_session: AsyncSession,
        regular_build: Build,
        start_build,
    ):
        """
        albs-frontend computes its pager as total_builds / 10 (BuildFeed.vue),
        so the page size is part of the API contract and not a free knob.
        """
        template = (
            await async_session.execute(
                select(Build.team_id, BuildTask.platform_id)
                .join(BuildTask, BuildTask.build_id == Build.id)
                .limit(1)
            )
        ).first()
        assert template is not None, "No build task to copy the platform from"
        team_id, platform_id = template

        for number in range(15):
            build = Build(owner_id=ADMIN_USER_ID, team_id=team_id,
                          mock_options={})
            async_session.add(build)
            await async_session.flush()
            task_ref = BuildTaskRef(
                url=f"https://git.almalinux.org/rpms/filler{number}.git",
                git_ref=f"a{number}",
                ref_type=4,
            )
            async_session.add(task_ref)
            await async_session.flush()
            async_session.add(
                BuildTask(
                    build_id=build.id,
                    platform_id=platform_id,
                    ref_id=task_ref.id,
                    status=0,
                    index=0,
                    arch="aarch64",
                    mock_options={},
                )
            )
        await async_session.commit()

        pages = []
        for page_number in (1, 2):
            response = await self.make_request(
                "get",
                f"/api/v1/builds/?pageNumber={page_number}",
            )
            message = f"Cannot get page {page_number}:\n{response.text}"
            assert response.status_code == self.status_codes.HTTP_200_OK, (
                message
            )
            pages.append(response.json())

        assert len(pages[0]["builds"]) == BUILDS_PER_PAGE == 10
        assert len(pages[1]["builds"]) == BUILDS_PER_PAGE == 10
        first, second = (
            [build["id"] for build in page["builds"]] for page in pages
        )
        assert not set(first) & set(second), "Pages overlap"
        message = "Page 2 is not the continuation of page 1"
        assert min(first) > max(second), message
        assert pages[0]["total_builds"] == pages[1]["total_builds"]
        message = "total_builds is smaller than the builds already listed"
        assert pages[0]["total_builds"] >= len(first) + len(second), message

    async def test_build_delete(
        self,
        async_session: AsyncSession,
        create_errata,
        build_done,
        build_for_release,
        pulp_removal_calls,
    ):
        build_id = build_for_release.id
        before = await _build_rows(async_session, build_id)
        assert before["build_artifacts"], "The build has no artifacts"
        await async_session.close()
        response = await self.make_request(
            "delete",
            f"/api/v1/builds/{build_id}/remove",
        )
        assert response.status_code == self.status_codes.HTTP_204_NO_CONTENT
        await _assert_build_removed(async_session, build_id, before)
        sent, deleted = pulp_removal_calls
        message = "Pulp was called while handling the request"
        assert not deleted, message
        assert sent == [before["pulp_repos"]]

    async def test_modular_build_delete(
        self,
        async_session: AsyncSession,
        base_platform,
        base_product,
        modular_build: Build,
        modular_build_done,
        pulp_removal_calls,
    ):
        build_id = modular_build.id
        before = await _build_rows(async_session, build_id)
        assert before["rpm_module_ids"], "The build has no modules"
        await async_session.close()
        response = await self.make_request(
            "delete",
            f"/api/v1/builds/{build_id}/remove",
        )
        message = f"Cannot delete modular build:\n{response.text}"
        assert (
            response.status_code == self.status_codes.HTTP_204_NO_CONTENT
        ), message
        await _assert_build_removed(async_session, build_id, before)
        sent, deleted = pulp_removal_calls
        assert not deleted
        assert sent == [before["pulp_repos"]]

    async def test_build_delete_queue_failure(
        self,
        async_session: AsyncSession,
        monkeypatch,
        caplog,
        regular_build: Build,
        start_build,
    ):
        def send(repos):
            raise ConnectionError("RabbitMQ is down")

        monkeypatch.setattr(remove_build_pulp_repos, "send", send)
        build_id = regular_build.id
        before = await _build_rows(async_session, build_id)
        assert before["pulp_repos"], "The build has no repositories"
        await async_session.close()
        with caplog.at_level(logging.ERROR):
            response = await self.make_request(
                "delete",
                f"/api/v1/builds/{build_id}/remove",
            )
        # The build is deleted already, its repositories are logged
        assert response.status_code == self.status_codes.HTTP_204_NO_CONTENT
        await _assert_build_removed(async_session, build_id, before)
        message = next(
            record.getMessage()
            for record in caplog.records
            if "cannot be queued" in record.getMessage()
        )
        for repo in before["pulp_repos"]:
            assert repo["pulp_href"] in message

    async def test_build_delete_still_referenced(
        self,
        monkeypatch,
        regular_build: Build,
        pulp_removal_calls,
    ):
        async def remove_build_data(*args, **kwargs):
            raise IntegrityError("DELETE", {}, Exception("still referenced"))

        monkeypatch.setattr(
            "alws.crud.build.remove_build_data",
            remove_build_data,
        )
        response = await self.make_request(
            "delete",
            f"/api/v1/builds/{regular_build.id}/remove",
        )
        assert response.status_code == self.status_codes.HTTP_409_CONFLICT
        assert "still referenced" in response.json()["detail"]
        sent, _ = pulp_removal_calls
        assert not sent


@pytest.fixture
def pulp_removal_calls(monkeypatch):
    """
    Record the repositories sent to the Pulp removal actor and any
    deletion in Pulp made while the request is handled
    """
    sent = []
    deleted = []

    def send(repos):
        sent.append(repos)

    async def delete_by_href(self, href, wait_for_result=False):
        deleted.append(href)

    monkeypatch.setattr(remove_build_pulp_repos, "send", send)
    monkeypatch.setattr(PulpClient, "delete_by_href", delete_by_href)
    return sent, deleted


async def _build_rows(session: AsyncSession, build_id: int) -> dict:
    task_ids = (
        (
            await session.execute(
                select(BuildTask.id).where(BuildTask.build_id == build_id)
            )
        )
        .scalars()
        .all()
    )
    repos = (
        await session.execute(
            select(Repository.id, Repository.name, Repository.pulp_href)
            .join(BuildRepo, BuildRepo.c.repository_id == Repository.id)
            .where(BuildRepo.c.build_id == build_id)
        )
    ).all()
    return {
        "task_ids": task_ids,
        "ref_ids": (
            (
                await session.execute(
                    select(BuildTask.ref_id).where(BuildTask.id.in_(task_ids))
                )
            )
            .scalars()
            .all()
        ),
        "build_artifacts": (
            (
                await session.execute(
                    select(BuildTaskArtifact.id).where(
                        BuildTaskArtifact.build_task_id.in_(task_ids)
                    )
                )
            )
            .scalars()
            .all()
        ),
        "rpm_module_ids": (
            (
                await session.execute(
                    select(BuildTaskRpmModuleMapping.c.rpm_module_id).where(
                        BuildTaskRpmModuleMapping.c.build_task_id.in_(task_ids)
                    )
                )
            )
            .scalars()
            .all()
        ),
        "repo_ids": [repo.id for repo in repos],
        "pulp_repos": [
            {"name": repo.name, "pulp_href": repo.pulp_href} for repo in repos
        ],
    }


async def _assert_build_removed(
    session: AsyncSession,
    build_id: int,
    before: dict,
):
    async def count(model, *where):
        return (
            await session.execute(
                select(func.count()).select_from(model).where(*where)
            )
        ).scalar()

    left = {
        "builds": await count(Build, Build.id == build_id),
        "build_tasks": await count(BuildTask, BuildTask.build_id == build_id),
        "build_task_refs": await count(
            BuildTaskRef, BuildTaskRef.id.in_(before["ref_ids"])
        ),
        "build_artifacts": await count(
            BuildTaskArtifact,
            BuildTaskArtifact.id.in_(before["build_artifacts"]),
        ),
        "build_tasks_rpm_modules_mapping": await count(
            BuildTaskRpmModuleMapping,
            BuildTaskRpmModuleMapping.c.build_task_id.in_(before["task_ids"]),
        ),
        "rpm_module": await count(
            RpmModule, RpmModule.id.in_(before["rpm_module_ids"])
        ),
        "build_repo": await count(BuildRepo, BuildRepo.c.build_id == build_id),
        "repositories": await count(
            Repository, Repository.id.in_(before["repo_ids"])
        ),
        "test_tasks": await count(
            models.TestTask,
            models.TestTask.build_task_id.in_(before["task_ids"]),
        ),
        "binary_rpms": await count(BinaryRpm, BinaryRpm.build_id == build_id),
        "source_rpms": await count(SourceRpm, SourceRpm.build_id == build_id),
    }
    assert not any(left.values()), f"Rows of the build are left: {left}"


@pytest.mark.usefixtures(
    "get_multilib_packages_from_pulp",
    "enable_beholder",
    "mock_beholder_call",
)
class TestModularBuilds(BaseAsyncTestCase):
    async def test_multilib_virt(
        self,
        multilib_virt_with_artifacts: str,
        modules_artifacts: dict,
        virt_modular_build: Build,
        get_empty_module_from_pulp_db,
        virt_build_done,
        tmp_path,
    ):
        index_with_artifacts = IndexWrapper.from_template(
            multilib_virt_with_artifacts,
        )

        module_files = [
            tmp_path / f"modules.{module.name}-{module.arch}.yaml"
            for module in index_with_artifacts.iter_modules()
        ]

        for module_file in module_files:
            build_index = IndexWrapper.from_template(module_file.read_text())
            for build_module in build_index.iter_modules():
                module = index_with_artifacts.get_module(
                    build_module.name,
                    build_module.stream,
                )
                assert (
                    build_module.get_rpm_artifacts()
                    == module.get_rpm_artifacts()
                )

        for arch in ["i686", "ppc64le"]:
            for module in index_with_artifacts.iter_modules():
                module_file = tmp_path / f"modules.{module.name}-{arch}.yaml"
                build_index = IndexWrapper.from_template(
                    module_file.read_text()
                )
                for build_module in build_index.iter_modules():
                    artifacts = modules_artifacts[f"{build_module.name}:{arch}"]
                    assert build_module.get_rpm_artifacts() == artifacts

    async def test_multilib_ruby(
        self,
        multilib_ruby_with_artifacts: str,
        modules_artifacts: dict,
        ruby_modular_build: Build,
        get_empty_module_from_pulp_db,
        ruby_build_done,
        tmp_path,
    ):
        index_with_artifacts = IndexWrapper.from_template(
            multilib_ruby_with_artifacts,
        )

        module_files = [
            tmp_path / f"modules.{module.name}-{module.arch}.yaml"
            for module in index_with_artifacts.iter_modules()
        ]

        for module_file in module_files:
            build_index = IndexWrapper.from_template(module_file.read_text())
            for build_module in build_index.iter_modules():
                module = index_with_artifacts.get_module(
                    build_module.name,
                    build_module.stream,
                )
                assert (
                    build_module.get_rpm_artifacts()
                    == module.get_rpm_artifacts()
                )

        for arch in ["i686", "aarch64"]:
            for module in index_with_artifacts.iter_modules():
                module_file = tmp_path / f"modules.{module.name}-{arch}.yaml"
                build_index = IndexWrapper.from_template(
                    module_file.read_text()
                )
                for build_module in build_index.iter_modules():
                    artifacts = modules_artifacts[f"{build_module.name}:{arch}"]
                    assert build_module.get_rpm_artifacts() == artifacts

    async def test_multilib_subversion(
        self,
        multilib_subversion_with_artifacts: str,
        modules_artifacts: dict,
        subversion_modular_build: Build,
        get_empty_module_from_pulp_db,
        subversion_build_done,
        tmp_path,
    ):
        index_with_artifacts = IndexWrapper.from_template(
            multilib_subversion_with_artifacts,
        )

        module_files = [
            tmp_path / f"modules.{module.name}-{module.arch}.yaml"
            for module in index_with_artifacts.iter_modules()
        ]

        for module_file in module_files:
            build_index = IndexWrapper.from_template(module_file.read_text())
            for build_module in build_index.iter_modules():
                module = index_with_artifacts.get_module(
                    build_module.name,
                    build_module.stream,
                )
                assert (
                    build_module.get_rpm_artifacts()
                    == module.get_rpm_artifacts()
                )
        for arch in ["i686", "aarch64"]:
            for module in index_with_artifacts.iter_modules():
                module_file = tmp_path / f"modules.{module.name}-{arch}.yaml"
                build_index = IndexWrapper.from_template(
                    module_file.read_text()
                )
                for build_module in build_index.iter_modules():
                    artifacts = modules_artifacts[f"{build_module.name}:{arch}"]
                    assert build_module.get_rpm_artifacts() == artifacts

    async def test_multilib_llvm(
        self,
        multilib_llvm_with_artifacts: str,
        modules_artifacts: dict,
        llvm_modular_build: Build,
        get_empty_module_from_pulp_db,
        llvm_build_done,
        tmp_path,
    ):
        index_with_artifacts = IndexWrapper.from_template(
            multilib_llvm_with_artifacts,
        )
        module_files = [
            tmp_path / f"modules.{module.name}-{module.arch}.yaml"
            for module in index_with_artifacts.iter_modules()
        ]

        for module_file in module_files:
            build_index = IndexWrapper.from_template(module_file.read_text())
            for build_module in build_index.iter_modules():
                module = index_with_artifacts.get_module(
                    build_module.name,
                    build_module.stream,
                )
                assert (
                    build_module.get_rpm_artifacts()
                    == module.get_rpm_artifacts()
                )

        for module in index_with_artifacts.iter_modules():
            module_file = tmp_path / f"modules.{module.name}-i686.yaml"
            build_index = IndexWrapper.from_template(module_file.read_text())
            for build_module in build_index.iter_modules():
                artifacts = modules_artifacts[f"{build_module.name}:i686"]
                assert build_module.get_rpm_artifacts() == artifacts
