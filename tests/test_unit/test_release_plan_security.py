"""
The release plan is sent by the client, so committing or reverting a release
must not take from it what is released, where to, or where Pulp credentials
are sent.
"""

import asyncio
import copy
import uuid
from types import SimpleNamespace

import pytest

from alws.constants import ReleaseStatus
from alws.errors import EmptyReleasePlan, MissingRepository, ReleaseLogicError
from alws.release_planner import (
    AlmaLinuxReleasePlanner,
    CommunityReleasePlanner,
)

pytestmark = pytest.mark.anyio

BUILD_HREF = f"/pulp/api/v3/content/rpm/packages/{uuid.uuid4()}/"
SRC_HREF = f"/pulp/api/v3/content/rpm/packages/{uuid.uuid4()}/"
FOREIGN_HREF = f"/pulp/api/v3/content/rpm/packages/{uuid.uuid4()}/"
MODULE_TEMPLATE = (
    "---\ndocument: modulemd\nversion: 2\ndata:\n  name: perl\n"
    "  stream: \"5.30\"\n  version: 8060020220503123456\n"
    "  context: deadbeef\n  arch: x86_64\n  summary: perl\n"
    "  description: perl\n  license:\n    module:\n    - MIT\n...\n"
)
MODULE_KEY = ("perl", "5.30", "8060020220503123456", "deadbeef", "x86_64")


def make_repo(repo_id, name, arch="x86_64", debug=False, production=True):
    return SimpleNamespace(
        id=repo_id,
        name=name,
        arch=arch,
        debug=debug,
        production=production,
        type="rpm",
        url=f"http://pulp/pulp/content/prod/{name}-{arch}/",
        pulp_href=f"/pulp/api/v3/repositories/rpm/rpm/{uuid.uuid4()}/",
    )


def package_info(href=BUILD_HREF, name="chan", arch="x86_64"):
    return {
        "name": name,
        "epoch": "0",
        "version": "1.0",
        "release": "1.el8",
        "arch": arch,
        "sha256": f"sha-of-{name}",
        "build_id": 1,
        "artifact_href": href,
        "cas_hash": None,
        "full_name": f"{name}-1.0-1.el8.{arch}.rpm",
        "source": "chan-1.0-1.el8.src.rpm",
    }


def plan_package(href=BUILD_HREF, repos=(), **overrides):
    package = package_info(href)
    package.update(force=False, force_not_notarized=False, href_from_repo=None)
    package.update(overrides)
    return {
        "package": package,
        "repositories": list(repos),
        "repo_arch_location": ["x86_64"],
    }


def repo_dict(repo):
    return {
        "id": repo.id,
        "name": repo.name,
        "arch": repo.arch,
        "debug": repo.debug,
        "url": repo.url,
    }


class FakePulp:
    def __init__(self):
        self.added = {}
        self.removed = {}
        self.modules_yaml_urls = []
        self.module_queries = []
        # modules.yaml of the production repositories
        self.modules_yaml = None
        self.failing_repos = set()
        self.timing_out_repos = set()
        self.failing_publications = set()
        self.published = []

    async def modify_repository(self, repo_href, add=None, remove=None):
        if repo_href in self.failing_repos:
            raise ConnectionError(f"cannot modify {repo_href}")
        if add:
            self.added.setdefault(repo_href, []).extend(add)
        if remove:
            self.removed.setdefault(repo_href, []).extend(remove)
        if repo_href in self.timing_out_repos:
            # the change is done, but the client stopped waiting for it
            raise asyncio.TimeoutError()

    async def create_rpm_publication(self, repo_href):
        if repo_href in self.failing_publications:
            raise ConnectionError(f"cannot publish {repo_href}")
        self.published.append(repo_href)
        return {}

    async def get_repo_modules_yaml(self, url):
        self.modules_yaml_urls.append(url)
        return self.modules_yaml

    async def get_modules(self, **kwargs):
        self.module_queries.append(kwargs)
        return [{"pulp_href": "/pulp/api/v3/content/rpm/modulemds/1/"}]


class FakeDB:
    async def execute(self, *args, **kwargs):
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: []),
        )


@pytest.fixture
def prod_repos():
    return {
        "appstream": make_repo(1, "almalinux-8-appstream"),
        "baseos": make_repo(2, "almalinux-8-baseos"),
        "appstream_debug": make_repo(
            3, "almalinux-8-appstream-debuginfo", debug=True
        ),
    }


@pytest.fixture
def release(prod_repos):
    platform = SimpleNamespace(
        id=1,
        name="AlmaLinux-8",
        repos=list(prod_repos.values()),
        copy_priority_arches=["x86_64"],
    )
    return SimpleNamespace(
        id=42,
        build_ids=[1],
        build_task_ids=[10],
        platform=platform,
        product=SimpleNamespace(name="AlmaLinux", repositories=[], builds=[]),
        plan={
            "packages": [
                plan_package(repos=[repo_dict(prod_repos["appstream"])]),
            ],
            "repositories": [repo_dict(repo) for repo in prod_repos.values()],
            "modules": [],
        },
    )


@pytest.fixture
def no_prod_packages(monkeypatch):
    monkeypatch.setattr(
        "alws.release_planner.get_rpm_packages_from_repositories",
        lambda **kwargs: [],
    )


@pytest.fixture
def signed_builds(monkeypatch):
    async def verify(*args, **kwargs):
        return True

    monkeypatch.setattr(
        "alws.release_planner.sign_task.verify_signed_build",
        verify,
    )


def make_planner(planner_class, user=None, db=None):
    planner = planner_class(db=db)
    planner.pulp_client = FakePulp()
    planner.codenotary_enabled = False
    planner._release_user = user

    async def get_release_packages_info(release):
        return {
            BUILD_HREF: package_info(BUILD_HREF),
            SRC_HREF: package_info(SRC_HREF, arch="src"),
        }

    async def get_release_module_keys(release):
        return {MODULE_KEY}

    # the modules of the modules.yaml of the build repositories
    planner.repo_module_keys = set()

    async def get_release_repo_module_keys(release):
        return set(planner.repo_module_keys)

    planner.get_release_repo_module_keys = get_release_repo_module_keys

    async def get_release_artifact_hrefs(release, own_tasks_only=False):
        return {BUILD_HREF, SRC_HREF}

    # the hrefs in the production repositories before the commit
    planner.present_hrefs = {}

    async def get_hrefs_in_repository(repo_href, hrefs):
        present = planner.present_hrefs.get(repo_href, set()) | set(
            planner.pulp_client.added.get(repo_href, ())
        )
        return present & set(hrefs)

    planner.get_release_packages_info = get_release_packages_info
    planner.get_release_module_keys = get_release_module_keys
    planner.get_release_artifact_hrefs = get_release_artifact_hrefs
    planner.get_hrefs_in_repository = get_hrefs_in_repository
    return planner


@pytest.fixture
def almalinux_planner(no_prod_packages, signed_builds):
    return make_planner(AlmaLinuxReleasePlanner)


async def test_package_info_is_taken_from_the_database(
    almalinux_planner,
    release,
    prod_repos,
):
    package = release.plan["packages"][0]["package"]
    package.update(
        name="evil",
        sha256="forged",
        href_from_repo=FOREIGN_HREF,
        full_name="evil-1-1.x86_64.rpm",
    )
    await almalinux_planner.execute_release_plan(release)
    package = release.plan["packages"][0]["package"]
    assert package["name"] == "chan"
    assert package["sha256"] == "sha-of-chan"
    assert package["href_from_repo"] is None
    assert almalinux_planner.pulp_client.added == {
        prod_repos["appstream"].pulp_href: [BUILD_HREF],
    }


async def test_package_of_another_build_is_not_released(
    almalinux_planner,
    release,
    prod_repos,
):
    release.plan["packages"].append(
        plan_package(FOREIGN_HREF, repos=[repo_dict(prod_repos["baseos"])]),
    )
    with pytest.raises(ReleaseLogicError, match="not a package of the release"):
        await almalinux_planner.execute_release_plan(release)
    assert almalinux_planner.pulp_client.added == {}


@pytest.mark.parametrize(
    "repository",
    [
        # a repository of another platform with an existing name
        {"id": 999, "name": "almalinux-9-appstream", "arch": "x86_64"},
        {"id": 999, "name": "almalinux-8-appstream", "arch": "riscv64"},
        {"id": 999, "name": "some-product-repo", "arch": "x86_64"},
    ],
)
async def test_package_is_released_only_to_platform_repos(
    almalinux_planner,
    release,
    repository,
):
    release.plan["packages"][0]["repositories"] = [repository]
    with pytest.raises(MissingRepository):
        await almalinux_planner.execute_release_plan(release)
    assert almalinux_planner.pulp_client.added == {}


async def test_repository_is_resolved_from_the_database(
    almalinux_planner,
    release,
    prod_repos,
):
    # the plan id and URL of a repository are not trusted
    repository = repo_dict(prod_repos["baseos"])
    repository.update(id=prod_repos["appstream"].id, url="http://evil/")
    release.plan["packages"][0]["repositories"] = [repository]
    await almalinux_planner.execute_release_plan(release)
    assert almalinux_planner.pulp_client.added == {
        prod_repos["baseos"].pulp_href: [BUILD_HREF],
    }


async def test_release_without_builds_is_not_executed(
    almalinux_planner,
    release,
):
    release.build_ids = []
    with pytest.raises(EmptyReleasePlan):
        await almalinux_planner.execute_release_plan(release)
    assert almalinux_planner.pulp_client.added == {}


def make_notarizing_planner(is_superuser: bool, authenticated: bool):
    planner = make_planner(
        AlmaLinuxReleasePlanner,
        user=SimpleNamespace(is_superuser=is_superuser),
    )
    planner.codenotary_enabled = True

    async def authenticate_package(checksum):
        return checksum, authenticated

    planner.authenticate_package = authenticate_package
    return planner


@pytest.mark.parametrize(
    "is_superuser, released",
    [(False, False), (True, True)],
)
async def test_force_not_notarized_needs_superuser(
    no_prod_packages,
    signed_builds,
    release,
    is_superuser,
    released,
):
    planner = make_notarizing_planner(is_superuser, authenticated=False)
    release.plan["packages"][0]["package"]["force_not_notarized"] = True
    if released:
        await planner.execute_release_plan(release)
        assert planner.pulp_client.added
    else:
        # the user is told why the flag doesn't help
        with pytest.raises(ReleaseLogicError, match="only a superuser"):
            await planner.execute_release_plan(release)
        assert planner.pulp_client.added == {}
    # the choice of the user is kept in the plan
    assert release.plan["packages"][0]["package"]["force_not_notarized"]


async def test_force_not_notarized_of_notarized_package_is_harmless(
    no_prod_packages,
    signed_builds,
    release,
):
    # the frontend can set the flag for all packages at once
    planner = make_notarizing_planner(is_superuser=False, authenticated=True)
    release.plan["packages"][0]["package"]["force_not_notarized"] = True
    await planner.execute_release_plan(release)
    assert planner.pulp_client.added


async def test_not_notarized_package_is_not_released(
    no_prod_packages,
    signed_builds,
    release,
):
    planner = make_notarizing_planner(is_superuser=True, authenticated=False)
    with pytest.raises(ReleaseLogicError, match="not authenticated by CAS"):
        await planner.execute_release_plan(release)
    assert planner.pulp_client.added == {}


def plan_module(repository, **overrides):
    fields = ("name", "stream", "version", "context", "arch")
    module = dict(zip(fields, MODULE_KEY))
    module["template"] = MODULE_TEMPLATE
    module.update(overrides)
    return {"module": module, "repositories": [repository]}


async def test_module_repo_url_is_taken_from_the_database(
    almalinux_planner,
    release,
    prod_repos,
):
    repository = repo_dict(prod_repos["appstream"])
    repository["url"] = "http://evil.example.com/steal/"
    # the version may lose its precision in the frontend
    release.plan["modules"] = [
        plan_module(repository, version="8060020220503123000"),
    ]
    await almalinux_planner.execute_release_plan(release)
    pulp = almalinux_planner.pulp_client
    assert pulp.modules_yaml_urls == [prod_repos["appstream"].url]
    assert [query["version"] for query in pulp.module_queries] == [
        MODULE_KEY[2],
    ]


@pytest.mark.parametrize(
    "overrides",
    [{"name": "evil"}, {"stream": "6"}, {"arch": "aarch64"}],
)
async def test_module_of_another_build_is_not_released(
    almalinux_planner,
    release,
    prod_repos,
    overrides,
):
    release.plan["modules"] = [
        plan_module(repo_dict(prod_repos["appstream"]), **overrides),
    ]
    with pytest.raises(ReleaseLogicError, match="not a module of the release"):
        await almalinux_planner.execute_release_plan(release)
    pulp = almalinux_planner.pulp_client
    assert pulp.modules_yaml_urls == []
    assert pulp.added == {}


@pytest.fixture
def community_release(release):
    product_repos = [
        make_repo(11, "user-product-almalinux-8-x86_64-dr"),
        make_repo(12, "user-product-almalinux-8-debug-x86_64-dr", debug=True),
    ]
    release.product = SimpleNamespace(
        name="user-product",
        repositories=product_repos,
        builds=[],
    )
    mapping = CommunityReleasePlanner.get_production_repositories_mapping(
        release.product,
        platform_name="almalinux-8",
    )
    release.plan = {
        "packages": [plan_package(repos=[mapping[("x86_64", False)]])],
        "repositories": list(mapping.values()),
        "modules": [],
    }
    return release


async def test_community_module_repo_url_is_taken_from_the_database(
    community_release,
):
    planner = make_planner(CommunityReleasePlanner, db=FakeDB())
    repository = dict(community_release.plan["repositories"][0])
    repository["url"] = "http://evil.example.com/steal/"
    community_release.plan["modules"] = [plan_module(repository)]
    await planner.execute_release_plan(community_release)
    product_repo = community_release.product.repositories[0]
    assert planner.pulp_client.modules_yaml_urls == [product_repo.url]
    assert planner.pulp_client.added[product_repo.pulp_href][0] == BUILD_HREF


async def test_community_package_of_another_build_is_not_released(
    community_release,
):
    planner = make_planner(CommunityReleasePlanner, db=FakeDB())
    community_release.plan["packages"][0]["package"]["artifact_href"] = (
        FOREIGN_HREF
    )
    with pytest.raises(ReleaseLogicError):
        await planner.execute_release_plan(community_release)
    assert planner.pulp_client.added == {}


async def test_revert_removes_only_release_packages_from_platform_repos(
    release,
    prod_repos,
):
    planner = make_planner(AlmaLinuxReleasePlanner)
    foreign_repo = {"id": 999, "name": "other", "arch": "x86_64"}
    release.plan["packages"] = [
        plan_package(
            repos=[repo_dict(prod_repos["appstream"]), foreign_repo],
        ),
        plan_package(FOREIGN_HREF, repos=[repo_dict(prod_repos["baseos"])]),
    ]
    # the repositories hold the packages
    planner.present_hrefs = {
        prod_repos["appstream"].pulp_href: {BUILD_HREF},
        prod_repos["baseos"].pulp_href: {FOREIGN_HREF},
    }
    removed_hrefs, repo_ids = await planner.remove_packages_from_repositories(
        release,
    )
    assert removed_hrefs == [BUILD_HREF]
    assert repo_ids == [prod_repos["appstream"].id]
    assert planner.pulp_client.removed == {
        prod_repos["appstream"].pulp_href: [BUILD_HREF],
    }



async def test_revert_leaves_package_the_plan_found_in_a_repository(
    release,
    prod_repos,
):
    # href_from_repo is a package the commit found in the repository, or
    # one an update of the plan names: it isn't the release's to remove
    planner = make_planner(AlmaLinuxReleasePlanner)
    baseos = prod_repos["baseos"]
    release.plan["packages"] = [
        plan_package(repos=[repo_dict(baseos)], href_from_repo=FOREIGN_HREF),
    ]
    planner.present_hrefs = {baseos.pulp_href: {BUILD_HREF, FOREIGN_HREF}}
    await planner.remove_packages_from_repositories(release)
    assert planner.pulp_client.removed == {baseos.pulp_href: [BUILD_HREF]}


async def test_community_revert_leaves_package_the_plan_found(
    community_release,
):
    planner = make_planner(CommunityReleasePlanner, db=FakeDB())
    package = community_release.plan["packages"][0]["package"]
    package["href_from_repo"] = FOREIGN_HREF
    repo_href = community_release.product.repositories[0].pulp_href
    planner.present_hrefs = {repo_href: {BUILD_HREF, FOREIGN_HREF}}
    await planner.remove_packages_from_repositories(community_release)
    assert planner.pulp_client.removed == {repo_href: [BUILD_HREF]}


async def test_community_revert_removes_only_from_product_repos(
    community_release,
    prod_repos,
):
    planner = make_planner(CommunityReleasePlanner)
    product_repo = community_release.product.repositories[0]
    community_release.plan["packages"][0]["repositories"].append(
        repo_dict(prod_repos["baseos"]),
    )
    # the repositories hold the package
    planner.present_hrefs = {
        product_repo.pulp_href: {BUILD_HREF},
        prod_repos["baseos"].pulp_href: {BUILD_HREF},
    }
    await planner.remove_packages_from_repositories(community_release)
    assert planner.pulp_client.removed == {
        product_repo.pulp_href: [BUILD_HREF],
    }


async def test_revert_of_plan_without_release_packages_does_nothing(release):
    planner = make_planner(AlmaLinuxReleasePlanner)
    release.plan = copy.deepcopy(release.plan)
    release.plan["packages"][0]["package"]["artifact_href"] = FOREIGN_HREF
    assert await planner.remove_packages_from_repositories(release) == ([], [])
    assert planner.pulp_client.removed == {}


async def test_commit_and_revert_find_the_same_repository(
    no_prod_packages,
    signed_builds,
    release,
    prod_repos,
):
    # the plan id of a repository disagrees with its name, the package is
    # released to the repository named and removed from the same one
    repository = repo_dict(prod_repos["appstream"])
    repository["id"] = prod_repos["baseos"].id
    release.plan["packages"][0]["repositories"] = [repository]
    planner = make_planner(AlmaLinuxReleasePlanner)
    await planner.execute_release_plan(release)
    await planner.remove_packages_from_repositories(release)
    appstream_href = prod_repos["appstream"].pulp_href
    assert planner.pulp_client.added == {appstream_href: [BUILD_HREF]}
    assert planner.pulp_client.removed == {appstream_href: [BUILD_HREF]}


async def test_community_commit_and_revert_find_the_same_repository(
    community_release,
):
    planner = make_planner(CommunityReleasePlanner, db=FakeDB())
    debug_repo = community_release.product.repositories[1]
    repository = community_release.plan["packages"][0]["repositories"][0]
    # the id of another product repository with the arch and the debug
    # flag of the x86_64 one
    community_release.plan["packages"][0]["repositories"] = [
        dict(repository, id=debug_repo.id),
    ]
    await planner.execute_release_plan(community_release)
    await planner.remove_packages_from_repositories(community_release)
    repo_href = community_release.product.repositories[0].pulp_href
    assert planner.pulp_client.added == {repo_href: [BUILD_HREF]}
    assert planner.pulp_client.removed == {repo_href: [BUILD_HREF]}


def module_template(version: str) -> str:
    return MODULE_TEMPLATE.replace(MODULE_KEY[2], version)


@pytest.mark.parametrize(
    "plan_version, repo_version, released",
    [
        # the plan template pretends to be the module already in the repo
        ("8060020220503000000", "8060020220503000000", True),
        # the plan template differs, the module of the build is in the repo
        ("8060020220503000000", MODULE_KEY[2], False),
    ],
)
async def test_module_presence_is_checked_by_database_module(
    almalinux_planner,
    release,
    prod_repos,
    plan_version,
    repo_version,
    released,
):
    pulp = almalinux_planner.pulp_client
    pulp.modules_yaml = module_template(repo_version)
    release.plan["modules"] = [
        plan_module(
            repo_dict(prod_repos["appstream"]),
            template=module_template(plan_version),
        ),
    ]
    messages = await almalinux_planner.execute_release_plan(release)
    assert bool(pulp.module_queries) is released, messages
    assert any("already in" in message for message in messages) is not released


async def test_community_repos_with_unset_debug_flag(community_release):
    # old repositories have debug NULL in the database
    for repo in community_release.product.repositories:
        if not repo.debug:
            repo.debug = None
    for repository in community_release.plan["packages"][0]["repositories"]:
        repository["debug"] = None
    planner = make_planner(CommunityReleasePlanner, db=FakeDB())
    await planner.execute_release_plan(community_release)
    await planner.remove_packages_from_repositories(community_release)
    repo_href = community_release.product.repositories[0].pulp_href
    assert planner.pulp_client.added == {repo_href: [BUILD_HREF]}
    assert planner.pulp_client.removed == {repo_href: [BUILD_HREF]}


def release_to_two_repos(release, prod_repos, present=(BUILD_HREF,)):
    """
    The release plan puts the package in AppStream and BaseOS, which hold
    the hrefs given.
    """
    release.plan["packages"] = [
        plan_package(
            repos=[
                repo_dict(prod_repos["appstream"]),
                repo_dict(prod_repos["baseos"]),
            ],
        ),
    ]
    return {
        prod_repos["appstream"].pulp_href: set(present),
        prod_repos["baseos"].pulp_href: set(present),
    }


async def test_revert_removes_only_packages_of_its_own_tasks(
    release,
):
    planner = make_planner(AlmaLinuxReleasePlanner)

    async def get_release_artifact_hrefs(release, own_tasks_only=False):
        # the package is of a task of the build the release doesn't have
        return set() if own_tasks_only else {BUILD_HREF, SRC_HREF}

    planner.get_release_artifact_hrefs = get_release_artifact_hrefs
    await planner.remove_packages_from_repositories(release)
    assert planner.pulp_client.removed == {}


async def test_failed_removal_names_the_changed_repositories(
    release,
    prod_repos,
):
    planner = make_planner(AlmaLinuxReleasePlanner)
    appstream_href = prod_repos["appstream"].pulp_href
    baseos_href = prod_repos["baseos"].pulp_href
    planner.present_hrefs = release_to_two_repos(release, prod_repos)
    planner.pulp_client.failing_repos = {baseos_href}
    with pytest.raises(ReleaseLogicError) as error:
        await planner.remove_packages_from_repositories(release)
    message = str(error.value)
    assert "removed from these repositories: almalinux-8-appstream" in message
    assert "not from these ones: almalinux-8-baseos" in message
    # the changed repository is published
    assert planner.pulp_client.published == [appstream_href]


async def test_community_revert_of_failed_commit_keeps_product_builds(
    community_release,
):
    # FakeDB finds no build released by the release
    build = SimpleNamespace(id=community_release.build_ids[0])
    community_release.product.builds = [build]
    planner = make_planner(CommunityReleasePlanner, db=FakeDB())
    await planner.revert_release_plan(community_release)
    assert community_release.product.builds == [build]


@pytest.mark.parametrize("in_repo", [True, False])
async def test_revert_removes_what_repos_hold(
    release,
    prod_repos,
    in_repo,
):
    # e.g. the commit changed AppStream and failed on another repository
    planner = make_planner(AlmaLinuxReleasePlanner)
    appstream_href = prod_repos["appstream"].pulp_href
    if in_repo:
        planner.present_hrefs = {appstream_href: {BUILD_HREF}}
    await planner.remove_packages_from_repositories(release)
    expected = {appstream_href: [BUILD_HREF]} if in_repo else {}
    assert planner.pulp_client.removed == expected


@pytest.mark.parametrize("in_build_repo", [True, False])
async def test_module_only_in_build_repo_modules_yaml_is_released(
    almalinux_planner,
    release,
    prod_repos,
    in_build_repo,
):
    # e.g. a module of a task the release leaves out, the plan generator
    # takes every module of the modules.yaml of the build repository
    other_key = ("perl-DBI", "1.641", "8060020220503123456", "cafe", "x86_64")
    if in_build_repo:
        almalinux_planner.repo_module_keys = {other_key}
    release.plan["modules"] = [
        plan_module(
            repo_dict(prod_repos["appstream"]),
            **dict(zip(("name", "stream", "version", "context"), other_key)),
        ),
    ]
    if in_build_repo:
        await almalinux_planner.execute_release_plan(release)
        assert almalinux_planner.pulp_client.module_queries[0]["name"] == (
            "perl-DBI"
        )
    else:
        with pytest.raises(ReleaseLogicError, match="not a module"):
            await almalinux_planner.execute_release_plan(release)


async def test_revert_resets_errata_only_of_release_build_packages(release):
    planner = make_planner(AlmaLinuxReleasePlanner)
    # FOREIGN_HREF was taken from another production repository, another
    # release released it
    hrefs = await planner.get_errata_hrefs_to_reset(
        release,
        [BUILD_HREF, FOREIGN_HREF],
    )
    assert hrefs == [BUILD_HREF]


ROUNDED_VERSION = str(int(float(MODULE_KEY[2])))


@pytest.mark.parametrize(
    "other_key, plan_context",
    [
        # another build of the stream with another context
        (("perl", "5.30", "8060020220503999999", "beefdead", "x86_64"),
         MODULE_KEY[3]),
        # another build of the stream with the same context
        (("perl", "5.30", "8060020230101000000", MODULE_KEY[3], "x86_64"),
         MODULE_KEY[3]),
    ],
)
def test_module_with_rounded_version_is_found_among_builds(
    other_key,
    plan_context,
):
    # the frontend rounds the version, so it matches no module exactly
    assert ROUNDED_VERSION != MODULE_KEY[2]
    release_modules = {
        ("perl", "5.30", "x86_64"): [MODULE_KEY, other_key],
    }
    module_info = dict(
        zip(("name", "stream", "version", "context", "arch"), MODULE_KEY),
        version=ROUNDED_VERSION,
        context=plan_context,
    )
    matched = AlmaLinuxReleasePlanner.match_release_module(
        module_info,
        release_modules,
    )
    assert matched["version"] == MODULE_KEY[2]


async def test_retried_commit_publishes_again(
    no_prod_packages,
    signed_builds,
    release,
    prod_repos,
):
    appstream_href = prod_repos["appstream"].pulp_href
    planner = make_planner(AlmaLinuxReleasePlanner)
    planner.pulp_client.failing_publications = {appstream_href}
    with pytest.raises(ConnectionError):
        await planner.execute_release_plan(release)
    # the package was added, but the repository wasn't published
    planner = make_planner(AlmaLinuxReleasePlanner)
    planner.present_hrefs = {appstream_href: {BUILD_HREF}}
    await planner.execute_release_plan(release)
    assert planner.pulp_client.added == {}
    assert planner.pulp_client.published == [appstream_href]


async def test_retried_revert_publishes_again(release, prod_repos):
    appstream_href = prod_repos["appstream"].pulp_href
    planner = make_planner(AlmaLinuxReleasePlanner)
    planner.present_hrefs = {appstream_href: {BUILD_HREF}}
    planner.pulp_client.failing_publications = {appstream_href}
    with pytest.raises(ConnectionError):
        await planner.remove_packages_from_repositories(release)
    # the package was removed, but the repository wasn't published
    planner = make_planner(AlmaLinuxReleasePlanner)
    await planner.remove_packages_from_repositories(release)
    assert planner.pulp_client.removed == {}
    assert planner.pulp_client.published == [appstream_href]



async def test_retried_revert_resets_errata_of_what_is_gone(
    release,
    prod_repos,
):
    # an earlier attempt removed the package and failed to publish
    planner = make_planner(AlmaLinuxReleasePlanner, db=FakeDB())
    release.status = ReleaseStatus.COMPLETED
    reset = []
    get_errata_hrefs_to_reset = planner.get_errata_hrefs_to_reset

    async def spy(release, hrefs):
        reset.extend(hrefs)
        return await get_errata_hrefs_to_reset(release, hrefs)

    planner.get_errata_hrefs_to_reset = spy
    await planner.revert_release_plan(release)
    assert planner.pulp_client.removed == {}
    assert reset == [BUILD_HREF]

async def test_partial_revert_resets_errata_of_what_it_removed(
    release,
    prod_repos,
):
    planner = make_planner(AlmaLinuxReleasePlanner, db=FakeDB())
    release.status = ReleaseStatus.COMPLETED
    release.plan["packages"] = [
        plan_package(repos=[repo_dict(prod_repos["appstream"])]),
        plan_package(
            href=SRC_HREF,
            repos=[repo_dict(prod_repos["baseos"])],
        ),
    ]
    planner.present_hrefs = {
        prod_repos["appstream"].pulp_href: {BUILD_HREF},
        prod_repos["baseos"].pulp_href: {SRC_HREF},
    }
    planner.pulp_client.failing_repos = {prod_repos["baseos"].pulp_href}
    reset = []
    get_errata_hrefs_to_reset = planner.get_errata_hrefs_to_reset

    async def spy(release, hrefs):
        reset.extend(hrefs)
        return await get_errata_hrefs_to_reset(release, hrefs)

    planner.get_errata_hrefs_to_reset = spy
    with pytest.raises(ReleaseLogicError, match="not from these ones"):
        await planner.revert_release_plan(release)
    assert reset == [BUILD_HREF]
    # the builds stay released while packages of them are left
    assert release.status == ReleaseStatus.COMPLETED


def in_production(monkeypatch, repos, href=BUILD_HREF, name="chan"):
    """
    Makes the Pulp database hold the package in the repositories.
    """
    info = package_info(href, name=name)
    pulp_package = SimpleNamespace(
        name=info["name"],
        epoch=info["epoch"],
        version=info["version"],
        release=info["release"],
        arch=info["arch"],
        pulp_href=href,
        repo_ids=[
            uuid.UUID(repo.pulp_href.rstrip("/").split("/")[-1])
            for repo in repos
        ],
    )
    monkeypatch.setattr(
        "alws.release_planner.get_rpm_packages_from_repositories",
        lambda **kwargs: [pulp_package],
    )


async def test_retried_commit_publishes_repository_holding_the_package(
    monkeypatch,
    signed_builds,
    release,
    prod_repos,
):
    appstream = prod_repos["appstream"]
    planner = make_planner(AlmaLinuxReleasePlanner)
    planner.pulp_client.failing_publications = {appstream.pulp_href}
    in_production(monkeypatch, [])
    with pytest.raises(ConnectionError):
        await planner.execute_release_plan(release)
    # the package was added, but the repository wasn't published
    planner = make_planner(AlmaLinuxReleasePlanner)
    planner.present_hrefs = {appstream.pulp_href: {BUILD_HREF}}
    in_production(monkeypatch, [appstream])
    await planner.execute_release_plan(release)
    assert planner.pulp_client.added == {}
    assert planner.pulp_client.published == [appstream.pulp_href]


async def test_partial_revert_keeps_errata_of_package_left_in_a_repository(
    release,
    prod_repos,
):
    planner = make_planner(AlmaLinuxReleasePlanner, db=FakeDB())
    release.status = ReleaseStatus.COMPLETED
    planner.present_hrefs = release_to_two_repos(release, prod_repos)
    planner.pulp_client.failing_repos = {prod_repos["baseos"].pulp_href}
    reset = []
    get_errata_hrefs_to_reset = planner.get_errata_hrefs_to_reset

    async def spy(release, hrefs):
        reset.extend(hrefs)
        return await get_errata_hrefs_to_reset(release, hrefs)

    planner.get_errata_hrefs_to_reset = spy
    with pytest.raises(ReleaseLogicError, match="not from these ones"):
        await planner.revert_release_plan(release)
    assert reset == []


