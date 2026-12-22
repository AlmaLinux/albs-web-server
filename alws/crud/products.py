import asyncio
import logging
from collections import defaultdict
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Union,
)

from sqlalchemy import and_, or_, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import (
    joinedload,
    load_only,
    noload,
    selectinload,
    with_expression,
)
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.expression import func

from alws import models
from alws.config import settings
from alws.constants import BuildTaskStatus
from alws.crud.teams import create_team, create_team_roles, get_teams
from alws.crud.user import get_user
from alws.dramatiq.products import perform_product_modification
from alws.errors import DataNotFoundError, PermissionDenied, ProductError
from alws.models import Build, Product, Repository, Team, UserRole
from alws.perms import actions
from alws.perms.authorization import can_perform
from alws.perms.enforcement import deny
from alws.schemas.product_schema import Platform, ProductCreate
from alws.schemas.team_schema import TeamCreate
from alws.utils.copr import (
    create_product_repo,
    create_product_sign_key_repo,
    get_product_repo_name,
)
from alws.utils.pulp_client import PulpClient

__all__ = [
    'create_product',
    'get_products',
    'modify_product',
    'remove_product',
]


logger = logging.getLogger(__name__)

# How many of a product's newest builds the public product routes return;
# long-lived products have tens of thousands of builds.
PRODUCT_BUILDS_LIMIT = 100


async def add_repos_to_product(
    db: AsyncSession,
    pulp_client: PulpClient,
    product: models.Product,
    owner: models.User,
    platforms: List[models.Platform],
    product_repos: List[models.Repository],
):
    repos_to_insert = []
    repo_tasks = []
    # Repositories of products created before the product ID was part
    # of the names keep the names they have
    rpm_repos = [repo for repo in product_repos if repo.type != 'sign_key']
    legacy_names = any(
        not repo.name.startswith(f'{product.id}-') for repo in rpm_repos
    )
    product_id = None if legacy_names else product.id
    product_repo_hrefs = {repo.pulp_href for repo in product_repos}
    taken_repo_names = set()
    if product_id is not None:
        # Pulp repositories with these names left over from a failed
        # attempt are used again, unless the names are taken by
        # repositories of others, see create_product_repo()
        repo_names = [
            get_product_repo_name(
                product.name,
                owner.username,
                platform.name.lower(),
                arch,
                is_debug,
                product_id=product_id,
            )
            for platform in platforms
            for arch, is_debug in (
                *(
                    (arch, is_debug)
                    for arch in platform.arch_list
                    for is_debug in (True, False)
                ),
                ('src', False),
            )
        ]
        own_repo_ids = [repo.id for repo in product_repos if repo.id]
        taken_repo_names = set(
            (
                await db.execute(
                    select(models.Repository.name).where(
                        models.Repository.name.in_(repo_names),
                        models.Repository.id.not_in(own_repo_ids),
                    )
                )
            )
            .scalars()
            .all()
        )

    for platform in platforms:
        platform_name = platform.name.lower()
        repo_tasks.extend((
            create_product_repo(
                pulp_client,
                product.name,
                owner.username,
                platform_name,
                arch,
                is_debug,
                product_id=product_id,
                product_repo_hrefs=product_repo_hrefs,
                taken_repo_names=taken_repo_names,
            )
            for arch in platform.arch_list
            for is_debug in (True, False)
        ))
        repo_tasks.append(
            create_product_repo(
                pulp_client,
                product.name,
                owner.username,
                platform_name,
                'src',
                False,
                product_id=product_id,
                product_repo_hrefs=product_repo_hrefs,
                taken_repo_names=taken_repo_names,
            )
        )
    task_results = await asyncio.gather(*repo_tasks)

    for (
        repo_name,
        repo_url,
        arch,
        pulp_href,
        export_path,
        is_debug,
    ) in task_results:
        repo = models.Repository(
            name=repo_name,
            url=repo_url,
            arch=arch,
            pulp_href=pulp_href,
            type=arch,
            debug=is_debug,
            production=True,
            export_path=export_path,
        )

        repos_to_insert.append(repo)
    return repos_to_insert


async def create_product(
    db: AsyncSession,
    payload: ProductCreate,
) -> models.Product:
    pulp_client = PulpClient(
        settings.pulp_host,
        settings.pulp_user,
        settings.pulp_password,
    )
    items_to_insert = []

    owner = await get_user(db, user_id=payload.owner_id)
    if not owner:
        raise ProductError(f'Incorrect owner ID: {payload.owner_id}')

    product = await get_products(db, product_name=payload.name)
    if product:
        raise ProductError(f'Product with name={payload.name} already exist')

    team_name = f'{payload.name}_team'
    teams = await get_teams(db, name=team_name)
    if teams:
        team, *_ = teams
        # The team named after the product gets to manage it: a team
        # someone else created beforehand is not taken over
        if team.owner_id != payload.owner_id:
            raise ProductError(
                f'Team {team_name} exists already and belongs to another user'
            )
    else:
        team_payload = TeamCreate(team_name=team_name, user_id=payload.owner_id)
        team = await create_team(db, team_payload, flush=True)
    team_roles = await create_team_roles(db, team_name)

    product_payload = payload.model_dump()
    product_payload['team_id'] = team.id

    product = models.Product(**product_payload)
    product.platforms = (
        (
            await db.execute(
                select(models.Platform).where(
                    models.Platform.name.in_(
                        [platform.name for platform in payload.platforms]
                    ),
                ),
            )
        )
        .scalars()
        .all()
    )

    product.repositories = []
    # the product ID is a part of the repository names
    db.add(product)
    await db.flush()
    repos = await add_repos_to_product(
        db=db,
        pulp_client=pulp_client,
        product=product,
        owner=owner,
        platforms=product.platforms,
        product_repos=[],
    )
    items_to_insert.extend(repos)
    product.repositories.extend(repos)

    # Create sign key repository if a product is community
    if payload.is_community:
        repo_name, repo_url, repo_href = await create_product_sign_key_repo(
            pulp_client, owner.username, product.name, product_id=product.id
        )
        repo = models.Repository(
            name=repo_name,
            url=repo_url,
            arch='sign_key',
            pulp_href=repo_href,
            debug=False,
            production=True,
            type='sign_key',
        )
        product.repositories.append(repo)
        items_to_insert.append(repo)
    items_to_insert.append(product)

    owner.roles.extend(team_roles)

    db.add_all(items_to_insert)
    db.add(owner)
    await db.flush()
    await db.refresh(
        product,
        attribute_names=[
            'roles',
            'repositories',
            'platforms',
            'builds',
            'sign_keys',
            'team',
            'permissions',
        ],
    )
    await db.refresh(product.team, attribute_names=['roles'])
    return product


async def _load_newest_builds(
    db: AsyncSession,
    db_products: List[models.Product],
    limit: int,
):
    if not db_products:
        return
    newest = (
        select(models.ProductBuilds.c.build_id)
        .where(models.ProductBuilds.c.product_id == models.Product.id)
        .order_by(models.ProductBuilds.c.build_id.desc())
        .limit(limit)
        .lateral()
    )
    builds = defaultdict(list)
    for product_id, build in await db.execute(
        select(models.Product.id, models.Build)
        .select_from(models.Product)
        .join(newest, true())
        .join(models.Build, models.Build.id == newest.c.build_id)
        .where(models.Product.id.in_([p.id for p in db_products]))
        .order_by(models.Build.id.desc())
        .options(load_only(models.Build.id))
    ):
        builds[product_id].append(build)
    for db_product in db_products:
        set_committed_value(db_product, 'builds', builds[db_product.id])


async def get_products(
    db: AsyncSession,
    search_string: Optional[str] = None,
    page_number: Optional[int] = None,
    product_id: Optional[int] = None,
    product_name: Optional[str] = None,
    builds_limit: Optional[int] = None,
) -> Union[
    List[models.Product],
    models.Product,
    Dict[str, Any],
    None,
]:
    # Without builds_limit, Product.builds holds every build of the product,
    # loaded id-only (product_schema.ProductBuild only serializes the id).
    # With it, only the newest builds_limit builds per product are loaded
    # and builds_count holds the total, so the size of a response no longer
    # grows with the number of builds.
    if builds_limit is None:
        builds_loader = selectinload(models.Product.builds).load_only(
            models.Build.id
        )
    else:
        builds_loader = noload(models.Product.builds)

    def generate_query(count=False):
        query = (
            select(models.Product)
            .order_by(
                models.Product.id.desc(),
            )
            .options(
                builds_loader,
                with_expression(
                    models.Product.builds_count,
                    select(func.count())
                    .where(
                        models.ProductBuilds.c.product_id == models.Product.id
                    )
                    .scalar_subquery(),
                ),
                selectinload(models.Product.owner),
                selectinload(models.Product.platforms),
                selectinload(models.Product.repositories),
                selectinload(models.Product.roles).selectinload(
                    models.UserRole.actions
                ),
                selectinload(models.Product.team).selectinload(
                    models.Team.owner
                ),
                selectinload(models.Product.team)
                .selectinload(models.Team.roles)
                .selectinload(models.UserRole.actions),
                selectinload(models.Product.team).selectinload(
                    models.Team.members
                ),
                selectinload(models.Product.team).selectinload(
                    models.Team.products
                ),
            )
        )
        if count:
            query = select(func.count(models.Product.id))
        if search_string:
            query = query.filter(
                or_(
                    models.Product.name.like(f'%{search_string}%'),
                    models.Product.title.like(f'%{search_string}%'),
                )
            )
        if page_number and not count:
            query = query.slice(10 * page_number - 10, 10 * page_number)
        return query

    if page_number:
        db_products = (await db.execute(generate_query())).scalars().all()
        if builds_limit is not None:
            await _load_newest_builds(db, db_products, builds_limit)
        return {
            'products': db_products,
            'total_products': (
                await db.execute(generate_query(count=True))
            ).scalar(),
            'current_page': page_number,
        }
    if product_id or product_name:
        query = generate_query().where(
            or_(
                models.Product.id == product_id,
                models.Product.name == product_name,
            )
        )
        db_product = (await db.execute(query)).scalars().first()
        if db_product and builds_limit is not None:
            await _load_newest_builds(db, [db_product], builds_limit)
        return db_product
    db_products = (await db.execute(generate_query())).scalars().all()
    if builds_limit is not None:
        await _load_newest_builds(db, db_products, builds_limit)
    return db_products


async def remove_product(
    db: AsyncSession,
    product_id: int,
    user_id: int,
):
    db_product = await get_products(db, product_id=product_id)
    db_user = await get_user(db, user_id=user_id)
    if not can_perform(db_product, db_user, actions.DeleteProduct.name):
        raise PermissionDenied(
            f"User has no permissions to delete the product {db_product.name}"
        )
    if not db_product:
        raise DataNotFoundError(f"Product={product_id} doesn't exist")
    active_builds_by_team_id = (
        (
            await db.execute(
                select(models.Build.id)
                .join(models.BuildTask)
                .where(
                    models.Build.team_id == db_product.team_id,
                    models.BuildTask.status.in_([
                        BuildTaskStatus.IDLE,
                        BuildTaskStatus.STARTED,
                    ]),
                )
            )
        )
        .scalars()
        .all()
    )
    if active_builds_by_team_id:
        raise ProductError(
            'Cannot remove product, please wait until the following '
            f'builds are finished: {str(active_builds_by_team_id)}'
        )
    pulp_client = PulpClient(
        settings.pulp_host,
        settings.pulp_user,
        settings.pulp_password,
    )
    delete_tasks = []
    product_repo_names = {repo.name for repo in db_product.repositories}
    # every pulp entity of a product is named after "{owner}-{product}",
    # but so are the entities of a product whose name starts with the same
    # string (e.g. "user-almalinux" and "user-almalinux-extras"), that's why
    # the search results are matched against the product repositories
    # by their exact name below
    # repositories created since the product ID is a part of their names
    # start with it
    name_prefixes = (
        f"{db_product.pulp_base_distro_name}-",
        f"{db_product.id}-{db_product.pulp_base_distro_name}-",
    )
    # a community product keeps its sign key in a file repository,
    # the rest of the product repositories are RPM ones
    search_results = await asyncio.gather(*(
        search(include_fields=fields, **{"name__startswith": name_prefix})
        for name_prefix in name_prefixes
        for search, fields in (
            (pulp_client.get_rpm_repositories, ["pulp_href", "name"]),
            (pulp_client.get_file_repositories, ["pulp_href", "name"]),
            (
                pulp_client.get_rpm_distros,
                ["pulp_href", "name", "repository"],
            ),
            (
                pulp_client.get_file_distros,
                ["pulp_href", "name", "repository"],
            ),
        )
    ))
    rpm_repos, file_repos, rpm_distros, file_distros = [], [], [], []
    for index, result in enumerate(search_results):
        (rpm_repos, file_repos, rpm_distros, file_distros)[index % 4].extend(
            result
        )
    # some repos from db can be absent in pulp or have an outdated href
    # in case if you reset pulp db, but didn't reset non-pulp db,
    # so pulp is the source of truth for what has to be deleted
    repo_hrefs_to_delete = {
        repo["pulp_href"]
        for repo in rpm_repos + file_repos
        if repo["name"] in product_repo_names
    }
    # a distribution is usually named "{repo_name}-distro",
    # see PulpClient.create_rpm_distro(), but the repository it serves
    # is a more reliable sign of ownership
    distro_names_to_delete = {
        f"{repo_name}-distro" for repo_name in product_repo_names
    }
    for product_distro in rpm_distros + file_distros:
        if (
            product_distro.get("repository") not in repo_hrefs_to_delete
            and product_distro["name"] not in distro_names_to_delete
        ):
            continue
        delete_tasks.append(
            pulp_client.delete_by_href(product_distro["pulp_href"]),
        )
    for repo_href in repo_hrefs_to_delete:
        delete_tasks.append(pulp_client.delete_by_href(repo_href))
    await asyncio.gather(*delete_tasks)
    await db.delete(db_product)
    await db.flush()


async def modify_product(
    db: AsyncSession,
    build_id: int,
    product: str,
    user_id: int,
    modification: str,
):
    db_product = await get_products(db, product_name=product)
    if not db_product:
        raise DataNotFoundError(f"Product={product} doesn't exist")
    db_user = await get_user(db, user_id=user_id)
    if not db_user:
        raise DataNotFoundError(f"User={user_id} doesn't exist")
    if not can_perform(db_product, db_user, actions.UpdateProduct.name):
        raise PermissionDenied(
            f'User has no permissions to modify the product "{db_product.name}"'
        )

    db_build = await db.execute(
        select(models.Build)
        .where(
            models.Build.id == build_id,
        )
        .options(
            selectinload(models.Build.repos),
            selectinload(models.Build.tasks).selectinload(
                models.BuildTask.rpm_modules
            ),
            selectinload(models.Build.tasks).selectinload(
                models.BuildTask.platform
            ),
            selectinload(models.Build.team)
            .selectinload(models.Team.roles)
            .selectinload(models.UserRole.actions),
            selectinload(models.Build.owner)
            .selectinload(models.User.roles)
            .selectinload(models.UserRole.actions),
        ),
    )
    db_build = db_build.scalars().first()
    if not db_build:
        raise DataNotFoundError(f"Build={build_id} doesn't exist")

    if modification == 'add':
        # Adding a build to a product releases its packages to the product
        # repositories, so it takes the same right on the build as releasing
        if not can_perform(db_build, db_user, actions.ReleaseBuild.name):
            deny(
                f'User has no permissions to release the build {build_id}',
                check='product:add_build',
                user_id=user_id,
            )
        if db_build in db_product.builds:
            error_msg = f"Can't add build {build_id} to {product} as it's already part of the product"
            raise ProductError(error_msg)
    if modification == 'remove':
        if db_build not in db_product.builds:
            error_msg = (
                f"Can't remove build {build_id} "
                f"from {product} as it's not part "
                "of the product"
            )
            raise ProductError(error_msg)

    await db.flush()
    perform_product_modification.send(db_build.id, db_product.id, modification)


async def add_platform_to_product(
    session: AsyncSession,
    product_id: int,
    platforms: List[Platform],
    user_id: int,
):
    pulp_client = PulpClient(
        settings.pulp_host,
        settings.pulp_user,
        settings.pulp_password,
    )
    db_product = await get_products(session, product_id=product_id)
    db_user = await get_user(session, user_id=user_id)
    if not db_user:
        raise DataNotFoundError(f"User={user_id} doesn't exist")
    if not db_product:
        raise DataNotFoundError(f"Product={product_id} doesn't exist")
    if not can_perform(db_product, db_user, actions.UpdateProduct.name):
        raise PermissionDenied(
            f'User has no permissions to modify the product "{db_product.name}"'
        )
    db_platforms = (
        (
            await session.execute(
                select(models.Platform).where(
                    models.Platform.name.in_(
                        [platform.name for platform in platforms]
                    ),
                ),
            )
        )
        .scalars()
        .all()
    )
    db_product.platforms.extend(db_platforms)
    repos = await add_repos_to_product(
        db=session,
        pulp_client=pulp_client,
        owner=db_product.owner,
        product=db_product,
        platforms=db_platforms,
        product_repos=db_product.repositories,
    )
    existing_repo_names = {repo.name for repo in db_product.repositories}
    new_repos = [
        repo
        for repo in repos
        if repo.name not in existing_repo_names
    ]
    if not new_repos:
        return
    db_product.repositories.extend(new_repos)
    session.add_all(new_repos)


async def get_repo_products(
    session: AsyncSession,
    repository: str,
) -> List[Product]:
    """
    Returns the products whose permissions apply to an upload to the
    repository with the given name, the name of the Pulp repository the
    upload changes.

    The repository is matched by its exact name: build and product
    repositories have the name of their Pulp repository, production
    repositories the name without the arch, which is stored apart.
    For a build repository the product of the build's team is
    returned, otherwise every product holding the repository.
    """
    product_relationships = (
        selectinload(Product.owner),
        selectinload(Product.roles).selectinload(UserRole.actions),
        selectinload(Product.team)
        .selectinload(Team.roles)
        .selectinload(UserRole.actions),
    )
    if repository.endswith("br"):
        build = (
            (
                await session.execute(
                    select(Build)
                    .filter(Build.repos.any(Repository.name == repository))
                    .options(
                        joinedload(Build.team)
                        .joinedload(Team.products)
                        .options(*product_relationships)
                    )
                )
            )
            .unique()
            .scalars()
            .first()
        )
        if not build or not build.team or not build.team.products:
            return []
        return [build.team.products[0]]
    conditions = [Repository.name == repository]
    if '-' in repository:
        repo_name, repo_arch = repository.rsplit('-', 1)
        conditions.append(
            and_(
                Repository.name == repo_name,
                Repository.arch == repo_arch,
            )
        )
    query = (
        select(Product)
        .filter(Product.repositories.any(or_(*conditions)))
        .order_by(Product.id)
        .options(*product_relationships)
    )
    return list((await session.execute(query)).scalars().all())
