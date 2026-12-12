import logging
from unittest.mock import AsyncMock

import pytest

from alws.crud import repository as repo_crud
from scripts import bootstrap_repositories

pytestmark = pytest.mark.anyio

REPO_INFO = {
    "name": "test-bootstrap-repo",
    "arch": "x86_64",
    "type": "rpm",
    "debug": False,
    "production": True,
    "remote_url": "http://example.com/remote/",
}
REPO_NAME = "test-bootstrap-repo-x86_64"
REPO_HREF = "/pulp/api/v3/repositories/rpm/rpm/test-bootstrap-repo/"
BASE_URL = "http://pulp.example.com/pulp/content/prod/test-bootstrap-repo/"


@pytest.fixture
def created_repository(monkeypatch):
    """Records the repository the bootstrap creates in the database."""
    monkeypatch.setattr(bootstrap_repositories, "REPO_CACHE", {})
    monkeypatch.setattr(
        repo_crud, "search_repository", AsyncMock(return_value=None)
    )
    create_repository = AsyncMock(side_effect=lambda db, payload: payload)
    monkeypatch.setattr(repo_crud, "create_repository", create_repository)
    return create_repository


@pytest.mark.parametrize("has_distro", [False, True])
async def test_production_repository_gets_distribution_url(
    created_repository,
    has_distro,
):
    """
    A Pulp repository without a distribution gets one, and the repository
    is recorded with its base URL either way.
    """
    pulp_client = AsyncMock()
    pulp_client.get_rpm_repository.return_value = {"pulp_href": REPO_HREF}
    pulp_client.get_rpm_distro.return_value = (
        {"base_url": BASE_URL} if has_distro else None
    )
    pulp_client.create_rpm_distro.return_value = BASE_URL

    repository = await bootstrap_repositories.get_repository(
        pulp_client,
        dict(REPO_INFO),
        REPO_NAME,
        True,
        logging.getLogger(__name__),
    )

    pulp_client.get_rpm_distro.assert_awaited_once_with(
        f"{REPO_NAME}-distro"
    )
    if has_distro:
        pulp_client.create_rpm_distro.assert_not_awaited()
    else:
        pulp_client.create_rpm_distro.assert_awaited_once_with(
            REPO_NAME, REPO_HREF, base_path_start="prod"
        )
    assert repository.url == BASE_URL
    assert repository.pulp_href == REPO_HREF
    assert bootstrap_repositories.REPO_CACHE[REPO_NAME] == (
        BASE_URL,
        REPO_HREF,
    )
