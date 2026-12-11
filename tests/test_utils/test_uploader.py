import uuid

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


def add_to_repo(module_id, repo_id):
    with open_session("pulp") as pulp_db:
        pulp_db.execute(
            text(
                "INSERT INTO core_repositorycontent VALUES "
                "(:id, :content_id, :repo_id, :version_id, NULL)"
            ),
            {
                "id": uuid.uuid4(),
                "content_id": module_id,
                "repo_id": repo_id,
                "version_id": uuid.uuid4(),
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
