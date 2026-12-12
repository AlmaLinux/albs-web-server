import typing

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.sql.expression import func

from alws import models
from alws.crud.teams import get_teams
from alws.errors import DataNotFoundError, TestRepositoryError
from alws.schemas import test_repository_schema
from alws.perms.authorization import can_perform
from alws.perms.enforcement import deny
from alws.errors import (
    PermissionDenied,
)
from alws.perms import actions
from alws.crud import user as user_crud
from alws.perms.roles import (
    SYSTEM_ROLES,
    Contributor,
    Observer,
)
from alws.models import (
    Team,
    User,
    UserRole,
)



async def get_repositories(
    session: AsyncSession,
    page_number: typing.Optional[int] = None,
    repository_id: typing.Optional[int] = None,
    name: typing.Optional[str] = None,
) -> typing.Union[
    typing.List[models.TestRepository],
    typing.Dict[str, typing.Any],
    models.TestRepository,
]:
    def generate_query(count=False):
        query = (
            select(models.TestRepository)
            .order_by(models.TestRepository.id.desc())
            .options(
                joinedload(models.TestRepository.packages),
                joinedload(models.TestRepository.team).joinedload(models.Team.roles),
                joinedload(models.TestRepository.owner),
                joinedload(models.TestRepository.roles),
            )
        )
        if name:
            query = query.where(models.TestRepository.name == name)
        if count:
            query = select(func.count(models.TestRepository.id))
        if page_number and not count:
            query = query.slice(10 * page_number - 10, 10 * page_number)
        return query

    if page_number:
        return {
            "test_repositories": (
                (await session.execute(generate_query()))
                .unique()
                .scalars()
                .all()
            ),
            "total_test_repositories": (
                (await session.execute(generate_query(count=True)))
                .unique()
                .scalar()
            ),
            "current_page": page_number,
        }

    if repository_id:
        query = generate_query().where(
            models.TestRepository.id == repository_id
        )
        db_repo = (await session.execute(query)).unique().scalars().first()
        return db_repo
    return (await session.execute(generate_query())).unique().scalars().all()


async def get_package_mapping(
    session: AsyncSession,
    package_id: typing.Optional[int] = None,
    name: typing.Optional[str] = None,
) -> typing.Union[
    typing.List[models.PackageTestRepository],
    models.PackageTestRepository,
]:
    def generate_query():
        query = select(models.PackageTestRepository).order_by(
            models.PackageTestRepository.id.desc()
        )
        if name:
            query = query.where(
                models.PackageTestRepository.package_name == name
            )
        return query

    if package_id:
        query = generate_query().where(
            models.PackageTestRepository.id == package_id
        )
        db_package = (await session.execute(query)).unique().scalars().first()
        return db_package
    return (await session.execute(generate_query())).unique().scalars().all()


async def check_package_mapping_permission(
    session: AsyncSession,
    user: models.User,
    repository_id: typing.Optional[int] = None,
    package_id: typing.Optional[int] = None,
):
    """
    Raises PermissionDenied unless the user can update the test repository
    the package mapping belongs to. A missing repository or mapping is left
    to the caller to report.
    """
    if user.is_superuser:
        return
    if repository_id is None:
        db_package = await get_package_mapping(session, package_id=package_id)
        if not db_package:
            return
        repository_id = db_package.test_repository_id
    db_repo = await get_repositories(session, repository_id=repository_id)
    if not db_repo:
        return
    db_user = await user_crud.get_user(session, user_id=user.id)
    if not can_perform(db_repo, db_user, actions.UpdateTest.name):
        deny(
            "User does not have permissions to update this test repository",
            check=f'test_repository:{actions.UpdateTest.name}',
            user_id=user.id,
        )


def can_create_test_repository(team: models.Team, user: models.User) -> bool:
    """
    Tells if the user works in the team: its owner, or the holder of a team
    role other than observer (contributor, manager, product maintainer,
    signer). The team roles and the user roles must be loaded already.
    """
    if user.is_superuser or team.owner_id == user.id:
        return True
    excluded_role_names = {
        get_team_role_name(team.name, role.name)
        for role in (Observer, *SYSTEM_ROLES)
    }
    working_role_ids = {
        role.id
        for role in team.roles
        if role.name not in excluded_role_names
    }
    return any(role.id in working_role_ids for role in user.roles)


async def check_repository_create_permission(
    session: AsyncSession,
    user: models.User,
    team_id: int,
):
    """
    A test repository joins a team and its contributors get to update it,
    so only someone who works in the team can create one for it, see
    can_create_test_repository(). The team roles aren't changed by the
    creation: the creator becomes the owner and can delete the
    repository, the contributors can update it with the update_test
    action their role has.
    """
    team = (
        (
            await session.execute(
                select(models.Team)
                .where(models.Team.id == team_id)
                .options(selectinload(models.Team.roles))
            )
        )
        .scalars()
        .first()
    )
    if team is None:
        raise TestRepositoryError(f"Unknown team ID: {team_id}")
    if user.is_superuser or team.owner_id == user.id:
        return
    db_user = await user_crud.get_user(session, user_id=user.id)
    if not can_create_test_repository(team, db_user):
        deny(
            "User does not have permissions to add test repositories "
            "to this team",
            check='test_repository:create',
            user_id=user.id,
        )


async def create_package_mapping(
    session: AsyncSession,
    payload: test_repository_schema.PackageTestRepositoryCreate,
    test_repository_id: int,
    flush: bool = False,
) -> models.PackageTestRepository:
    test_repository = await get_repositories(
        session,
        repository_id=test_repository_id,
    )

    if not test_repository:
        raise DataNotFoundError(
            f"Unknown test repository ID: {test_repository_id}"
        )

    new_package = models.PackageTestRepository(
        **payload.model_dump(),
        test_repository_id=test_repository_id,
    )
    new_package.test_repository = test_repository
    session.add(new_package)
    await session.flush()
    await session.refresh(new_package)
    return new_package


async def bulk_create_package_mapping(
    session: AsyncSession,
    payload: typing.List[test_repository_schema.PackageTestRepositoryCreate],
    repository_id: int,
):
    test_repo = await get_repositories(
        session,
        repository_id=repository_id,
    )
    if not test_repo:
        raise DataNotFoundError(f"Unknown test repository ID: {repository_id}")
    existing_packages = [
        (pkg.package_name, pkg.folder_name) for pkg in test_repo.packages
    ]
    new_packages = [
        models.PackageTestRepository(
            **pkg.model_dump(),
            test_repository_id=repository_id,
        )
        for pkg in payload
        if (pkg.package_name, pkg.folder_name) not in existing_packages
    ]
    session.add_all(new_packages)
    await session.flush()


def get_team_role_name(team_name: str, role_name: str):
    return f'{team_name}_{role_name}'

async def create_test_repository_role_mapping(session: AsyncSession, team_name: str):
    """
    The roles a new test repository of the team is shared with: the
    team's contributor role, as it is. The actions a role grants are
    shared by everything of the team, so the role is not changed here:
    contributors can update the repository, deleting it is up to the
    owner, managers and superusers.
    """
    required_roles = (Contributor,)
    role_names = [get_team_role_name(team_name, role.name) for role in required_roles]
    return (
        await session.execute(
            select(UserRole).where(
                UserRole.name.in_(role_names)
            ).options(
                selectinload(UserRole.actions)
            )
        )
    ).scalars().all()


async def create_repository(
    session: AsyncSession,
    payload: test_repository_schema.TestRepositoryCreate,
    owner_id: int,
    flush: bool = False,
) -> models.TestRepository:
    test_repository = (
        (
            await session.execute(
                select(models.TestRepository).where(
                    or_(
                        models.TestRepository.name == payload.name,
                        models.TestRepository.url == payload.url,
                    )
                )
            )
        )
        .scalars()
        .first()
    )

    if test_repository:
        raise TestRepositoryError("Test Repository already exists")

    repository = models.TestRepository(**payload.model_dump())
    repository.owner_id = owner_id

    team = await get_teams(session, team_id=payload.team_id)
    repository_roles = await create_test_repository_role_mapping(session, team.name)
    repository.team = team
    repository.roles = repository_roles

    session.add(repository)
    await session.flush()
    await session.refresh(repository)
    return repository


async def update_repository(
    session: AsyncSession,
    repository_id: int,
    payload: test_repository_schema.TestRepositoryUpdate,
    user: models.User,
) -> models.TestRepository:
    db_repo = await get_repositories(
        session,
        repository_id=repository_id,
    )
    if not db_repo:
        raise DataNotFoundError(f"Unknown test repository ID: {repository_id}")

    db_user = await user_crud.get_user(session, user_id=user.id)
    if not can_perform(db_repo, db_user, actions.UpdateTest.name):
        raise PermissionDenied(
            "User does not have permissions to update this test repository"
        )

    for field, value in payload.model_dump().items():
        setattr(db_repo, field, value)
    session.add(db_repo)
    await session.flush()
    await session.refresh(db_repo)
    return db_repo


async def delete_package_mapping(session: AsyncSession, package_id: int):
    db_package = await get_package_mapping(session, package_id=package_id)
    if not db_package:
        raise DataNotFoundError(f"Package={package_id} doesn`t exist")
    await session.delete(db_package)
    await session.flush()


async def bulk_delete_package_mapping(
    session: AsyncSession,
    package_ids: typing.List[int],
    repository_id: int,
):
    await session.execute(
        delete(models.PackageTestRepository).where(
            models.PackageTestRepository.id.in_(package_ids),
            models.PackageTestRepository.test_repository_id == repository_id,
        )
    )
    await session.flush()


async def delete_repository(
        session: AsyncSession,
        repository_id: int,
        user: models.User,
):
    db_repo = await get_repositories(session, repository_id=repository_id)
    if not db_repo:
        raise DataNotFoundError(
            f"Test repository={repository_id} doesn`t exist"
        )

    # The owner may delete the repository even without a team role that
    # grants delete_test: the contributor role, under which test
    # repositories are usually created, doesn't, as it would let every
    # contributor of the team delete any of them.
    db_user = await user_crud.get_user(session, user_id=user.id)
    is_owner = db_repo.owner_id is not None and db_repo.owner_id == user.id
    if not is_owner and not can_perform(
        db_repo, db_user, actions.DeleteTest.name
    ):
        raise PermissionDenied(
            "User does not have permissions to delete this test repository"
        )
    await session.delete(db_repo)
    await session.flush()
