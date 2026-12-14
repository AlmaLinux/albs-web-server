import logging
import re
import typing

import redis.asyncio as aioredis
import sqlalchemy
from fastapi_sqla import open_async_session
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.expression import func

from alws import models
from alws.config import settings
from alws.dramatiq import remove_build_pulp_repos, start_build
from alws.errors import (
    BuildError,
    BuildSearchError,
    DataNotFoundError,
    PermissionDenied,
)
from alws.perms import actions
from alws.perms.authorization import can_perform, has_team_action
from alws.perms.enforcement import deny
from alws.schemas import build_schema
from alws.utils.pulp_utils import get_rpm_package_hrefs

BUILDS_PER_PAGE = 10


async def create_build(
    db: AsyncSession,
    build: build_schema.BuildCreate,
    user_id: int,
) -> models.Build:
    # Not the payload itself: source URLs may carry credentials
    logging.info(
        'Creating a build of %d tasks for product %s by user %s',
        len(build.tasks),
        build.product_id,
        user_id,
    )
    product = (
        (
            await db.execute(
                select(models.Product)
                .where(models.Product.id == build.product_id)
                .options(
                    selectinload(models.Product.team)
                    .selectinload(models.Team.roles)
                    .selectinload(models.UserRole.actions),
                    selectinload(models.Product.roles).selectinload(
                        models.UserRole.actions
                    ),
                    selectinload(models.Product.owner),
                )
            )
        )
        .scalars()
        .first()
    )
    if not product:
        raise ValueError(f'Cannot find product with id {build.product_id}')

    user = (
        (
            await db.execute(
                select(models.User)
                .where(models.User.id == user_id)
                .options(
                    selectinload(models.User.roles).selectinload(
                        models.UserRole.actions
                    )
                )
            )
        )
        .scalars()
        .first()
    )
    if not user:
        raise ValueError(f'Cannot find user with id {user_id}')

    if not can_perform(product, user, actions.CreateBuild.name):
        raise PermissionDenied(
            'User has no permissions '
            f'to create build for the product "{product.name}"'
        )

    db_build = models.Build(
        owner_id=user_id,
        mock_options=build.mock_options,
        team_id=product.team_id,
    )
    if build.platform_flavors:
        flavors = await db.execute(
            select(models.PlatformFlavour).where(
                models.PlatformFlavour.id.in_(build.platform_flavors)
            )
        )
        flavors = flavors.scalars().all()
        for flavour in flavors:
            db_build.platform_flavors.append(flavour)
    db.add(db_build)
    await db.flush()
    await db.commit()
    await db.refresh(db_build)
    start_build.send(db_build.id, build.model_dump())
    return db_build


def _build_load_options() -> tuple:
    """
    Eager loaders for everything build_schema.Build serializes.

    Every entry is a separate SELECT ... IN (...) issued by SQLAlchemy, so
    the amount of rows fetched does not depend on how the builds themselves
    were found.
    """
    tasks = selectinload(models.Build.tasks)
    return (
        selectinload(models.Build.owner),
        selectinload(models.Build.linked_builds),
        selectinload(models.Build.platform_flavors),
        selectinload(models.Build.products),
        selectinload(models.Build.sign_tasks),
        tasks.selectinload(models.BuildTask.platform),
        tasks.selectinload(models.BuildTask.ref),
        tasks.selectinload(models.BuildTask.artifacts),
        tasks.selectinload(models.BuildTask.rpm_modules),
        tasks.selectinload(models.BuildTask.performance_stats),
        tasks.selectinload(models.BuildTask.test_tasks).selectinload(
            models.TestTask.performance_stats
        ),
    )


def _build_tasks_exists(
    project: typing.Optional[str] = None,
    ref: typing.Optional[str] = None,
    platform_id: typing.Optional[int] = None,
    build_task_arch: typing.Optional[str] = None,
    pulp_hrefs: typing.Optional[typing.List[str]] = None,
):
    """
    Correlated EXISTS over the build tasks of a build.

    All the task-level conditions live in a single subquery on purpose: they
    have to be satisfied by the same build task, the way an INNER JOIN would
    require it. Compared to joining the tasks into the outer query this
    cannot multiply the build rows, so neither DISTINCT nor a sort of the
    whole result set is needed and Postgres may stop reading builds as soon
    as the page is full.
    """
    subquery = select(1).select_from(models.BuildTask)
    if project is not None or ref is not None:
        subquery = subquery.join(
            models.BuildTaskRef,
            models.BuildTaskRef.id == models.BuildTask.ref_id,
        )
    if pulp_hrefs is not None:
        subquery = subquery.join(
            models.BuildTaskArtifact,
            models.BuildTaskArtifact.build_task_id == models.BuildTask.id,
        )
    subquery = subquery.where(models.BuildTask.build_id == models.Build.id)
    if project is not None:
        # match the beginning of the repository (or SRPM file) name only,
        # i.e. the last part of the URL, otherwise "rpm" or "git" match
        # every build through ".../rpms/..." or "//git.almalinux.org"
        subquery = subquery.where(
            models.BuildTaskRef.url.regexp_match(
                f"/{re.escape(project)}[^/]*$",
            ),
        )
    if ref is not None:
        subquery = subquery.where(
            sqlalchemy.or_(
                models.BuildTaskRef.url.like(f"%{ref}%"),
                models.BuildTaskRef.git_ref.like(f"%{ref}%"),
            )
        )
    if platform_id is not None:
        subquery = subquery.where(models.BuildTask.platform_id == platform_id)
    if build_task_arch is not None:
        subquery = subquery.where(models.BuildTask.arch == build_task_arch)
    if pulp_hrefs is not None:
        # a single array parameter that Postgres hashes, rather than an
        # IN list that Postgres < 14 compares to every artifact one by one
        hrefs = sqlalchemy.literal(pulp_hrefs, ARRAY(sqlalchemy.Text))
        subquery = subquery.where(
            models.BuildTaskArtifact.href.in_(select(func.unnest(hrefs))),
            models.BuildTaskArtifact.type == "rpm",
        )
    return subquery.correlate(models.Build).exists()


async def _get_pulp_hrefs(
    rpm_name: typing.Optional[str] = None,
    rpm_epoch: typing.Optional[str] = None,
    rpm_version: typing.Optional[str] = None,
    rpm_release: typing.Optional[str] = None,
    rpm_arch: typing.Optional[str] = None,
) -> typing.Optional[typing.List[str]]:
    """
    hrefs of the packages matching the rpm_* filters, None if there are none.

    Resolved once per request: the listing needs the same hrefs for the page
    query and for the count, and asking Pulp twice is a wasted round trip.
    """
    rpm_params = {
        "name": rpm_name,
        "epoch": rpm_epoch,
        "version": rpm_version,
        "release": rpm_release,
        "arch": rpm_arch,
    }
    if not any(rpm_params.values()):
        return None
    # only the name is indexed in Pulp, the other fields alone would read
    # the whole rpm_package table
    if not rpm_name:
        raise BuildSearchError(
            "rpm_name is required to search by the other rpm_* fields"
        )
    max_packages = settings.builds_search_max_rpm_packages
    # read the Pulp database instead of paging through the Pulp API,
    # 100 packages per request
    async with open_async_session(key="pulp_async") as pulp_db:
        hrefs = await get_rpm_package_hrefs(
            pulp_db, **rpm_params, limit=max_packages + 1
        )
    if len(hrefs) > max_packages:
        raise BuildSearchError(
            f"More than {max_packages} RPM packages match, narrow the search "
            "down with rpm_version, rpm_release or rpm_arch"
        )
    return hrefs


async def get_builds(
    db: AsyncSession,
    build_id: typing.Optional[int] = None,
    page_number: typing.Optional[int] = None,
    created_by: typing.Optional[int] = None,
    project: typing.Optional[str] = None,
    ref: typing.Optional[str] = None,
    rpm_name: typing.Optional[str] = None,
    rpm_epoch: typing.Optional[str] = None,
    rpm_version: typing.Optional[str] = None,
    rpm_release: typing.Optional[str] = None,
    rpm_arch: typing.Optional[str] = None,
    platform_id: typing.Optional[int] = None,
    build_task_arch: typing.Optional[str] = None,
    released: typing.Optional[bool] = None,
    signed: typing.Optional[bool] = None,
    is_running: typing.Optional[bool] = None,
) -> typing.Union[models.Build, typing.List[models.Build], dict]:
    if build_id is not None:
        # A lookup by primary key needs no filtering machinery at all.
        result = await db.execute(
            select(models.Build)
            .where(models.Build.id == build_id)
            .where(_build_tasks_exists())
            .options(*_build_load_options())
        )
        return result.scalars().first()

    pulp_hrefs = await _get_pulp_hrefs(
        rpm_name=rpm_name,
        rpm_epoch=rpm_epoch,
        rpm_version=rpm_version,
        rpm_release=rpm_release,
        rpm_arch=rpm_arch,
    )
    conditions = [
        _build_tasks_exists(
            project=project,
            ref=ref,
            platform_id=platform_id,
            build_task_arch=build_task_arch,
            pulp_hrefs=pulp_hrefs,
        )
    ]
    if created_by is not None:
        conditions.append(models.Build.owner_id == created_by)
    if released is not None:
        conditions.append(models.Build.released == released)
    if signed is not None:
        conditions.append(models.Build.signed == signed)
    if is_running is not None:
        conditions.append(
            models.Build.finished_at.is_(None)
            if is_running
            else models.Build.finished_at.is_not(None)
        )

    # `page_number is None` means the caller wants no pagination at all.
    # Anything below the first page is a bad request value rather than a
    # request for every build, so clamp it instead of falling through to
    # the unpaginated branch or building a negative OFFSET below.
    if page_number is not None and page_number < 1:
        page_number = 1

    if page_number is None:
        result = await db.execute(
            select(models.Build)
            .where(*conditions)
            .order_by(models.Build.id.desc())
            .options(*_build_load_options())
        )
        return result.scalars().all()

    # The page is resolved as bare ids first, so that the eager loaders run
    # for the ten builds of the page instead of for every matching build.
    build_ids = (
        (
            await db.execute(
                select(models.Build.id)
                .where(*conditions)
                .order_by(models.Build.id.desc())
                .limit(BUILDS_PER_PAGE)
                .offset(BUILDS_PER_PAGE * (page_number - 1))
            )
        )
        .scalars()
        .all()
    )
    builds = []
    if build_ids:
        builds = (
            (
                await db.execute(
                    select(models.Build)
                    .where(models.Build.id.in_(build_ids))
                    .order_by(models.Build.id.desc())
                    .options(*_build_load_options())
                )
            )
            .scalars()
            .all()
        )
    total_builds = (
        await db.execute(
            select(func.count(models.Build.id)).where(*conditions)
        )
    ).scalar()
    return {
        "builds": builds,
        "total_builds": total_builds,
        "current_page": page_number,
    }


async def get_build_releases(
    db: AsyncSession,
    build_id: int,
) -> typing.List[build_schema.BuildRelease]:
    """
    Every release the build has ever been put into, newest first.

    models.Build.release_id only keeps the release the build got into last,
    so the full history has to be looked up from the releases side. Columns
    are selected explicitly to keep the huge release plan out of the query.
    """
    result = await db.execute(
        select(
            models.Release.id,
            models.Release.status,
            models.Release.created_at,
            models.Platform.name.label("platform_name"),
            models.Product.name.label("product_name"),
        )
        .join(
            models.Platform,
            models.Release.platform_id == models.Platform.id,
        )
        .join(
            models.Product,
            models.Release.product_id == models.Product.id,
        )
        .where(models.Release.build_ids.any(build_id))
        .order_by(models.Release.id.desc())
    )
    return [build_schema.BuildRelease(**row._asdict()) for row in result.all()]


async def get_module_preview(
    redis: aioredis.client.Redis,
    platform: models.Platform,
    flavors: typing.List[models.PlatformFlavour],
    module_request: build_schema.ModulePreviewRequest,
) -> build_schema.ModulePreview:
    refs, modules, enabled_modules = await build_schema.get_module_refs(
        redis=redis,
        task=module_request.ref,
        platform=platform,
        flavors=flavors,
        platform_arches=module_request.platform_arches,
    )
    return build_schema.ModulePreview(
        refs=refs,
        module_name=module_request.ref.git_repo_name,
        module_stream=module_request.ref.module_stream_from_ref(),
        modules_yaml='\n'.join(modules),
        enabled_modules=enabled_modules,
        git_ref=module_request.ref.git_ref,
    )


async def remove_build_data(
    db: AsyncSession,
    build_id: int,
) -> typing.List[typing.Dict[str, str]]:
    """
    Delete the build and every row that depends on it with set-based
    statements, without loading the build into the session.

    Returns the Pulp repositories of the build ({'name', 'pulp_href'}),
    which the caller removes from Pulp once the deletion is committed.
    """
    task_ids = select(models.BuildTask.id).where(
        models.BuildTask.build_id == build_id
    )
    test_task_ids = select(models.TestTask.id).where(
        models.TestTask.build_task_id.in_(task_ids)
    )
    pulp_repos = [
        {'name': name, 'pulp_href': pulp_href}
        for name, pulp_href in (
            await db.execute(
                select(models.Repository.name, models.Repository.pulp_href)
                .join(
                    models.BuildRepo,
                    models.BuildRepo.c.repository_id == models.Repository.id,
                )
                .where(models.BuildRepo.c.build_id == build_id)
            )
        ).all()
        if pulp_href
    ]
    # The test tasks use the test log repository of the build, the union
    # keeps any other repository they point to from blocking the deletion
    repo_ids = (
        (
            await db.execute(
                sqlalchemy.union(
                    select(models.BuildRepo.c.repository_id).where(
                        models.BuildRepo.c.build_id == build_id
                    ),
                    select(models.TestTask.repository_id).where(
                        models.TestTask.build_task_id.in_(task_ids),
                        models.TestTask.repository_id.is_not(None),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    # The modules of a modular build are created for this build only
    module_ids = (
        (
            await db.execute(
                select(models.BuildTaskRpmModuleMapping.c.rpm_module_id)
                .where(
                    models.BuildTaskRpmModuleMapping.c.build_task_id.in_(
                        task_ids
                    )
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    statements = (
        delete(models.BuildRepo).where(models.BuildRepo.c.build_id == build_id),
        delete(models.BuildPlatformFlavour).where(
            models.BuildPlatformFlavour.c.build_id == build_id
        ),
        delete(models.SignTask).where(models.SignTask.build_id == build_id),
        delete(models.BinaryRpm).where(models.BinaryRpm.build_id == build_id),
        delete(models.SourceRpm).where(models.SourceRpm.build_id == build_id),
        delete(models.PerformanceStats).where(
            models.PerformanceStats.build_task_id.in_(task_ids)
        ),
        delete(models.PerformanceStats).where(
            models.PerformanceStats.test_task_id.in_(test_task_ids)
        ),
        delete(models.TestTaskArtifact).where(
            models.TestTaskArtifact.test_task_id.in_(test_task_ids)
        ),
        delete(models.TestTask).where(
            models.TestTask.build_task_id.in_(task_ids)
        ),
        # errata_to_albs_packages and new_errata_to_albs_packages
        # rows go away with the artifacts (ON DELETE CASCADE)
        delete(models.BuildTaskArtifact).where(
            models.BuildTaskArtifact.build_task_id.in_(task_ids)
        ),
        delete(models.BuildTaskDependency).where(
            sqlalchemy.or_(
                models.BuildTaskDependency.c.build_task_id.in_(task_ids),
                models.BuildTaskDependency.c.build_task_dependency.in_(
                    task_ids
                ),
            )
        ),
        delete(models.BuildTaskRpmModuleMapping).where(
            models.BuildTaskRpmModuleMapping.c.build_task_id.in_(task_ids)
        ),
    )
    for statement in statements:
        await db.execute(statement)
    if repo_ids:
        await db.execute(
            delete(models.Repository).where(models.Repository.id.in_(repo_ids))
        )
    ref_ids = (
        (
            await db.execute(
                delete(models.BuildTask)
                .where(models.BuildTask.build_id == build_id)
                .returning(models.BuildTask.ref_id)
            )
        )
        .scalars()
        .all()
    )
    await db.execute(
        delete(models.BuildDependency).where(
            sqlalchemy.or_(
                models.BuildDependency.c.build_dependency == build_id,
                models.BuildDependency.c.build_id == build_id,
            )
        )
    )
    if ref_ids:
        await db.execute(
            delete(models.BuildTaskRef).where(
                models.BuildTaskRef.id.in_(set(ref_ids))
            )
        )
    if module_ids:
        # Keep a module another build task still uses
        await db.execute(
            delete(models.RpmModule).where(
                models.RpmModule.id.in_(module_ids),
                ~sqlalchemy.exists().where(
                    models.BuildTaskRpmModuleMapping.c.rpm_module_id
                    == models.RpmModule.id
                ),
            )
        )
    await db.execute(delete(models.Build).where(models.Build.id == build_id))
    return pulp_repos


async def check_build_permission(
    db: AsyncSession,
    build_id: int,
    user: models.User,
    action: actions.Action,
):
    """
    Raises PermissionDenied unless the user can perform the action on
    the build: its owner, a member of its team whose role allows the action
    or a superuser. A missing build is left to the caller to report.
    """
    if user.is_superuser:
        return
    build = (
        (
            await db.execute(
                select(models.Build)
                .where(models.Build.id == build_id)
                .options(
                    selectinload(models.Build.team).selectinload(
                        models.Team.roles
                    ),
                )
            )
        )
        .scalars()
        .first()
    )
    if build is None or build.owner_id == user.id:
        return
    db_user = (
        (
            await db.execute(
                select(models.User)
                .where(models.User.id == user.id)
                .options(
                    selectinload(models.User.roles).selectinload(
                        models.UserRole.actions
                    ),
                )
            )
        )
        .scalars()
        .first()
    )
    if not has_team_action(build.team, db_user, action.name):
        deny(
            f'User does not have permissions to perform "{action.name}" '
            f'on build {build_id}',
            check=f'build:{action.name}',
            user_id=user.id,
        )


async def remove_build_job(db: AsyncSession, build_id: int):
    build = (
        (
            await db.execute(
                select(models.Build)
                .where(models.Build.id == build_id)
                .options(selectinload(models.Build.products))
            )
        )
        .scalars()
        .first()
    )
    if build is None:
        raise DataNotFoundError(f'Build with {build_id} not found')
    if build.products:
        product_names = "\n".join((product.name for product in build.products))
        raise BuildError(
            f"Cannot delete Build={build_id}, "
            f"build contains in following products:\n{product_names}"
        )
    if build.released:
        raise BuildError(f"Build with {build_id} is released")
    pulp_repos = await remove_build_data(db, build_id)
    # Pulp repositories are removed in the background and only after
    # the build is gone from the database, so a failed deletion leaves
    # an orphan in Pulp rather than a build pointing to nothing
    await db.commit()
    queue_pulp_repos_removal(build_id, pulp_repos)


def queue_pulp_repos_removal(
    build_id: int,
    pulp_repos: typing.List[typing.Dict[str, str]],
):
    """
    Queue the removal of the Pulp repositories of a build deleted and
    committed already. A failure to queue it doesn't undo the deletion:
    the repositories are logged to be removed from Pulp by hand.
    """
    if not pulp_repos:
        return
    try:
        remove_build_pulp_repos.send(pulp_repos)
    except Exception:
        logging.exception(
            'Build %d is deleted, but the removal of its Pulp repositories '
            'cannot be queued, remove them by hand: %s',
            build_id,
            ' '.join(repo['pulp_href'] for repo in pulp_repos),
        )
