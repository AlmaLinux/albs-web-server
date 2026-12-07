import copy
import typing

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.expression import func, tuple_

from alws import models
from alws.constants import ReleaseStatus
from alws.errors import (
    DataNotFoundError,
    PermissionDenied,
    PlatformMissingError,
    ProductError,
)
from alws.perms import actions
from alws.perms.authorization import can_perform
from alws.crud.user import get_user
from alws.release_planner import get_releaser_class
from alws.schemas import release_schema

RELEASES_PER_PAGE = 10

__all__ = [
    "get_releases",
    "create_release",
    "commit_release",
    "update_release",
]


async def refresh_release_errata_statuses(
    db: AsyncSession,
    releases: typing.List[models.Release],
):
    # The release plan keeps a snapshot of errata statuses taken when the
    # release was planned or committed, while errata are released later
    # in background, so the actual statuses are taken from the DB
    errata_keys = {
        (errata["id"], errata["platform_id"])
        for release in releases
        for errata in (release.plan or {}).get("errata", [])
    }
    if not errata_keys:
        return
    statuses = {
        (record_id, platform_id): status.value
        for record_id, platform_id, status in (
            await db.execute(
                select(
                    models.NewErrataRecord.id,
                    models.NewErrataRecord.platform_id,
                    models.NewErrataRecord.release_status,
                ).where(
                    tuple_(
                        models.NewErrataRecord.id,
                        models.NewErrataRecord.platform_id,
                    ).in_(errata_keys)
                )
            )
        ).all()
    }
    for release in releases:
        plan_errata = (release.plan or {}).get("errata")
        if not plan_errata:
            continue
        plan = copy.deepcopy(release.plan)
        for errata in plan["errata"]:
            status = statuses.get((errata["id"], errata["platform_id"]))
            if status:
                errata["release_status"] = status
        # the plan is changed only for the response and
        # must not be written back to the DB
        set_committed_value(release, "plan", plan)


async def get_releases(
    db: AsyncSession,
    page_number: typing.Optional[int] = None,
    release_id: typing.Optional[int] = None,
    product_id: typing.Optional[int] = None,
    platform_id: typing.Optional[int] = None,
    status: typing.Optional[int] = None,
    package_name: typing.Optional[str] = None,
) -> typing.Union[
    models.Release,
    typing.Dict[str, typing.Any],
    typing.List[models.Release],
]:
    # Anything below the first page is a bad value rather than a request for
    # every release, so clamp it instead of falling through to the
    # unpaginated branch or building a negative OFFSET below. `None` keeps
    # meaning "no pagination", which is what GET /releases/ passes when
    # pageNumber is omitted.
    if page_number is not None and page_number < 1:
        page_number = 1

    def generate_query(count=False):
        query = (
            select(models.Release)
            .options(
                selectinload(models.Release.owner),
                selectinload(models.Release.platform),
                selectinload(models.Release.product),
                selectinload(models.Release.performance_stats),
            )
            .order_by(models.Release.id.desc())
        )
        if count:
            query = select(func.count(models.Release.id))
        if release_id:
            query = query.where(models.Release.id == release_id)
        if package_name:
            query = query.filter(
                models.Release.plan["packages"].astext.like(
                    f'%"name": "{package_name}%'
                ),
            )
        if status:
            query = query.filter(
                models.Release.status == status,
            )
        if product_id:
            query = query.filter(
                models.Release.product_id == product_id,
            )
        if platform_id:
            query = query.filter(
                models.Release.platform_id == platform_id,
            )
        if page_number and not count:
            query = query.slice(
                RELEASES_PER_PAGE * page_number - RELEASES_PER_PAGE,
                RELEASES_PER_PAGE * page_number,
            )
        return query

    if release_id:
        release = (await db.execute(generate_query())).scalars().first()
        if release:
            await refresh_release_errata_statuses(db, [release])
        return release
    releases = (await db.execute(generate_query())).scalars().all()
    await refresh_release_errata_statuses(db, releases)
    if page_number:
        return {
            "releases": releases,
            "total_releases": (
                await db.execute(generate_query(count=True))
            ).scalar(),
            "current_page": page_number,
        }
    return releases


async def __get_product(db: AsyncSession, product_id: int) -> models.Product:
    product = (
        (
            await db.execute(
                select(models.Product).where(models.Product.id == product_id)
            )
        )
        .scalars()
        .first()
    )
    if not product:
        raise ProductError(f"Product with ID {product_id} not found")
    return product


async def check_compatible_platforms(
    session: AsyncSession,
    build_ids: typing.List[int],
    target_platform_id: int,
):
    build_tasks = (
        (
            await session.execute(
                select(models.BuildTask)
                .where(models.BuildTask.build_id.in_(build_ids))
                .options(selectinload(models.BuildTask.platform))
            )
        )
        .scalars()
        .all()
    )
    platform = (
        (
            await session.execute(
                select(models.Platform).where(
                    models.Platform.id == target_platform_id
                )
            )
        )
        .scalars()
        .first()
    )
    compatible_release_platforms = set(
        await platform.get_compatible_release_platforms(session)
    )
    build_platforms = {build_task.platform for build_task in build_tasks}
    missing_ref_platforms = build_platforms - compatible_release_platforms
    if missing_ref_platforms:
        raise PlatformMissingError(
            f'Cannot release packages for platform(s): "{missing_ref_platforms}", '
            f'check reference platforms for platform: {platform}'
        )


async def create_release(
    db: AsyncSession,
    user_id: int,
    payload: release_schema.ReleaseCreate,
) -> models.Release:
    product = await __get_product(db, payload.product_id)
    releaser = get_releaser_class(product)(db)
    release = await releaser.create_new_release(user_id, payload)
    stats = models.PerformanceStats(
        release_id=release.id, statistics=releaser.stats.copy()
    )
    db.add(stats)
    await db.flush()
    return await releaser.get_final_release(release.id)


async def update_release(
    db: AsyncSession,
    release_id: int,
    user_id: int,
    payload: release_schema.ReleaseUpdate,
) -> models.Release:
    release = (
        (
            await db.execute(
                select(models.Release).where(models.Release.id == release_id)
            )
        )
        .scalars()
        .first()
    )
    product = await __get_product(db, release.product_id)
    releaser = get_releaser_class(product)(db)
    release = await releaser.update_release(release_id, payload, user_id)
    for perf_stat in release.performance_stats:
        new_stats = copy.deepcopy(perf_stat.statistics)
        new_stats.update(**releaser.stats)
        perf_stat.statistics = new_stats
    await db.flush()
    return await releaser.get_final_release(release_id)


async def commit_release(
    db: AsyncSession,
    release_id: int,
    user_id: int,
) -> typing.List[typing.Tuple[str, int]]:
    release = (
        (
            await db.execute(
                select(models.Release).where(models.Release.id == release_id)
            )
        )
        .scalars()
        .first()
    )
    product = await __get_product(db, release.product_id)
    releaser = get_releaser_class(product)(db)
    release, _ = await releaser.commit_release(release_id, user_id)
    for perf_stat in release.performance_stats:
        new_stats = copy.deepcopy(perf_stat.statistics)
        new_stats.update(**releaser.stats)
        perf_stat.statistics = new_stats
    await db.flush()
    return releaser.errata_to_release


async def revert_release(
    db: AsyncSession,
    release_id: int,
    user_id: int,
):
    release = await get_releases(db, release_id=release_id)
    if not release:
        raise DataNotFoundError(f"{release_id=} not found")
    product = await __get_product(db, release.product_id)
    releaser = get_releaser_class(product)(db)
    await releaser.revert_release(release_id, user_id)


async def check_release_permission(
    db: AsyncSession,
    release_id: int,
    user: models.User,
) -> models.Release:
    """
    Returns the release if the user may commit or revert it, the same check
    the release planner makes in the background. It has to be made before
    the release is marked as in progress: a denial in the worker doesn't
    undo that, and the release would stay in progress for good.
    """
    release = (
        (
            await db.execute(
                select(models.Release)
                .where(models.Release.id == release_id)
                .options(
                    selectinload(models.Release.owner),
                    selectinload(models.Release.team)
                    .selectinload(models.Team.roles)
                    .selectinload(models.UserRole.actions),
                )
            )
        )
        .scalars()
        .first()
    )
    if release is None:
        raise DataNotFoundError(f"Release with ID {release_id} not found")
    db_user = await get_user(db, user_id=user.id)
    if not can_perform(release, db_user, actions.ReleaseToProduct.name):
        raise PermissionDenied(
            "User does not have permissions to commit or revert this release"
        )
    return release


async def remove_release(
    db: AsyncSession,
    release_id: int,
    user: models.User,
):
    release = (
        (
            await db.execute(
                select(models.Release).where(
                    models.Release.id == release_id,
                    models.Release.status == ReleaseStatus.SCHEDULED,
                )
            )
        )
        .scalars()
        .first()
    )
    if release is None:
        return {
            'message': (
                'There is no scheduled release plan with ID ' f'"{release_id}"'
            ),
        }
    if not can_perform(release, user, actions.DeleteRelease.name):
        raise PermissionDenied(
            "User does not have permissions to delete this release"
        )
    await db.delete(release)
    await db.flush()
    return {
        'message': (f'Scheduled release with ID "{release_id}" is removed'),
    }
