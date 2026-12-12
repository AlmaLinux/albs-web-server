from typing import List

from fastapi import APIRouter, Depends
from fastapi_sqla import AsyncSessionDependency
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alws import dramatiq, models
from alws.auth import get_current_user
from alws.auth.service_tokens import get_token_id
from alws.crud import build as build_crud
from alws.crud import test
from alws.dependencies import get_async_db_key
from alws.perms import actions
from alws.perms.dependencies import require_service, require_task_claim
from alws.schemas import test_schema

router = APIRouter(
    prefix='/tests',
    tags=['tests'],
    dependencies=[Depends(get_current_user)],
)

public_router = APIRouter(
    prefix='/tests',
    tags=['tests'],
)


# Test results and the test tasks queue are for the test system only
@router.post(
    '/{test_task_id}/result/',
    dependencies=[Depends(require_service)],
)
async def update_test_task_result(
    test_task_id: int,
    result: test_schema.TestTaskResult,
    session: AsyncSession = Depends(
        AsyncSessionDependency(key=get_async_db_key())
    ),
    user: models.User = Depends(require_service),
):
    claimed_by = (
        await session.execute(
            select(models.TestTask.claimed_by).where(
                models.TestTask.id == test_task_id
            )
        )
    ).scalar_one_or_none()
    require_task_claim(claimed_by, user)
    dramatiq.tests.complete_test_task.send(test_task_id, result.model_dump())
    return {'ok': True}


@router.get(
    '/get_test_tasks/',
    response_model=List[test_schema.TestTaskPayload],
    dependencies=[Depends(require_service)],
)
async def get_test_tasks(
    session: AsyncSession = Depends(
        AsyncSessionDependency(key=get_async_db_key())
    ),
    user: models.User = Depends(require_service),
):
    return await test.get_available_test_tasks(
        session, claimed_by=get_token_id(user)
    )


@router.put('/build/{build_id}/restart')
async def restart_build_tests(
    build_id: int,
    only_failed: bool = False,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    await build_crud.check_build_permission(
        db, build_id, user, actions.CreateBuild
    )
    await test.restart_build_tests(db, build_id, only_failed=only_failed)
    return {'ok': True}


@router.put('/build_task/{build_task_id}/restart')
async def restart_build_task_tests(
    build_task_id: int,
    only_failed: bool = False,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    build_id = (
        await db.execute(
            select(models.BuildTask.build_id).where(
                models.BuildTask.id == build_task_id
            )
        )
    ).scalar()
    if build_id is not None:
        await build_crud.check_build_permission(
            db, build_id, user, actions.CreateBuild
        )
    await test.restart_build_task_tests(
        db,
        build_task_id,
        only_failed=only_failed,
    )
    return {'ok': True}


@router.put('/build/{build_id}/cancel')
async def cancel_build_tests(
    build_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: models.User = Depends(get_current_user),
):
    await build_crud.check_build_permission(
        db, build_id, user, actions.CreateBuild
    )
    await test.cancel_build_tests(db, build_id)
    return {'ok': True}


@public_router.get(
    '/{build_task_id}/latest',
    response_model=List[test_schema.TestTask],
)
async def get_latest_test_results(
    build_task_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await test.get_test_tasks_by_build_task(db, build_task_id)


@public_router.get(
    '/{build_task_id}/logs',
    response_model=List[test_schema.TestLog],
)
async def get_test_logs(
    build_task_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await test.get_test_logs(build_task_id, db)


@public_router.get(
    '/{build_task_id}/{revision}',
    response_model=List[test_schema.TestTask],
)
async def get_latest_test_results_by_revision(
    build_task_id: int,
    revision: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await test.get_test_tasks_by_build_task(
        db,
        build_task_id,
        latest=False,
        revision=revision,
    )
