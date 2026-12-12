import typing

from fastapi import Depends, WebSocket
from fastapi_sqla import AsyncSessionDependency
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from alws import models
from alws.auth import get_current_user
from alws.auth.dependencies import get_jwt_strategy
from alws.auth.service_tokens import check_task_claim, get_token_id
from alws.auth.user_manager import UserManager
from alws.config import settings
from alws.constants import DEFAULT_PRODUCT
from alws.crud.user import get_user
from alws.dependencies import get_async_db_key, get_async_db_session
from alws.perms import actions
from alws.perms.authorization import has_team_action
from alws.perms.enforcement import deny, is_enforced

__all__ = [
    'has_system_action',
    'is_service_websocket',
    'require_errata_admin',
    'require_platform_admin',
    'require_service',
    'require_task_claim',
]


async def get_default_team(db: AsyncSession) -> typing.Optional[models.Team]:
    return (
        (
            await db.execute(
                select(models.Team)
                .join(models.Product, models.Product.team_id == models.Team.id)
                .where(models.Product.name == DEFAULT_PRODUCT)
                .options(selectinload(models.Team.roles))
            )
        )
        .scalars()
        .first()
    )


async def has_system_action(
    db: AsyncSession,
    user: models.User,
    action: actions.Action,
) -> bool:
    """
    Tells if the user can perform an action that is not bound to an object:
    managing errata or platforms, acting as a build node and so on.

    Every team has its own copy of each role, so such an action is granted
    only by a role of the team that owns the default product. A role with
    the same name in any other team gives nothing here.
    """
    if user.is_superuser:
        return True
    db_user = await get_user(db, user_id=user.id)
    if not db_user:
        return False
    return has_team_action(await get_default_team(db), db_user, action.name)


def require_system_action(action: actions.Action):
    async def dependency(
        user: models.User = Depends(get_current_user),
        db: AsyncSession = Depends(
            AsyncSessionDependency(key=get_async_db_key())
        ),
    ) -> models.User:
        if not await has_system_action(db, user, action):
            deny(
                f'User does not have the "{action.name}" permission',
                check=action.name,
                user_id=user.id,
            )
        return user

    return dependency


require_errata_admin = require_system_action(actions.ManageErrata)
require_platform_admin = require_system_action(actions.ManagePlatforms)
_require_service_role = require_system_action(actions.ActAsService)


def has_required_service_token(user: models.User) -> bool:
    return not settings.service_token_required or bool(get_token_id(user))


async def require_service(
    user: models.User = Depends(_require_service_role),
) -> models.User:
    """
    The caller must be allowed to act as a service and, once
    settings.service_token_required is on, use a service token with an ID,
    see alws.auth.service_tokens.
    """
    if not has_required_service_token(user):
        deny(
            'A service token issued to this node is required',
            check='service_token',
            user_id=user.id,
        )
    return user


def require_task_claim(
    claimed_by: typing.Optional[str],
    user: models.User,
):
    """Only the token a task was handed out to may report its result"""
    if not check_task_claim(claimed_by, user):
        deny(
            'The task was handed out to another node',
            check='task_claim',
            user_id=user.id,
        )


async def is_service_websocket(websocket: WebSocket) -> bool:
    """
    Tells if a websocket was opened by a service account.

    The HTTP authentication dependencies need a Request and can't be used
    for a websocket, so the bearer token is checked here by hand: the user
    must be active and verified, as get_current_user requires, and must be
    allowed to act as a service.
    """
    allowed, user_id = await _check_service_websocket(websocket)
    if not allowed and not is_enforced():
        deny('', check=actions.ActAsService.name, user_id=user_id)
        return True
    return allowed


async def _check_service_websocket(
    websocket: WebSocket,
) -> typing.Tuple[bool, typing.Optional[int]]:
    scheme, _, token = websocket.headers.get('authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not token.strip():
        return False, None
    async with get_async_db_session() as db:
        user_manager = UserManager(
            SQLAlchemyUserDatabase(
                db,
                models.User,
                oauth_account_table=models.UserOauthAccount,
            )
        )
        user = await get_jwt_strategy().read_token(token.strip(), user_manager)
        if not user or not user.is_active or not user.is_verified:
            return False, user.id if user else None
        allowed = await has_system_action(
            db, user, actions.ActAsService
        ) and has_required_service_token(user)
        return allowed, user.id
