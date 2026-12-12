import asyncio
import datetime
import logging
import typing
import urllib.parse
from collections import defaultdict
from dataclasses import dataclass
from types import SimpleNamespace

from fastapi_sqla import open_async_session
from sqlalchemy import or_, update, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from alws import models
from alws.config import settings
from alws.constants import GenKeyStatus, SignStatus
from alws.crud.user import get_user
from alws.dependencies import get_async_db_key
from alws.errors import (
    BuildAlreadySignedError,
    DataNotFoundError,
    GenKeyError,
    PermissionDenied,
    SignError,
)
from alws.perms import actions
from alws.perms.authorization import can_perform
from alws.perms.dependencies import (
    has_required_service_token,
    has_system_action,
)
from alws.pulp_models import RpmPackage
from alws.schemas import sign_schema
from alws.utils.copr import create_product_sign_key_repo
from alws.utils.debuginfo import is_debuginfo_rpm
from alws.utils.pulp_client import PulpClient
from alws.utils.pulp_utils import get_rpm_packages_by_checksums
from alws.utils.rpm_package import get_rpm_packages_info


def _get_artifacts_sha256(
    artifacts: typing.List[models.BuildTaskArtifact],
) -> typing.Dict[int, typing.Optional[str]]:
    """
    Returns the sha256 checksum of every artifact, by artifact id,
    or None for an artifact without an href or whose package or package
    file is not found in Pulp.

    The checksum is looked up in Pulp by the artifact's current href.
    The checksum recorded in the artifact meta when the build finished
    is not used: the href of a noarch artifact is later pointed to the
    package built for another architecture, which can differ from the
    one the meta was recorded for.
    """
    with_href = [artifact for artifact in artifacts if artifact.href]
    pulp_info = get_rpm_packages_info(with_href) if with_href else {}
    return {
        artifact.id: pulp_info.get(artifact.href, {}).get("sha256")
        for artifact in artifacts
    }


@dataclass(eq=True, frozen=True)
class RepoUniqueKey:
    arch: str
    debug: bool
    platform_id: int


async def __get_build_repos(
    db: AsyncSession,
    build_id: int,
    build: typing.Optional[models.Build] = None,
) -> dict[RepoUniqueKey, models.Repository]:
    logging.info("Get repositories for %s Build", build_id)
    if not build:
        builds = await db.execute(
            select(models.Build)
            .where(models.Build.id == build_id)
            .options(selectinload(models.Build.repos))
        )
        build = builds.scalars().first()
    return {
        RepoUniqueKey(
            arch=repo.arch,
            debug=repo.debug,
            platform_id=repo.platform_id,
        ): repo
        for repo in build.repos
        if repo.type == "rpm" and not repo.production
    }


def __get_package_url(base_url: str, package_name: str) -> str:
    pkg_first_letter = package_name[0].lower()
    return urllib.parse.urljoin(
        base_url, f"Packages/{pkg_first_letter}/{package_name}"
    )


async def get_sign_tasks(
    db: AsyncSession,
    build_id: typing.Optional[int] = None,
) -> typing.List[models.SignTask]:
    query = select(models.SignTask)
    if build_id:
        query = query.where(models.SignTask.build_id == build_id)
    query = query.options(selectinload(models.SignTask.sign_key))
    result = await db.execute(query)
    return result.scalars().all()


async def get_gen_key_task(
    db: AsyncSession,
    gen_key_task_id: int,
) -> models.GenKeyTask:
    gen_key_tasks = await db.execute(
        select(models.GenKeyTask)
        .where(models.GenKeyTask.id == gen_key_task_id)
        .options(
            selectinload(models.GenKeyTask.product).selectinload(
                models.Product.repositories
            ),
            selectinload(models.GenKeyTask.product).selectinload(
                models.Product.owner
            ),
            selectinload(models.GenKeyTask.product)
            .selectinload(models.Product.team)
            .selectinload(models.Team.roles),
        )
    )
    return gen_key_tasks.scalars().first()


async def create_gen_key_task(
    db: AsyncSession,
    product: models.Product,
    user: models.User,
) -> models.GenKeyTask:
    user = await get_user(db, user.id)
    if not can_perform(product, user, actions.GenKey.name):
        raise PermissionDenied(
            'User does not have permissions '
            'to generate sign key for that product'
        )
    gen_key_task = models.GenKeyTask(
        status=GenKeyStatus.IDLE,
        product=product,
        product_id=product.id,
    )
    db.add(gen_key_task)
    await db.flush()
    await db.refresh(gen_key_task)
    return await get_gen_key_task(db=db, gen_key_task_id=gen_key_task.id)


async def create_sign_task(
    db: AsyncSession,
    payload: sign_schema.SignTaskCreate,
    user_id: int,
) -> models.SignTask:
    user = await get_user(db, user_id)
    builds = await db.execute(
        select(models.Build)
        .where(models.Build.id == payload.build_id)
        .options(
            selectinload(models.Build.source_rpms),
            selectinload(models.Build.binary_rpms),
            selectinload(models.Build.owner)
            .selectinload(models.User.roles)
            .selectinload(models.UserRole.actions),
            selectinload(models.Build.team)
            .selectinload(models.Team.roles)
            .selectinload(models.UserRole.actions),
        )
    )
    build = builds.scalars().first()
    if not build:
        raise DataNotFoundError(
            f"Build with ID {payload.build_id} does not exist"
        )
    if build.signed:
        raise BuildAlreadySignedError(
            f"Build with ID {payload.build_id} is already signed"
        )
    if not build.source_rpms or not build.binary_rpms:
        raise ValueError(
            f"No built packages in build with ID {payload.build_id}"
        )
    sign_keys = await db.execute(
        select(models.SignKey)
        .where(models.SignKey.id == payload.sign_key_id)
        .options(
            selectinload(models.SignKey.owner),
            selectinload(models.SignKey.roles).selectinload(
                models.UserRole.actions
            ),
        )
    )
    sign_key = sign_keys.scalars().first()

    if not sign_key:
        raise DataNotFoundError(
            f"Sign key with ID {payload.sign_key_id} does not exist"
        )

    if not can_perform(build, user, actions.SignBuild.name):
        raise PermissionDenied(
            "User does not have permissions to sign this build"
        )
    if not can_perform(sign_key, user, actions.UseSignKey.name):
        raise PermissionDenied(
            "User does not have permissions to use this sign key"
        )

    if not sign_key.active:
        raise PermissionDenied(
            "This sign key is inactive"
        )

    sign_task = models.SignTask(
        status=SignStatus.IDLE,
        build_id=payload.build_id,
        sign_key_id=payload.sign_key_id,
    )
    db.add(sign_task)
    await db.flush()
    await db.refresh(sign_task)
    sign_tasks = await db.execute(
        select(models.SignTask)
        .where(models.SignTask.id == sign_task.id)
        .options(selectinload(models.SignTask.sign_key))
    )
    return sign_tasks.scalars().first()


async def can_use_key_for_sync_sign(
    db: AsyncSession,
    user: models.User,
    keyid: str,
) -> bool:
    """
    Tells if the user can have arbitrary content signed with the key:
    either it's a service account, or the user may use the key itself.
    A service account may use any key only with a token the node endpoints
    accept: once settings.service_token_required is on, a token with an
    ID, see alws.perms.dependencies.require_service().
    """
    if await has_system_action(
        db, user, actions.ActAsService
    ) and has_required_service_token(user):
        return True
    sign_key = (
        (
            await db.execute(
                select(models.SignKey)
                .where(
                    models.SignKey.keyid == keyid,
                    models.SignKey.active.is_(True),
                )
                .options(
                    selectinload(models.SignKey.owner),
                    selectinload(models.SignKey.roles).selectinload(
                        models.UserRole.actions
                    ),
                )
            )
        )
        .scalars()
        .first()
    )
    if not sign_key or not sign_key.owner:
        return False
    db_user = await get_user(db, user.id)
    return can_perform(sign_key, db_user, actions.UseSignKey.name)


async def requeue_stale_sign_tasks(db: AsyncSession) -> None:
    """
    Hands out again the sign tasks taken more than sign_task_timeout_minutes
    ago and not completed, like build tasks whose node stopped pinging
    them: the sign node may be gone, or its token revoked, and nothing
    else returns them to the queue. The task is no longer bound to the
    token that took it.

    The time is counted from ts, which taking a task sets to the time it
    was taken and reporting its result pushes 2 hours ahead, so a task
    whose result was reported and never processed is handed out again
    too. Only tasks with taken_at are considered: those taken before it
    was recorded are left as they are, even with a ts from a reported
    result, so that deploying this doesn't sign them again.
    """
    expired = datetime.datetime.utcnow() - datetime.timedelta(
        minutes=settings.sign_task_timeout_minutes
    )
    # SKIP LOCKED: a sign node polling at the same time requeues the
    # rest, instead of both waiting on each other's rows
    stale = (
        select(models.SignTask.id)
        .where(
            models.SignTask.status == SignStatus.IN_PROGRESS,
            models.SignTask.taken_at.is_not(None),
            models.SignTask.ts < expired,
        )
        .with_for_update(skip_locked=True)
    )
    await db.execute(
        update(models.SignTask)
        .where(models.SignTask.id.in_(stale.scalar_subquery()))
        .values(status=SignStatus.IDLE, claimed_by=None, taken_at=None)
        .execution_options(synchronize_session=False)
    )


async def requeue_stale_gen_key_tasks(db: AsyncSession) -> None:
    """
    The same as requeue_stale_sign_tasks() for community key generation
    tasks, with gen_key_task_timeout_minutes. Their ts is set only when
    a task is taken, and only since it was recorded, so tasks taken
    before have none and are left as they are.
    """
    expired = datetime.datetime.utcnow() - datetime.timedelta(
        minutes=settings.gen_key_task_timeout_minutes
    )
    # SKIP LOCKED: a sign node polling at the same time requeues the
    # rest, instead of both waiting on each other's rows
    stale = (
        select(models.GenKeyTask.id)
        .where(
            models.GenKeyTask.status == GenKeyStatus.IN_PROGRESS,
            models.GenKeyTask.ts.is_not(None),
            models.GenKeyTask.ts < expired,
        )
        .with_for_update(skip_locked=True)
    )
    await db.execute(
        update(models.GenKeyTask)
        .where(models.GenKeyTask.id.in_(stale.scalar_subquery()))
        .values(status=GenKeyStatus.IDLE, claimed_by=None)
        .execution_options(synchronize_session=False)
    )


async def get_available_gen_key_task(
    db: AsyncSession,
    claimed_by: typing.Optional[str] = None,
) -> typing.Optional[models.GenKeyTask]:
    await requeue_stale_gen_key_tasks(db)
    gen_key_tasks = await db.execute(
        select(models.GenKeyTask)
        .where(models.GenKeyTask.status == GenKeyStatus.IDLE)
        .options(
            selectinload(models.GenKeyTask.product).selectinload(
                models.Product.owner
            ),
        )
        # Same queue pop as for sign tasks: the row lock makes the claim
        # exclusive when two sign nodes poll at the same time, and SKIP
        # LOCKED hands the second one the next task.
        .order_by(models.GenKeyTask.id.asc())
        .with_for_update(skip_locked=True, of=models.GenKeyTask)
        .limit(1)
    )
    gen_key_task = gen_key_tasks.scalars().first()
    if not gen_key_task:
        return None
    await db.execute(
        update(models.GenKeyTask)
        .where(models.GenKeyTask.id == gen_key_task.id)
        .values(
            status=GenKeyStatus.IN_PROGRESS,
            claimed_by=claimed_by,
            ts=datetime.datetime.utcnow(),
        )
    )
    await db.refresh(gen_key_task)
    return gen_key_task


async def _fail_sign_task(
    db: AsyncSession,
    sign_task_id: int,
    error_message: str,
):
    """
    Fails a sign task that cannot be handed out, so that it does not
    keep the tasks after it from being handed out.
    """
    logging.error("Sign task %s: %s", sign_task_id, error_message)
    await db.execute(
        update(models.SignTask)
        .where(models.SignTask.id == sign_task_id)
        .values(status=SignStatus.FAILED, error_message=error_message)
    )
    await db.flush()


async def get_available_sign_task(
    db: AsyncSession,
    key_ids: typing.List[str],
    claimed_by: typing.Optional[str] = None,
) -> typing.Dict[str, typing.Any]:
    await requeue_stale_sign_tasks(db)
    sign_tasks = await db.execute(
        select(models.SignTask)
        .join(models.SignTask.sign_key)
        .where(
            models.SignTask.status == SignStatus.IDLE,
            models.SignKey.keyid.in_(key_ids),
            or_(
                models.SignTask.ts <= datetime.datetime.utcnow(),
                models.SignTask.ts.is_(None),
            ),
        )
        .options(selectinload(models.SignTask.sign_key))
        # Same queue pop as the build and test dispatchers. Beyond the cost
        # of fetching every idle task to use one, the unlocked read followed
        # by the unconditional UPDATE below let two sign nodes polling at the
        # same time claim the same task; the row lock makes the claim
        # exclusive, and SKIP LOCKED keeps the second node moving.
        .order_by(models.SignTask.id.asc())
        .with_for_update(skip_locked=True, of=models.SignTask)
        .limit(1)
    )
    sign_task = sign_tasks.scalars().first()
    if not sign_task:
        return {}

    now = datetime.datetime.utcnow()
    await db.execute(
        update(models.SignTask)
        .where(models.SignTask.id == sign_task.id)
        .values(
            status=SignStatus.IN_PROGRESS,
            claimed_by=claimed_by,
            ts=now,
            taken_at=now,
        )
    )

    build_src_rpms = await db.execute(
        select(models.SourceRpm)
        .where(models.SourceRpm.build_id == sign_task.build_id)
        .options(
            selectinload(models.SourceRpm.artifact)
            .selectinload(models.BuildTaskArtifact.build_task)
            .selectinload(models.BuildTask.platform)
        )
    )
    build_src_rpms = build_src_rpms.scalars().all()
    if not build_src_rpms:
        await _fail_sign_task(
            db, sign_task.id, "The build has no source packages to sign"
        )
        return {}
    build_binary_rpms = await db.execute(
        select(models.BinaryRpm)
        .where(models.BinaryRpm.build_id == sign_task.build_id)
        .options(
            selectinload(models.BinaryRpm.artifact)
            .selectinload(models.BuildTaskArtifact.build_task)
            .selectinload(models.BuildTask.platform)
        )
    )
    build_binary_rpms = build_binary_rpms.scalars().all()
    if not build_binary_rpms:
        await _fail_sign_task(
            db, sign_task.id, "The build has no binary packages to sign"
        )
        return {}
    checksums = _get_artifacts_sha256([
        rpm.artifact for rpm in (*build_src_rpms, *build_binary_rpms)
    ])
    no_checksum = sorted(
        rpm.artifact.name
        for rpm in (*build_src_rpms, *build_binary_rpms)
        if not checksums.get(rpm.artifact.id)
    )
    if no_checksum:
        # the sign node checks every downloaded package against its
        # checksum, a package without one cannot be signed
        await _fail_sign_task(
            db,
            sign_task.id,
            "Cannot find the sha256 checksum of the packages: "
            + ", ".join(no_checksum),
        )
        return {}
    sign_task_payload = {
        "id": sign_task.id,
        "build_id": sign_task.build_id,
        "keyid": sign_task.sign_key.keyid,
        "sign_files": bool(sign_task.sign_key.add_files_signature),
    }
    packages = []
    no_repo = []

    repo_mapping = await __get_build_repos(db, sign_task.build_id)
    for src_rpm in build_src_rpms:
        build_task = src_rpm.artifact.build_task
        repo_unique_key = RepoUniqueKey(
            arch='src',
            debug=False,
            platform_id=build_task.platform_id,
        )
        repo = repo_mapping.get(repo_unique_key)
        if repo is None:
            no_repo.append(src_rpm.artifact.name)
            continue
        packages.append({
            "id": src_rpm.artifact.id,
            "name": src_rpm.artifact.name,
            "cas_hash": src_rpm.artifact.cas_hash,
            "checksum": checksums[src_rpm.artifact.id],
            "checksum_type": "sha256",
            "arch": "src",
            "type": "rpm",
            "download_url": __get_package_url(repo.url, src_rpm.artifact.name),
            "platform_id": build_task.platform_id,
            "platform_name": (
                build_task.platform.name if build_task.platform else None
            ),
        })

    for binary_rpm in build_binary_rpms:
        build_task = binary_rpm.artifact.build_task
        debug = is_debuginfo_rpm(binary_rpm.artifact.name)
        repo_unique_key = RepoUniqueKey(
            arch=build_task.arch,
            debug=debug,
            platform_id=build_task.platform_id,
        )
        repo = repo_mapping.get(repo_unique_key)
        if repo is None:
            no_repo.append(binary_rpm.artifact.name)
            continue
        packages.append({
            "id": binary_rpm.artifact.id,
            "name": binary_rpm.artifact.name,
            "cas_hash": binary_rpm.artifact.cas_hash,
            "checksum": checksums[binary_rpm.artifact.id],
            "checksum_type": "sha256",
            "arch": build_task.arch,
            "type": "rpm",
            "download_url": __get_package_url(
                repo.url, binary_rpm.artifact.name
            ),
            "platform_id": build_task.platform_id,
            "platform_name": (
                build_task.platform.name if build_task.platform else None
            ),
        })
    if no_repo:
        # the packages cannot be downloaded by the sign node
        await _fail_sign_task(
            db,
            sign_task.id,
            "Cannot find the build repository of the packages: "
            + ", ".join(sorted(no_repo)),
        )
        return {}
    sign_task_payload["packages"] = packages
    await db.flush()
    return sign_task_payload


async def get_sign_task(
    db: AsyncSession,
    sign_task_id: int,
) -> models.SignTask:
    sign_tasks = await db.execute(
        select(models.SignTask)
        .where(models.SignTask.id == sign_task_id)
        .options(selectinload(models.SignTask.sign_key))
    )
    return sign_tasks.scalars().first()


async def accept_sign_task_report(
    db: AsyncSession,
    sign_task_id: int,
) -> bool:
    """
    Postpones the time a sign task can be handed out again for a report
    of it to be processed, and returns whether the report is to be
    processed.

    The processing of a report holds the task row locked, for as long as
    the signed packages take to be added in Pulp. A sign node that gets
    no answer in time repeats its report, which must not wait for the
    earlier one to be processed either: a locked task is skipped and
    the report is not processed again. A report of a task that does not
    exist is not processed either.
    """
    sign_task = await db.scalar(
        select(models.SignTask)
        .where(models.SignTask.id == sign_task_id)
        .with_for_update(skip_locked=True)
    )
    if sign_task is None:
        logging.warning(
            "Sign task %s is being processed or does not exist, "
            "its report is not processed again",
            sign_task_id,
        )
        return False
    sign_task.ts = datetime.datetime.utcnow() + datetime.timedelta(hours=2)
    await db.flush()
    return True


async def complete_gen_key_task(
    gen_key_task_id: int,
    payload: sign_schema.GenKeyTaskComplete,
    db: AsyncSession,
) -> typing.Optional[models.SignKey]:
    gen_key_task = await get_gen_key_task(
        db=db,
        gen_key_task_id=gen_key_task_id,
    )
    if not gen_key_task:
        raise GenKeyError(f'Gen key task with id "{gen_key_task_id}" is absent')
    if payload.success:
        task_status = GenKeyStatus.COMPLETED
        error_message = None
    else:
        task_status = GenKeyStatus.FAILED
        error_message = payload.error_message
    await db.execute(
        update(models.GenKeyTask)
        .where(models.GenKeyTask.id == gen_key_task_id)
        .values(
            status=task_status,
            error_message=error_message,
        )
    )
    if not payload.success:
        return
    sign_key_repo = next(
        (r for r in gen_key_task.product.repositories if r.type == 'sign_key'),
        None,
    )
    pulp_client = PulpClient(
        settings.pulp_host,
        settings.pulp_user,
        settings.pulp_password,
    )
    if not sign_key_repo:
        repo_name, repo_url, repo_href = await create_product_sign_key_repo(
            pulp_client=pulp_client,
            owner_name=gen_key_task.product.owner.username,
            product_name=gen_key_task.product.name,
            product_id=gen_key_task.product.id,
        )
        sign_key_repo = models.Repository(
            name=repo_name,
            url=repo_url,
            arch='sign_key',
            pulp_href=repo_href,
            debug=False,
            production=True,
        )
        db.add(sign_key_repo)
    result = await pulp_client.get_files(
        relative_path=payload.file_name,
    )
    if not result:
        await pulp_client.create_file(
            file_name=payload.file_name,
            artifact_href=payload.sign_key_href,
            repo=sign_key_repo.pulp_href,
        )
    sign_key_url = urllib.parse.urljoin(
        sign_key_repo.url,
        payload.file_name,
    )
    roles = [r for r in gen_key_task.product.team.roles if 'signer' in r.name]

    await db.execute(
        update(models.SignKey).where(
            and_(models.SignKey.product_id == gen_key_task.product.id,
                 models.SignKey.active)
        ).values(active=False, archived=datetime.datetime.utcnow())
    )
    await db.commit()

    sign_key = models.SignKey(
        name=payload.key_name,
        description=f'Community key "{payload.key_name}"',
        is_community=True,
        keyid=payload.key_id,
        fingerprint=payload.fingerprint,
        public_url=sign_key_url,
        product_id=gen_key_task.product_id,
        product=gen_key_task.product,
        roles=roles,
        owner=gen_key_task.product.owner,
    )
    db.add(sign_key)
    await db.flush()
    await db.refresh(sign_key)
    return sign_key


def _get_mapping_rpm_per_platform(
    rpms: typing.List[typing.Union[models.SourceRpm, models.BinaryRpm]],
) -> dict[str, int]:
    return {
        rpm.artifact.name: rpm.artifact.build_task.platform_id for rpm in rpms
    }


def _get_rpm_file_name(package: typing.Any) -> str:
    """
    Returns the file name of an RPM package given by its name, version,
    release and arch, which the names of build artifacts are.
    """
    return (
        f"{package.name}-{package.version}-{package.release}"
        f".{package.arch}.rpm"
    )


def _check_signed_packages(
    reported: typing.List[sign_schema.SignedRpmInfo],
    expected: typing.Dict[int, typing.Tuple[str, str]],
) -> typing.Tuple[
    typing.List[sign_schema.SignedRpmInfo], typing.Optional[str]
]:
    """
    Checks the packages a sign node reports as signed against the ones
    the task covers, given as (name, arch) by artifact id.

    Returns the reported packages with the name and arch of their
    artifact, and an error message if the report does not cover exactly
    the packages of the task.
    """
    reported_ids = [package.id for package in reported]
    duplicated = sorted(
        {pkg_id for pkg_id in reported_ids if reported_ids.count(pkg_id) > 1}
    )
    if duplicated:
        return [], f"Packages reported more than once: {duplicated}"
    unexpected = sorted(set(reported_ids) - set(expected))
    if unexpected:
        return [], f"Packages that are not part of the task: {unexpected}"
    missing = sorted(set(expected) - set(reported_ids))
    if missing:
        return [], (
            "Packages of the task are not reported as signed: "
            + ", ".join(expected[pkg_id][0] for pkg_id in missing)
        )
    checked = []
    for package in reported:
        name, arch = expected[package.id]
        if package.name != name or (
            package.arch is not None and package.arch != arch
        ):
            return [], (
                f"Package {package.id} is reported as "
                f"{package.name} ({package.arch}), expected {name} ({arch})"
            )
        checked.append(package.model_copy(update={"name": name, "arch": arch}))
    return checked, None


def _get_unsigned_checksums(
    artifacts: typing.List[models.BuildTaskArtifact],
) -> typing.Set[str]:
    """
    Returns the sha256 checksums of the packages of an unsigned build:
    the ones the artifacts point to in Pulp, which are handed out for
    signing, and the ones they were built as, recorded in their meta.

    The href of a noarch artifact is pointed to the package built for
    another architecture once every architecture is built, and the
    package it was built as stays in Pulp unsigned, with the same file
    name. Its checksum is kept in the meta, as 'built_sha256' or, for
    artifacts pointed to another package before that was done, as
    'sha256'.
    """
    checksums = set(_get_artifacts_sha256(artifacts).values())
    for artifact in artifacts:
        meta = artifact.meta or {}
        checksums.add(meta.get("sha256"))
        checksums.add(meta.get("built_sha256"))
    checksums.discard(None)
    return checksums


def _check_packages_changed(
    reported: typing.List[sign_schema.SignedRpmInfo],
    unsigned_checksums: typing.Set[str],
) -> typing.Optional[str]:
    """
    Returns an error message if a package reported as signed has the
    checksum of a package of the build before signing.

    Signing always changes a package: the sign node replaces its
    signature with a new one, which carries its creation time, even
    when the package is already signed with the same key.
    """
    unchanged = sorted(
        package.name
        for package in reported
        if package.sha256 in unsigned_checksums
    )
    if unchanged:
        return (
            "Packages reported as signed are packages of the build "
            "before signing: " + ", ".join(unchanged)
        )
    return None


async def complete_sign_task(
    sign_task_id: int,
    payload: sign_schema.SignTaskComplete,
) -> typing.Optional[models.SignTask]:
    async def __process_single_package(
        pkg: sign_schema.SignedRpmInfo,
        pulp_db_packages: typing.Dict[str, RpmPackage],
    ) -> typing.Tuple[str, dict]:
        sha256 = None
        file_name = None
        rpm_pkg = pulp_db_packages.get(pkg.sha256)
        if rpm_pkg:
            new_pkg_href = rpm_pkg.pulp_href
            sha256 = pkg.sha256
            file_name = _get_rpm_file_name(rpm_pkg)
        else:
            new_pkg_href = await pulp_client.create_rpm_package(
                pkg.name, pkg.href
            )
            if new_pkg_href:
                package_info = await pulp_client.get_rpm_package(
                    new_pkg_href,
                    include_fields=[
                        "sha256",
                        "name",
                        "version",
                        "release",
                        "arch",
                    ],
                )
                sha256 = package_info["sha256"]
                file_name = _get_rpm_file_name(
                    SimpleNamespace(**package_info)
                )
        logging.debug("Process single package %s", pkg.id)
        return pkg.name, {
            "id": pkg.id,
            "href": new_pkg_href,
            "sha256": sha256,
            "file_name": file_name,
            "original_sha256": pkg.sha256,
            "cas_hash": pkg.cas_hash,
        }

    async def __failed_post_processing(
        task: models.SignTask,
        statistics: dict,
        error_message: str,
    ) -> models.SignTask:
        logging.info("Sign task %s failed: %s", sign_task_id, error_message)
        finish_time = datetime.datetime.utcnow()
        statistics["web_server_processing_time"] = int(
            (finish_time - start_time).total_seconds()
        )
        task.stats = statistics
        task.status = SignStatus.FAILED
        task.error_message = error_message
        db.add(task)
        await db.flush()
        await db.refresh(task)
        return task

    async def __already_signed() -> models.SignTask:
        logging.error(
            "Sign task %s: build %s is already signed",
            sign_task_id,
            build_id,
        )
        return await __failed_post_processing(
            sign_task,
            stats,
            f"Build {build_id} is already signed",
        )

    task_started_time = None
    if getattr(payload, "stats", None) and isinstance(payload.stats, dict):
        task_started_time = payload.stats.pop("sign_task_start_time", None)
        if task_started_time:
            task_started_time = datetime.datetime.fromisoformat(
                task_started_time,
            )
        stats = payload.stats.copy()
    else:
        stats = {}

    start_time = datetime.datetime.utcnow()
    similar_rpms_mapping = defaultdict(list)
    packages_to_add = defaultdict(list)
    srpms_mapping = defaultdict(list)

    logging.info("Start processing task %s", sign_task_id)
    async with open_async_session(key=get_async_db_key()) as db:
        # The row lock, held until the report is processed, keeps two
        # reports of the same task from both finding it in progress
        sign_tasks = await db.execute(
            select(models.SignTask)
            .where(models.SignTask.id == sign_task_id)
            .options(selectinload(models.SignTask.sign_key))
            .with_for_update(of=models.SignTask)
        )
        sign_task = sign_tasks.scalars().first()
        if not sign_task:
            logging.error(
                "Sign task %s does not exist, its report is ignored",
                sign_task_id,
            )
            return None
        # Only a task handed out to a sign node can be completed, once
        if sign_task.status != SignStatus.IN_PROGRESS:
            logging.error(
                "Sign task %s is not in progress (status %s), "
                "its report is ignored",
                sign_task_id,
                sign_task.status,
            )
            return sign_task
        # The task, not the report, says which build and key are signed
        build_id = sign_task.build_id
        if payload.build_id != build_id:
            logging.error(
                "Sign task %s is for build %s, but build %s is reported",
                sign_task_id,
                build_id,
                payload.build_id,
            )
            return await __failed_post_processing(
                sign_task,
                stats,
                f"Reported build {payload.build_id} does not match "
                f"the task build {build_id}",
            )
        builds = await db.execute(
            select(models.Build)
            .where(models.Build.id == build_id)
            .options(selectinload(models.Build.repos))
        )
        build = builds.scalars().first()
        # A build is signed once: no task is created for a signed build,
        # but tasks created while it was unsigned can still be handed out
        # after another one signed it. Its artifacts then point to the
        # signed packages, and the packages before signing are no longer
        # the ones a report is checked against. The build is not locked,
        # as the report is processed for minutes; another task of the build
        # completed meanwhile is caught when the build is marked as signed.
        if build.signed:
            return await __already_signed()
        source_rpms = await db.execute(
            select(models.SourceRpm)
            .where(models.SourceRpm.build_id == build_id)
            .options(
                selectinload(models.SourceRpm.artifact).selectinload(
                    models.BuildTaskArtifact.build_task,
                )
            )
        )
        source_rpms = source_rpms.scalars().all()
        binary_rpms = await db.execute(
            select(models.BinaryRpm)
            .where(models.BinaryRpm.build_id == build_id)
            .options(
                selectinload(models.BinaryRpm.artifact).selectinload(
                    models.BuildTaskArtifact.build_task,
                )
            )
        )
        binary_rpms = binary_rpms.scalars().all()

        for srpm in source_rpms:
            srpms_mapping[srpm.artifact.href].append(srpm.artifact)

        all_rpms = source_rpms + binary_rpms
        rpms_per_platforms_mapping = _get_mapping_rpm_per_platform(all_rpms)
        for rpm in all_rpms:
            similar_rpms_mapping[rpm.artifact.name].append(rpm)
        modified_items = []
        converted_packages = {}
        repo_mapping = await __get_build_repos(
            db, build_id, build=build
        )
        pulp_client = PulpClient(
            settings.pulp_host, settings.pulp_user, settings.pulp_password
        )

        if not payload.success:
            return await __failed_post_processing(
                sign_task,
                stats,
                payload.error_message or "Signing failed on the sign node",
            )

        # Check packages sign fingerprint, if it's not matching then
        # fast-fail the process
        logging.debug("Check packages sign fingerprint")
        for package in payload.packages or []:
            # Check that package fingerprint matches the requested
            if package.fingerprint != sign_task.sign_key.fingerprint:
                logging.error(
                    "Package %s is signed with a wrong GPG key %s, "
                    "expected fingerprint: %s",
                    package.name,
                    package.fingerprint,
                    sign_task.sign_key.fingerprint,
                )
                return await __failed_post_processing(
                    sign_task,
                    stats,
                    f"Package {package.name} is signed with a wrong key "
                    f"{package.fingerprint}",
                )
        # The task covers every source and binary package of the build,
        # as handed out by get_available_sign_task; all of them must be
        # signed, and each one is processed as the artifact it was sent as
        expected_packages = {
            rpm.artifact.id: (rpm.artifact.name, "src")
            for rpm in source_rpms
        }
        expected_packages.update({
            rpm.artifact.id: (rpm.artifact.name, rpm.artifact.build_task.arch)
            for rpm in binary_rpms
        })
        signed_packages, error_message = _check_signed_packages(
            payload.packages or [], expected_packages
        )
        if not error_message:
            error_message = _check_packages_changed(
                signed_packages,
                _get_unsigned_checksums([rpm.artifact for rpm in all_rpms]),
            )
        if error_message:
            logging.error("Sign task %s: %s", sign_task_id, error_message)
            return await __failed_post_processing(
                sign_task, stats, error_message
            )

        if signed_packages:
            # Map packages to architectures to add them into proper repositories
            package_arches_mapping = defaultdict(set)
            # Make mapping for conversion (name-href mapping)
            packages_to_convert = {}
            for package in signed_packages:
                package_arches_mapping[package.name].add(package.arch)
                if package.name not in packages_to_convert:
                    packages_to_convert[package.name] = package
            pulp_db_packages = get_rpm_packages_by_checksums(
                [pkg.sha256 for pkg in packages_to_convert.values()],
            )
            logging.info("Start processing packages for task %s", sign_task_id)
            results = await asyncio.gather(*(
                __process_single_package(package, pulp_db_packages)
                for package in packages_to_convert.values()
            ))
            converted_packages = dict(results)
            logging.info("Finish processing packages for task %s", sign_task_id)
            logging.info(
                "Updating href and add sign key for every srpm in project"
            )
            # check every package before changing any artifact, so that a
            # failed task leaves the build as it was
            for pkg_name, pkg_info in converted_packages.items():
                if not pkg_info["href"]:
                    error_message = f"Package {pkg_name} href is missing"
                elif not pkg_info["sha256"]:
                    error_message = (
                        f"Package {pkg_name} sha256 checksum is missing"
                    )
                elif pkg_info["sha256"] != pkg_info["original_sha256"]:
                    error_message = f"Package {pkg_name} checksum differs"
                elif pkg_info["file_name"] != pkg_name:
                    # the package is found by the checksum the sign node
                    # reports, or uploaded from the file it reports,
                    # neither of which may point the artifact to another
                    # package
                    error_message = (
                        f"Package {pkg_name} is reported as package "
                        f"{pkg_info['file_name']}"
                    )
                else:
                    continue
                logging.error("Sign task %s: %s", sign_task_id, error_message)
                return await __failed_post_processing(
                    sign_task, stats, error_message
                )
            for pkg_name, pkg_info in converted_packages.items():
                debug = is_debuginfo_rpm(pkg_name)
                for arch in package_arches_mapping.get(pkg_name, []):
                    repo_unique_key = RepoUniqueKey(
                        arch=arch,
                        debug=debug,
                        platform_id=rpms_per_platforms_mapping[pkg_name],
                    )
                    repo = repo_mapping[repo_unique_key]
                    packages_to_add[repo.pulp_href].append(pkg_info["href"])

            # The packages were uploaded for minutes: the build is checked
            # again before its repositories are changed, so that a task that
            # lost to another one of the build mostly leaves them alone
            if await db.scalar(
                select(models.Build.signed).where(models.Build.id == build_id)
            ):
                return await __already_signed()
            logging.info("Start modify repository for task %s", sign_task_id)
            await asyncio.gather(*(
                pulp_client.modify_repository(repo_href, add=packages)
                for repo_href, packages in packages_to_add.items()
            ))
            logging.info("Finish modify repository for task %s", sign_task_id)

        # The artifacts are changed and the build is marked as signed in a
        # savepoint, with no Pulp call left, so that the build row is locked
        # only until the commit. The artifacts are written before the build,
        # in the order the completion of a build task writes them. If another
        # task of the build marked it as signed meanwhile, the build is not
        # updated, and the artifacts are left as that task wrote them.
        savepoint = await db.begin_nested()
        for pkg_name, pkg_info in converted_packages.items():
            new_href = pkg_info["href"]
            for db_pkg in similar_rpms_mapping.get(pkg_name, []):
                # we should update href and add sign key
                # for every srpm in project
                db_sprms = srpms_mapping.get(db_pkg.artifact.href, [])
                for db_sprm in db_sprms:
                    db_sprm.href = new_href
                    db_sprm.sign_key = sign_task.sign_key
                    db_sprm.cas_hash = pkg_info["cas_hash"]
                    modified_items.append(db_sprm)

                db_pkg.artifact.href = new_href
                db_pkg.artifact.sign_key = sign_task.sign_key
                db_pkg.artifact.cas_hash = pkg_info["cas_hash"]
                modified_items.append(db_pkg)
                modified_items.append(db_pkg.artifact)
        db.add_all(modified_items)
        await db.flush()
        marked = await db.execute(
            update(models.Build)
            .where(
                models.Build.id == build_id,
                models.Build.signed.is_not(True),
            )
            .values(signed=True)
            .execution_options(synchronize_session=False)
        )
        if marked.rowcount != 1:
            await savepoint.rollback()
            return await __already_signed()
        await savepoint.commit()

        sign_task.status = SignStatus.COMPLETED
        sign_task.log_href = payload.log_href
        sign_task.error_message = payload.error_message

        finish_time = datetime.datetime.utcnow()
        stats["web_server_processing_time"] = int(
            (finish_time - start_time).total_seconds()
        )
        sign_task.stats = stats
        sign_task.started_at = task_started_time
        sign_task.finished_at = datetime.datetime.utcnow()

        db.add(sign_task)
        logging.info("Sign task %s is finished", sign_task_id)
        return sign_task


async def verify_signed_build(
    db: AsyncSession,
    build_id: int,
    platform_id: int,
) -> bool:
    build = await db.execute(
        select(models.Build)
        .where(models.Build.id == build_id)
        .options(
            selectinload(models.Build.source_rpms)
            .selectinload(models.SourceRpm.artifact)
            .selectinload(models.BuildTaskArtifact.sign_key),
            selectinload(models.Build.binary_rpms)
            .selectinload(models.BinaryRpm.artifact)
            .selectinload(models.BuildTaskArtifact.sign_key),
        )
    )
    build = build.scalars().first()
    if not build:
        raise DataNotFoundError(f"Build with ID {build_id} does not exist")
    if not build.signed:
        raise SignError(f"Build with ID {build_id} has not already signed")
    if not build.source_rpms or not build.binary_rpms:
        raise ValueError(f"No built packages in build with ID {build_id}")
    platform = await db.execute(
        select(models.Platform)
        .where(models.Platform.id == platform_id)
        .options(
            selectinload(models.Platform.sign_keys),
            selectinload(models.Platform.reference_platforms)
            .selectinload(models.Platform.sign_keys),
        )
    )
    platform = platform.scalars().first()
    if not platform:
        raise DataNotFoundError(f"{platform_id=} doesn't exist")
    if not platform.sign_keys:
        raise DataNotFoundError(f"{platform_id=} has no sign keys")
    first_sign_key, *_ = platform.sign_keys
    if not first_sign_key:
        raise DataNotFoundError(f"Sign key for {platform_id=} doesn't exist")

    all_rpms = build.source_rpms + build.binary_rpms
    compatible_platforms = await platform.get_compatible_release_platforms(db)
    platform_names = set()
    all_sign_keys = set()
    for platform in compatible_platforms:
        if not platform.sign_keys:
            continue
        all_sign_keys.update(platform.sign_keys)
        platform_names.add(platform.name)

    for rpm in all_rpms:
        if rpm.artifact.sign_key not in all_sign_keys:
            raise SignError(
                f'Sign key "{rpm.artifact.sign_key}" '
                f'for "{rpm.artifact.name}" package '
                "doesn't match with sign keys "
                f'from "{platform_names}" platform(s)'
            )
    return True
