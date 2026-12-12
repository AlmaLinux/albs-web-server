import asyncio
import copy
import datetime
import logging
import re
import traceback
import typing
from abc import ABCMeta, abstractmethod
from collections import defaultdict
from types import SimpleNamespace

from immudb_wrapper import ImmudbWrapper
from sqlalchemy import or_, tuple_, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from alws import models
from alws.config import settings
from alws.constants import (
    LOWEST_PRIORITY,
    BeholderKey,
    BeholderMatchMethod,
    ErrataPackageStatus,
    ErrataReleaseStatus,
    PackageNevra,
    ReleasePackageTrustness,
    ReleaseStatus,
    RepoType,
)
from alws.crud import products as product_crud
from alws.crud import sign_task
from alws.crud import user as user_crud
from alws.errors import (
    DataNotFoundError,
    EmptyReleasePlan,
    MissingRepository,
    PermissionDenied,
    ReleaseLogicError,
    ReleaseStateError,
    SignError,
)
from alws.perms import actions
from alws.perms.authorization import can_perform
from alws.pulp_models import RpmPackage
from alws.schemas import release_schema
from alws.utils.beholder_client import BeholderClient
from alws.utils.debuginfo import clean_debug_name, is_debuginfo_rpm
from alws.utils.errata import get_nevra, is_errata_package_matched
from alws.utils.github_integration_helper import (
    close_issues,
)
from alws.utils.measurements import (
    class_measure_work_time_async,
    measure_stage,
    record_stage,
)
from alws.utils.modularity import IndexWrapper
from alws.utils.parsing import (
    clean_release,
    get_clean_distr_name,
    get_source_srpm_name,
)
from alws.utils.pulp_client import PulpClient
from alws.utils.pulp_utils import (
    get_content_ids_in_repository,
    get_rpm_packages_by_ids,
    get_rpm_packages_from_repositories,
    get_rpm_packages_from_repository,
    get_uuid_from_pulp_href,
)

BEHOLDER_PLAN_STAGES = (
    "beholder_requests",
    "beholder_cache_build",
    "release_repos_matching",
)

# plan packages grouped by name, version and cleaned release
GroupedRpms = typing.Dict[typing.Tuple[str, str, str], typing.List[dict]]
# name, stream, version, context and arch of a module
ModuleKey = typing.Tuple[str, str, str, str, str]


class PartialRevertError(ReleaseLogicError):
    """Packages were removed from some repositories only."""

    def __init__(self, message: str, removed_hrefs: typing.List[str]):
        super().__init__(message)
        self.removed_hrefs = removed_hrefs


def is_lock_not_available(error: DBAPIError) -> bool:
    """
    Tells if the error is PostgreSQL's lock_not_available, raised by
    SELECT ... FOR UPDATE NOWAIT for a row another transaction locks.
    """
    orig = getattr(error, "orig", None)
    code = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    return code == "55P03"


def _as_float(value: str) -> typing.Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "CommunityReleasePlanner",
    "AlmaLinuxReleasePlanner",
    "get_releaser_class",
]


class BaseReleasePlanner(metaclass=ABCMeta):
    def __init__(self, db: AsyncSession):
        self.base_platform: typing.Optional[models.Platform] = None
        self.compatible_release_platforms: typing.List[models.Platform] = []
        self._db = db
        self.pulp_client = PulpClient(
            settings.pulp_host,
            settings.pulp_user,
            settings.pulp_password,
        )
        self.codenotary_enabled = settings.codenotary_enabled
        if self.codenotary_enabled:
            self._immudb_wrapper = ImmudbWrapper(
                username=settings.immudb_username,
                password=settings.immudb_password,
                database=settings.immudb_database,
                immudb_address=settings.immudb_address,
                public_key_file=settings.immudb_public_key_file,
            )
        self.stats = {}
        # the user who commits the release
        self._release_user: typing.Optional[models.User] = None
        # the release the task works on, and the claim it holds on it
        self._claim: typing.Optional[str] = None
        # (record_id, platform_id) of errata records that should be released
        # once the release commit is stored in the DB
        self.errata_to_release: typing.List[typing.Tuple[str, int]] = []

    async def revert_release(
        self,
        release_id: int,
        user_id: int,
        claim: typing.Optional[str] = None,
        claim_holder: typing.Optional[dict] = None,
    ):
        message = "Successfully reverted release"
        logging.info("Start reverting release: %d", release_id)
        user = await user_crud.get_user(self.db, user_id=user_id)
        release = await self.get_release_for_update(release_id)
        if not release:
            raise DataNotFoundError(f"{release_id=} not found")
        if not await self.start_task(release, claim, claim_holder):
            logging.warning(
                "Release %d is not reverted: another task took it over",
                release_id,
            )
            return

        if not can_perform(release, user, actions.ReleaseToProduct.name):
            raise PermissionDenied(
                "User does not have permissions to update release"
            )
        try:
            await self.revert_release_plan(release)
        except Exception:
            message = f"Cannot revert release:\n{traceback.format_exc()}"
            release.status = ReleaseStatus.FAILED
            logging.exception("Cannot revert release: %d", release_id)
        if not await self.still_owns_release(release, self._claim):
            return
        # for updating release plan, we should use deepcopy
        release_plan = copy.deepcopy(release.plan)
        release_plan["last_log"] = message
        release.plan = release_plan
        release.finished_at = datetime.datetime.utcnow()
        await self.db.flush()
        logging.info("Release %d revert finished: %s", release_id, message)

    @staticmethod
    def owns_release(
        release: models.Release,
        claim: typing.Optional[str],
    ) -> bool:
        """
        Says if a commit or revert task may act on the release.

        The endpoint marks the release in progress and passes its start time
        to the task as the claim. A newer claim means that the release was
        given to a newer task, e.g. because this one was stuck. Tasks queued
        without a claim act on any release in progress.
        """
        if release.status != ReleaseStatus.IN_PROGRESS:
            return False
        if claim is None:
            return True
        return (
            release.started_at is not None
            and release.started_at.isoformat() == claim
        )

    async def start_task(
        self,
        release: models.Release,
        claim: typing.Optional[str],
        claim_holder: typing.Optional[dict],
    ) -> bool:
        """
        Takes over the release locked for update if the task owns it.

        The start time of the task replaces that of the claim, so that the
        release counts as stale only once the task itself may have run for
        too long, however long it waited in the queue. The new claim is put
        in the claim holder, for the worker to mark the release failed with.
        """
        if not self.owns_release(release, claim):
            return False
        release.started_at = datetime.datetime.utcnow()
        self._claim = release.started_at.isoformat()
        if claim_holder is not None:
            claim_holder["claim"] = self._claim
        await self.db.flush()
        return True

    async def still_owns_release(
        self,
        release: models.Release,
        claim: typing.Optional[str],
    ) -> bool:
        """
        Locks the release again before the result is written, in case the
        session committed meanwhile, e.g. while errata were processed.
        Discards the changes of the session if a newer task owns it.
        """
        # the new status of the release must not be flushed before the
        # stored one is read
        with self.db.no_autoflush:
            current = (
                await self.db.execute(
                    select(models.Release.status, models.Release.started_at)
                    .where(models.Release.id == release.id)
                    .with_for_update()
                )
            ).first()
        owned = current is not None and self.owns_release(
            SimpleNamespace(status=current.status, started_at=current.started_at),
            claim,
        )
        if not owned:
            logging.warning(
                "Result of release %d is dropped: another task took it over",
                release.id,
            )
            await self.db.rollback()
        return owned

    def get_release_repositories(
        self,
        release: models.Release,
    ) -> typing.Dict[int, models.Repository]:
        """
        Returns the repositories the release may change, by ID.
        """
        raise NotImplementedError()

    def find_release_repository(
        self,
        release: models.Release,
        repository: dict,
    ) -> typing.Optional[models.Repository]:
        """
        Returns the repository a plan entry stands for, or None if it isn't
        one the release may change. Commit and revert use the same lookup,
        so a revert removes packages from the repository they were added to.
        """
        raise NotImplementedError()

    def get_release_repository(
        self,
        release: models.Release,
        repository: dict,
    ) -> models.Repository:
        repo = self.find_release_repository(release, repository)
        if repo is None:
            raise MissingRepository(
                f"Repository {repository.get('name')} "
                f"({repository.get('arch')}) is not a repository "
                "the release can be committed to"
            )
        return repo

    async def remove_packages_from_repositories(
        self,
        release: models.Release,
    ) -> typing.Tuple[typing.List[str], typing.List[int]]:
        """
        Removes from Pulp what the commit of the release added, as its plan
        says: the packages of the release build tasks, from the plan
        repositories that hold them. Another package of the same name and
        version that the commit found in a repository, href_from_repo,
        stays; the plan can't name another package to remove either.

        Returns the packages of the plan no plan repository holds any more,
        and the repositories changed.

        Every repository of the plan the revert changes or could have
        changed is published, so that a revert run again after a failed
        publication publishes it.
        """
        repos_by_id = self.get_release_repositories(release)
        own_hrefs = await self.get_release_artifact_hrefs(
            release,
            own_tasks_only=True,
        )
        planned = defaultdict(list)
        for pkg_dict in release.plan.get("packages", []):
            package = pkg_dict.get("package", {})
            if package.get("artifact_href") not in own_hrefs:
                continue
            hrefs = [package["artifact_href"]]
            for repository in pkg_dict.get("repositories", []):
                repo = self.find_release_repository(release, repository)
                if repo is None:
                    continue
                planned[repo.id].extend(
                    href for href in hrefs if href not in planned[repo.id]
                )
        removals = {}
        for repo_id, hrefs in planned.items():
            present = await self.get_hrefs_in_repository(
                repos_by_id[repo_id].pulp_href,
                hrefs,
            )
            removals[repo_id] = [href for href in hrefs if href in present]
        repo_ids = [repo_id for repo_id, hrefs in removals.items() if hrefs]
        results = await asyncio.gather(
            *(
                self.pulp_client.modify_repository(
                    repos_by_id[repo_id].pulp_href,
                    remove=removals[repo_id],
                )
                for repo_id in repo_ids
            ),
            return_exceptions=True,
        )
        failed = {
            repo_id: result
            for repo_id, result in zip(repo_ids, results)
            if isinstance(result, BaseException)
        }
        changed = [repo_id for repo_id in repo_ids if repo_id not in failed]
        await asyncio.gather(*(
            self.pulp_client.create_rpm_publication(
                repos_by_id[repo_id].pulp_href,
            )
            for repo_id in removals
            if repo_id not in failed
        ))
        # The packages that no plan repository holds any more are those
        # whose errata are reset, also those an earlier attempt removed: a
        # package that is still in a repository the revert failed for
        # isn't removed, its errata stay as they are
        left_hrefs = {href for repo_id in failed for href in removals[repo_id]}
        removed_hrefs = list(dict.fromkeys(
            href
            for hrefs in planned.values()
            for href in hrefs
            if href not in left_hrefs
        ))
        if failed:
            errors = "; ".join(str(error) for error in failed.values())
            raise PartialRevertError(
                "Packages were removed from these repositories: "
                f"{self.repo_names(repos_by_id, changed)}, but not from "
                f"these ones: {self.repo_names(repos_by_id, failed)}: "
                f"{errors}",
                removed_hrefs,
            )
        return removed_hrefs, changed

    @staticmethod
    def repo_names(
        repos_by_id: typing.Dict[int, models.Repository],
        repo_ids: typing.Iterable[int],
    ) -> str:
        return ", ".join(repos_by_id[repo_id].name for repo_id in repo_ids)

    async def get_release_packages_info(
        self,
        release: models.Release,
    ) -> typing.Dict[str, typing.Dict[str, typing.Any]]:
        """
        Returns the packages the release can release, by artifact href,
        with their data taken from the database and Pulp.

        These are the RPMs of the release builds, of its build tasks if it
        names them, built for the release platform or a compatible one.
        """
        self.compatible_release_platforms = (
            await release.platform.get_compatible_release_platforms(self.db)
        )
        task_ids = set(release.build_task_ids or ())

        def rpm_options(relationship, rpm_class):
            return (
                selectinload(relationship)
                .selectinload(rpm_class.artifact)
                .selectinload(models.BuildTaskArtifact.build_task)
                .selectinload(models.BuildTask.platform)
            )

        builds = (
            (
                await self.db.execute(
                    select(models.Build)
                    .where(models.Build.id.in_(release.build_ids))
                    .options(
                        rpm_options(
                            models.Build.source_rpms,
                            models.SourceRpm,
                        ),
                        rpm_options(
                            models.Build.binary_rpms,
                            models.BinaryRpm,
                        ),
                        selectinload(models.Build.binary_rpms)
                        .selectinload(models.BinaryRpm.source_rpm)
                        .selectinload(models.SourceRpm.artifact),
                    )
                )
            )
            .scalars()
            .all()
        )
        build_rpms = [
            (build, rpm)
            for build in builds
            for rpm in (*build.source_rpms, *build.binary_rpms)
            if (not task_ids or rpm.artifact.build_task_id in task_ids)
            and self.can_be_released_to_target_platform(
                artifact_platform=rpm.artifact.build_task.platform,
            )
        ]
        pulp_packages = {
            package["pulp_href"]: SimpleNamespace(**package)
            for package in await self.get_pulp_packages_info(
                [rpm for _, rpm in build_rpms],
                # the RPMs are filtered already, so they are all asked for
                list({rpm.artifact.build_task_id for _, rpm in build_rpms}),
            )
        }
        packages = {}
        for build, rpm in build_rpms:
            href = rpm.artifact.href
            pulp_package = pulp_packages.get(href)
            if pulp_package is None:
                continue
            full_name = rpm.artifact.name
            source_rpm = getattr(rpm, "source_rpm", None)
            source = source_rpm.artifact.name if source_rpm else None
            if ".src.rpm" in full_name:
                source = full_name
            packages[href] = {
                "name": pulp_package.name,
                "epoch": pulp_package.epoch,
                "version": pulp_package.version,
                "release": pulp_package.release,
                "arch": pulp_package.arch,
                "sha256": pulp_package.sha256,
                "build_id": build.id,
                "artifact_href": href,
                "cas_hash": rpm.artifact.cas_hash,
                "full_name": full_name,
                "source": source,
            }
        return packages

    @staticmethod
    def update_plan_packages(
        plan: dict,
        packages_info: typing.Dict[str, typing.Dict[str, typing.Any]],
    ):
        """
        Replaces what the plan says about its packages with the data of the
        database. The plan still chooses the packages, the repositories and
        the force flags.
        """
        for pkg_dict in plan["packages"]:
            package = pkg_dict["package"]
            href = package.get("artifact_href")
            info = packages_info.get(href)
            if info is None:
                raise ReleaseLogicError(
                    f"{package.get('full_name') or href} is not a package of "
                    "the release"
                )
            package.update(copy.deepcopy(info))
            # set again from the production repositories
            package["href_from_repo"] = None

    @staticmethod
    def _artifact_hrefs_query(
        build_ids: typing.Iterable[int],
        build_task_ids: typing.Optional[typing.Iterable[int]] = None,
    ):
        """
        Returns the query of the RPM hrefs of the builds, or of their tasks
        given by build_task_ids, if any are.
        """
        query = (
            select(models.BuildTaskArtifact.href)
            .join(
                models.BuildTask,
                models.BuildTask.id == models.BuildTaskArtifact.build_task_id,
            )
            .where(
                models.BuildTask.build_id.in_(list(build_ids or ())),
                models.BuildTaskArtifact.type == "rpm",
            )
        )
        if build_task_ids:
            query = query.where(
                models.BuildTask.id.in_(list(build_task_ids)),
            )
        return query

    async def get_release_artifact_hrefs(
        self,
        release: models.Release,
        own_tasks_only: bool = False,
    ) -> typing.Set[str]:
        """
        Returns the RPM hrefs of the release builds, with own_tasks_only
        of the build tasks of the release only.
        """
        query = self._artifact_hrefs_query(
            release.build_ids,
            release.build_task_ids if own_tasks_only else None,
        )
        return set((await self.db.execute(query)).scalars().all())

    async def get_errata_hrefs_to_reset(
        self,
        release: models.Release,
        removed_hrefs: typing.List[str],
    ) -> typing.List[str]:
        """
        Returns the removed hrefs that are artifacts of the release build
        tasks, those whose errata are reset.
        """
        own_hrefs = await self.get_release_artifact_hrefs(
            release,
            own_tasks_only=True,
        )
        return [href for href in removed_hrefs if href in own_hrefs]

    async def get_hrefs_in_repository(
        self,
        repo_href: str,
        hrefs: typing.Iterable[str],
    ) -> typing.Set[str]:
        """
        Returns those of the content hrefs the repository holds now.
        """
        hrefs_by_id = {}
        for href in hrefs:
            try:
                hrefs_by_id[get_uuid_from_pulp_href(href)] = href
            except (ValueError, IndexError):
                continue
        present_ids = get_content_ids_in_repository(
            get_uuid_from_pulp_href(repo_href),
            hrefs_by_id,
        )
        return {hrefs_by_id[content_id] for content_id in present_ids}

    async def add_to_repositories(
        self,
        release: models.Release,
        packages_by_repo: typing.Dict[int, typing.List[str]],
        modules_by_repo: typing.Dict[int, typing.List[str]],
        present_repo_ids: typing.Iterable[int] = (),
    ):
        """
        Adds the packages and modules to the repositories and publishes the
        repositories of the plan.

        Every repository the plan targets is published, also when the
        packages were there already, given by present_repo_ids if the plan
        leaves them out: an earlier attempt may have added them and failed
        to publish.
        """
        repos_by_id = self.get_release_repositories(release)
        to_add = defaultdict(list)
        for repo_id, hrefs in packages_by_repo.items():
            hrefs = list(dict.fromkeys(hrefs))
            present = await self.get_hrefs_in_repository(
                repos_by_id[repo_id].pulp_href,
                hrefs,
            )
            to_add[repo_id].extend(href for href in hrefs if href not in present)
        for repo_id, hrefs in modules_by_repo.items():
            to_add[repo_id].extend(
                href for href in hrefs if href not in to_add[repo_id]
            )
        to_add = {repo_id: hrefs for repo_id, hrefs in to_add.items() if hrefs}

        repo_ids = list(to_add)
        results = await asyncio.gather(
            *(
                self.pulp_client.modify_repository(
                    repos_by_id[repo_id].pulp_href,
                    add=to_add[repo_id],
                )
                for repo_id in repo_ids
            ),
            return_exceptions=True,
        )
        failed = {
            repo_id: result
            for repo_id, result in zip(repo_ids, results)
            if isinstance(result, BaseException)
        }
        targets = list(dict.fromkeys([
            *packages_by_repo,
            *modules_by_repo,
            *(
                repo_id
                for repo_id in present_repo_ids
                if repo_id in repos_by_id
            ),
        ]))
        changed = [repo_id for repo_id in targets if repo_id not in failed]
        # Pulp may have done the change and failed only to report it
        for repo_id in failed:
            present = await self.get_hrefs_in_repository(
                repos_by_id[repo_id].pulp_href,
                to_add[repo_id],
            )
            if present:
                changed.append(repo_id)
        await asyncio.gather(*(
            self.pulp_client.create_rpm_publication(
                repos_by_id[repo_id].pulp_href,
            )
            for repo_id in changed
        ))
        if failed:
            errors = "; ".join(
                f"{repos_by_id[repo_id].name}: {error!r}"
                for repo_id, error in failed.items()
            )
            not_changed = [
                repo_id for repo_id in failed if repo_id not in changed
            ]
            raise ReleaseLogicError(
                "Packages were added to these repositories: "
                f"{self.repo_names(repos_by_id, changed)}, but not to "
                f"these ones: {self.repo_names(repos_by_id, not_changed)}; "
                f"Pulp errors: {errors}"
            ) from next(iter(failed.values()))

    async def get_release_module_keys(
        self,
        release: models.Release,
    ) -> typing.Set[ModuleKey]:
        """
        Returns the modules of the release build tasks.
        """
        query = (
            select(models.BuildTask)
            .where(models.BuildTask.build_id.in_(release.build_ids))
            .options(selectinload(models.BuildTask.rpm_modules))
        )
        if release.build_task_ids:
            query = query.where(models.BuildTask.id.in_(release.build_task_ids))
        tasks = (await self.db.execute(query)).scalars().all()
        return {
            (
                module.name,
                module.stream,
                str(module.version),
                module.context,
                module.arch,
            )
            for task in tasks
            for module in task.rpm_modules
        }

    async def get_release_repo_module_keys(
        self,
        release: models.Release,
    ) -> typing.Set[ModuleKey]:
        """
        Returns the modules of the modules.yaml of the build repositories of
        the release build tasks, which the plan is made from.
        """
        query = (
            select(models.BuildTask)
            .where(models.BuildTask.build_id.in_(release.build_ids))
            .options(
                selectinload(models.BuildTask.rpm_modules),
                selectinload(models.BuildTask.build)
                .selectinload(models.Build.repos)
                .selectinload(models.Repository.platform),
            )
        )
        if release.build_task_ids:
            query = query.where(models.BuildTask.id.in_(release.build_task_ids))
        tasks = (await self.db.execute(query)).scalars().all()
        repo_urls = [
            module_repo.url
            for module_repo in (
                next(self.iter_module_repos(task), None)
                for task in tasks
                if task.rpm_modules
            )
            if module_repo is not None
        ]
        keys = set()
        for template in (await self.get_modules_templates(repo_urls)).values():
            if isinstance(template, BaseException):
                raise template
            if not template:
                continue
            for module in IndexWrapper.from_template(template).iter_modules():
                keys.add((
                    module.name,
                    module.stream,
                    str(module.version),
                    module.context,
                    module.arch,
                ))
        return keys

    @staticmethod
    def match_release_module(
        module_info: dict,
        release_modules: typing.Dict[
            typing.Tuple[str, str, str],
            typing.List[ModuleKey],
        ],
    ) -> typing.Optional[typing.Dict[str, str]]:
        """
        Returns the module of the release a plan module stands for.

        The frontend may round a module version, so when no module matches
        exactly, the modules of the same name, stream and arch are narrowed
        by context, then by version compared as a number.
        """
        fields = ("name", "stream", "version", "context", "arch")
        candidates = release_modules.get(
            (
                str(module_info.get("name")),
                str(module_info.get("stream")),
                str(module_info.get("arch")),
            ),
            [],
        )
        version = str(module_info.get("version"))
        context = module_info.get("context")
        same_context = [key for key in candidates if key[3] == context]
        matched = [key for key in same_context if key[2] == version]
        if not matched and len(same_context) == 1:
            matched = same_context
        if not matched:
            try:
                plan_version = float(version)
            except ValueError:
                return None
            matched = [
                key
                for key in same_context
                if _as_float(key[2]) == plan_version
            ]
        if len(matched) != 1:
            return None
        return dict(zip(fields, matched[0]))

    async def get_modules_to_add(
        self,
        release: models.Release,
        plan: dict,
        get_module_repository: typing.Callable[[dict], models.Repository],
        messages: typing.List[str],
    ) -> typing.Dict[int, typing.List[str]]:
        """
        Returns the Pulp hrefs of the plan modules by repository ID, leaving
        out modules a repository holds already.

        A plan module must be a module of the release; what is released is
        the module of the database, and the modules.yaml read is that of the
        repository in the database.
        """
        plan_modules = plan.get("modules") or []
        if not plan_modules:
            return {}

        def by_name_stream_arch(keys):
            result = defaultdict(list)
            for key in keys:
                result[(key[0], key[1], key[4])].append(key)
            return result

        release_modules = by_name_stream_arch(
            await self.get_release_module_keys(release),
        )
        repo_modules = None
        matched_modules = []
        for module in plan_modules:
            module_info = module["module"]
            db_module = self.match_release_module(module_info, release_modules)
            if db_module is None:
                # e.g. a module of a task of the build the release leaves
                # out: the plan takes every module of the build repository
                if repo_modules is None:
                    repo_modules = by_name_stream_arch(
                        await self.get_release_repo_module_keys(release),
                    )
                db_module = self.match_release_module(module_info, repo_modules)
            if db_module is None:
                raise ReleaseLogicError(
                    "Module {name}:{stream}:{version}:{context}:{arch} is "
                    "not a module of the release".format(
                        **{
                            field: module_info.get(field)
                            for field in (
                                "name",
                                "stream",
                                "version",
                                "context",
                                "arch",
                            )
                        }
                    )
                )
            repos = [
                get_module_repository(repository)
                for repository in module.get("repositories", [])
            ]
            matched_modules.append((db_module, repos))

        repo_module_indexes = {}
        added = defaultdict(set)
        modules_by_repo = defaultdict(list)
        for db_module, repos in matched_modules:
            nsvca = "{name}:{stream}:{version}:{context}:{arch}".format(
                **db_module
            )
            for repo in repos:
                # for old module releases that have duplicated repos
                if nsvca in added[repo.id]:
                    continue
                added[repo.id].add(nsvca)
                index = repo_module_indexes.get(repo.id)
                if index is None:
                    template = await self.pulp_client.get_repo_modules_yaml(
                        repo.url,
                    )
                    index = IndexWrapper()
                    if template:
                        index = IndexWrapper.from_template(template)
                    repo_module_indexes[repo.id] = index
                if any(
                    prod_module.nsvca == nsvca
                    for prod_module in index.iter_modules()
                ):
                    messages.append(
                        f'Module {nsvca} skipped, module already in '
                        f'"{repo.name}-{repo.arch}" modules.yaml'
                    )
                    continue
                # The module of the database has its final version, and it
                # exists in Pulp already, so it is added to the repository
                # as it is.
                module_pulp_hrefs = await self.pulp_client.get_modules(
                    **db_module,
                    fields="pulp_href",
                    use_next=False,
                )
                if not module_pulp_hrefs:
                    raise ReleaseLogicError(f"Module {nsvca} is not in Pulp")
                # We assume there's only one module with the same module
                # nsvca in pulp.
                modules_by_repo[repo.id].append(
                    module_pulp_hrefs[0]["pulp_href"],
                )
        return modules_by_repo

    async def revert_release_plan(
        self,
        release: models.Release,
    ):
        raise NotImplementedError()

    @property
    def db(self):
        return self._db

    @abstractmethod
    async def get_release_plan(
        self,
        base_platform: models.Platform,
        build_ids: typing.List[int],
        build_tasks: typing.Optional[typing.List[int]] = None,
        product: typing.Optional[models.Product] = None,
    ) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def update_release_plan(
        self,
        plan: dict,
        release: models.Release,
    ) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def execute_release_plan(
        self,
        release: models.Release,
    ) -> typing.List[str]:
        raise NotImplementedError()

    @staticmethod
    def is_beta_build(build: models.Build) -> bool:
        return False

    @staticmethod
    def is_debug_repository(repo_name: str) -> bool:
        return bool(re.search(r"debug(info|source|)", repo_name))

    async def authenticate_package(self, package_checksum: str):
        is_authenticated = False
        if self.codenotary_enabled:
            response = self._immudb_wrapper.authenticate(
                package_checksum,
            )
            is_authenticated = response.get('verified', False)
        return package_checksum, is_authenticated

    @class_measure_work_time_async("get_packages_info_pulp_api")
    async def get_pulp_packages_info(
        self,
        build_rpms: typing.List[
            typing.Union[models.SourceRpm, models.BinaryRpm]
        ],
        build_tasks: typing.Optional[typing.List[int]] = None,
    ) -> typing.List[typing.Dict[str, typing.Any]]:
        packages_fields = [
            RpmPackage.content_ptr_id,
            RpmPackage.name,
            RpmPackage.epoch,
            RpmPackage.version,
            RpmPackage.release,
            RpmPackage.arch,
        ]
        pulp_packages = get_rpm_packages_by_ids(
            [
                get_uuid_from_pulp_href(rpm.artifact.href)
                for rpm in build_rpms
                if build_tasks and rpm.artifact.build_task_id in build_tasks
            ],
            packages_fields,
        )
        return [
            {
                "name": package.name,
                "epoch": package.epoch,
                "version": package.version,
                "release": package.release,
                "arch": package.arch,
                "pulp_href": package.pulp_href,
                "sha256": package.sha256,
            }
            for _, package in pulp_packages.items()
        ]

    def can_be_released_to_target_platform(
        self,
        artifact_platform: models.Platform,
    ) -> bool:
        return artifact_platform in self.compatible_release_platforms

    def iter_module_repos(
        self,
        task: models.BuildTask,
    ) -> typing.Iterator[models.Repository]:
        return (
            build_repo
            for build_repo in task.build.repos
            if build_repo.arch == task.arch
            and not build_repo.debug
            and build_repo.type == "rpm"
            and self.can_be_released_to_target_platform(
                artifact_platform=build_repo.platform,
            )
        )

    async def get_modules_templates(
        self,
        repo_urls: typing.Iterable[str],
    ) -> typing.Dict[str, typing.Union[str, None, BaseException]]:
        """
        Downloads modules.yaml of the repositories concurrently.

        A failed download is returned as its exception, so the caller
        raises it only if it really needs that template.
        """
        urls = list(dict.fromkeys(repo_urls))
        templates = await asyncio.gather(
            *(self.pulp_client.get_repo_modules_yaml(url) for url in urls),
            return_exceptions=True,
        )
        return dict(zip(urls, templates))

    @class_measure_work_time_async("get_packages_info_pulp_and_db")
    async def get_pulp_packages(
        self,
        build_ids: typing.List[int],
        build_tasks: typing.Optional[typing.List[int]] = None,
    ) -> typing.Tuple[typing.List[dict], typing.List[str], typing.List[dict]]:
        src_rpm_names = []
        pulp_packages = []

        builds_q = (
            select(models.Build)
            .where(models.Build.id.in_(build_ids))
            .options(
                selectinload(models.Build.platform_flavors),
                selectinload(models.Build.source_rpms)
                .selectinload(models.SourceRpm.artifact)
                .selectinload(models.BuildTaskArtifact.build_task)
                .selectinload(models.BuildTask.platform)
                .selectinload(models.Platform.reference_platforms),
                selectinload(models.Build.binary_rpms)
                .selectinload(models.BinaryRpm.artifact)
                .selectinload(models.BuildTaskArtifact.build_task)
                .selectinload(models.BuildTask.platform)
                .selectinload(models.Platform.reference_platforms),
                selectinload(models.Build.binary_rpms)
                .selectinload(models.BinaryRpm.source_rpm)
                .selectinload(models.SourceRpm.artifact),
                selectinload(models.Build.tasks)
                .selectinload(models.BuildTask.rpm_modules),
                selectinload(models.Build.repos)
                .selectinload(models.Repository.platform),
            )
        )
        build_result = await self.db.execute(builds_q)
        modules_to_release = defaultdict(dict)
        for build in build_result.scalars().all():
            build_rpms = [
                build_rpm
                for rpms_list in [
                    build.source_rpms,
                    build.binary_rpms,
                ]
                for build_rpm in rpms_list
                if self.can_be_released_to_target_platform(
                    artifact_platform=build_rpm.artifact.build_task.platform,
                )
            ]
            logging.debug('Build RPMs "%s"', build_rpms)
            pulp_artifacts = await self.get_pulp_packages_info(
                build_rpms,
                build_tasks,
            )
            pulp_artifacts = {
                artifact_dict.pop("pulp_href"): artifact_dict
                for artifact_dict in pulp_artifacts
            }
            for rpm in build_rpms:
                artifact_task_id = rpm.artifact.build_task_id
                if build_tasks and artifact_task_id not in build_tasks:
                    continue
                artifact_name = rpm.artifact.name
                source_name = None
                pkg_info = copy.deepcopy(pulp_artifacts[rpm.artifact.href])
                pkg_info["is_beta"] = self.is_beta_build(build)
                pkg_info["build_id"] = build.id
                pkg_info["artifact_href"] = rpm.artifact.href
                pkg_info["cas_hash"] = rpm.artifact.cas_hash
                pkg_info["href_from_repo"] = None
                pkg_info["full_name"] = artifact_name
                build_task = next(
                    task for task in build.tasks if task.id == artifact_task_id
                )
                pkg_info["task_arch"] = build_task.arch
                pkg_info["force"] = False
                pkg_info["force_not_notarized"] = False
                source_rpm = getattr(rpm, "source_rpm", None)
                if source_rpm:
                    source_name = source_rpm.artifact.name
                if ".src.rpm" in artifact_name:
                    src_rpm_names.append(artifact_name)
                    source_name = artifact_name
                pkg_info["source"] = source_name
                pulp_packages.append(pkg_info)

            module_tasks = [
                task
                for task in build.tasks
                if task.rpm_modules and task.id in build_tasks
            ]
            # download modules.yaml of all tasks at once instead of one by
            # one; a task that turns out to be skipped below or a failed
            # download that isn't used doesn't change the result
            modules_templates = await self.get_modules_templates(
                module_repo.url
                for module_repo in (
                    next(self.iter_module_repos(task), None)
                    for task in module_tasks
                )
                if module_repo is not None
            )
            for task in module_tasks:
                skip_modules_processing = True
                for module in task.rpm_modules:
                    key = (
                        module.name,
                        module.stream,
                        module.version,
                        module.arch,
                    )
                    if key not in modules_to_release:
                        skip_modules_processing = False
                if skip_modules_processing:
                    continue
                module_repo = next(self.iter_module_repos(task))
                template = modules_templates[module_repo.url]
                if isinstance(template, BaseException):
                    raise template
                module_index = IndexWrapper()
                if template:
                    module_index = IndexWrapper.from_template(template)
                for module in module_index.iter_modules():
                    key = (
                        module.name,
                        module.stream,
                        str(module.version),
                        module.arch,
                    )
                    # in some cases we have also devel module in template,
                    # we should add all modules from template
                    modules_to_release[key] = {
                        "build_id": build.id,
                        "name": module.name,
                        "stream": module.stream,
                        # Module version needs to be converted into
                        # string because it's going to be involved later
                        # in release plan. When interacting with API
                        # via Swagger or albs-frontend, we'll lose
                        # precision as described here:
                        # https://github.com/tiangolo/fastapi/issues/2483#issuecomment-744576007
                        "version": str(module.version),
                        "context": module.context,
                        "arch": module.arch,
                        "template": module.render(),
                    }

        pulp_rpm_modules = list(modules_to_release.values())
        return pulp_packages, src_rpm_names, pulp_rpm_modules

    async def get_final_release(self, release_id: int) -> models.Release:
        release_res = await self.db.execute(
            select(models.Release)
            .where(models.Release.id == release_id)
            .options(
                selectinload(models.Release.owner),
                selectinload(models.Release.platform),
                selectinload(models.Release.product),
                selectinload(models.Release.performance_stats),
            )
        )
        return release_res.scalars().first()

    async def get_release_for_update(
        self,
        release_id: int,
        nowait: bool = False,
    ) -> typing.Optional[models.Release]:
        """
        Returns the release locked for update, with its attributes read
        again. With nowait a release locked by a running task raises
        ReleaseStateError at once instead of waiting for the task.
        """
        query = (
            select(models.Release)
            .where(models.Release.id == release_id)
            .options(
                selectinload(models.Release.owner),
                selectinload(models.Release.owner).selectinload(
                    models.User.oauth_accounts
                ),
                selectinload(models.Release.owner)
                .selectinload(models.User.roles)
                .selectinload(models.UserRole.actions),
                selectinload(models.Release.owner).selectinload(
                    models.User.oauth_accounts
                ),
                selectinload(models.Release.team)
                .selectinload(models.Team.roles)
                .selectinload(models.UserRole.actions),
                selectinload(models.Release.platform).selectinload(
                    models.Platform.reference_platforms
                ),
                selectinload(models.Release.platform).selectinload(
                    models.Platform.repos.and_(
                        models.Repository.production.is_(True),
                    ),
                ),
                selectinload(models.Release.product).selectinload(
                    models.Product.repositories
                ),
                selectinload(models.Release.product).selectinload(
                    models.Product.builds
                ),
                selectinload(models.Release.performance_stats),
            )
            .with_for_update(nowait=nowait)
            .execution_options(populate_existing=True)
        )
        try:
            release_result = await self.db.execute(query)
        except DBAPIError as error:
            if is_lock_not_available(error):
                raise ReleaseStateError(
                    "The release is being committed or reverted"
                ) from error
            raise
        release = release_result.scalars().first()
        return release

    async def check_builds_release_permission(
        self,
        user: models.User,
        build_ids: typing.List[int],
    ):
        builds = (
            (
                await self.db.execute(
                    select(models.Build)
                    .where(models.Build.id.in_(build_ids))
                    .options(
                        selectinload(models.Build.team)
                        .selectinload(models.Team.roles)
                        .selectinload(models.UserRole.actions),
                        selectinload(models.Build.owner)
                        .selectinload(models.User.roles)
                        .selectinload(models.UserRole.actions),
                    )
                )
            )
            .scalars()
            .all()
        )
        missing = set(build_ids) - {build.id for build in builds}
        if missing:
            raise DataNotFoundError(
                f"Builds {', '.join(map(str, sorted(missing)))} not found"
            )
        for build in builds:
            if not can_perform(build, user, actions.ReleaseBuild.name):
                raise PermissionDenied(
                    "User does not have permissions to release build"
                    f" {build.id}"
                )

    @class_measure_work_time_async("create_new_release")
    async def create_new_release(
        self,
        user_id: int,
        payload: release_schema.ReleaseCreate,
    ) -> models.Release:
        start = datetime.datetime.utcnow()
        user = await user_crud.get_user(self.db, user_id=user_id)
        logging.info("User %d is creating a release", user_id)

        platform = await self.db.execute(
            select(models.Platform)
            .where(
                models.Platform.id == payload.platform_id,
            )
            .options(
                selectinload(models.Platform.reference_platforms),
                selectinload(
                    models.Platform.repos.and_(
                        models.Repository.production.is_(True)
                    )
                ),
                selectinload(models.Platform.roles).selectinload(
                    models.UserRole.actions
                ),
            ),
        )
        platform = platform.scalars().first()
        product = await product_crud.get_products(
            self.db,
            product_id=payload.product_id,
        )
        await self.check_builds_release_permission(user, payload.builds)

        if not can_perform(product, user, actions.ReleaseToProduct.name):
            raise PermissionDenied(
                "User does not have permissions to release to this product"
            )

        new_release = models.Release()
        new_release.build_ids = payload.builds
        if getattr(payload, "build_tasks", None):
            new_release.build_task_ids = payload.build_tasks
        new_release.platform = platform
        new_release.plan = await self.get_release_plan(
            base_platform=platform,
            build_ids=payload.builds,
            build_tasks=payload.build_tasks,
            product=product,
        )
        new_release.owner = user
        new_release.team_id = product.team_id
        new_release.product_id = product.id
        new_release.started_at = start
        new_release.finished_at = datetime.datetime.utcnow()
        self.db.add(new_release)
        await self.db.flush()

        logging.info("New release %d successfully created", new_release.id)
        return await self.get_final_release(new_release.id)

    @class_measure_work_time_async("update_release")
    async def update_release(
        self,
        release_id: int,
        payload: release_schema.ReleaseUpdate,
        user_id: int,
    ) -> models.Release:
        logging.info("Updating release %d", release_id)
        user = await user_crud.get_user(self.db, user_id=user_id)

        release = await self.get_release_for_update(release_id, nowait=True)
        if not release:
            raise DataNotFoundError(f"Release with ID {release_id} not found")

        if not can_perform(release, user, actions.ReleaseToProduct.name):
            raise PermissionDenied(
                "User does not have permissions to update release"
            )
        if release.status in (
            ReleaseStatus.IN_PROGRESS,
            ReleaseStatus.COMPLETED,
        ):
            raise ReleaseStateError(
                "A release that is in progress or completed cannot be changed"
            )

        build_tasks = getattr(payload, "build_tasks", None)
        # the same builds in another order are no change
        builds_changed = bool(payload.builds) and (
            sorted(payload.builds) != sorted(release.build_ids or [])
        )
        build_tasks_changed = bool(build_tasks) and (
            sorted(build_tasks) != sorted(release.build_task_ids or [])
        )
        if builds_changed or build_tasks_changed:
            builds = payload.builds or release.build_ids
            # the release may only get builds the user can release, as when
            # it is created
            await self.check_builds_release_permission(user, builds)
            release.build_ids = builds
            if build_tasks:
                release.build_task_ids = build_tasks
            elif builds_changed:
                # tasks of the old builds aren't tasks of the new ones, and
                # a plan is made only of the packages of the given tasks:
                # the release gets every task of the new builds
                release.build_task_ids = list(
                    (
                        await self.db.execute(
                            select(models.BuildTask.id)
                            .where(models.BuildTask.build_id.in_(builds))
                            .order_by(models.BuildTask.id)
                        )
                    ).scalars().all()
                )
            new_plan = await self.get_release_plan(
                base_platform=release.platform,
                build_ids=builds,
                build_tasks=release.build_task_ids,
                product=release.product,
            )
        elif (
            payload.plan is not None
            and "packages" in payload.plan.model_fields_set
        ):
            # a plan without packages, e.g. {}, leaves the plan as it is,
            # and what a plan leaves out stays as it was
            client_plan = payload.plan.model_dump()
            for key in ("repositories", "modules", "errata"):
                if (
                    key not in payload.plan.model_fields_set
                    and key in (release.plan or {})
                ):
                    client_plan[key] = release.plan[key]
            # TODO: Add packages presence check in community repos
            new_plan = await self.update_release_plan(client_plan, release)
        else:
            new_plan = None
        if new_plan is not None:
            release.plan = new_plan
        release.started_at = datetime.datetime.utcnow()
        release.finished_at = datetime.datetime.utcnow()
        self.db.add(release)
        await self.db.flush()
        await self.db.refresh(release)
        logging.info("Successfully updated release %d", release_id)
        return await self.get_final_release(release.id)

    @class_measure_work_time_async("commit_release")
    async def commit_release(
        self,
        release_id: int,
        user_id: int,
        claim: typing.Optional[str] = None,
        claim_holder: typing.Optional[dict] = None,
    ) -> typing.Tuple[models.Release, typing.Optional[str]]:
        """
        Returns the release and the commit log, or None in place of the log
        if the release was left alone because another task owns it.
        """
        logging.info("Committing release %d", release_id)

        user = await user_crud.get_user(self.db, user_id=user_id)
        release = await self.get_release_for_update(release_id)
        if not release:
            raise DataNotFoundError(f"Release with ID {release_id} not found")
        if not await self.start_task(release, claim, claim_holder):
            logging.warning(
                "Release %d is not committed: another task took it over",
                release_id,
            )
            return await self.get_final_release(release_id), None

        if not can_perform(release, user, actions.ReleaseToProduct.name):
            raise PermissionDenied(
                "User does not have permissions to commit the release"
            )

        self._release_user = user
        builds_released = False
        try:
            release_messages = await self.execute_release_plan(release)
        except (
            EmptyReleasePlan,
            MissingRepository,
            SignError,
            ReleaseLogicError,
        ) as e:
            message = f"Cannot commit release: {str(e)}"
            release.status = ReleaseStatus.FAILED
        except Exception:
            message = f"Cannot commit release:\n{traceback.format_exc()}"
            release.status = ReleaseStatus.FAILED
        else:
            message = "Successfully committed release"
            if release_messages:
                message += "\nWARNING:\n"
                message += "\n".join(release_messages)
            release.status = ReleaseStatus.COMPLETED
            builds_released = True
            if settings.github_integration_enabled:
                try:
                    await close_issues(build_ids=release.build_ids)
                except Exception as err:
                    logging.exception(
                        "Cannot move issue to the Released section: %s",
                        err,
                    )

        if not await self.still_owns_release(release, self._claim):
            return await self.get_final_release(release_id), None
        if builds_released:
            # a failed commit leaves the builds alone: another release may
            # have released them
            await self.db.execute(
                update(models.Build)
                .where(models.Build.id.in_(release.build_ids))
                .values(release_id=release.id, released=True)
            )
        # for updating release plan, we should use deepcopy
        release_plan = copy.deepcopy(release.plan)
        release_plan["last_log"] = message
        release.plan = release_plan
        release.finished_at = datetime.datetime.utcnow()
        self.db.add(release)
        await self.db.flush()
        await self.db.refresh(release)
        logging.info("Successfully committed release %d", release_id)
        release = await self.get_final_release(release_id)
        return release, message


class CommunityReleasePlanner(BaseReleasePlanner):
    @class_measure_work_time_async("revert_release_plan")
    async def revert_release_plan(
        self,
        release: models.Release,
    ):
        await self.remove_packages_from_repositories(release)
        # the product keeps builds that another release released
        released_build_ids = set(
            (
                await self.db.execute(
                    select(models.Build.id).where(
                        models.Build.id.in_(release.build_ids),
                        models.Build.release_id == release.id,
                        models.Build.released.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        await self.db.execute(
            update(models.Build)
            .where(
                models.Build.id.in_(release.build_ids),
                models.Build.release_id == release.id,
            )
            .values(
                release_id=None,
                released=False,
            )
        )
        release.product.builds = [
            build
            for build in release.product.builds
            if build.id not in released_build_ids
        ]
        release.status = ReleaseStatus.REVERTED

    @staticmethod
    def iter_platform_repositories(
        product: models.Product,
        platform_name: str,
    ) -> typing.Iterator[typing.Tuple[str, models.Repository]]:
        """
        Yields the pretty names and the product repositories of the platform.
        """
        for repo in product.repositories:
            pretty_name = CommunityReleasePlanner.get_repo_pretty_name(
                repo.name,
            )
            if re.search(
                rf"{re.escape(platform_name)}(-debug)?$",
                pretty_name,
                # We get lowered platform_name and some old repos
                # contain camel case platform in repo names
                re.IGNORECASE,
            ):
                yield pretty_name, repo

    def get_product_repositories(
        self,
        release: models.Release,
    ) -> typing.Dict[typing.Tuple[str, bool], models.Repository]:
        return {
            (repo.arch, bool(repo.debug)): repo
            for _, repo in self.iter_platform_repositories(
                release.product,
                release.platform.name.lower(),
            )
            # the type of a product package repository is its arch
            if repo.type != "sign_key"
        }

    def get_release_repositories(
        self,
        release: models.Release,
    ) -> typing.Dict[int, models.Repository]:
        return {
            repo.id: repo
            for repo in self.get_product_repositories(release).values()
        }

    def find_release_repository(
        self,
        release: models.Release,
        repository: dict,
    ) -> typing.Optional[models.Repository]:
        # the product has one repository for an arch and the debug flag
        return self.get_product_repositories(release).get(
            (repository.get("arch"), bool(repository.get("debug"))),
        )

    @staticmethod
    def get_repo_pretty_name(repo_name: str) -> str:
        regex = re.compile(
            r"-([a-z0-9_]+)(?P<debug>-debug)?-dr$"
        )
        pretty_name = regex.sub("", repo_name)
        debug_part = regex.search(repo_name)
        if debug_part and debug_part["debug"]:
            pretty_name += debug_part["debug"]
        return pretty_name

    @staticmethod
    def get_production_repositories_mapping(
        product: models.Product,
        include_pulp_href: bool = False,
        platform_name: str = "",
    ) -> dict:
        result = {}

        for pretty_name, repo in (
            CommunityReleasePlanner.iter_platform_repositories(
                product,
                platform_name,
            )
        ):
            main_info = {
                "id": repo.id,
                "name": pretty_name,
                "url": repo.url,
                "arch": repo.arch,
                "debug": repo.debug,
            }
            if include_pulp_href:
                main_info["pulp_href"] = repo.pulp_href
            # old repositories have debug NULL in the database
            result[(repo.arch, bool(repo.debug))] = main_info

        return result

    @class_measure_work_time_async("get_release_plan")
    async def get_release_plan(
        self,
        base_platform: models.Platform,
        build_ids: typing.List[int],
        build_tasks: typing.Optional[typing.List[int]] = None,
        product: typing.Optional[models.Product] = None,
    ) -> dict:
        self.base_platform = base_platform
        self.compatible_release_platforms = (
            await base_platform.get_compatible_release_platforms(self._db)
        )
        release_plan = {"modules": {}}
        added_packages = set()

        db_repos_mapping = self.get_production_repositories_mapping(
            product,
            platform_name=base_platform.name.lower(),
        )
        if not db_repos_mapping:
            raise ValueError("There is no matched repositories")

        (
            pulp_packages,
            src_rpm_names,
            pulp_rpm_modules,
        ) = await self.get_pulp_packages(
            build_ids,
            build_tasks=build_tasks,
        )

        release_plan["repositories"] = list(db_repos_mapping.values())

        plan_packages = []
        builds = await self.db.execute(
            select(models.Build)
            .where(models.Build.id.in_(build_ids))
            .options(selectinload(models.Build.repos))
        )
        i686_pkgs_in_x86_64_repos = []
        x86_64_build_repos_ids = [
            get_uuid_from_pulp_href(repo.pulp_href)
            for build in builds.scalars().all()
            for repo in build.repos
            if repo.arch == "x86_64"
        ]
        for repo_id in x86_64_build_repos_ids:
            for rpm_pkg in get_rpm_packages_from_repository(
                repo_id,
                pkg_arches=["i686"],
            ):
                i686_pkgs_in_x86_64_repos.append(rpm_pkg.pulp_href)
        for pkg in pulp_packages:
            if pkg["full_name"] in added_packages:
                continue
            is_debug = is_debuginfo_rpm(pkg["full_name"])
            arch = pkg["arch"]
            if arch == "noarch":
                repositories = [
                    db_repos_mapping.get((a, is_debug))
                    for a in base_platform.arch_list
                    if (a, is_debug) in db_repos_mapping
                ]
            else:
                repositories = [db_repos_mapping[(arch, is_debug)]]
            repo_arch_location = [arch]
            if (
                arch == "i686"
                and pkg["artifact_href"] in i686_pkgs_in_x86_64_repos
            ):
                repo_arch_location.append("x86_64")
            if arch == "noarch":
                repo_arch_location = base_platform.arch_list
            plan_packages.append({
                "package": pkg,
                "repositories": repositories,
                "repo_arch_location": repo_arch_location,
            })
            added_packages.add(pkg["full_name"])
        release_plan["packages"] = plan_packages

        if pulp_rpm_modules:
            plan_modules = []
            for module in pulp_rpm_modules:
                # Modules go only in non-debug repos
                repository = db_repos_mapping[(module["arch"], False)]
                plan_modules.append(
                    {"module": module, "repositories": [repository]}
                )
            release_plan["modules"] = plan_modules

        return release_plan

    @class_measure_work_time_async("update_release_plan")
    async def update_release_plan(
        self,
        plan: dict,
        release: models.Release,
    ) -> dict:
        # We do not need to take additional actions for release update
        # right now
        return plan

    @class_measure_work_time_async("execute_release_plan")
    async def execute_release_plan(
        self,
        release: models.Release,
    ) -> typing.List[str]:
        additional_messages = []
        if not release.build_ids:
            raise EmptyReleasePlan("Cannot execute a release without builds")
        if not release.plan.get("packages") or not release.plan.get(
            "repositories"
        ):
            raise EmptyReleasePlan(
                "Cannot execute plan with empty packages or repositories: "
                "{packages}, {repositories}".format_map(release.plan)
            )

        plan = copy.deepcopy(release.plan)
        packages_info = await self.get_release_packages_info(release)
        self.update_plan_packages(plan, packages_info)
        release.plan = plan

        packages_by_repo = defaultdict(list)
        for pkg in plan["packages"]:
            package = pkg["package"]
            for repository in pkg["repositories"]:
                repo = self.get_release_repository(release, repository)
                packages_by_repo[repo.id].append(package["artifact_href"])

        def get_module_repository(repository: dict) -> models.Repository:
            # modules go only in non-debug repos
            return self.get_release_repository(
                release,
                {**repository, "debug": False},
            )

        modules_by_repo = await self.get_modules_to_add(
            release,
            plan,
            get_module_repository,
            additional_messages,
        )
        await self.add_to_repositories(
            release,
            packages_by_repo,
            modules_by_repo,
        )
        builds = await self.db.execute(
            select(models.Build).where(
                models.Build.id.in_(release.build_ids),
            )
        )
        for build in builds.scalars().all():
            if build in release.product.builds:
                continue
            release.product.builds.append(build)

        return additional_messages


class AlmaLinuxReleasePlanner(BaseReleasePlanner):
    def __init__(self, db: AsyncSession):
        super().__init__(db)
        self.base_platform = None
        self.clean_base_dist_name_lower = None
        self.repo_name_regex = re.compile(
            r"\w+-(\w+-|)+\d+-(beta-|)(?P<name>\w+(-\w+)?)",
        )
        self._beholder_client = BeholderClient(settings.beholder_host)

    @staticmethod
    def is_beta_build(build: models.Build):
        if not hasattr(build, "platform_flavors"):
            return False
        if not build.platform_flavors:
            return False
        # Search for beta flavor
        found = False
        for flavor in build.platform_flavors:
            if bool(re.search(r"(-beta)$", flavor.name, re.IGNORECASE)):
                found = True
                break
        return found

    @class_measure_work_time_async("revert_release_plan_execution")
    async def revert_release_plan(
        self,
        release: models.Release,
    ):
        partial_error = None
        try:
            removed_hrefs, _ = await self.remove_packages_from_repositories(
                release,
            )
        except PartialRevertError as error:
            # the errata of what was removed are reset all the same
            partial_error = error
            removed_hrefs = error.removed_hrefs
        # packages the commit took from other production repositories were
        # released by other releases, their errata stay as they are
        pkgs_to_remove = await self.get_errata_hrefs_to_reset(
            release,
            removed_hrefs,
        )
        subquery = (
            select(models.BuildTaskArtifact.id)
            .where(
                models.BuildTaskArtifact.href.in_(pkgs_to_remove),
            )
            .scalar_subquery()
        )
        errata_pkgs = await self.db.execute(
            select(models.NewErrataToALBSPackage).where(
                or_(
                    models.NewErrataToALBSPackage.albs_artifact_id.in_(
                        subquery
                    ),
                    models.NewErrataToALBSPackage.pulp_href.in_(pkgs_to_remove),
                )
            )
        )
        for errata_pkg in errata_pkgs.scalars().all():
            errata_pkg.status = ErrataPackageStatus.proposal
        if partial_error is not None:
            # the builds stay released while packages of them are left
            raise partial_error
        await self.db.execute(
            update(models.Build)
            .where(
                models.Build.id.in_(release.build_ids),
                models.Build.release_id == release.id,
            )
            .values(
                release_id=None,
                released=False,
            )
        )
        release.status = ReleaseStatus.REVERTED

    @staticmethod
    def get_platform_repositories(
        release: models.Release,
    ) -> typing.Dict[typing.Tuple[str, str], models.Repository]:
        return {
            (repo.name, repo.arch): repo
            for repo in release.platform.repos
            if repo.production
        }

    def get_release_repositories(
        self,
        release: models.Release,
    ) -> typing.Dict[int, models.Repository]:
        return {
            repo.id: repo
            for repo in self.get_platform_repositories(release).values()
        }

    def find_release_repository(
        self,
        release: models.Release,
        repository: dict,
    ) -> typing.Optional[models.Repository]:
        # by name and arch: the plan ID of a repository isn't trusted
        return self.get_platform_repositories(release).get(
            (repository.get("name"), repository.get("arch")),
        )

    @property
    def release_user_is_superuser(self) -> bool:
        return bool(getattr(self._release_user, "is_superuser", False))

    @class_measure_work_time_async("packages_presence_check")
    async def check_packages_presence_in_prod_repositories(
        self,
        packages_list: typing.List[typing.Dict[str, typing.Any]],
    ) -> typing.Tuple[
        typing.DefaultDict[str, typing.List[int]],
        typing.DefaultDict[str, typing.List[int]],
    ]:
        repo_mapping = {}
        for repo in self.base_platform.repos:
            pulp_repo_id = get_uuid_from_pulp_href(repo.pulp_href)
            repo_mapping[pulp_repo_id] = (repo.id, repo.arch)

        pkg_names = []
        pkg_epochs = []
        pkg_versions = []
        pkg_releases = []
        pkg_arches = []
        pkgs_mapping = {}
        for package_info in packages_list:
            package = package_info["package"]
            nevra = PackageNevra(
                package["name"],
                package["epoch"],
                package["version"],
                package["release"],
                package["arch"],
            )
            pkgs_mapping[nevra] = package["full_name"]
            for collection, key in (
                (pkg_names, "name"),
                (pkg_epochs, "epoch"),
                (pkg_versions, "version"),
                (pkg_releases, "release"),
                (pkg_arches, "arch"),
            ):
                collection.append(package[key])

        packages_presence_info = defaultdict(list)
        pulp_packages = get_rpm_packages_from_repositories(
            repo_ids=list(repo_mapping),
            pkg_names=pkg_names,
            pkg_epochs=pkg_epochs,
            pkg_versions=pkg_versions,
            pkg_releases=pkg_releases,
            pkg_arches=pkg_arches,
        )
        for pulp_pkg in pulp_packages:
            full_name = pkgs_mapping.get(
                PackageNevra(
                    pulp_pkg.name,
                    pulp_pkg.epoch,
                    pulp_pkg.version,
                    pulp_pkg.release,
                    pulp_pkg.arch,
                )
            )
            if full_name is None:
                continue
            for repo_id in pulp_pkg.repo_ids:
                repo_info = repo_mapping.get(repo_id)
                if not repo_info:
                    continue
                packages_presence_info[full_name].append(
                    (pulp_pkg.pulp_href, *repo_info),
                )

        packages_from_repos = defaultdict(list)
        packages_in_repos = defaultdict(list)
        for package_info in packages_list:
            package = package_info["package"]
            full_name = package["full_name"]
            presence_info = packages_presence_info.get(full_name)
            data = None
            pkg_presence_by_repo_arch = {}
            if presence_info is None:
                continue
            # if packages were founded in pulp prod repos with same NEVRA,
            # we should take their hrefs by priority arches from platform
            for href, repo_id, repo_arch in presence_info:
                packages_in_repos[full_name].append(repo_id)
                pkg_presence_by_repo_arch[repo_arch] = (href, repo_id)
            for repo_arch, repo_info in pkg_presence_by_repo_arch.items():
                if repo_arch == "i686":
                    continue
                if repo_arch in self.base_platform.copy_priority_arches:
                    data = repo_info
                    break
                data = repo_info
            if data is None:
                continue
            repo_pkg_href, repo_id = data
            package["href_from_repo"] = repo_pkg_href
            packages_from_repos[full_name] = repo_id

        return packages_from_repos, packages_in_repos

    def get_devel_repo_key(
        self,
        arch: str,
        is_debug: bool,
        task_arch: str = "",
        is_module: bool = False,
    ):
        repo_name = "-".join((
            self.clean_base_dist_name_lower,
            self.base_platform.distr_version,
            "devel-debuginfo" if is_debug else "devel",
        ))
        repo_arch = arch if arch == "src" else task_arch
        if is_module:
            repo_arch = arch
        return RepoType(repo_name, repo_arch, is_debug)

    def get_devel_repo(
        self,
        arch: str,
        is_debug: bool,
        repos_mapping: dict,
        task_arch: str = "",
        is_module: bool = False,
    ) -> typing.Optional[dict]:
        devel_repo_key = self.get_devel_repo_key(
            arch,
            is_debug,
            task_arch=task_arch,
            is_module=is_module,
        )
        devel_repo = repos_mapping.get(devel_repo_key)
        if devel_repo is None:
            logging.debug(
                "Cannot find devel repo for %s by key: %s",
                "module" if is_module else "package",
                devel_repo_key,
            )
        return devel_repo

    async def get_pulp_based_response(
        self,
        pulp_packages: list,
        rpm_modules: list,
        repos_mapping: dict,
        prod_repos: list,
    ) -> dict:
        packages = []
        added_packages = set()
        for package in pulp_packages:
            full_name = package["full_name"]
            package_arch = package["arch"]
            package.pop("is_beta")
            is_debug = is_debuginfo_rpm(package["name"])
            if full_name in added_packages:
                continue
            devel_repo = self.get_devel_repo(
                arch=package_arch,
                is_debug=is_debug,
                repos_mapping=repos_mapping,
                task_arch=package["task_arch"],
            )
            if devel_repo is None:
                logging.debug(
                    "Skipping package=%s, repositories is missing",
                    full_name,
                )
                continue
            repo_arch_location = [package_arch]
            if package_arch == "noarch":
                repo_arch_location = self.base_platform.arch_list
            packages.append({
                "package": package,
                "repositories": [devel_repo],
                "repo_arch_location": repo_arch_location,
            })
            added_packages.add(full_name)
        (
            pkgs_from_repos,
            pkgs_in_repos,
        ) = await self.check_packages_presence_in_prod_repositories(packages)

        return {
            "packages": packages,
            "repositories": prod_repos,
            "packages_from_repos": pkgs_from_repos,
            "packages_in_repos": pkgs_in_repos,
            "modules": rpm_modules,
        }

    @staticmethod
    def update_beholder_cache(
        beholder_cache: typing.Dict[BeholderKey, typing.Any],
        packages: typing.List[dict],
        strong_arches: dict,
        is_beta: bool,
        is_devel: bool,
        priority: int,
        matched: str,
    ):
        def generate_key(pkg_arch: str) -> BeholderKey:
            return BeholderKey(
                pkg["name"],
                pkg["version"],
                pkg_arch,
                is_beta,
                is_devel,
            )

        for pkg in packages:
            key = generate_key(pkg["arch"])
            pkg["priority"] = priority
            pkg["matched"] = matched
            pkg_repos = pkg.get('repositories', [])
            prev_pkg = beholder_cache.get(key, {})
            if pkg_repos:
                for repo in pkg['repositories']:
                    repo['name'] = re.sub(
                        r'^\w+-(\w+-|)+\d+-(beta-|)',
                        '',
                        repo['name'],
                    )
                    repo['priority'] = priority
                pkg['repositories'].extend([
                    repo
                    for repo in prev_pkg.get('repositories', [])
                    if repo not in pkg_repos
                ])
            beholder_cache[key] = pkg
            for weak_arch in strong_arches[pkg["arch"]]:
                second_key = generate_key(weak_arch)
                # if we've already found repos for i686 arch
                # we don't need to override them,
                # because there can be multilib info
                cache_item = beholder_cache.get(second_key, {})
                if (
                    cache_item.get("repositories", [])
                    and weak_arch == "i686"
                    and priority >= cache_item["priority"]
                ):
                    continue
                replaced_pkg = copy.deepcopy(pkg)
                for repo in replaced_pkg["repositories"]:
                    if repo["arch"] == pkg["arch"]:
                        repo["arch"] = weak_arch
                beholder_cache[second_key] = replaced_pkg

    def find_release_repos(
        self,
        pkg_name: str,
        pkg_version: str,
        pkg_arch: str,
        is_beta: bool,
        is_devel: bool,
        is_debug: bool,
        beholder_cache: typing.Dict[BeholderKey, typing.Any],
    ) -> typing.Set[typing.Tuple[RepoType, int, str]]:
        def generate_key(beta: bool) -> BeholderKey:
            return BeholderKey(
                pkg_name,
                pkg_version,
                pkg_arch,
                beta,
                is_devel,
            )

        release_repositories = set()
        beholder_key = generate_key(is_beta)
        logging.debug(
            "At find_release_repos - beholder_key: %s",
            beholder_key,
        )
        predicted_package = beholder_cache.get(beholder_key, {})
        # if we doesn't found info from stable/beta,
        # we can try to find info by opposite stable/beta flag
        if not predicted_package:
            beholder_key = generate_key(not is_beta)
            logging.debug(
                "Not predicted_package, beholder_key: %s",
                beholder_key,
            )
            predicted_package = beholder_cache.get(beholder_key, {})
        # if we doesn't found info by current version,
        # then we should try find info by other versions
        if not predicted_package:
            beholder_keys = [
                key
                for key in beholder_cache
                if (
                    pkg_name == key.name
                    and pkg_arch == key.arch
                    and is_devel == key.is_devel
                )
            ]
            logging.debug(
                "Still not predicted_package, beholder_keys: %s",
                beholder_keys,
            )
            predicted_package = next(
                (beholder_cache[key] for key in beholder_keys),
                {},
            )
        for repo in predicted_package.get("repositories", []):
            trustness: int = repo["priority"]
            matched: str = predicted_package["matched"]
            repo_name = repo["name"]
            # in cases if we try to find debug repos by non debug name
            if is_debug and not repo_name.endswith("debuginfo"):
                repo_name += "-debuginfo"
            release_repo_name = "-".join((
                self.clean_base_dist_name_lower,
                self.base_platform.distr_version,
                repo_name,
            ))
            release_repo = RepoType(release_repo_name, repo["arch"], is_debug)
            release_repositories.add((release_repo, trustness, matched))
        return release_repositories

    @staticmethod
    def _beholder_matched_to_priority(matched: str) -> int:
        priority = LOWEST_PRIORITY
        if matched in BeholderMatchMethod.green():
            priority = ReleasePackageTrustness.MAXIMUM.value
        elif matched in BeholderMatchMethod.yellow():
            priority = ReleasePackageTrustness.MEDIUM.value
        return priority

    async def get_release_plan(
        self,
        build_ids: typing.List[int],
        base_platform: models.Platform,
        build_tasks: typing.Optional[typing.List[int]] = None,
        product: typing.Optional[models.Product] = None,
    ) -> dict:
        # all Beholder requests of the plan reuse one connection pool
        async with self._beholder_client:
            plan = await self.get_packages_release_plan(
                build_ids=build_ids,
                base_platform=base_platform,
                build_tasks=build_tasks,
            )
        plan["errata"] = await self.get_release_errata(plan, base_platform.id)
        return plan

    @class_measure_work_time_async("get_release_plan")
    async def get_packages_release_plan(
        self,
        build_ids: typing.List[int],
        base_platform: models.Platform,
        build_tasks: typing.Optional[typing.List[int]] = None,
    ) -> dict:
        packages = []
        rpm_modules = []
        beholder_cache = {}
        repos_mapping = {}
        strong_arches = defaultdict(list)
        added_packages = set()
        prod_repos = []
        # these stages are summed up across the calls inside this method,
        # so the values left from a previous plan shouldn't be added to
        for stage in BEHOLDER_PLAN_STAGES:
            self.stats.pop(stage, None)
        self.base_platform = base_platform
        self.compatible_release_platforms = (
            await base_platform.get_compatible_release_platforms(self._db)
        )

        (
            pulp_packages,
            src_rpm_names,
            pulp_rpm_modules,
        ) = await self.get_pulp_packages(
            build_ids,
            build_tasks=build_tasks,
        )

        clean_base_dist_name = get_clean_distr_name(base_platform.name)
        if clean_base_dist_name is None:
            raise ValueError(
                f"Base distribution name is malformed: {base_platform.name}"
            )
        self.clean_base_dist_name_lower = clean_base_dist_name.lower()

        for repo in base_platform.repos:
            repo_dict = {
                "id": repo.id,
                "name": repo.name,
                "arch": repo.arch,
                "debug": repo.debug,
                "url": repo.url,
            }
            repo_key = RepoType(repo.name, repo.arch, repo.debug)
            repos_mapping[repo_key] = repo_dict
            prod_repos.append(repo_dict)

        for weak_arch in base_platform.weak_arch_list:
            strong_arches[weak_arch["depends_on"]].append(weak_arch["name"])

        if not settings.package_beholder_enabled:
            rpm_modules = [
                {"module": module, "repositories": []} for module in rpm_modules
            ]
            return await self.get_pulp_based_response(
                pulp_packages=pulp_packages,
                rpm_modules=rpm_modules,
                repos_mapping=repos_mapping,
                prod_repos=prod_repos,
            )

        for module in pulp_rpm_modules:
            module_name = module["name"]
            module_stream = module["stream"]
            module_arch_list = [module["arch"]]
            module_nvsca = (
                f"{module_name}:{module['version']}:{module_stream}:"
                f"{module['context']}:{module['arch']}"
            )
            for strong_arch, weak_arches in strong_arches.items():
                if module["arch"] in weak_arches:
                    module_arch_list.append(strong_arch)

            with measure_stage(self.stats, "beholder_requests"):
                module_responses = (
                    await self._beholder_client.retrieve_responses(
                        self.base_platform.platforms_list_for_beholder,
                        module_name=module_name,
                        module_stream=module_stream,
                        module_arch_list=module_arch_list,
                    )
                )
            module_info = {"module": module, "repositories": []}
            if not module_responses:
                devel_repo = self.get_devel_repo(
                    arch=module["arch"],
                    is_debug=False,
                    repos_mapping=repos_mapping,
                    is_module=True,
                )
                if devel_repo is None:
                    logging.debug(
                        "Skipping module=%s, devel repo is missing",
                        module_nvsca,
                    )
                    continue
                module_info["repositories"].append(devel_repo)
            rpm_modules.append(module_info)
            matched = BeholderMatchMethod.EXACT.value
            for module_response in module_responses:
                distr = module_response["distribution"]
                is_beta = distr["version"].endswith("-beta")
                is_devel = module_response["name"].endswith("-devel")
                for _packages in module_response["artifacts"]:
                    self.update_beholder_cache(
                        beholder_cache,
                        _packages["packages"],
                        strong_arches,
                        is_beta,
                        is_devel,
                        module_response["priority"],
                        matched,
                    )
                trustness = module_response["priority"]
                module_repo = module_response["repository"]
                repo_name = self.repo_name_regex.search(
                    module_repo["name"]
                ).groupdict()["name"]
                release_repo_name = "-".join((
                    self.clean_base_dist_name_lower,
                    base_platform.distr_version,
                    repo_name,
                ))
                repo_key = RepoType(release_repo_name, module["arch"], False)
                prod_repo = repos_mapping.get(repo_key)
                if prod_repo is None:
                    prod_repo = self.get_devel_repo(
                        arch=module["arch"],
                        is_debug=False,
                        repos_mapping=repos_mapping,
                        is_module=True,
                    )
                    trustness = ReleasePackageTrustness.UNKNOWN
                    if prod_repo is None:
                        logging.debug(
                            "Skipping module=%s, devel repo is missing",
                            module_nvsca,
                        )
                        continue
                module_repo_dict = {
                    "name": repo_key.name,
                    "arch": repo_key.arch,
                    "debug": repo_key.debug,
                    "url": prod_repo["url"],
                    "trustness": trustness,
                    "matched": matched,
                }
                if module_repo_dict in module_info["repositories"]:
                    continue
                module_info["repositories"].append(module_repo_dict)

        with measure_stage(self.stats, "beholder_requests"):
            beholder_responses = await self._beholder_client.retrieve_responses(
                self.base_platform.platforms_list_for_beholder,
                data={
                    "source_rpms": src_rpm_names,
                    "match": BeholderMatchMethod.all(),
                },
            )

        cache_build_start = datetime.datetime.utcnow()
        for beholder_response in beholder_responses:
            distr = beholder_response["distribution"]
            is_beta = distr["version"].endswith("-beta")
            is_devel = False
            for pkg_list in beholder_response.get("packages", {}):
                # we should apply matches in reversed order
                # to overwrite less accurate results by more accurate
                # name_only -> name_version -> closest -> exact
                for matched in BeholderMatchMethod.all():
                    if matched not in pkg_list['packages'].keys():
                        continue
                    response_priority = self._beholder_matched_to_priority(
                        matched,
                    )
                    self.update_beholder_cache(
                        beholder_cache,
                        pkg_list["packages"][matched],
                        strong_arches,
                        is_beta,
                        is_devel,
                        response_priority,
                        matched,
                    )
        record_stage(self.stats, "beholder_cache_build", cache_build_start)
        if not beholder_cache:
            return await self.get_pulp_based_response(
                pulp_packages=pulp_packages,
                rpm_modules=rpm_modules,
                repos_mapping=repos_mapping,
                prod_repos=prod_repos,
            )
        # pass the objects as is: logging formats them only when DEBUG
        # is enabled, while str() would build these huge strings anyway
        logging.debug("beholder_cache: %s", beholder_cache)
        logging.debug("pulp_packages: %s", pulp_packages)
        logging.debug("repos_mapping: %s", repos_mapping)
        matching_start = datetime.datetime.utcnow()
        for package in pulp_packages:
            pkg_name = package["name"]
            pkg_version = package["version"]
            pkg_arch = package["arch"]
            full_name = package["full_name"]
            is_beta = package.pop("is_beta")
            is_debug = is_debuginfo_rpm(pkg_name)
            if full_name in added_packages:
                continue
            release_repository_keys = set()
            release_repositories = set()
            for is_devel in (False, True):
                repositories = self.find_release_repos(
                    pkg_name=pkg_name,
                    pkg_version=pkg_version,
                    pkg_arch=pkg_arch,
                    is_debug=is_debug,
                    is_beta=is_beta,
                    is_devel=is_devel,
                    beholder_cache=beholder_cache,
                )
                # if we didn't find the repos for debug package, we can try to
                # find repos by same package name but without debug suffix
                if not repositories and is_debug:
                    repositories = self.find_release_repos(
                        pkg_name=clean_debug_name(pkg_name),
                        pkg_version=pkg_version,
                        pkg_arch=pkg_arch,
                        is_debug=is_debug,
                        is_beta=is_beta,
                        is_devel=is_devel,
                        beholder_cache=beholder_cache,
                    )
                release_repository_keys.update(repositories)
            pulp_repo_arch_location = [pkg_arch]
            if pkg_arch == "noarch":
                pulp_repo_arch_location = self.base_platform.arch_list
            pkg_info = {
                "package": package,
                "repositories": [],
                "repo_arch_location": pulp_repo_arch_location,
            }
            if not release_repository_keys:
                devel_repo = self.get_devel_repo(
                    arch=pkg_arch,
                    is_debug=is_debug,
                    repos_mapping=repos_mapping,
                    task_arch=package["task_arch"],
                )
                if devel_repo is None:
                    logging.debug(
                        "Skipping package=%s, devel repo is missing",
                        full_name,
                    )
                    continue
                devel_repo["trustness"] = ReleasePackageTrustness.UNKNOWN
                pkg_info["repositories"].append(devel_repo)
                packages.append(pkg_info)
                added_packages.add(full_name)
                continue
            noarch_repos = set()
            arches_by_repo_name = defaultdict(set)
            for (
                release_repo_key,
                trustness,
                matched,
            ) in release_repository_keys:
                release_repo = repos_mapping.get(release_repo_key)
                # in some cases we get repos that we can't match
                if release_repo is None:
                    release_repo_key = self.get_devel_repo_key(
                        arch=pkg_arch,
                        is_debug=is_debug,
                        task_arch=package["task_arch"],
                    )
                    release_repo = self.get_devel_repo(
                        arch=pkg_arch,
                        is_debug=is_debug,
                        repos_mapping=repos_mapping,
                        task_arch=package["task_arch"],
                    )
                    trustness = ReleasePackageTrustness.UNKNOWN
                    if not release_repo:
                        logging.debug(
                            "Skipping package=%s, devel repo is missing",
                            full_name,
                        )
                        continue
                release_repo["trustness"] = trustness
                release_repo["matched"] = matched
                repo_name = release_repo['name']
                repo_arch_location = [release_repo["arch"]]
                # we should add i686 arch for correct multilib showing in UI
                if pkg_arch == "i686" and "x86_64" in repo_arch_location:
                    repo_arch_location.append("i686")
                if pkg_arch == "noarch":
                    if release_repo["name"] in noarch_repos:
                        continue
                    noarch_repos.add(release_repo["name"])
                    repo_arch_location = pulp_repo_arch_location
                arches_by_repo_name[repo_name].update(repo_arch_location)
                release_repositories.add(release_repo_key)
            # for every repository we should add pkg_info
            # for correct package location in UI
            processed_repos = []
            for repo_key in release_repositories:
                repo = repos_mapping[repo_key]
                repo_name = repo['name']
                if repo_name in processed_repos:
                    continue
                copy_pkg_info = copy.deepcopy(pkg_info)
                copy_pkg_info.update({
                    # TODO: need to send only one repo instead of list
                    "repositories": [repo],
                    "repo_arch_location": list(arches_by_repo_name[repo_name]),
                })
                packages.append(copy_pkg_info)
                processed_repos.append(repo_name)
            added_packages.add(full_name)
        record_stage(self.stats, "release_repos_matching", matching_start)

        (
            pkgs_from_repos,
            pkgs_in_repos,
        ) = await self.check_packages_presence_in_prod_repositories(packages)
        return {
            "packages": packages,
            "packages_from_repos": pkgs_from_repos,
            "packages_in_repos": pkgs_in_repos,
            "modules": rpm_modules,
            "repositories": prod_repos,
        }

    @class_measure_work_time_async("execute_release_plan")
    async def execute_release_plan(
        self,
        release: models.Release,
    ) -> typing.List[str]:
        additional_messages = []
        if not release.build_ids:
            # nothing would be checked for a signature below
            raise EmptyReleasePlan("Cannot execute a release without builds")
        if not release.plan.get("packages") or (
            not release.plan.get("repositories")
        ):
            raise EmptyReleasePlan(
                "Cannot execute plan with empty packages or repositories: "
                "{packages}, {repositories}".format_map(release.plan)
            )
        for build_id in release.build_ids:
            try:
                verified = await sign_task.verify_signed_build(
                    self.db, build_id, release.platform.id
                )
            except (DataNotFoundError, ValueError, SignError) as e:
                msg = f"The build {build_id} was not verified, because\n{e}"
                raise SignError(msg)
            if not verified:
                msg = f"Cannot execute plan with wrong singing of {build_id}"
                raise SignError(msg)

        self.base_platform = release.platform
        plan = copy.deepcopy(release.plan)
        packages_info = await self.get_release_packages_info(release)
        self.update_plan_packages(plan, packages_info)
        # check packages presence in prod repos
        (
            pkgs_from_repos,
            pkgs_in_repos,
        ) = await self.check_packages_presence_in_prod_repositories(
            plan["packages"],
        )
        plan["packages_from_repos"] = pkgs_from_repos
        plan["packages_in_repos"] = pkgs_in_repos
        release.plan = plan

        packages_mapping = {}
        if self.codenotary_enabled:
            packages_mapping = dict(
                await asyncio.gather(*(
                    self.authenticate_package(pkg_dict["package"]["sha256"])
                    for pkg_dict in plan["packages"]
                ))
            )

        packages_by_repo = defaultdict(list)
        # repositories that hold packages of the plan already
        present_repo_ids = set()
        for package_dict in plan["packages"]:
            package = package_dict["package"]
            pkg_full_name = package["full_name"]
            force_flag = package.get("force", False)
            if (
                self.codenotary_enabled
                and not packages_mapping[package["sha256"]]
            ):
                if not package.get("force_not_notarized", False):
                    raise ReleaseLogicError(
                        f"Cannot release {pkg_full_name}, "
                        "package is not authenticated by CAS"
                    )
                if not self.release_user_is_superuser:
                    raise ReleaseLogicError(
                        f"Cannot release {pkg_full_name}, package is not "
                        "authenticated by CAS and only a superuser can "
                        "release a package that isn't notarized"
                    )
            existing_repo_ids = pkgs_in_repos.get(pkg_full_name, ())
            package_href = package["href_from_repo"]
            # if force release is enabled for package,
            # we should release package from build repo
            if force_flag or package_href is None:
                package_href = package["artifact_href"]
            for repository in package_dict["repositories"]:
                repo = self.get_release_repository(release, repository)
                if repo.id in existing_repo_ids and not force_flag:
                    if package["href_from_repo"] is not None:
                        present_repo_ids.add(repo.id)
                        continue
                    raise ReleaseLogicError(
                        f"Cannot release {pkg_full_name} in "
                        f"{repo.name}-{repo.arch}, package already in repo "
                        "and force release is disabled"
                    )
                packages_by_repo[repo.id].append(package_href)

        def get_module_repository(repository: dict) -> models.Repository:
            repo = self.get_release_repository(release, repository)
            if repo.debug:
                raise MissingRepository(
                    f"Modules cannot be released to {repo.name}"
                )
            return repo

        modules_by_repo = await self.get_modules_to_add(
            release,
            plan,
            get_module_repository,
            additional_messages,
        )
        await self.add_to_repositories(
            release,
            packages_by_repo,
            modules_by_repo,
            present_repo_ids,
        )
        return additional_messages

    @staticmethod
    def get_plan_rpms(plan: dict) -> typing.List[dict]:
        # packages are repeated in the plan for every release repository
        rpms = {}
        for pkg_dict in plan.get("packages", []):
            package = pkg_dict["package"]
            if package["arch"] == "src":
                continue
            rpms[package["artifact_href"]] = package
        return list(rpms.values())

    @staticmethod
    def group_rpms_for_errata(
        rpms: typing.List[dict],
    ) -> GroupedRpms:
        # is_errata_package_matched() requires the same name, version and
        # cleaned release, so an errata package needs to be compared only
        # with the packages of its group instead of the whole plan
        grouped_rpms = defaultdict(list)
        for rpm in rpms:
            key = (rpm["name"], rpm["version"], clean_release(rpm["release"]))
            grouped_rpms[key].append(rpm)
        return grouped_rpms

    @staticmethod
    def get_errata_package_rpms(
        errata_pkg: models.NewErrataPackage,
        grouped_rpms: GroupedRpms,
    ) -> typing.List[dict]:
        key = (
            errata_pkg.name,
            errata_pkg.version,
            clean_release(errata_pkg.release),
        )
        return [
            rpm
            for rpm in grouped_rpms.get(key, [])
            if is_errata_package_matched(errata_pkg, rpm)
        ]

    async def get_errata_records_for_plan(
        self,
        plan: dict,
        platform_id: int,
        for_update: bool = False,
    ) -> typing.List[models.NewErrataRecord]:
        rpms = self.get_plan_rpms(plan)
        if not rpms:
            return []
        # only the same name and version can match, so don't load errata
        # packages of the other versions (e.g. the whole kernel history)
        errata_pkgs = await self.db.execute(
            select(models.NewErrataPackage).where(
                models.NewErrataPackage.platform_id == platform_id,
                tuple_(
                    models.NewErrataPackage.name,
                    models.NewErrataPackage.version,
                ).in_(sorted({(rpm["name"], rpm["version"]) for rpm in rpms})),
            )
        )
        grouped_rpms = self.group_rpms_for_errata(rpms)
        record_ids = {
            errata_pkg.errata_record_id
            for errata_pkg in errata_pkgs.scalars().all()
            if self.get_errata_package_rpms(errata_pkg, grouped_rpms)
        }
        if not record_ids:
            return []
        query = (
            select(models.NewErrataRecord)
            .where(
                models.NewErrataRecord.id.in_(record_ids),
                models.NewErrataRecord.platform_id == platform_id,
            )
            .options(
                selectinload(models.NewErrataRecord.packages).selectinload(
                    models.NewErrataPackage.albs_packages
                ),
            )
            .order_by(models.NewErrataRecord.id)
        )
        if for_update:
            query = query.with_for_update()
        records = (await self.db.execute(query)).scalars().all()
        # errata for a module stream must be released only with that module
        plan_modules = {
            f"{module['module']['name']}:{module['module']['stream']}"
            for module in plan.get("modules", [])
        }
        return [
            record
            for record in records
            if not record.module or record.module in plan_modules
        ]

    @classmethod
    def get_missing_errata_packages(
        cls,
        record: models.NewErrataRecord,
        grouped_rpms: GroupedRpms,
    ) -> typing.List[str]:
        # errata package is covered when the release brings it or
        # it is already released to production repositories
        return [
            get_nevra(errata_pkg, clean=False)
            for errata_pkg in record.packages
            if not cls.get_errata_package_rpms(errata_pkg, grouped_rpms)
            and not any(
                albs_pkg.status == ErrataPackageStatus.released
                for albs_pkg in errata_pkg.albs_packages
            )
        ]

    @class_measure_work_time_async("get_release_errata")
    async def get_release_errata(
        self,
        plan: dict,
        platform_id: int,
        previous_errata: typing.Optional[typing.List[dict]] = None,
    ) -> typing.List[dict]:
        grouped_rpms = self.group_rpms_for_errata(self.get_plan_rpms(plan))
        # keep records that user has excluded from the release
        excluded = {
            (errata["id"], errata["platform_id"])
            for errata in previous_errata or []
            if not errata.get("release", True)
        }
        release_errata = []
        for record in await self.get_errata_records_for_plan(plan, platform_id):
            # released and being released errata have nothing to do
            # with this release
            if record.release_status not in (
                ErrataReleaseStatus.NOT_RELEASED,
                ErrataReleaseStatus.FAILED,
            ):
                continue
            missing_packages = self.get_missing_errata_packages(
                record,
                grouped_rpms,
            )
            ready = not missing_packages
            release_errata.append({
                "id": record.id,
                "platform_id": record.platform_id,
                "title": record.get_title(),
                "severity": record.severity,
                "release_status": record.release_status.value,
                "packages_count": len(record.packages),
                "missing_packages": missing_packages,
                "ready": ready,
                "release": (
                    ready and (record.id, record.platform_id) not in excluded
                ),
            })
        return release_errata

    async def match_released_errata_packages(
        self,
        release: models.Release,
        records: typing.List[models.NewErrataRecord],
    ):
        # errata could come after the build was done, so the released
        # packages aren't matched to errata packages yet
        rpms = self.get_plan_rpms(release.plan)
        artifact_ids = dict(
            (
                await self.db.execute(
                    select(
                        models.BuildTaskArtifact.href,
                        models.BuildTaskArtifact.id,
                    ).where(
                        models.BuildTaskArtifact.href.in_(
                            [rpm["artifact_href"] for rpm in rpms]
                        )
                    )
                )
            ).all()
        )
        grouped_rpms = self.group_rpms_for_errata(rpms)
        for record in records:
            if record.release_status == ErrataReleaseStatus.RELEASED:
                continue
            for errata_pkg in record.packages:
                matched_ids = {
                    albs_pkg.albs_artifact_id
                    for albs_pkg in errata_pkg.albs_packages
                }
                matched_hrefs = {
                    albs_pkg.pulp_href for albs_pkg in errata_pkg.albs_packages
                }
                for rpm in self.get_errata_package_rpms(
                    errata_pkg,
                    grouped_rpms,
                ):
                    artifact_id = artifact_ids.get(rpm["artifact_href"])
                    if (
                        artifact_id is None
                        or artifact_id in matched_ids
                        or rpm["artifact_href"] in matched_hrefs
                    ):
                        continue
                    errata_pkg.albs_packages.append(
                        models.NewErrataToALBSPackage(
                            albs_artifact_id=artifact_id,
                            status=ErrataPackageStatus.released,
                            name=rpm["name"],
                            version=rpm["version"],
                            release=rpm["release"],
                            epoch=int(rpm["epoch"]),
                            arch=rpm["arch"],
                        )
                    )
                    # the UI groups errata packages by their source package,
                    # get_matching_albs_packages() fills it for the packages
                    # matched on errata creation; the plan keeps the source
                    # RPM of every build package
                    if errata_pkg.source_srpm is None:
                        errata_pkg.source_srpm = get_source_srpm_name(
                            rpm.get("source")
                        )
        await self.db.flush()

    @class_measure_work_time_async("check_released_errata_packages")
    async def check_released_errata_packages(
        self,
        release: models.Release,
    ):
        if release.status != ReleaseStatus.COMPLETED:
            return
        package_hrefs = [
            package["package"]["artifact_href"]
            for package in release.plan["packages"]
        ]
        subquery = (
            select(models.BuildTaskArtifact.id)
            .where(models.BuildTaskArtifact.href.in_(package_hrefs))
            .scalar_subquery()
        )
        albs_pkgs = await self.db.execute(
            select(models.NewErrataToALBSPackage)
            .where(
                or_(
                    models.NewErrataToALBSPackage.albs_artifact_id.in_(
                        subquery
                    ),
                    models.NewErrataToALBSPackage.pulp_href.in_(package_hrefs),
                )
            )
            .options(selectinload(models.NewErrataToALBSPackage.errata_package))
        )
        albs_pkgs = albs_pkgs.scalars().all()

        if not albs_pkgs:
            return

        released_records = set(
            (
                await self.db.execute(
                    select(
                        models.NewErrataRecord.id,
                        models.NewErrataRecord.platform_id,
                    ).where(
                        models.NewErrataRecord.id.in_({
                            albs_pkg.errata_package.errata_record_id
                            for albs_pkg in albs_pkgs
                        }),
                        models.NewErrataRecord.release_status
                        == ErrataReleaseStatus.RELEASED,
                    )
                )
            ).all()
        )

        # Only set their status to 'released' if errata_record is not released
        for albs_pkg in albs_pkgs:
            errata_pkg = albs_pkg.errata_package
            record_key = (errata_pkg.errata_record_id, errata_pkg.platform_id)
            if record_key in released_records:
                continue
            albs_pkg.status = ErrataPackageStatus.released
        await self.db.flush()

    def schedule_errata_release(
        self,
        release: models.Release,
        records: typing.List[models.NewErrataRecord],
    ) -> typing.List[str]:
        messages = []
        selected = {
            (errata["id"], errata["platform_id"])
            for errata in release.plan.get("errata", [])
            if errata.get("release")
        }
        for record in records:
            if (record.id, record.platform_id) not in selected:
                continue
            if record.release_status not in (
                ErrataReleaseStatus.NOT_RELEASED,
                ErrataReleaseStatus.FAILED,
            ):
                messages.append(
                    f"Errata {record.id} skipped, "
                    f"it is {record.release_status.value}"
                )
                continue
            missing_packages = [
                get_nevra(errata_pkg, clean=False)
                for errata_pkg in record.packages
                if not any(
                    albs_pkg.status == ErrataPackageStatus.released
                    for albs_pkg in errata_pkg.albs_packages
                )
            ]
            if missing_packages:
                messages.append(
                    f"Errata {record.id} skipped, the following packages "
                    f"are not released: {', '.join(missing_packages)}"
                )
                continue
            record.release_status = ErrataReleaseStatus.IN_PROGRESS
            record.last_release_log = None
            self.errata_to_release.append((record.id, record.platform_id))
            messages.append(f"Errata {record.id} release has been scheduled")
        return messages

    async def process_release_errata(
        self,
        release: models.Release,
    ) -> typing.List[str]:
        if release.status != ReleaseStatus.COMPLETED:
            return []
        try:
            async with self.db.begin_nested():
                records = await self.get_errata_records_for_plan(
                    release.plan,
                    release.platform_id,
                    for_update=True,
                )
                await self.match_released_errata_packages(release, records)
                await self.check_released_errata_packages(release)
                messages = self.schedule_errata_release(release, records)
                await self.db.flush()
        except Exception:
            logging.exception(
                "Cannot process errata for release %d",
                release.id,
            )
            self.errata_to_release = []
            return [f"Cannot process errata:\n{traceback.format_exc()}"]
        return messages

    @class_measure_work_time_async("update_release_plan")
    async def update_release_plan(
        self,
        plan: dict,
        release: models.Release,
    ) -> dict:
        updated_plan = plan.copy()
        self.base_platform = release.platform
        (
            pkgs_from_repos,
            pkgs_in_repos,
        ) = await self.check_packages_presence_in_prod_repositories(
            plan["packages"],
        )
        updated_plan["packages_from_repos"] = pkgs_from_repos
        updated_plan["packages_in_repos"] = pkgs_in_repos
        updated_plan["errata"] = await self.get_release_errata(
            updated_plan,
            release.platform_id,
            previous_errata=plan.get("errata"),
        )
        return updated_plan

    @class_measure_work_time_async("commit_release")
    async def commit_release(
        self,
        release_id: int,
        user_id: int,
        claim: typing.Optional[str] = None,
        claim_holder: typing.Optional[dict] = None,
    ) -> typing.Tuple[models.Release, typing.Optional[str]]:
        release, message = await super().commit_release(
            release_id,
            user_id,
            claim,
            claim_holder,
        )
        if message is None:
            return release, message
        errata_messages = await self.process_release_errata(release)
        if errata_messages:
            message += "\nERRATA:\n" + "\n".join(errata_messages)
            release_plan = copy.deepcopy(release.plan)
            release_plan["last_log"] = message
            scheduled = set(self.errata_to_release)
            for errata in release_plan.get("errata", []):
                if (errata["id"], errata["platform_id"]) in scheduled:
                    errata["release_status"] = (
                        ErrataReleaseStatus.IN_PROGRESS.value
                    )
            release.plan = release_plan
            await self.db.flush()
        return release, message

def get_releaser_class(
    product: models.Product,
) -> typing.Union[
    typing.Type[CommunityReleasePlanner], typing.Type[AlmaLinuxReleasePlanner]
]:
    if product.is_community:
        return CommunityReleasePlanner
    return AlmaLinuxReleasePlanner
