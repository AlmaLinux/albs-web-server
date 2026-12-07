import typing

from fastapi import APIRouter, Depends
from fastapi_sqla import AsyncSessionDependency
from sqlalchemy.ext.asyncio import AsyncSession

from alws.crud import platform as pl_crud
from alws.crud import repository
from alws.dependencies import get_async_db_key
from alws.perms.dependencies import require_platform_admin
from alws.schemas import platform_schema

# A platform defines the mock configuration and the repositories
# of every build made for it
router = APIRouter(
    prefix='/platforms',
    tags=['platforms'],
    dependencies=[Depends(require_platform_admin)],
)

public_router = APIRouter(
    prefix='/platforms',
    tags=['platforms'],
)


@router.post('/', response_model=platform_schema.Platform)
async def create_platform(
    platform: platform_schema.PlatformCreate,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await pl_crud.create_platform(db, platform)


@router.put('/', response_model=platform_schema.Platform)
async def modify_platform(
    platform: platform_schema.PlatformModify,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await pl_crud.modify_platform(db, platform)


@public_router.get(
    '/', response_model=typing.List[platform_schema.PlatformResponse]
)
async def get_platforms(
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    platforms = await pl_crud.get_platforms(db)
    result = []
    for platform in platforms:
        platform_data = platform.data or {}
        mock_data = platform_data.get("mock", {}) or {}
        result.append(
            {
                **platform_schema.PlatformResponse.from_orm(platform).dict(
                    exclude={"data"}
                ),
                "data": {
                    "versions": platform_data.get("versions", []),
                    # Expose the list of SRPM names that must be built with
                    # secure boot enabled so the UI can warn the user when
                    # one of these packages is queued without is_secure_boot.
                    "secure_boot_required_packages": mock_data.get(
                        "secure_boot_required_packages", []
                    ),
                },
            }
        )
    return result


@router.patch(
    '/{platform_id}/add-repositories', response_model=platform_schema.Platform
)
async def add_repositories_to_platform(
    platform_id: int,
    repositories_ids: typing.List[int],
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await repository.add_to_platform(db, platform_id, repositories_ids)


@router.patch(
    '/{platform_id}/remove-repositories',
    response_model=platform_schema.Platform,
)
async def remove_repositories_to_platform(
    platform_id: int,
    repositories_ids: typing.List[int],
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await repository.remove_from_platform(
        db, platform_id, repositories_ids
    )
