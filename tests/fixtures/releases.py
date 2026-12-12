import pytest

from alws.release_planner import BaseReleasePlanner
from tests.test_utils.pulp_utils import get_rpm_pkg_info


@pytest.fixture
async def get_pulp_packages_info(monkeypatch):
    async def func(*args, **kwargs):
        _, build_rpms, build_tasks, *_ = args
        return [
            get_rpm_pkg_info(rpm.artifact)
            for rpm in build_rpms
            if build_tasks and rpm.artifact.build_task_id in build_tasks
        ]

    monkeypatch.setattr(BaseReleasePlanner, "get_pulp_packages_info", func)


@pytest.fixture
def disable_packages_check_in_prod_repos(monkeypatch):
    def func(*args, **kwargs):
        return []

    monkeypatch.setattr(
        "alws.release_planner.get_rpm_packages_from_repositories",
        func,
    )


@pytest.fixture
async def disable_sign_verify(monkeypatch):
    async def func(*args, **kwargs):
        return True

    monkeypatch.setattr(
        "alws.release_planner.sign_task.verify_signed_build",
        func,
    )


@pytest.fixture(autouse=True)
def mock_get_packages_from_64_bit_repos(monkeypatch):
    def func(*args, **kwargs):
        return []

    monkeypatch.setattr(
        "alws.release_planner.get_rpm_packages_from_repository",
        func,
    )


@pytest.fixture(autouse=True)
def mock_get_content_ids_in_repository(monkeypatch):
    # there's no Pulp database in tests: repositories hold nothing
    def func(*args, **kwargs):
        return set()

    monkeypatch.setattr(
        "alws.release_planner.get_content_ids_in_repository",
        func,
    )


@pytest.fixture
def repositories_hold_release_packages(monkeypatch):
    # the repositories hold whatever is looked for, e.g. once the release
    # was committed
    def func(repo_id, content_ids, *args, **kwargs):
        return set(content_ids)

    monkeypatch.setattr(
        "alws.release_planner.get_content_ids_in_repository",
        func,
    )
