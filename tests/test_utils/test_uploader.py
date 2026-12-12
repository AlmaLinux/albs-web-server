import hashlib
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from fastapi_sqla import open_session
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.errors import UploadError
from alws.utils.modularity import IndexWrapper
from alws.utils.uploader import MetadataUploader
from tests.constants import ADMIN_USER_ID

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


def make_uploader(
    repo_name="target-repo",
    can_change_shared_content=False,
    session=None,
):
    uploader = MetadataUploader(
        session,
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


@pytest.mark.parametrize(
    "other_repo",
    [None, "other-product-repo", "removed-from-other-repo"],
)
@pytest.mark.parametrize("can_change_shared_content", [False, True])
async def test_module_defaults_are_not_changed_in_place(
    pulp_module,
    other_repo,
    can_change_shared_content,
):
    """
    Changed module defaults are created as new content which replaces
    the existing ones in the target repository, whoever uploads them and
    whichever other repositories contain the existing ones.
    """
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, defaults_snippet = add_defaults("minimal")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    if other_repo:
        add_to_repo(
            defaults_id,
            repo_ids["other-product-repo"],
            removed=other_repo == "removed-from-other-repo",
        )
    uploader = make_uploader(
        can_change_shared_content=can_change_shared_content
    )
    uploader.pulp.create_module_defaults.return_value = "new-defaults-href"

    _, _, defaults_hrefs = await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert defaults_hrefs == ["new-defaults-href"]
    name, stream, profiles, snippet = (
        uploader.pulp.create_module_defaults.await_args.args
    )
    assert (name, stream, profiles) == ("testmodule", "1", ["common"])
    assert "[common]" in snippet
    assert stored_defaults(defaults_id) == defaults_snippet
    assert uploader.replaced_defaults_hrefs == [defaults_href(defaults_id)]


async def test_replaced_module_defaults_are_removed_from_repository(
    pulp_module,
    monkeypatch,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, _ = add_defaults("minimal")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    monkeypatch.setattr(
        "alws.utils.uploader."
        "get_removed_rpm_packages_from_latest_repo_version",
        lambda repo_id: [],
    )
    uploader = make_uploader()
    uploader.pulp.create_module_defaults.return_value = "new-defaults-href"
    uploader.pulp.get_repo_modules.return_value = ["old-module-href"]

    await uploader.upload_modules(
        repo_href(repo_ids["target-repo"]),
        module_content(profile="common"),
    )

    uploader.pulp.modify_repository.assert_awaited_once_with(
        repo_href(repo_ids["target-repo"]),
        add=[
            f"/pulp/api/v3/content/rpm/modulemds/{module_id}/",
            "new-defaults-href",
        ],
        remove=["old-module-href", defaults_href(defaults_id)],
    )


async def test_module_defaults_already_in_repository_are_kept(pulp_module):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    defaults_id, _ = add_defaults("common")
    add_to_repo(defaults_id, repo_ids["target-repo"])
    uploader = make_uploader()

    _, _, defaults_hrefs = await uploader.upload_rpm_modules(
        module_content(profile="common"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert defaults_hrefs == [defaults_href(defaults_id)]
    assert uploader.replaced_defaults_hrefs == []
    assert not uploader.pulp.mock_calls


@pytest.fixture
async def build_repos(async_session: AsyncSession, pulp_module):
    """
    The target repository belongs to a product. 'build-repo' and
    'build-debug-repo' are repositories of a build of the product's
    team in the product, 'foreign-build-repo' is a repository of a
    build of another team added to the product and 'other-build-repo'
    is a repository of a build outside it.
    """
    _, repo_ids, _ = pulp_module
    names = (
        "build-repo",
        "build-debug-repo",
        "foreign-build-repo",
        "other-build-repo",
    )
    with open_session("pulp") as pulp_db:
        for name in names:
            repo_ids[name] = uuid.uuid4()
            pulp_db.execute(
                text("INSERT INTO core_repository VALUES (:id, :name)"),
                {"id": repo_ids[name], "name": name},
            )
    repos = {
        name: models.Repository(
            name=name,
            arch="x86_64",
            url=f"http://example.com/{name}/",
            type="rpm",
            debug=name == "build-debug-repo",
            pulp_href=repo_href(repo_ids[name]),
        )
        for name in ("target-repo", *names)
    }
    product_team = models.Team(
        name="uploader-test-team",
        owner_id=ADMIN_USER_ID,
    )
    foreign_team = models.Team(
        name="uploader-test-foreign-team",
        owner_id=ADMIN_USER_ID,
    )
    product_build = models.Build(
        owner_id=ADMIN_USER_ID,
        mock_options={},
        team=product_team,
        repos=[repos["build-repo"], repos["build-debug-repo"]],
    )
    foreign_build = models.Build(
        owner_id=ADMIN_USER_ID,
        mock_options={},
        team=foreign_team,
        repos=[repos["foreign-build-repo"]],
    )
    other_build = models.Build(
        owner_id=ADMIN_USER_ID,
        mock_options={},
        repos=[repos["other-build-repo"]],
    )
    product = models.Product(
        name="uploader-test-product",
        owner_id=ADMIN_USER_ID,
        team=product_team,
        repositories=[repos["target-repo"]],
        builds=[product_build, foreign_build],
    )
    async_session.add_all([product, other_build])
    await async_session.commit()
    yield repos
    build_ids = [product_build.id, foreign_build.id, other_build.id]
    team_ids = [product_team.id, foreign_team.id]
    await async_session.execute(
        delete(models.ProductBuilds).where(
            models.ProductBuilds.c.product_id == product.id
        )
    )
    await async_session.execute(
        delete(models.ProductRepositories).where(
            models.ProductRepositories.c.product_id == product.id
        )
    )
    await async_session.execute(
        delete(models.BuildRepo).where(
            models.BuildRepo.c.build_id.in_(build_ids)
        )
    )
    await async_session.execute(
        delete(models.Product).where(models.Product.id == product.id)
    )
    await async_session.execute(
        delete(models.Build).where(models.Build.id.in_(build_ids))
    )
    await async_session.execute(
        delete(models.Team).where(models.Team.id.in_(team_ids))
    )
    await async_session.execute(
        delete(models.Repository).where(
            models.Repository.id.in_([repo.id for repo in repos.values()])
        )
    )
    await async_session.commit()


async def test_module_of_product_build_repository_is_updated(
    async_session: AsyncSession,
    pulp_module,
    build_repos,
):
    """
    A module released to a product is also in the build repository it
    was released from, which does not keep its owner from fixing it.
    """
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["build-repo"])
    uploader = make_uploader(session=async_session)
    new_snippet, _ = render("Changed description")

    await uploader.upload_rpm_modules(
        module_content(description="Changed description"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert stored_snippet(module_id) == new_snippet


async def test_module_of_own_build_repositories_is_updated(
    async_session: AsyncSession,
    pulp_module,
    build_repos,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["build-repo"])
    add_to_repo(module_id, repo_ids["build-debug-repo"])
    uploader = make_uploader("build-repo", session=async_session)
    new_snippet, _ = render("Changed description")

    await uploader.upload_rpm_modules(
        module_content(description="Changed description"),
        repo_href=repo_href(repo_ids["build-repo"]),
    )

    assert stored_snippet(module_id) == new_snippet


@pytest.mark.parametrize(
    "other_repos",
    [
        ("other-build-repo",),
        ("build-repo", "other-product-repo"),
        # a build of another team added to the product is not one of
        # the product's own
        ("foreign-build-repo",),
        ("build-repo", "foreign-build-repo"),
    ],
)
async def test_module_of_unrelated_repository_is_not_changed(
    async_session: AsyncSession,
    pulp_module,
    build_repos,
    other_repos,
):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    for name in other_repos:
        add_to_repo(module_id, repo_ids[name])
    uploader = make_uploader(session=async_session)

    with pytest.raises(UploadError) as error:
        await uploader.upload_rpm_modules(
            module_content(description="Changed description"),
            repo_href=repo_href(repo_ids["target-repo"]),
        )

    assert error.value.status == status.HTTP_409_CONFLICT
    # only the repository that keeps the change from being made is named
    assert f"({other_repos[-1]})" in error.value.detail
    assert stored_snippet(module_id) == snippet


async def test_module_of_product_repository_is_not_changed_from_build(
    async_session: AsyncSession,
    pulp_module,
    build_repos,
):
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["build-repo"])
    add_to_repo(module_id, repo_ids["target-repo"])
    uploader = make_uploader("build-repo", session=async_session)

    with pytest.raises(UploadError) as error:
        await uploader.upload_rpm_modules(
            module_content(description="Changed description"),
            repo_href=repo_href(repo_ids["build-repo"]),
        )

    assert error.value.status == status.HTTP_409_CONFLICT
    assert stored_snippet(module_id) == snippet


async def test_privileged_upload_publishes_repositories_sharing_module(
    pulp_module,
    monkeypatch,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["other-product-repo"])
    monkeypatch.setattr(
        "alws.utils.uploader."
        "get_removed_rpm_packages_from_latest_repo_version",
        lambda repo_id: [],
    )
    uploader = make_uploader(can_change_shared_content=True)
    uploader.pulp.get_repo_modules.return_value = []

    await uploader.upload_modules(
        repo_href(repo_ids["target-repo"]),
        module_content(description="Changed description"),
    )

    published = [
        call.args[0]
        for call in uploader.pulp.create_rpm_publication.await_args_list
    ]
    assert sorted(published) == sorted([
        repo_href(repo_ids["target-repo"]),
        repo_href(repo_ids["other-product-repo"]),
    ])


async def test_module_change_publishes_build_repository_sharing_module(
    async_session: AsyncSession,
    pulp_module,
    build_repos,
    monkeypatch,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["build-repo"])
    monkeypatch.setattr(
        "alws.utils.uploader."
        "get_removed_rpm_packages_from_latest_repo_version",
        lambda repo_id: [],
    )
    uploader = make_uploader(session=async_session)
    uploader.pulp.get_repo_modules.return_value = []

    await uploader.upload_modules(
        repo_href(repo_ids["target-repo"]),
        module_content(description="Changed description"),
    )

    published = [
        call.args[0]
        for call in uploader.pulp.create_rpm_publication.await_args_list
    ]
    assert sorted(published) == sorted([
        repo_href(repo_ids["target-repo"]),
        repo_href(repo_ids["build-repo"]),
    ])


async def test_unchanged_module_does_not_publish_other_repositories(
    pulp_module,
    monkeypatch,
):
    module_id, repo_ids, _ = pulp_module
    add_to_repo(module_id, repo_ids["target-repo"])
    add_to_repo(module_id, repo_ids["other-product-repo"])
    monkeypatch.setattr(
        "alws.utils.uploader."
        "get_removed_rpm_packages_from_latest_repo_version",
        lambda repo_id: [],
    )
    uploader = make_uploader(can_change_shared_content=True)
    uploader.pulp.get_repo_modules.return_value = []

    await uploader.upload_modules(
        repo_href(repo_ids["target-repo"]),
        module_content(),
    )

    uploader.pulp.create_rpm_publication.assert_awaited_once_with(
        repo_href(repo_ids["target-repo"])
    )


async def test_new_module_is_added_to_product_repository(
    async_session: AsyncSession,
    pulp_module,
    monkeypatch,
):
    """
    A new module uploaded to a repository other than a build repository
    is added to it and published, without a record of it in the build
    system, which only keeps the modules of build tasks.
    """
    _, repo_ids, _ = pulp_module
    monkeypatch.setattr(
        "alws.utils.uploader."
        "get_removed_rpm_packages_from_latest_repo_version",
        lambda repo_id: [],
    )
    uploader = make_uploader(session=async_session)
    new_module_href = f"/pulp/api/v3/content/rpm/modulemds/{uuid.uuid4()}/"
    uploader.pulp.create_module.return_value = new_module_href
    uploader.pulp.get_repo_modules.return_value = ["old-module-href"]

    await uploader.upload_modules(
        repo_href(repo_ids["target-repo"]),
        module_content().replace("abcdef12", "fedcba21"),
    )

    uploader.pulp.create_module.assert_awaited_once()
    uploader.pulp.modify_repository.assert_awaited_once_with(
        repo_href(repo_ids["target-repo"]),
        add=[new_module_href],
        remove=["old-module-href"],
    )
    uploader.pulp.create_rpm_publication.assert_awaited_once_with(
        repo_href(repo_ids["target-repo"])
    )
    db_modules = (
        await async_session.execute(
            select(models.RpmModule).where(
                models.RpmModule.pulp_href == new_module_href
            )
        )
    ).scalars().all()
    assert db_modules == []


def add_module(description, module_id=None):
    """
    Stores another module in Pulp with the same name, stream, version,
    context and arch as the one of the pulp_module fixture.
    """
    module_id = module_id or uuid.uuid4()
    snippet, description = render(description)
    with open_session("pulp") as pulp_db:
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
    return module_id


async def test_module_of_target_repository_is_preferred(pulp_module):
    """
    Of several modules in Pulp with the same name, stream, version,
    context and arch, the one in the target repository is taken.
    """
    module_id, repo_ids, snippet = pulp_module
    add_to_repo(module_id, repo_ids["other-product-repo"])
    target_module_id = add_module("Changed description")
    add_to_repo(target_module_id, repo_ids["target-repo"])
    uploader = make_uploader()

    _, module_hrefs, _ = await uploader.upload_rpm_modules(
        module_content(description="Changed description"),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert module_hrefs == [
        f"/pulp/api/v3/content/rpm/modulemds/{target_module_id}/"
    ]
    assert stored_snippet(module_id) == snippet
    assert not uploader.pulp.mock_calls


async def test_module_outside_target_repository_is_chosen_by_id(pulp_module):
    module_id, repo_ids, _ = pulp_module
    # stored in another order than the one of their IDs
    other_ids = [uuid.UUID(int=number) for number in (3, 1, 2)]
    for other_id in other_ids:
        add_module("Original description", module_id=other_id)
    for other_id in (module_id, *other_ids):
        add_to_repo(other_id, repo_ids["other-product-repo"])
    uploader = make_uploader()

    _, module_hrefs, _ = await uploader.upload_rpm_modules(
        module_content(),
        repo_href=repo_href(repo_ids["target-repo"]),
    )

    assert module_hrefs == [
        f"/pulp/api/v3/content/rpm/modulemds/{uuid.UUID(int=1)}/"
    ]
