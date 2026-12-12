import json
import typing
import uuid

from fastapi import APIRouter, Depends, HTTPException, WebSocket, status
from fastapi_sqla import AsyncSessionDependency
from redis import asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from alws import dramatiq
from alws.auth import get_current_user
from alws.auth.service_tokens import get_token_id
from alws.crud import sign_task
from alws.dependencies import get_async_db_key, get_redis
from alws.models import User
from alws.perms import actions
from alws.perms.dependencies import (
    is_service_websocket,
    require_service,
    require_task_claim,
)
from alws.perms.enforcement import deny
from alws.schemas import sign_schema

router = APIRouter(
    prefix='/sign-tasks',
    tags=['sign-tasks'],
    dependencies=[Depends(get_current_user)],
)

public_router = APIRouter(
    prefix='/sign-tasks',
    tags=['sign-tasks'],
)


@public_router.get('/', response_model=typing.List[sign_schema.SignTask])
async def get_sign_tasks(
    build_id: int = None,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await sign_task.get_sign_tasks(db, build_id=build_id)


@router.post('/', response_model=sign_schema.SignTask)
async def create_sign_task(
    payload: sign_schema.SignTaskCreate,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user=Depends(get_current_user),
):
    return await sign_task.create_sign_task(db, payload, user.id)


@router.post(
    '/get_sign_task/',
    response_model=typing.Union[sign_schema.AvailableSignTask, dict],
    dependencies=[Depends(require_service)],
)
async def get_available_sign_task(
    payload: sign_schema.SignTaskGet,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(require_service),
) -> typing.Union[sign_schema.AvailableSignTask, dict]:
    result = await sign_task.get_available_sign_task(
        db, payload.key_ids, claimed_by=get_token_id(user)
    )
    if any([
        not result.get(item) for item in ['build_id', 'id', 'keyid', 'packages']
    ]):
        return {}
    return result


@router.post(
    '/{sign_task_id}/complete/',
    response_model=sign_schema.SignTaskCompleteResponse,
    dependencies=[Depends(require_service)],
)
async def complete_sign_task(
    sign_task_id: int,
    payload: sign_schema.SignTaskComplete,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(require_service),
):
    # Only the node the task was handed out to may report its result
    task = await sign_task.get_sign_task(db, sign_task_id)
    if task is not None:
        require_task_claim(task.claimed_by, user)
    # A report of a task whose report is being processed is answered
    # without waiting for it, and without being processed again
    if await sign_task.accept_sign_task_report(db, sign_task_id):
        dramatiq.sign_task.complete_sign_task.send(
            sign_task_id, payload.model_dump()
        )
    return {'success': True}


@router.post(
    '/sync_sign_task/',
    response_model=typing.Union[
        sign_schema.SyncSignTaskResponse,
        sign_schema.SyncSignTaskError,
    ],
)
async def create_small_sign_task(
    payload: sign_schema.SyncSignTaskRequest,
    redis: aioredis.Redis = Depends(get_redis),
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    # The content is signed as is, so the caller must be allowed
    # to use the very key it asks for
    if not await sign_task.can_use_key_for_sync_sign(
        db, user, payload.pgp_keyid
    ):
        deny(
            'User does not have permissions to use this sign key',
            check=f'sync_sign:{actions.UseSignKey.name}',
            user_id=user.id,
        )
    task_id = str(uuid.uuid1())
    task_payload = {
        'task_id': task_id,
        'content': payload.content,
        'key_id': payload.pgp_keyid,
        'sig_type': payload.sig_type,
    }
    pubsub = redis.pubsub()
    await pubsub.subscribe(task_id)
    await redis.publish('small_sign_tasks', json.dumps(task_payload))
    while True:
        message = await pubsub.get_message(
            ignore_subscribe_messages=True, timeout=60
        )
        if not message:
            continue
        # First message arrived at this channel is our answer
        return json.loads(message['data'])


# The websocket is registered on the public router and authenticates
# the caller itself: the HTTP bearer dependency of the private router
# needs a Request, which a websocket connection doesn't have.
@public_router.websocket('/sign_task_queue/')
async def iter_sync_sign_tasks(
    websocket: WebSocket, redis: aioredis.Redis = Depends(get_redis)
):
    # Whoever reads this queue gets the content to sign and answers
    # with the signatures, so only a sign node may connect
    if not await is_service_websocket(websocket):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    pubsub = redis.pubsub()
    await pubsub.subscribe('small_sign_tasks')
    while True:
        message = await pubsub.get_message(
            ignore_subscribe_messages=True, timeout=60
        )
        if message is None:
            continue
        payload = json.loads(message['data'])
        await websocket.send_text(message['data'].decode())
        response = await websocket.receive_text()
        await redis.publish(payload['task_id'], response)


@router.post(
    '/community/get_gen_sign_key_task/',
    response_model=typing.Union[dict, sign_schema.AvailableGenKeyTask],
    dependencies=[Depends(require_service)],
)
async def get_avaiable_gen_key_task(
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(require_service),
):
    gen_key_task = await sign_task.get_available_gen_key_task(
        db, claimed_by=get_token_id(user)
    )
    if gen_key_task:
        return {
            'id': gen_key_task.id,
            'product_name': gen_key_task.product.name,
            'user_name': gen_key_task.product.owner.username,
            'user_email': gen_key_task.product.owner.email,
        }
    else:
        return {}


@router.post(
    '/community/{gen_key_task_id}/complete/',
    response_model=sign_schema.SignKey,
    dependencies=[Depends(require_service)],
)
async def complete_gen_key_task(
    gen_key_task_id: int,
    payload: sign_schema.GenKeyTaskComplete,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(require_service),
):
    gen_key_task = await sign_task.get_gen_key_task(db, gen_key_task_id)
    if not gen_key_task:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Gen key task with id "{gen_key_task_id}" is absent',
        )
    # The key ends up as the product's sign key, so only the node the
    # task was handed out to may provide it
    require_task_claim(gen_key_task.claimed_by, user)
    sign_key = await sign_task.complete_gen_key_task(
        gen_key_task_id=gen_key_task_id,
        payload=payload,
        db=db,
    )
    return sign_key
