import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi_sqla import open_async_session
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from alws import dramatiq, models
from alws.constants import SignStatus
from alws.crud import sign_task as sign_task_crud
from alws.crud.sign_task import (
    complete_sign_task,
    get_available_sign_task,
)
from alws.routers import sign_task as sign_task_router
from alws.schemas.sign_schema import AvailableSignTask, SignTaskComplete
from tests.constants import ADMIN_USER_ID


@pytest.fixture
async def multi_platform_sign_task(
    async_session: AsyncSession,
    base_platform: models.Platform,
    sign_key: models.SignKey,
):
    second_platform = models.Platform(
        name="Test-Sign-Platform",
        type="rpm",
        distr_type="rhel",
        distr_version="10",
        test_dist_name="test",
        arch_list=["x86_64"],
        data={},
    )
    async_session.add(second_platform)
    await async_session.flush()

    repos = [
        models.Repository(
            name=f"test-sign-repo-{platform.id}-{arch}",
            arch=arch,
            url=f"http://example.com/{platform.id}-{arch}/",
            type="rpm",
            debug=False,
            production=False,
            platform_id=platform.id,
        )
        for platform in (base_platform, second_platform)
        for arch in ("src", "x86_64")
    ]
    build = models.Build(
        owner_id=ADMIN_USER_ID,
        mock_options={},
        repos=repos,
    )
    build_tasks = {}
    for platform in (base_platform, second_platform):
        ref = models.BuildTaskRef(url="http://example.com/test.git")
        async_session.add(ref)
        await async_session.flush()
        build_task = models.BuildTask(
            build=build,
            platform_id=platform.id,
            ref_id=ref.id,
            status=0,
            index=0,
            arch="x86_64",
            mock_options={},
        )
        build_tasks[platform.id] = build_task
        async_session.add(build_task)
    async_session.add(build)
    await async_session.flush()

    source_rpms = []
    binary_rpms = []
    artifacts = []
    for platform in (base_platform, second_platform):
        build_task = build_tasks[platform.id]
        src_artifact = models.BuildTaskArtifact(
            build_task_id=build_task.id,
            name=f"test-package-{platform.id}-1.0-1.src.rpm",
            type="rpm",
            href=f"test-src-href-{platform.id}",
            meta={"sha256": f"{platform.id:064x}"},
        )
        binary_artifact = models.BuildTaskArtifact(
            build_task_id=build_task.id,
            name=f"test-package-{platform.id}-1.0-1.x86_64.rpm",
            type="rpm",
            href=f"test-binary-href-{platform.id}",
            meta={"sha256": f"{platform.id:063x}f"},
        )
        artifacts.extend([src_artifact, binary_artifact])
        async_session.add_all([src_artifact, binary_artifact])
        await async_session.flush()
        source_rpm = models.SourceRpm(
            build_id=build.id,
            artifact_id=src_artifact.id,
        )
        async_session.add(source_rpm)
        await async_session.flush()
        binary_rpm = models.BinaryRpm(
            build_id=build.id,
            artifact_id=binary_artifact.id,
            source_rpm_id=source_rpm.id,
        )
        async_session.add(binary_rpm)
        source_rpms.append(source_rpm)
        binary_rpms.append(binary_rpm)

    sign_task = models.SignTask(
        build_id=build.id,
        sign_key_id=sign_key.id,
        status=SignStatus.IDLE,
    )
    async_session.add(sign_task)
    await async_session.commit()

    yield {
        "sign_key": sign_key,
        "platforms": (base_platform, second_platform),
        "build": build,
        "artifacts": artifacts,
        "sign_task": sign_task,
    }

    repo_ids = [repo.id for repo in repos]
    await async_session.execute(delete(models.BinaryRpm))
    await async_session.execute(delete(models.SourceRpm))
    await async_session.execute(delete(models.BuildTaskArtifact))
    await async_session.execute(delete(models.SignTask))
    await async_session.execute(delete(models.BuildTask))
    await async_session.execute(delete(models.BuildTaskRef))
    await async_session.execute(delete(models.BuildRepo))
    await async_session.execute(
        delete(models.Repository).where(
            models.Repository.id.in_(repo_ids)
        )
    )
    await async_session.execute(
        delete(models.Build).where(models.Build.id == build.id)
    )
    await async_session.execute(
        delete(models.Platform).where(
            models.Platform.id == second_platform.id
        )
    )
    await async_session.commit()


@pytest.fixture
def pulp_checksums(multi_platform_sign_task, monkeypatch):
    """
    Pulp package checksums by href, as get_rpm_packages_info returns them.
    The checksums differ from the ones recorded in the artifact meta.
    """
    checksums = {
        artifact.href: f"{artifact.id:064x}"[::-1]
        for artifact in multi_platform_sign_task["artifacts"]
    }

    def get_rpm_packages_info(artifacts):
        return {
            artifact.href: {"sha256": checksums[artifact.href]}
            for artifact in artifacts
            if artifact.href in checksums
        }

    monkeypatch.setattr(
        "alws.crud.sign_task.get_rpm_packages_info",
        get_rpm_packages_info,
    )
    return checksums


@pytest.mark.anyio
class TestGetAvailableSignTask:
    async def test_payload_contains_platform_info(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
    ):
        sign_key = multi_platform_sign_task["sign_key"]
        platforms = multi_platform_sign_task["platforms"]
        platform_names = {p.id: p.name for p in platforms}

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload, "No sign task payload returned"
        packages = payload["packages"]
        # one source and one binary RPM per platform
        assert len(packages) == 4
        src_platforms = set()
        binary_platforms = set()
        for package in packages:
            assert package["platform_id"] in platform_names
            assert (
                package["platform_name"]
                == platform_names[package["platform_id"]]
            )
            if package["arch"] == "src":
                src_platforms.add(package["platform_id"])
            else:
                binary_platforms.add(package["platform_id"])
        expected_platform_ids = set(platform_names)
        assert src_platforms == expected_platform_ids
        assert binary_platforms == expected_platform_ids

    async def test_payload_contains_package_checksums(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
    ):
        sign_key = multi_platform_sign_task["sign_key"]
        expected = {
            artifact.id: pulp_checksums[artifact.href]
            for artifact in multi_platform_sign_task["artifacts"]
        }

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload, "No sign task payload returned"
        packages = payload["packages"]
        assert {package["id"] for package in packages} == set(expected)
        for package in packages:
            assert package["checksum"] == expected[package["id"]]
            assert package["checksum_type"] == "sha256"
        # the router response model must not drop the checksum
        response = AvailableSignTask(**payload).model_dump()
        for package in response["packages"]:
            assert package["checksum"] == expected[package["id"]]

    async def test_checksum_is_taken_from_pulp_not_from_build_meta(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
    ):
        """
        The href of a noarch artifact is pointed to the package built for
        another architecture after the build, while its meta keeps the
        checksum of the package it was built as. The checksum sent to the
        sign node must be the one of the package the href points to.
        """
        sign_key = multi_platform_sign_task["sign_key"]
        artifacts = multi_platform_sign_task["artifacts"]
        repointed = artifacts[1]
        repointed.href = "test-binary-href-repointed"
        await async_session.commit()
        pulp_sha256 = "a" * 64
        pulp_checksums[repointed.href] = pulp_sha256
        assert repointed.meta["sha256"] != pulp_sha256

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        checksums = {
            package["id"]: package["checksum"]
            for package in payload["packages"]
        }
        assert checksums[repointed.id] == pulp_sha256

    async def test_checksum_is_taken_from_pulp_without_build_meta(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
    ):
        sign_key = multi_platform_sign_task["sign_key"]
        legacy = multi_platform_sign_task["artifacts"][0]
        legacy.meta = None
        await async_session.commit()

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        checksums = {
            package["id"]: package["checksum"]
            for package in payload["packages"]
        }
        assert checksums[legacy.id] == pulp_checksums[legacy.href]

    async def test_task_without_checksum_is_not_handed_out(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
    ):
        sign_key = multi_platform_sign_task["sign_key"]
        sign_task = multi_platform_sign_task["sign_task"]
        missing = multi_platform_sign_task["artifacts"][0]
        del pulp_checksums[missing.href]

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload == {}
        await async_session.refresh(sign_task)
        assert sign_task.status == SignStatus.FAILED
        assert missing.name in sign_task.error_message

    async def test_task_with_package_file_missing_in_pulp_fails(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        """
        A package whose file is gone from Pulp fails its task instead of
        keeping the task, and every task after it, from being handed out.
        """
        sign_key = multi_platform_sign_task["sign_key"]
        sign_task = multi_platform_sign_task["sign_task"]
        artifacts = multi_platform_sign_task["artifacts"]
        for artifact in artifacts:
            artifact.href = (
                f"/pulp/api/v3/content/rpm/packages/{uuid.uuid4()}/"
            )
        await async_session.commit()
        missing = artifacts[0]

        def get_rpm_packages_by_ids(pkg_ids, pkg_fields):
            packages = {}
            for artifact in artifacts:
                content_artifact = SimpleNamespace(
                    artifact=None
                    if artifact is missing
                    else SimpleNamespace(sha256=f"{artifact.id:064x}")
                )
                packages[artifact.href] = SimpleNamespace(
                    pulp_href=artifact.href,
                    name="test-package",
                    epoch="0",
                    version="1.0",
                    release="1",
                    arch="x86_64",
                    rpm_sourcerpm=None,
                    content=SimpleNamespace(
                        core_contentartifact=[content_artifact]
                    ),
                )
            return packages

        monkeypatch.setattr(
            "alws.utils.rpm_package.get_rpm_packages_by_ids",
            get_rpm_packages_by_ids,
        )

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload == {}
        await async_session.refresh(sign_task)
        assert sign_task.status == SignStatus.FAILED
        assert missing.name in sign_task.error_message

    async def test_task_without_build_repository_fails(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
    ):
        sign_key = multi_platform_sign_task["sign_key"]
        sign_task = multi_platform_sign_task["sign_task"]
        build = multi_platform_sign_task["build"]
        await async_session.execute(
            delete(models.BuildRepo).where(
                models.BuildRepo.c.build_id == build.id,
                models.BuildRepo.c.repository_id.in_(
                    select(models.Repository.id).where(
                        models.Repository.arch == "x86_64"
                    )
                ),
            )
        )
        await async_session.commit()
        await async_session.refresh(build, ["repos"])

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload == {}
        await async_session.refresh(sign_task)
        assert sign_task.status == SignStatus.FAILED
        binary = multi_platform_sign_task["artifacts"][1]
        assert binary.name in sign_task.error_message

    @pytest.mark.parametrize(
        "removed, error",
        [
            ((models.BinaryRpm,), "no binary packages"),
            ((models.BinaryRpm, models.SourceRpm), "no source packages"),
        ],
    )
    async def test_task_without_packages_fails(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
        removed,
        error,
    ):
        """
        A task for a build without packages to sign fails instead of
        being left in progress with nothing handed out.
        """
        sign_key = multi_platform_sign_task["sign_key"]
        sign_task = multi_platform_sign_task["sign_task"]
        build = multi_platform_sign_task["build"]
        for model in removed:
            await async_session.execute(
                delete(model).where(model.build_id == build.id)
            )
        await async_session.commit()

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload == {}
        await async_session.refresh(sign_task)
        assert sign_task.status == SignStatus.FAILED
        assert error in sign_task.error_message

    async def test_task_with_artifact_without_href_fails(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        """
        An artifact without an href fails its task instead of keeping the
        task, and every task after it, from being handed out.
        """
        sign_key = multi_platform_sign_task["sign_key"]
        sign_task = multi_platform_sign_task["sign_task"]
        artifacts = multi_platform_sign_task["artifacts"]
        for artifact in artifacts:
            artifact.href = (
                f"/pulp/api/v3/content/rpm/packages/{uuid.uuid4()}/"
            )
        missing = artifacts[0]
        missing.href = ""
        await async_session.commit()

        def get_rpm_packages_by_ids(pkg_ids, pkg_fields):
            return {
                artifact.href: SimpleNamespace(
                    pulp_href=artifact.href,
                    name="test-package",
                    epoch="0",
                    version="1.0",
                    release="1",
                    arch="x86_64",
                    rpm_sourcerpm=None,
                    content=SimpleNamespace(
                        core_contentartifact=[
                            SimpleNamespace(
                                artifact=SimpleNamespace(
                                    sha256=f"{artifact.id:064x}"
                                )
                            )
                        ]
                    ),
                )
                for artifact in artifacts
                if artifact.href
            }

        monkeypatch.setattr(
            "alws.utils.rpm_package.get_rpm_packages_by_ids",
            get_rpm_packages_by_ids,
        )

        payload = await get_available_sign_task(
            async_session, [sign_key.keyid]
        )

        assert payload == {}
        await async_session.refresh(sign_task)
        assert sign_task.status == SignStatus.FAILED
        assert missing.name in sign_task.error_message


async def _sign_build_elsewhere(build_id: int):
    """Another task of the build signs it, in a transaction of its own."""
    async with open_async_session(key="async") as other_db:
        # fails instead of waiting for a lock the report may hold
        await other_db.execute(text("SET LOCAL lock_timeout = '5s'"))
        await other_db.execute(
            update(models.Build)
            .where(models.Build.id == build_id)
            .values(signed=True)
        )


def _signed_packages(artifacts, fingerprint):
    """
    Packages reported as signed, with checksums of their own, which are
    neither the ones handed out nor the ones recorded in the meta.
    """
    return [
        {
            "id": artifact.id,
            "name": artifact.name,
            "arch": "src" if artifact.name.endswith(".src.rpm") else "x86_64",
            "type": "rpm",
            "href": f"/pulp/api/v3/artifacts/{artifact.id}/",
            "fingerprint": fingerprint,
            "sha256": "5" * 32 + f"{artifact.id:032x}",
        }
        for artifact in artifacts
    ]


@pytest.mark.anyio
class TestCompleteSignTask:
    """Completion reports are checked against the task they complete."""

    @pytest.fixture(autouse=True)
    async def task_in_progress(
        self, async_session, multi_platform_sign_task, pulp_checksums
    ):
        """
        The task has been handed out to a sign node, with the Pulp
        checksums of its packages.
        """
        multi_platform_sign_task["sign_task"].status = SignStatus.IN_PROGRESS
        await async_session.commit()

    @staticmethod
    def _pulp_package(file_name: str, **fields) -> SimpleNamespace:
        """A Pulp package with the NEVRA of an RPM file name."""
        nvr, arch, _ = file_name.rsplit(".", 2)
        name, version, release = nvr.rsplit("-", 2)
        return SimpleNamespace(
            name=name, version=version, release=release, arch=arch, **fields
        )

    def _found_in_pulp(self, monkeypatch, packages, file_names=None):
        """
        Signed packages are found in Pulp by their checksums, as the given
        files or else as the files they are reported as.
        """
        file_names = file_names or {}
        by_sha256 = {
            package["sha256"]: self._pulp_package(
                file_names.get(package["name"], package["name"]),
                pulp_href=f"signed-{package['sha256']}",
            )
            for package in packages
        }
        monkeypatch.setattr(
            "alws.crud.sign_task.get_rpm_packages_by_checksums",
            lambda checksums: {
                sha256: by_sha256[sha256]
                for sha256 in checksums
                if sha256 in by_sha256
            },
        )

    async def _assert_task_failed(
        self, async_session, data, status=SignStatus.FAILED
    ):
        async def fresh(model, obj_id):
            result = await async_session.execute(
                select(model)
                .where(model.id == obj_id)
                .execution_options(populate_existing=True)
            )
            return result.scalars().one()

        sign_task = await fresh(models.SignTask, data["sign_task"].id)
        build = await fresh(models.Build, data["build"].id)
        assert sign_task.status == status
        assert sign_task.error_message
        assert not build.signed
        for artifact in data["artifacts"]:
            artifact = await fresh(models.BuildTaskArtifact, artifact.id)
            assert artifact.sign_key_id is None
            assert artifact.href.startswith("test-")

    async def test_wrong_key_fingerprint_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
    ):
        data = multi_platform_sign_task
        assert data["sign_key"].fingerprint != "F" * 40
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=_signed_packages(data["artifacts"], "F" * 40),
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)

    async def test_other_build_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
    ):
        data = multi_platform_sign_task
        other_build = models.Build(owner_id=ADMIN_USER_ID, mock_options={})
        async_session.add(other_build)
        await async_session.commit()
        payload = SignTaskComplete(
            build_id=other_build.id,
            success=True,
            packages=[],
        )
        try:
            await complete_sign_task(data["sign_task"].id, payload)

            await self._assert_task_failed(async_session, data)
            signed = await async_session.scalar(
                select(models.Build.signed).where(
                    models.Build.id == other_build.id
                )
            )
            assert not signed
        finally:
            await async_session.execute(
                delete(models.Build).where(
                    models.Build.id == other_build.id
                )
            )
            await async_session.commit()

    async def test_package_outside_build_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
    ):
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        packages[0]["id"] = max(a.id for a in data["artifacts"]) + 1000
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)

    async def test_complete_report_signs_build(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        self._found_in_pulp(monkeypatch, packages)
        pulp_client = SimpleNamespace(modify_repository=AsyncMock())
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        sign_task = await async_session.scalar(
            select(models.SignTask)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        signed = await async_session.scalar(
            select(models.Build.signed).where(
                models.Build.id == data["build"].id
            )
        )
        assert sign_task.status == SignStatus.COMPLETED
        assert signed
        pulp_client.modify_repository.assert_awaited()

    async def test_checksum_of_other_package_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        """
        A package is found in Pulp by the checksum the sign node reports,
        which must not make the artifact point to another package.
        """
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        self._found_in_pulp(
            monkeypatch,
            packages,
            file_names={packages[1]["name"]: "other-package-2.0-1.x86_64.rpm"},
        )
        pulp_client = SimpleNamespace(modify_repository=AsyncMock())
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)
        pulp_client.modify_repository.assert_not_awaited()

    @pytest.mark.parametrize("found_in_pulp", [True, False])
    async def test_package_handed_out_unchanged_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
        monkeypatch,
        found_in_pulp,
    ):
        """
        A package reported with the checksum it was handed out with is
        the package before signing, even though it is the package of its
        artifact.
        """
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        packages[1]["sha256"] = pulp_checksums[data["artifacts"][1].href]
        self._found_in_pulp(
            monkeypatch,
            packages if found_in_pulp else packages[:1] + packages[2:],
        )

        async def get_rpm_package(href, include_fields=None):
            return vars(
                self._pulp_package(
                    packages[1]["name"], sha256=packages[1]["sha256"]
                )
            )

        pulp_client = SimpleNamespace(
            modify_repository=AsyncMock(),
            create_rpm_package=AsyncMock(return_value="uploaded-href"),
            get_rpm_package=get_rpm_package,
        )
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)
        sign_task = await async_session.scalar(
            select(models.SignTask)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        assert packages[1]["name"] in sign_task.error_message
        pulp_client.create_rpm_package.assert_not_awaited()
        pulp_client.modify_repository.assert_not_awaited()

    @pytest.mark.parametrize("meta_key", ["built_sha256", "sha256"])
    async def test_package_as_built_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        pulp_checksums,
        monkeypatch,
        meta_key,
    ):
        """
        A noarch artifact pointed to the package built for another
        architecture keeps the checksum of the package it was built as,
        which stays in Pulp unsigned with the same file name. A package
        reported with that checksum is the package before signing.
        """
        data = multi_platform_sign_task
        repointed = data["artifacts"][1]
        built_sha256 = "b" * 64
        repointed.meta = {meta_key: built_sha256}
        await async_session.commit()
        assert built_sha256 not in pulp_checksums.values()
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        packages[1]["sha256"] = built_sha256
        self._found_in_pulp(monkeypatch, packages)
        pulp_client = SimpleNamespace(modify_repository=AsyncMock())
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)
        sign_task = await async_session.scalar(
            select(models.SignTask)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        assert packages[1]["name"] in sign_task.error_message
        pulp_client.modify_repository.assert_not_awaited()

    async def test_signed_build_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        """
        A task created before its build was signed by another one is not
        completed, whatever it reports: the packages before signing are
        no longer the ones the artifacts point to.
        """
        data = multi_platform_sign_task
        data["build"].signed = True
        await async_session.commit()
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        self._found_in_pulp(monkeypatch, packages)
        pulp_client = SimpleNamespace(modify_repository=AsyncMock())
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        sign_task = await async_session.scalar(
            select(models.SignTask)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        assert sign_task.status == SignStatus.FAILED
        assert "already signed" in sign_task.error_message
        for artifact in data["artifacts"]:
            artifact = await async_session.scalar(
                select(models.BuildTaskArtifact)
                .where(models.BuildTaskArtifact.id == artifact.id)
                .execution_options(populate_existing=True)
            )
            assert artifact.sign_key_id is None
            assert artifact.href.startswith("test-")
        pulp_client.modify_repository.assert_not_awaited()

    @pytest.mark.parametrize(
        "uploaded_name",
        [None, "other-package-2.0-1.x86_64.rpm"],
    )
    async def test_uploaded_package_is_checked(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
        uploaded_name,
    ):
        """
        A signed package not yet in Pulp is uploaded, and must be the
        package of its artifact.
        """
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        uploaded = packages[1]
        self._found_in_pulp(
            monkeypatch,
            [package for package in packages if package is not uploaded],
        )

        async def get_rpm_package(href, include_fields=None):
            return vars(
                self._pulp_package(
                    uploaded_name or uploaded["name"],
                    sha256=uploaded["sha256"],
                )
            )

        pulp_client = SimpleNamespace(
            modify_repository=AsyncMock(),
            create_rpm_package=AsyncMock(return_value="uploaded-href"),
            get_rpm_package=get_rpm_package,
        )
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        pulp_client.create_rpm_package.assert_awaited_once()
        if uploaded_name:
            await self._assert_task_failed(async_session, data)
            pulp_client.modify_repository.assert_not_awaited()
            return
        status = await async_session.scalar(
            select(models.SignTask.status)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        assert status == SignStatus.COMPLETED
        pulp_client.modify_repository.assert_awaited()

    @pytest.mark.parametrize("left_out", [None, 0, 3])
    async def test_incomplete_report_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        left_out,
    ):
        """
        A sign node reporting success must report every package of the
        task, an empty or partial report does not sign the build.
        """
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        if left_out is None:
            packages = []
        else:
            del packages[left_out]
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)

    async def test_duplicated_package_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
    ):
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        packages.append(dict(packages[0]))
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)

    @pytest.mark.parametrize("field", ["name", "arch"])
    async def test_package_reported_as_other_package_fails_task(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        field,
    ):
        data = multi_platform_sign_task
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        # the binary package of the first platform is reported under the
        # name or arch of its source package
        packages[1][field] = packages[0][field]
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)

    @pytest.mark.parametrize(
        "status",
        [SignStatus.IDLE, SignStatus.COMPLETED, SignStatus.FAILED],
    )
    async def test_task_not_in_progress_is_not_completed(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        status,
    ):
        data = multi_platform_sign_task
        data["sign_task"].status = status
        data["sign_task"].error_message = "Earlier report"
        await async_session.commit()
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=False,
            error_message="Reported again",
        )

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data, status=status)
        error_message = await async_session.scalar(
            select(models.SignTask.error_message).where(
                models.SignTask.id == data["sign_task"].id
            )
        )
        assert error_message == "Earlier report"

    async def test_build_signed_by_another_task_meanwhile(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        """
        Another task of the build signs it after the report found it
        unsigned: the report fails and leaves the artifacts alone.
        """
        data = multi_platform_sign_task
        build_id = data["build"].id
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        self._found_in_pulp(monkeypatch, packages)

        async def signed_by_another_task(*args, **kwargs):
            await _sign_build_elsewhere(build_id)

        pulp_client = SimpleNamespace(
            modify_repository=AsyncMock(side_effect=signed_by_another_task),
        )
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=build_id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        pulp_client.modify_repository.assert_awaited()
        sign_task = await async_session.scalar(
            select(models.SignTask)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        await self._assert_lost_to_another_task(async_session, data)

    async def test_build_signed_by_another_task_during_upload(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        monkeypatch,
    ):
        """
        Another task of the build signs it while the packages of the report
        are processed: the report fails before the build repositories are
        changed.
        """
        data = multi_platform_sign_task
        build_id = data["build"].id
        packages = _signed_packages(
            data["artifacts"], data["sign_key"].fingerprint
        )
        self._found_in_pulp(monkeypatch, packages)
        get_build_repos = sign_task_crud.__dict__["__get_build_repos"]

        async def signed_by_another_task(*args, **kwargs):
            await _sign_build_elsewhere(build_id)
            return await get_build_repos(*args, **kwargs)

        monkeypatch.setitem(
            sign_task_crud.__dict__,
            "__get_build_repos",
            signed_by_another_task,
        )
        pulp_client = SimpleNamespace(modify_repository=AsyncMock())
        monkeypatch.setattr(
            "alws.crud.sign_task.PulpClient", lambda *args: pulp_client
        )
        payload = SignTaskComplete(
            build_id=build_id,
            success=True,
            packages=packages,
        )

        await complete_sign_task(data["sign_task"].id, payload)

        pulp_client.modify_repository.assert_not_awaited()
        await self._assert_lost_to_another_task(async_session, data)

    @staticmethod
    async def _assert_lost_to_another_task(async_session, data):
        build_id = data["build"].id
        sign_task = await async_session.scalar(
            select(models.SignTask)
            .where(models.SignTask.id == data["sign_task"].id)
            .execution_options(populate_existing=True)
        )
        assert sign_task.status == SignStatus.FAILED
        assert sign_task.error_message == f"Build {build_id} is already signed"
        for artifact in data["artifacts"]:
            artifact = await async_session.scalar(
                select(models.BuildTaskArtifact)
                .where(models.BuildTaskArtifact.id == artifact.id)
                .execution_options(populate_existing=True)
            )
            assert artifact.sign_key_id is None
            assert artifact.href.startswith("test-")

    async def test_concurrent_report_waits_for_the_first_one(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
    ):
        """
        A report of a task whose earlier report is still being processed
        waits for it, and is then ignored as the task is no longer in
        progress.
        """
        data = multi_platform_sign_task
        sign_task_id = data["sign_task"].id
        # the earlier report holds the task
        await async_session.execute(
            select(models.SignTask)
            .where(models.SignTask.id == sign_task_id)
            .with_for_update()
        )
        payload = SignTaskComplete(
            build_id=data["build"].id,
            success=False,
            error_message="Second report",
        )
        second_report = asyncio.create_task(
            complete_sign_task(sign_task_id, payload)
        )
        try:
            # wait until the second report is held up by the earlier one
            for _ in range(100):
                async with open_async_session(key="async") as other_db:
                    waiting = await other_db.scalar(
                        text("SELECT count(*) FROM pg_locks WHERE NOT granted")
                    )
                if waiting or second_report.done():
                    break
                await asyncio.sleep(0.05)
            await async_session.execute(
                update(models.SignTask)
                .where(models.SignTask.id == sign_task_id)
                .values(
                    status=SignStatus.COMPLETED,
                    error_message="First report",
                )
            )
            await async_session.commit()
        except BaseException:
            # let the second report go on rather than wait for it forever
            await async_session.rollback()
            raise
        finally:
            await second_report

        await self._assert_task_failed(
            async_session, data, status=SignStatus.COMPLETED
        )
        error_message = await async_session.scalar(
            select(models.SignTask.error_message).where(
                models.SignTask.id == sign_task_id
            )
        )
        assert error_message == "First report"

    async def test_failure_report_without_message_sets_error_message(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
    ):
        data = multi_platform_sign_task
        payload = SignTaskComplete(build_id=data["build"].id, success=False)

        await complete_sign_task(data["sign_task"].id, payload)

        await self._assert_task_failed(async_session, data)

    async def test_unknown_task_is_ignored(
        self,
        multi_platform_sign_task,
    ):
        data = multi_platform_sign_task
        payload = SignTaskComplete(build_id=data["build"].id, success=True)

        assert await complete_sign_task(
            data["sign_task"].id + 1000, payload
        ) is None


@pytest.mark.anyio
class TestSignTaskReport:
    @pytest.fixture
    def sent_reports(self, monkeypatch) -> list:
        sent = []
        monkeypatch.setattr(
            dramatiq.sign_task.complete_sign_task,
            "send",
            lambda *args: sent.append(args),
        )
        return sent

    @staticmethod
    async def _report(sign_task_id: int, build_id: int):
        payload = SignTaskComplete(build_id=build_id, success=True)
        async with open_async_session(key="async") as db:
            return await sign_task_router.complete_sign_task(
                sign_task_id, payload, db=db
            )

    async def test_report_is_queued(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        sent_reports: list,
    ):
        data = multi_platform_sign_task
        sign_task_id = data["sign_task"].id

        response = await self._report(sign_task_id, data["build"].id)

        assert response == {"success": True}
        assert [args[0] for args in sent_reports] == [sign_task_id]
        ts = await async_session.scalar(
            select(models.SignTask.ts)
            .where(models.SignTask.id == sign_task_id)
            .execution_options(populate_existing=True)
        )
        assert ts is not None

    async def test_report_does_not_wait_for_one_being_processed(
        self,
        async_session: AsyncSession,
        multi_platform_sign_task,
        sent_reports: list,
    ):
        """
        A repeated report of a task whose report is being processed is
        answered without waiting for it, and is not processed again.
        """
        data = multi_platform_sign_task
        sign_task_id = data["sign_task"].id
        # the processing of the earlier report holds the task
        await async_session.execute(
            select(models.SignTask)
            .where(models.SignTask.id == sign_task_id)
            .with_for_update()
        )
        report = asyncio.create_task(
            self._report(sign_task_id, data["build"].id)
        )
        # the report may be waiting for the lock, so it is not cancelled:
        # the lock is released first and the report is awaited then
        done, _ = await asyncio.wait({report}, timeout=5)
        # the session has no changes to commit, which keeps its objects
        # loaded, unlike a rollback
        await async_session.commit()
        response = await report

        assert done, "The report waited for the one being processed"
        assert response == {"success": True}
        assert not sent_reports
