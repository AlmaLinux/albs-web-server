import typing

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi_sqla import AsyncSessionDependency
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.auth import get_current_user
from alws.crud import release as r_crud
from alws.dependencies import get_async_db_key
from alws.dramatiq import execute_release_plan, revert_release
from alws.errors import DataNotFoundError
from alws.schemas import release_schema

router = APIRouter(
    prefix="/releases",
    tags=["releases"],
    dependencies=[Depends(get_current_user)],
)

public_router = APIRouter(
    prefix="/releases",
    tags=["releases"],
)


async def _check_release_permission(
    db: AsyncSession,
    release_id: int,
    user: models.User,
):
    try:
        await r_crud.check_release_permission(db, release_id, user)
    except DataNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )


# TODO: add pulp db loader
@public_router.get(
    "/",
    response_model=typing.Union[
        typing.List[release_schema.Release], release_schema.ReleaseResponse
    ],
)
async def get_releases(
    # Omitting pageNumber returns the bare list[Release] of every matching
    # release, while passing it returns a ReleaseResponse page. Defaulting it
    # would change the response shape for API consumers that rely on the
    # array, so the unpaginated contract stays as it is.
    pageNumber: typing.Optional[int] = None,
    product_id: typing.Optional[int] = None,
    platform_id: typing.Optional[int] = None,
    status: typing.Optional[int] = None,
    package_name: typing.Optional[str] = None,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await r_crud.get_releases(
        db,
        page_number=pageNumber,
        product_id=product_id,
        platform_id=platform_id,
        status=status,
        package_name=package_name,
    )


@public_router.get("/{release_id}/", response_model=release_schema.Release)
async def get_release(
    release_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await r_crud.get_releases(db, release_id=release_id)


@router.post("/new/", response_model=release_schema.Release)
async def create_new_release(
    payload: release_schema.ReleaseCreate,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    await r_crud.check_compatible_platforms(
        db,
        payload.builds,
        payload.platform_id,
    )
    release = await r_crud.create_release(db, user.id, payload)
    return release


@router.put("/{release_id}/", response_model=release_schema.Release)
async def update_release(
    release_id: int,
    payload: release_schema.ReleaseUpdate,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    release = await r_crud.update_release(db, release_id, user.id, payload)
    return release


@router.post(
    "/{release_id}/commit/",
    response_model=release_schema.ReleaseCommitResult,
)
async def commit_release(
    release_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    await _check_release_permission(db, release_id, user)
    await _start_release_task(
        db,
        release_id,
        user,
        r_crud.COMMITTABLE_STATUSES,
        "committed",
        execute_release_plan,
    )
    return {"message": "Release plan execution has been started"}


async def _start_release_task(
    db: AsyncSession,
    release_id: int,
    user: models.User,
    statuses,
    action: str,
    actor,
):
    """
    Marks the release in progress before the task runs in background, and
    gives the task the claim on the release.
    """
    claim = await r_crud.claim_release(db, release_id, statuses, action)
    try:
        actor.send(release_id, user.id, claim.claim)
    except Exception:
        await r_crud.release_claim(db, release_id, claim)
        raise


@router.post(
    "/{release_id}/revert/",
    response_model=release_schema.ReleaseCommitResult,
)
async def revert_db_release(
    release_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    await _check_release_permission(db, release_id, user)
    await _start_release_task(
        db,
        release_id,
        user,
        r_crud.REVERTIBLE_STATUSES,
        "reverted",
        revert_release,
    )
    return {"message": "Release plan revert has been started"}


@router.delete(
    '/{release_id}/delete',
    response_model=release_schema.ReleaseCommitResult,
)
async def delete_release(
    release_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    """
    Delete only a scheduled release
    """
    await r_crud.remove_release(
        db=db,
        release_id=release_id,
        user=user,
    )
