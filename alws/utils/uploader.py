import datetime
import hashlib
import io
import logging
import re
import typing
from collections import defaultdict

from aiohttp.client_exceptions import ClientResponseError
from fastapi import UploadFile, status
from fastapi_sqla import open_session
from sqlalchemy import case, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws import models
from alws.config import settings
from alws.errors import UploadError
from alws.pulp_models import (
    CoreContent,
    CoreRepository,
    CoreRepositoryContent,
    RpmModulemd,
    RpmModulemdDefaults,
)
from alws.utils.modularity import IndexWrapper
from alws.utils.pulp_client import PulpClient
from alws.utils.pulp_utils import (
    get_removed_rpm_packages_from_latest_repo_version,
    get_uuid_from_pulp_href,
)


class MetadataUploader:
    def __init__(
        self,
        session: AsyncSession,
        repo_name: str,
        can_change_shared_content: bool = False,
    ):
        """
        Modules and module defaults in Pulp are shared by every
        repository that contains them. Unless can_change_shared_content
        is set, the uploader refuses to change the ones that another
        repository contains.
        """
        self.pulp = PulpClient(
            settings.pulp_host,
            settings.pulp_user,
            settings.pulp_password,
        )
        self.session = session
        self.repo_name = repo_name
        self.can_change_shared_content = can_change_shared_content
        # module defaults of the target repository replaced by the upload
        self.replaced_defaults_hrefs = []
        # other repositories containing modules changed in place, their
        # metadata is published again along with the target repository
        self.shared_repos_hrefs = []

    async def get_related_build_ids(self, repo_href: str) -> typing.Set[int]:
        """
        Returns the IDs of the builds whose repositories may share content
        with the given repository: the builds of the products the
        repository belongs to that belong to the team of the product, or
        the build of a build repository.

        Being in a product does not make a build one of the product's
        own: builds of other teams may be added to it, and their
        repositories are not counted as related.
        """
        target_ids = select(models.Repository.id).where(
            models.Repository.pulp_href == repo_href
        )
        product_builds = (
            await self.session.execute(
                select(models.ProductBuilds.c.build_id)
                .join(
                    models.ProductRepositories,
                    models.ProductRepositories.c.product_id
                    == models.ProductBuilds.c.product_id,
                )
                .join(
                    models.Product,
                    models.Product.id == models.ProductBuilds.c.product_id,
                )
                .join(
                    models.Build,
                    models.Build.id == models.ProductBuilds.c.build_id,
                )
                .where(
                    models.ProductRepositories.c.repository_id.in_(
                        target_ids
                    ),
                    models.Build.team_id == models.Product.team_id,
                )
            )
        ).scalars().all()
        own_builds = (
            await self.session.execute(
                select(models.BuildRepo.c.build_id).where(
                    models.BuildRepo.c.repository_id.in_(target_ids)
                )
            )
        ).scalars().all()
        return {*product_builds, *own_builds}

    async def get_unrelated_repos(
        self,
        other_repos: typing.Dict[str, str],
        repo_href: typing.Optional[str],
    ) -> typing.List[str]:
        """
        Returns the names of the given other repositories, by name with
        their hrefs, that are not build repositories of a build related
        to the target repository (see get_related_build_ids).
        """
        if self.session is None or not repo_href:
            return sorted(other_repos)
        related_builds = await self.get_related_build_ids(repo_href)
        if not related_builds:
            return sorted(other_repos)
        builds_by_href = defaultdict(set)
        rows = await self.session.execute(
            select(models.Repository.pulp_href, models.BuildRepo.c.build_id)
            .join(
                models.BuildRepo,
                models.BuildRepo.c.repository_id == models.Repository.id,
            )
            .where(models.Repository.pulp_href.in_(other_repos.values()))
        )
        for href, build_id in rows:
            builds_by_href[href].add(build_id)
        return sorted(
            name
            for name, href in other_repos.items()
            if not builds_by_href[href]
            or not builds_by_href[href] <= related_builds
        )

    async def check_shared_content_change(
        self,
        description: str,
        other_repos: typing.Dict[str, str],
        repo_href: typing.Optional[str],
        hint: str = "",
    ):
        """
        Rejects a change of Pulp content that the given other repositories
        contain, unless the uploader may change shared content or all of
        them are build repositories of builds related to the target
        repository, which hold the same content as the target one.
        """
        if not other_repos:
            return
        if self.can_change_shared_content:
            logging.warning(
                "%s is changed from %s, the change also applies to %s",
                description,
                self.repo_name,
                ", ".join(other_repos),
            )
            return
        unrelated_repos = await self.get_unrelated_repos(
            other_repos, repo_href
        )
        if not unrelated_repos:
            logging.info(
                "%s is changed from %s, the change also applies to the "
                "build repositories %s",
                description,
                self.repo_name,
                ", ".join(other_repos),
            )
            return
        raise UploadError(
            f"{description} already exists in other repositories "
            f"({', '.join(unrelated_repos)}) with different metadata, it "
            f"cannot be changed from {self.repo_name}.{hint}",
            status=status.HTTP_409_CONFLICT,
        )

    async def upload_comps(
        self,
        repo_href: str,
        comps_content: str,
        dry_run: bool = False,
    ) -> None:
        if dry_run:
            logging.info("DRY_RUN: Uploading comps:\n%s", comps_content)
            return
        logging.info("Uploading comps file")
        data = {
            "file": io.StringIO(comps_content),
            "repository": repo_href,
            "replace": "true",
        }
        await self.pulp.upload_comps(data)
        await self.pulp.create_rpm_publication(repo_href)
        logging.info("Comps file upload has been finished")

    @staticmethod
    def get_other_content_repos(
        pulp_session,
        content_id,
        repo_href: typing.Optional[str],
    ) -> typing.Dict[str, str]:
        """
        Returns the repositories, other than the given one, whose latest
        version contains the content, as their hrefs by name. Repositories
        the content was removed from do not count.
        """
        query = (
            select(CoreRepository.name, CoreRepository.pulp_id)
            .join(
                CoreRepositoryContent,
                CoreRepositoryContent.repository_id == CoreRepository.pulp_id,
            )
            .where(
                CoreRepositoryContent.content_id == content_id,
                CoreRepositoryContent.version_removed_id.is_(None),
            )
            .distinct()
        )
        if repo_href:
            query = query.where(
                CoreRepository.pulp_id != get_uuid_from_pulp_href(repo_href)
            )
        return {
            name: f"/pulp/api/v3/repositories/rpm/rpm/{pulp_id}/"
            for name, pulp_id in sorted(pulp_session.execute(query).all())
        }

    @staticmethod
    def get_repo_module_defaults(
        pulp_session,
        module_name: str,
        repo_href: str,
    ) -> typing.List[str]:
        """
        Returns the hrefs of the defaults of the module in the latest
        version of the repository.
        """
        defaults_ids = pulp_session.execute(
            select(RpmModulemdDefaults.content_ptr_id)
            .join(
                CoreRepositoryContent,
                CoreRepositoryContent.content_id
                == RpmModulemdDefaults.content_ptr_id,
            )
            .where(
                RpmModulemdDefaults.module == module_name,
                CoreRepositoryContent.repository_id
                == get_uuid_from_pulp_href(repo_href),
                CoreRepositoryContent.version_removed_id.is_(None),
            )
            .distinct()
        ).scalars().all()
        return sorted(
            f'/pulp/api/v3/content/rpm/modulemd_defaults/{defaults_id}/'
            for defaults_id in defaults_ids
        )

    async def upload_module_defaults(
        self,
        pulp_session,
        index: IndexWrapper,
        module,
        dry_run: bool = False,
        repo_href: typing.Optional[str] = None,
    ) -> typing.Optional[str]:
        """
        Returns the href of the defaults of the module stream in Pulp,
        creating them if Pulp has no identical ones, or None if the module
        has no defaults.

        Module defaults in Pulp are shared by every repository that
        contains them, so existing defaults are never changed: different
        defaults are created as new content, which replaces the defaults
        of the module in the target repository. The defaults they replace
        are recorded in replaced_defaults_hrefs to be removed from it.
        """
        defaults_snippet = index.get_module_defaults_as_str(module.name)
        default_profiles = index.get_module_default_profiles(
            module.name, module.stream
        )
        if not defaults_snippet or not default_profiles:
            return None
        defaults_checksum = hashlib.sha256(
            defaults_snippet.encode('utf-8')
        ).hexdigest()
        # Pulp keeps one copy of the same defaults, whatever their stream
        identical_defaults = (
            pulp_session.execute(
                select(RpmModulemdDefaults).where(
                    RpmModulemdDefaults.module == module.name,
                    RpmModulemdDefaults.digest == defaults_checksum,
                )
            )
            .scalars()
            .first()
        )
        if identical_defaults:
            logging.info("Module defaults are already present in Pulp")
            href = (
                f'/pulp/api/v3/content/rpm/modulemd_defaults/'
                f'{identical_defaults.content_ptr_id}/'
            )
        elif dry_run:
            logging.info(
                "DRY_RUN: Module defaults are not present in Pulp, creating"
            )
            return None
        else:
            logging.info("Module defaults are not present in Pulp, creating")
            href = await self.pulp.create_module_defaults(
                module.name,
                module.stream,
                default_profiles,
                defaults_snippet,
            )
        if repo_href and not dry_run:
            for replaced in self.get_repo_module_defaults(
                pulp_session, module.name, repo_href
            ):
                if (
                    replaced != href
                    and replaced not in self.replaced_defaults_hrefs
                ):
                    self.replaced_defaults_hrefs.append(replaced)
        return href

    @staticmethod
    def get_pulp_module(
        pulp_session,
        module,
        repo_href: typing.Optional[str],
    ) -> typing.Optional[RpmModulemd]:
        """
        Returns the module in Pulp with the name, stream, version, context
        and arch of the given one. Pulp tells modules apart by their digest
        as well, so several of them may match: the one in the latest
        version of the target repository is preferred, otherwise the
        choice is made by ID so that it is always the same.
        """
        query = select(RpmModulemd).where(
            RpmModulemd.name == module.name,
            RpmModulemd.arch == module.arch,
            RpmModulemd.stream == module.stream,
            RpmModulemd.version == str(module.version),
            RpmModulemd.context == module.context,
        )
        order = [RpmModulemd.content_ptr_id]
        if repo_href:
            in_target_repo = exists().where(
                CoreRepositoryContent.content_id
                == RpmModulemd.content_ptr_id,
                CoreRepositoryContent.repository_id
                == get_uuid_from_pulp_href(repo_href),
                CoreRepositoryContent.version_removed_id.is_(None),
            )
            order.insert(0, case((in_target_repo, 0), else_=1))
        return (
            pulp_session.execute(query.order_by(*order).limit(1))
            .scalars()
            .first()
        )

    async def upload_rpm_modules(
        self,
        module_content: str,
        dry_run: bool = False,
        repo_href: typing.Optional[str] = None,
    ):
        db_modules = []
        module_hrefs = []
        defaults_hrefs = []
        _index = IndexWrapper.from_template(module_content)
        with open_session('pulp') as pulp_session:
            for module in _index.iter_modules():
                pulp_module = self.get_pulp_module(
                    pulp_session, module, repo_href
                )
                module_snippet = module.render()
                pulp_href = None
                if not pulp_module:
                    if dry_run:
                        logging.info("DRY_RUN: Module is not present in Pulp, creating")
                    else:
                        logging.info("Module is not present in Pulp, creating")
                        pulp_href = await self.pulp.create_module(
                            module_snippet,
                            module.name,
                            module.stream,
                            module.context,
                            module.arch,
                            module.description,
                            version=module.version,
                            artifacts=module.get_rpm_artifacts(),
                            dependencies=list(module.get_runtime_deps().values()),
                            packages=[],
                            profiles=module.get_profiles(),
                        )
                        db_module = models.RpmModule(
                            name=module.name,
                            stream=module.stream,
                            context=module.context,
                            arch=module.arch,
                            version=str(module.version),
                            pulp_href=pulp_href,
                        )
                        db_modules.append(db_module)
                elif (
                    pulp_module.snippet == module_snippet
                    and pulp_module.description == module.description
                ):
                    logging.info("Module is already present in Pulp")
                    pulp_href = f'/pulp/api/v3/content/rpm/modulemds/{pulp_module.content_ptr_id}/'
                else:
                    # A module in Pulp is shared by every repository that
                    # contains it, changing it would change them all
                    other_repos = self.get_other_content_repos(
                        pulp_session, pulp_module.content_ptr_id, repo_href
                    )
                    await self.check_shared_content_change(
                        f"Module {pulp_module.nsvca}",
                        other_repos,
                        repo_href,
                        hint=(
                            " Upload it with a new version or context "
                            "instead."
                        ),
                    )
                    if dry_run:
                        logging.info("DRY_RUN: Updating existing module in Pulp")
                    else:
                        logging.info("Updating existing module in Pulp")
                        pulp_session.execute(
                            update(RpmModulemd)
                            .where(RpmModulemd.content_ptr_id == pulp_module.content_ptr_id)
                            .values(
                                snippet=module_snippet,
                                description=module.description,
                            )
                        )
                        pulp_session.execute(
                            update(CoreContent)
                            .where(CoreContent.pulp_id == pulp_module.content_ptr_id)
                            .values(pulp_last_updated=datetime.datetime.now())
                        )
                        pulp_href = f'/pulp/api/v3/content/rpm/modulemds/{pulp_module.content_ptr_id}/'
                        for other_href in other_repos.values():
                            if other_href not in self.shared_repos_hrefs:
                                self.shared_repos_hrefs.append(other_href)
                if pulp_href:
                    module_hrefs.append(pulp_href)

                href = await self.upload_module_defaults(
                    pulp_session,
                    _index,
                    module,
                    dry_run=dry_run,
                    repo_href=repo_href,
                )
                if href and href not in defaults_hrefs:
                    defaults_hrefs.append(href)
        return db_modules, module_hrefs, defaults_hrefs

    async def link_modules_to_build_tasks(
        self,
        db_modules: typing.List[models.RpmModule],
    ) -> None:
        """
        Records the modules created by an upload to a build repository as
        the modules of the build tasks of that repository. Modules
        uploaded to any other repository belong to no build task, so no
        record of them is kept.
        """
        re_result = re.search(
            # AlmaLinux-8-s390x-0000-debug-br
            r".+-(?P<arch>\w+)-(?P<build_id>\d+)(-br|-debug-br)$",
            self.repo_name,
            flags=re.IGNORECASE,
        )
        if not re_result:
            return
        re_result = re_result.groupdict()
        build_tasks = (
            (
                await self.session.execute(
                    select(models.BuildTask)
                    .where(
                        models.BuildTask.build_id == int(re_result["build_id"]),
                        models.BuildTask.arch == re_result["arch"],
                    )
                    .options(selectinload(models.BuildTask.rpm_modules))
                )
            )
            .scalars()
            .all()
        )
        if not build_tasks:
            return
        self.session.add_all(db_modules)
        for task in build_tasks:
            task.rpm_modules = db_modules
            self.session.add(task)
        await self.session.flush()

    async def upload_modules(
        self,
        repo_href: str,
        module_content: str,
        dry_run: bool = False,
    ):
        db_modules, module_hrefs, defaults_hrefs = await self.upload_rpm_modules(
            module_content,
            dry_run,
            repo_href=repo_href,
        )
        if db_modules and not dry_run:
            await self.link_modules_to_build_tasks(db_modules)

        final_additions = module_hrefs.copy()
        if defaults_hrefs:
            final_additions.extend(defaults_hrefs)
        if final_additions and not dry_run:
            logging.info("Getting information about repository")
            modules_in_version = await self.pulp.get_repo_modules(repo_href)
            logging.info("Adding modules and defaults to repository")
            await self.pulp.modify_repository(
                repo_href,
                add=final_additions,
                remove=modules_in_version + [
                    href
                    for href in self.replaced_defaults_hrefs
                    if href not in final_additions
                ],
            )
        if dry_run:
            logging.info("DRY_RUN: Modules upload has been finished")
            return
        removed_pkgs = get_removed_rpm_packages_from_latest_repo_version(
            get_uuid_from_pulp_href(repo_href),
        )
        if removed_pkgs:
            logging.info('Adding removed packages to repository')
            await self.pulp.modify_repository(
                repo_href,
                add=[pkg.pulp_href for pkg in removed_pkgs],
            )
        logging.info("Publishing new repository version")
        await self.pulp.create_rpm_publication(repo_href)
        for other_href in self.shared_repos_hrefs:
            if other_href == repo_href:
                continue
            logging.info(
                "Publishing %s, which contains the changed modules too",
                other_href,
            )
            await self.pulp.create_rpm_publication(other_href)
        logging.info("Modules upload has been finished")

    async def process_uploaded_files(
        self,
        module_content: typing.Optional[UploadFile] = None,
        comps_content: typing.Optional[UploadFile] = None,
        dry_run: bool = False,
    ) -> typing.List[str]:
        repo = await self.pulp.get_rpm_repository_by_params(
            {"name": self.repo_name},
        )
        if not repo:
            raise UploadError(
                f"{repo=} not found",
                status=status.HTTP_404_NOT_FOUND,
            )
        logging.debug("Start processing upload for repo: %s", repo["name"])
        repo_href = repo["pulp_href"]
        updated_metadata = []
        try:
            if module_content is not None:
                module_content = await module_content.read()
                await self.upload_modules(
                    repo_href,
                    module_content.decode(),
                    dry_run=dry_run,
                )
                updated_metadata.append("modules.yaml")
            if comps_content is not None:
                comps_content = await comps_content.read()
                await self.upload_comps(
                    repo_href,
                    comps_content.decode(),
                    dry_run=dry_run,
                )
                updated_metadata.append("comps.xml")
        except ClientResponseError as exc:
            raise UploadError(exc.message, exc.status)
        except UploadError:
            raise
        except Exception as exc:
            raise UploadError(str(exc))
        return updated_metadata
