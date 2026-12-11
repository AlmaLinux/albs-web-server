import hashlib
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from fastapi_sqla import open_session
from sqlalchemy import text

from alws.errors import UploadError
from alws.utils.modularity import IndexWrapper
from alws.utils.uploader import MetadataUploader

pytestmark = pytest.mark.anyio

MODULE_TEMPLATE = """---
document: modulemd
version: 2
data:
  name: testmodule
  stream: "1"
  version: 8100020230101000000
  context: abcdef12
  arch: x86_64
  summary: Test module
  description: {description}
  license:
    module:
    - MIT
  profiles:
    common:
      rpms:
      - testpackage
    minimal:
      rpms:
      - testpackage
...
"""

DEFAULTS_TEMPLATE = """---
document: modulemd-defaults
version: 1
data:
  module: testmodule
  stream: "1"
  profiles:
    "1": [{profile}]
...
"""

# The test database has no Pulp schema, so create the columns of the
# tables that the upload reads and writes.
PULP_TABLES = (
    "CREATE TABLE core_content (pulp_id uuid PRIMARY KEY, "
    "pulp_last_updated timestamp)",
    "CREATE TABLE core_repository (pulp_id uuid PRIMARY KEY, name text)",
    "CREATE TABLE core_repositorycontent (pulp_id uuid PRIMARY KEY, "
    "content_id uuid, repository_id uuid, version_added_id uuid, "
    "version_removed_id uuid)",
    "CREATE TABLE rpm_modulemd (content_ptr_id uuid PRIMARY KEY, "
    "name text, stream text, version text, context text, arch text, "
    "dependencies jsonb, artifacts jsonb, static_context boolean, "
    "snippet text, description text, profiles jsonb)",
    "CREATE TABLE rpm_modulemddefaults (content_ptr_id uuid PRIMARY KEY, "
    "module text, stream text, profiles jsonb, digest text, snippet text)",
)


def render(description: str):
    index = IndexWrapper.from_template(
        MODULE_TEMPLATE.format(description=description)
    )
    module = next(index.iter_modules())
    return module.render(), module.description


@pytest.fixture
def pulp_module():
    """
    One module in Pulp, contained in the target repository and in a
    repository of another product.
    """
    module_id = uuid.uuid4()
    repo_ids = {"target-repo": uuid.uuid4(), "other-product-repo": uuid.uuid4()}
    snippet, description = render("Original description")
    with open_session("pulp") as pulp_db:
        for statement in PULP_TABLES:
            pulp_db.execute(text(statement))
        pulp_db.execute(
            text("INSERT INTO core_content VALUES (:id, now())"),
            {"id": module_id},
        )
        pulp_db.execute(
            text(
                "INSERT INTO rpm_modulemd VALUES (:id, 'testmodule', '1', "
                "'8100020230101000000', 'abcdef12', 'x86_64', '{}', '{}', "
                "false, :snippet, :description, '{}')"
            ),
            {"id": module_id, "snippet": snippet, "description": description},
        )
        for name, repo_id in repo_ids.items():
            pulp_db.execute(
                text("INSERT INTO core_repository VALUES (:id, :name)"),
                {"id": repo_id, "name": name},
            )
    yield module_id, repo_ids, snippet
    with open_session("pulp") as pulp_db:
        for table in (
            "rpm_modulemddefaults",
            "rpm_modulemd",
            "core_repositorycontent",
            "core_repository",
            "core_content",
        ):
            pulp_db.execute(text(f"DROP TABLE {table}"))


def add_to_repo(module_id, repo_id, removed=False):
    """
    Adds the content to a version of the repository and, if removed is
    set, removes it from a later version.
    """
    with open_session("pulp") as pulp_db:
        pulp_db.execute(
            text(
                "INSERT INTO core_repositorycontent VALUES "
                "(:id, :content_id, :repo_id, :version_id, :removed_id)"
            ),
            {
                "id": uuid.uuid4(),
                "content_id": module_id,
                "repo_id": repo_id,
                "version_id": uuid.uuid4(),
                "removed_id": uuid.uuid4() if removed else None,
            },
        )


def stored_snippet(module_id):
    with open_session("pulp") as pulp_db:
        return pulp_db.execute(
            text(
                "SELECT snippet FROM rpm_modulemd WHERE content_ptr_id = :id"
            ),
            {"id": module_id},
        ).scalar_one()


def repo_href(repo_id):
    return f"/pulp/api/v3/repositories/rpm/rpm/{repo_id}/"


def module_content(description="Original description", profile=None):
    content = MODULE_TEMPLATE.format(description=description)
    if profile:
        content += DEFAULTS_TEMPLATE.format(profile=profile)
    return content


def add_defaults(profile, stream="1"):
    """Stores module defaults in Pulp, as an upload of them would."""
    index = IndexWrapper.from_template(module_content(profile=profile))
    snippet = index.get_module_defaults_as_str("testmodule")
    defaults_id = uuid.uuid4()
    with open_session("pulp") as pulp_db:
        pulp_db.execute(
            text("INSERT INTO core_content VALUES (:id, now())"),
            {"id": defaults_id},
        )
        pulp_db.execute(
            text(
                "INSERT INTO rpm_modulemddefaults VALUES (:id, 'testmodule', "
                ":stream, :profiles, :digest, :snippet)"
            ),
            {
                "id": defaults_id,
                "stream": stream,
                "profiles": f'["{profile}"]',
                "digest": hashlib.sha256(snippet.encode("utf-8")).hexdigest(),
                "snippet": snippet,
            },
        )
    return defaults_id, snippet


def stored_defaults(defaults_id):
    with open_session("pulp") as pulp_db:
        return pulp_db.execute(
            text(
                "SELECT snippet FROM rpm_modulemddefaults "
                "WHERE content_ptr_id = :id"
            ),
            {"id": defaults_id},
        ).scalar_one()


def make_uploader(repo_name="target-repo", can_change_shared_content=False):
    uploader = MetadataUploader(
        None,
        repo_name,
        can_change_shared_content=can_change_shared_content,
    )
    uploader.pulp = AsyncMock()
    return uploader


async def test_module_of_other_repository_is_not_changed(pulp_module):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["other-product-repo"])
    uploader = MetadataUploader(None, "target-repo")

    with pytest.raises(UploadError) as error:
        await uploader.upload_rpm_modules(
            MODULE_TEMPLATE.format(description="Changed description"),
            repo_href=repo_href(repo_ids["target-repo"]),
        )

    assert error.value.status == status.HTTP_409_CONFLICT
    assert "other-product-repo" in error.value.detail
    assert stored_snippet(module_id) == snippet


async def test_dry_run_reports_module_of_other_repository(pulp_module):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["other-product-repo"])
    uploader = MetadataUploader(None, "target-repo")

    with pytest.raises(UploadError):
        await uploader.upload_rpm_modules(
            MODULE_TEMPLATE.format(description="Changed description"),
            dry_run=True,
            repo_href=repo_href(repo_ids["target-repo"]),
        )

    assert stored_snippet(module_id) == snippet


async def test_same_module_of_other_repository_is_reused(pulp_module):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["other-product-repo"])
    uploader = MetadataUploader(None, "target-repo")

    _, module_hrefs, _ = await uploader.upload_rpm_modules(
        MODULE_TEMPLATE.format(description="Original description"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert module_hrefs == [
        f"/pulp/api/v3/content/rpm/modulemds/{module_id}/"
    ]
    assert stored_snippet(module_id) == snippet


async def test_module_of_target_repository_only_is_updated(pulp_module):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    uploader = MetadataUploader(None, "target-repo")
    new_snippet, _ = render("Changed description")

    _, module_hrefs, _ = await uploader.upload_rpm_modules(
        MODULE_TEMPLATE.format(description="Changed description"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert module_hrefs == [
        f"/pulp/api/v3/content/rpm/modulemds/{module_id}/"
    ]
    assert new_snippet != snippet
    assert stored_snippet(module_id) == new_snippet


async def test_dry_run_does_not_change_module_defaults(pulp_module):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("common")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    uploader = make_uploader()

    await uploader.upload_rpm_modules(
        module_content(profile="minimal"),
        dry_run=True,
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert stored_defaults(defaults_id) == defaults_snippet
    assert not uploader.pulp.mock_calls


async def test_dry_run_does_not_create_module_defaults(pulp_module):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    uploader = make_uploader()

    await uploader.upload_rpm_modules(
        module_content(profile="common"),
        dry_run=True,
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert not uploader.pulp.mock_calls


async def test_dry_run_does_not_change_repository(pulp_module, monkeypatch):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    monkeypatch.setattr(
        "alws.utils.uploader."
        "get_removed_rpm_packages_from_latest_repo_version",
        lambda repo_id: [AsyncMock(pulp_href="removed-package-href")],
    )
    uploader = make_uploader()

    await uploader.upload_modules(
        repo_href(repo_ids["target-repo"]),
        module_content(profile="common"),
        dry_run=True,
    )

    assert not uploader.pulp.mock_calls


def defaults_href(defaults_id):
    return f"/pulp/api/v3/content/rpm/modulemd_defaults/{defaults_id}/"


async def test_module_defaults_of_other_repository_are_not_changed(
    pulp_module,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("common")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    add_to_repo(defaults_id, repo_ids["other-product-repo"])
    uploader = make_uploader()

    with pytest.raises(UploadError) as error:
        await uploader.upload_rpm_modules(
            module_content(profile="minimal"),
            repo_href=repo_href(repo_ids["target-repo"]),
        )

    assert error.value.status == status.HTTP_409_CONFLICT
    assert "other-product-repo" in error.value.detail
    assert stored_defaults(defaults_id) == defaults_snippet


async def test_same_module_defaults_of_other_repository_are_reused(
    pulp_module,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("common")
    add_to_repo(defaults_id, repo_ids["other-product-repo"])
    uploader = make_uploader()

    _, _, defaults_hrefs = await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert defaults_hrefs == [defaults_href(defaults_id)]
    assert stored_defaults(defaults_id) == defaults_snippet
    assert not uploader.pulp.mock_calls


async def test_module_defaults_of_other_stream_are_not_changed(pulp_module):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("minimal", stream="2")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    uploader = make_uploader()
    uploader.pulp.create_module_defaults.return_value = "new-defaults-href"

    _, _, defaults_hrefs = await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert defaults_hrefs == ["new-defaults-href"]
    uploader.pulp.create_module_defaults.assert_awaited_once()
    assert stored_defaults(defaults_id) == defaults_snippet


async def test_module_defaults_of_target_repository_only_are_updated(
    pulp_module,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("minimal")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    uploader = make_uploader()

    _, _, defaults_hrefs = await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert defaults_hrefs == [defaults_href(defaults_id)]
    assert stored_defaults(defaults_id) != defaults_snippet
    assert "[common]" in stored_defaults(defaults_id)
    assert not uploader.pulp.mock_calls


async def test_module_removed_from_other_repository_is_updated(pulp_module):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["other-product-repo"], removed=True)
    uploader = make_uploader()
    new_snippet, _ = render("Changed description")

    await uploader.upload_rpm_modules(
        module_content(description="Changed description"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert stored_snippet(module_id) == new_snippet


async def test_module_defaults_removed_from_other_repository_are_updated(
    pulp_module,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("minimal")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    add_to_repo(defaults_id, repo_ids["other-product-repo"], removed=True)
    uploader = make_uploader()

    await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert "[common]" in stored_defaults(defaults_id)


async def test_privileged_upload_changes_module_of_other_repository(
    pulp_module,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["other-product-repo"])
    uploader = make_uploader(can_change_shared_content=True)
    new_snippet, _ = render("Changed description")

    _, module_hrefs, _ = await uploader.upload_rpm_modules(
        module_content(description="Changed description"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert module_hrefs == [
        f"/pulp/api/v3/content/rpm/modulemds/{module_id}/"
    ]
    assert stored_snippet(module_id) == new_snippet


async def test_privileged_upload_changes_module_defaults_of_other_repository(
    pulp_module,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, _ = add_defaults("minimal")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    add_to_repo(defaults_id, repo_ids["other-product-repo"])
    uploader = make_uploader(can_change_shared_content=True)

    _, _, defaults_hrefs = await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert defaults_hrefs == [defaults_href(defaults_id)]
    assert "[common]" in stored_defaults(defaults_id)
