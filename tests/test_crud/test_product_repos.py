from types import SimpleNamespace

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.crud.products import (
    add_repos_to_product,
    create_product,
    get_repo_products,
)
from alws.errors import ProductError
from alws.schemas.product_schema import ProductCreate
from alws.utils.copr import create_product_repo, get_product_repo_name
from alws.utils.pulp_client import PulpClient
from tests.test_utils.pulp_utils import get_repo_href

pytestmark = pytest.mark.anyio


@pytest.fixture
def pulp_repos(monkeypatch) -> dict:
    """RPM repositories in a fake Pulp, by name."""
    repos = {}

    async def create_rpm_repository(_, name, **kwargs):
        repos[name] = get_repo_href()
        return f"http://pulp/content/copr/{name}/", repos[name]

    async def get_rpm_repository(_, name):
        if name in repos:
            return {"name": name, "pulp_href": repos[name]}
        return None

    async def get_rpm_distro(_, name):
        return {"base_url": f"http://pulp/content/copr/{name}/"}

    monkeypatch.setattr(
        PulpClient, "create_rpm_repository", create_rpm_repository
    )
    monkeypatch.setattr(PulpClient, "get_rpm_repository", get_rpm_repository)
    monkeypatch.setattr(PulpClient, "get_rpm_distro", get_rpm_distro)
    return repos


def platform_payload(platform: models.Platform) -> dict:
    return {
        "id": platform.id,
        "name": platform.name,
        "distr_type": platform.distr_type,
        "distr_version": platform.distr_version,
        "arch_list": platform.arch_list,
        "modularity": {},
    }


async def add_user(async_session: AsyncSession, user_id: int, username: str):
    await async_session.execute(
        insert(models.User).values(
            id=user_id,
            username=username,
            email=f"{username}@example.com",
            is_superuser=False,
            is_verified=True,
        )
    )


async def test_same_repo_names_do_not_share_repositories(
    async_session: AsyncSession,
    base_platform: models.Platform,
    create_file_repository,
    pulp_repos: dict,
):
    # "alice-dev" + "tools" and "alice" + "dev-tools" made the same names
    await add_user(async_session, 901, "alice-dev")
    await add_user(async_session, 902, "alice")
    await async_session.commit()
    first = await create_product(
        async_session,
        ProductCreate(
            name="tools",
            owner_id=901,
            title="tools",
            platforms=[platform_payload(base_platform)],
            is_community=True,
        ),
    )
    await async_session.commit()

    second = await create_product(
        async_session,
        ProductCreate(
            name="dev-tools",
            owner_id=902,
            title="dev-tools",
            platforms=[platform_payload(base_platform)],
            is_community=True,
        ),
    )
    await async_session.commit()

    def rpm_repos(product):
        return [r for r in product.repositories if r.type != "sign_key"]

    first_repos = rpm_repos(first)
    second_repos = rpm_repos(second)
    assert first_repos and second_repos
    assert all(r.name.startswith(f"{first.id}-") for r in first_repos)
    assert all(r.name.startswith(f"{second.id}-") for r in second_repos)
    assert not {r.name for r in first_repos} & {r.name for r in second_repos}
    assert not (
        {r.pulp_href for r in first_repos}
        & {r.pulp_href for r in second_repos}
    )


async def test_existing_repo_of_other_product_is_not_used(pulp_repos: dict):
    repo_name = get_product_repo_name(
        "dev-tools", "alice", "almalinux-8", "x86_64", False
    )
    pulp_repos[repo_name] = get_repo_href()
    pulp_client = PulpClient("http://pulp", "user", "password")

    with pytest.raises(ProductError):
        await create_product_repo(
            pulp_client,
            "dev-tools",
            "alice",
            "almalinux-8",
            "x86_64",
            False,
        )

    *_, repo_href, _, _ = await create_product_repo(
        pulp_client,
        "dev-tools",
        "alice",
        "almalinux-8",
        "x86_64",
        False,
        product_repo_hrefs={pulp_repos[repo_name]},
    )
    assert repo_href == pulp_repos[repo_name]


async def test_existing_product_keeps_repo_names(
    async_session: AsyncSession,
    pulp_repos: dict,
):
    legacy_name = get_product_repo_name(
        "tools", "alice-dev", "almalinux-8", "x86_64", False
    )
    product = SimpleNamespace(id=7, name="tools")
    owner = SimpleNamespace(username="alice-dev")
    legacy_repo = models.Repository(
        name=legacy_name, type="x86_64", pulp_href=get_repo_href()
    )
    platform = SimpleNamespace(name="AlmaLinux-9", arch_list=["x86_64"])

    repos = await add_repos_to_product(
        db=async_session,
        pulp_client=PulpClient("http://pulp", "user", "password"),
        product=product,
        owner=owner,
        platforms=[platform],
        product_repos=[legacy_repo],
    )

    assert sorted(repo.name for repo in repos) == [
        "alice-dev-tools-almalinux-9-src-dr",
        "alice-dev-tools-almalinux-9-x86_64-debug-dr",
        "alice-dev-tools-almalinux-9-x86_64-dr",
    ]


async def add_new_platform_repos(async_session: AsyncSession):
    """Adds a platform to a product whose repositories have its ID."""
    product = SimpleNamespace(id=987654, name="tools")
    own_repo = models.Repository(
        name=get_product_repo_name(
            "tools", "alice", "almalinux-8", "x86_64", False, product_id=987654
        ),
        type="x86_64",
        pulp_href=get_repo_href(),
    )
    return await add_repos_to_product(
        db=async_session,
        pulp_client=PulpClient("http://pulp", "user", "password"),
        product=product,
        owner=SimpleNamespace(username="alice"),
        platforms=[SimpleNamespace(name="AlmaLinux-9", arch_list=["x86_64"])],
        product_repos=[own_repo],
    )


async def test_repo_left_over_by_failed_attempt_is_used(
    async_session: AsyncSession,
    pulp_repos: dict,
):
    # a failed attempt to add the platform created the repository in Pulp,
    # but not in the database
    left_over_name = get_product_repo_name(
        "tools", "alice", "almalinux-9", "x86_64", False, product_id=987654
    )
    pulp_repos[left_over_name] = get_repo_href()

    repos = await add_new_platform_repos(async_session)

    by_name = {repo.name: repo for repo in repos}
    assert by_name[left_over_name].pulp_href == pulp_repos[left_over_name]
    assert by_name[left_over_name].url.endswith(f"/{left_over_name}-distro/")
    assert len(repos) == 3


async def test_legacy_repo_of_other_product_with_id_prefix_is_not_used(
    async_session: AsyncSession,
    pulp_repos: dict,
):
    # the legacy name of product "tools" of owner "987654-alice" is
    # the same as a name of product 987654 of owner "alice"
    name = get_product_repo_name(
        "tools", "987654-alice", "almalinux-9", "x86_64", False
    )
    pulp_repos[name] = get_repo_href()
    async_session.add(
        models.Repository(
            name=name,
            arch="x86_64",
            url=f"http://pulp/content/copr/{name}/",
            type="x86_64",
            pulp_href=pulp_repos[name],
        )
    )
    await async_session.flush()

    with pytest.raises(ProductError):
        await add_new_platform_repos(async_session)


async def create_upload_product(
    async_session: AsyncSession,
    platform: models.Platform,
    user_id: int,
    username: str,
) -> models.Product:
    await add_user(async_session, user_id, username)
    await async_session.commit()
    product = await create_product(
        async_session,
        ProductCreate(
            name=f"{username}-uploads",
            owner_id=user_id,
            title=f"{username}-uploads",
            platforms=[platform_payload(platform)],
            is_community=True,
        ),
    )
    await async_session.commit()
    return product


async def test_repo_products_match_exact_repo_name(
    async_session: AsyncSession,
    base_platform: models.Platform,
    create_file_repository,
    pulp_repos: dict,
):
    product = await create_upload_product(
        async_session, base_platform, 911, "carol"
    )
    # production repositories are named without their arch
    product.repositories.append(
        models.Repository(
            name="uptest-8-appstream",
            arch="x86_64",
            url="http://pulp/content/uptest-8-appstream-x86_64/",
            type="rpm",
            pulp_href=get_repo_href(),
            production=True,
        )
    )
    async_session.add(product)
    await async_session.commit()

    async def product_ids(repository: str):
        products = await get_repo_products(async_session, repository)
        return [p.id for p in products]

    assert await product_ids("uptest-8-appstream-x86_64") == [product.id]
    for name in (
        "UPTEST-8-appstream-x86_64",
        "uptest_8-appstream-x86_64",
        "%-appstream-x86_64",
        "test-8-appstream-x86_64",
        "uptest-8-appstream-X86_64",
        "uptest-8-appstream-x86%",
    ):
        assert await product_ids(name) == [], name

    # product repositories are named as in Pulp, arch included
    dr_repo = next(
        repo
        for repo in product.repositories
        if repo.name.endswith("-x86_64-dr")
    )
    assert await product_ids(dr_repo.name) == [product.id]
    assert await product_ids(dr_repo.name.upper()) == []
    assert await product_ids(dr_repo.name[1:]) == []


async def test_repo_products_return_every_product_holding_repo(
    async_session: AsyncSession,
    base_platform: models.Platform,
    create_file_repository,
    pulp_repos: dict,
):
    first = await create_upload_product(
        async_session, base_platform, 912, "dave"
    )
    second = await create_upload_product(
        async_session, base_platform, 913, "erin"
    )
    shared = models.Repository(
        name="sharedtest-8-baseos",
        arch="x86_64",
        url="http://pulp/content/sharedtest-8-baseos-x86_64/",
        type="rpm",
        pulp_href=get_repo_href(),
        production=True,
    )
    first.repositories.append(shared)
    second.repositories.append(shared)
    async_session.add_all([first, second])
    await async_session.commit()

    products = await get_repo_products(
        async_session, "sharedtest-8-baseos-x86_64"
    )

    assert sorted(p.id for p in products) == sorted([first.id, second.id])
