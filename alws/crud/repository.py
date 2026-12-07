import asyncio
import logging
import typing

import sqlalchemy
from sqlalchemy import delete
from sqlalchemy.future import select
from sqlalchemy.orm import Session, selectinload

from alws import models
from alws.config import settings
from alws.schemas import remote_schema, repository_schema
from alws.utils.pulp_client import PulpClient

# How many repositories of a removed build are deleted from Pulp at once
PULP_REMOVAL_CONCURRENCY = 5


async def get_repositories(
    db: Session,
    repository_id: int = None,
) -> typing.List[models.Repository]:
    repo_q = select(models.Repository)
    if repository_id:
        repo_q = repo_q.where(models.Repository.id == repository_id)
    result = await db.execute(repo_q)
    return result.scalars().all()


async def get_repositories_by_platform_name(
    db: Session,
    platform_name: str,
) -> typing.List[models.Repository]:
    result = await db.execute(
        select(models.Platform)
        .where(models.Platform.name == platform_name)
        .options(selectinload(models.Platform.repos))
    )
    result = result.scalars().first()
    if result is None:
        return []
    return result.repos


async def create_repositories(
    db: Session,
    payload: typing.List[repository_schema.RepositoryCreate],
) -> typing.List[models.Repository]:
    # We need to update existing repositories instead of trying to create
    # new ones if they have the same parameters
    query_list = [
        sqlalchemy.and_(
            models.Repository.name == item.name,
            models.Repository.arch == item.arch,
            models.Repository.type == item.type,
        )
        for item in payload
    ]
    query = sqlalchemy.or_(*query_list).with_for_update()
    repos_mapping = {}
    repos_result = await db.execute(query)
    for repo in repos_result.scalars().all():
        repo_key = f'{repo.name}-{repo.arch}-{repo.debug}'
        repos_mapping[repo_key] = repo

    for repo_item in payload:
        repo_item_dict = repo_item.model_dump()
        repo_key = f'{repo_item.name}-{repo_item.arch}-{repo_item.debug}'
        if repo_key not in repos_mapping:
            repos_mapping[repo_key] = models.Repository(**repo_item_dict)
        else:
            repo = repos_mapping[repo_key]
            for field, value in repo_item_dict.items():
                setattr(repo, field, value)

    db.add_all(repos_mapping.values())
    await db.flush()

    for repo in repos_mapping.values():
        await db.refresh(repo)

    return list(repos_mapping.values())


async def create_repository(
    db: Session,
    payload: repository_schema.RepositoryCreate,
) -> models.Repository:
    query = select(models.Repository).where(
        models.Repository.name == payload.name,
        models.Repository.arch == payload.arch,
        models.Repository.type == payload.type,
        models.Repository.debug == payload.debug,
    )
    result = await db.execute(query)
    if result.scalars().first():
        raise ValueError('Repository already exists')
    repository = models.Repository(**payload.model_dump())
    db.add(repository)
    await db.flush()
    await db.refresh(repository)
    return repository


async def search_repository(
    db: Session,
    payload: repository_schema.RepositorySearch,
) -> models.Repository:
    query = select(models.Repository)
    for key, value in payload.model_dump().items():
        if key == 'name':
            query = query.where(models.Repository.name == value)
        elif key == 'arch':
            query = query.where(models.Repository.arch == value)
        elif key == 'type':
            query = query.where(models.Repository.type == value)
        elif key == 'debug':
            query = query.where(models.Repository.debug == value)
    result = await db.execute(query)
    return result.scalars().first()


async def update_repository(
    db: Session,
    repository_id: int,
    payload: repository_schema.RepositoryUpdate,
) -> models.Repository:
    db_repo = await db.execute(
        select(models.Repository).where(
            models.Repository.id == repository_id,
        )
    )
    db_repo = db_repo.scalars().first()
    for field, value in payload.model_dump(
        exclude_none=True, exclude_unset=True
    ).items():
        setattr(db_repo, field, value)
    db.add(db_repo)
    await db.flush()
    await db.refresh(db_repo)
    return db_repo


async def delete_repository(db: Session, repository_id: int):
    await db.execute(
        delete(models.Repository).where(
            models.Repository.id == repository_id,
        )
    )
    await db.flush()


async def add_to_platform(
    db: Session,
    platform_id: int,
    repository_ids: typing.List[int],
) -> models.Platform:
    platform_result = await db.execute(
        select(models.Platform)
        .where(models.Platform.id == platform_id)
        .options(selectinload(models.Platform.repos))
        .with_for_update()
    )
    platform = platform_result.scalars().first()
    if not platform:
        raise ValueError(f'Platform with id {platform_id} is missing')
    repositories_result = await db.execute(
        select(models.Repository).where(
            models.Repository.id.in_(repository_ids)
        )
    )
    repositories = repositories_result.scalars().all()

    new_repos_list = list(set(repositories + platform.repos))

    platform.repos = new_repos_list
    for repo in new_repos_list:
        repo.platform_id = platform_id
    db.add(platform)
    db.add_all(new_repos_list)
    await db.flush()

    platform_result = await db.execute(
        select(models.Platform)
        .where(models.Platform.id == platform_id)
        .options(selectinload(models.Platform.repos))
    )
    return platform_result.scalars().first()


async def remove_from_platform(
    db: Session,
    platform_id: int,
    repository_ids: typing.List[int],
) -> models.Platform:
    await db.execute(
        delete(models.PlatformRepo).where(
            models.PlatformRepo.c.platform_id == platform_id,
            models.PlatformRepo.c.repository_id.in_(repository_ids),
        )
    )
    await db.flush()

    platform_result = await db.execute(
        select(models.Platform)
        .where(models.Platform.id == platform_id)
        .options(selectinload(models.Platform.repos))
    )
    return platform_result.scalars().first()


async def create_repository_remote(
    db: Session,
    payload: remote_schema.RemoteCreate,
) -> models.RepositoryRemote:
    query = select(models.RepositoryRemote).where(
        models.RepositoryRemote.name == payload.name,
        models.RepositoryRemote.arch == payload.arch,
        models.RepositoryRemote.url == payload.url,
    )
    pulp_client = PulpClient(
        settings.pulp_host,
        settings.pulp_user,
        settings.pulp_password,
    )
    result = await db.execute(query)
    remote = result.scalars().first()
    pulp_remote = await pulp_client.get_rpm_remote(payload.name)
    # we need update db_remote according to pulp_remote in case if
    # we reset only pulp db
    if pulp_remote:
        remote_href = pulp_remote['pulp_href']
        await pulp_client.update_rpm_remote(
            remote_href,
            payload.url,
            remote_policy=payload.policy,
            proxy_url=payload.proxy_url,
            proxy_username=payload.proxy_username,
            proxy_password=payload.proxy_password,
        )
    else:
        remote_href = await pulp_client.create_rpm_remote(
            payload.name,
            payload.url,
            remote_policy=payload.policy,
            proxy_url=payload.proxy_url,
            proxy_username=payload.proxy_username,
            proxy_password=payload.proxy_password,
        )
    if remote:
        return remote
    remote = models.RepositoryRemote(
        name=payload.name,
        arch=payload.arch,
        url=payload.url,
        pulp_href=remote_href,
    )
    db.add(remote)
    await db.flush()
    await db.refresh(remote)
    return remote


async def update_repository_remote(
    db: Session,
    remote_id: int,
    payload: remote_schema.RemoteUpdate,
) -> models.RepositoryRemote:
    result = await db.execute(
        select(models.RepositoryRemote).where(
            models.RepositoryRemote.id == remote_id
        )
    )
    remote = result.scalars().first()
    for key, value in payload.model_dump().items():
        setattr(remote, key, value)
    db.add(remote)
    await db.flush()
    await db.refresh(remote)
    return remote


async def sync_repo_from_remote(
    db: Session,
    repository_id: int,
    payload: repository_schema.RepositorySync,
    wait_for_result: bool = False,
):
    repository = select(models.Repository).get(repository_id)
    remote = select(models.RepositoryRemote).get(payload.remote_id)

    pulp_client = PulpClient(
        settings.pulp_host,
        settings.pulp_user,
        settings.pulp_password,
    )
    return await pulp_client.sync_rpm_repo_from_remote(
        repository.pulp_href,
        remote.pulp_href,
        sync_policy=payload.sync_policy,
        wait_for_result=wait_for_result,
    )


async def remove_repos_from_pulp(
    repos: typing.List[typing.Dict[str, str]],
    concurrency: int = PULP_REMOVAL_CONCURRENCY,
) -> int:
    """
    Ask Pulp to remove repositories and their distributions, sending
    at most `concurrency` of them at a time.

    Each repo is a dict with its 'name' and 'pulp_href'. Its distribution
    is the one PulpClient.create_rpm_distro()/create_file_distro() made
    for it: named "{name}-distro" and serving that repository.

    Pulp deletes in tasks of its own, which aren't waited for: the
    caller runs in a worker shared with other actors. A distribution is
    removed only when it serves the repository, so it is checked and
    sent for removal before the repository: Pulp sets the repository of
    a distribution to NULL when it deletes the repository. The tasks
    and the requests that failed are logged; returns how many
    repositories couldn't be sent for removal.
    """
    pulp_client = PulpClient(
        settings.pulp_host, settings.pulp_user, settings.pulp_password
    )
    semaphore = asyncio.Semaphore(concurrency)

    async def remove_repo(repo: typing.Dict[str, str]) -> bool:
        name, repo_href = repo['name'], repo['pulp_href']
        if '/repositories/rpm/' in repo_href:
            get_distros = pulp_client.get_rpm_distros
        elif '/repositories/file/' in repo_href:
            get_distros = pulp_client.get_file_distros
        else:
            get_distros = None
        async with semaphore:
            try:
                hrefs = []
                if get_distros:
                    distros = await get_distros(
                        include_fields=['pulp_href', 'repository'],
                        name=f'{name}-distro',
                    )
                    for distro in distros:
                        if distro.get('repository') == repo_href:
                            hrefs.append(distro['pulp_href'])
                            continue
                        logging.warning(
                            'Keep distribution %s (%s): it does not serve '
                            'repository %s',
                            f'{name}-distro',
                            distro['pulp_href'],
                            repo_href,
                        )
                # The repository goes last: once Pulp deletes it, it sets
                # the repository of its distribution to NULL
                hrefs.append(repo_href)
                for href in hrefs:
                    task = await pulp_client.delete_by_href(href)
                    logging.info(
                        'Pulp task %s removes %s',
                        task.get('task'),
                        href,
                    )
            except Exception:
                logging.exception(
                    'Cannot remove repository %s (%s) from Pulp',
                    name,
                    repo_href,
                )
                return False
        return True

    results = await asyncio.gather(*(remove_repo(repo) for repo in repos))
    return results.count(False)
