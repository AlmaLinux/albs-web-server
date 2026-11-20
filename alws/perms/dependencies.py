import logging
import time
import typing

from fastapi import Depends, WebSocket
from fastapi_sqla import AsyncSessionDependency
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from alws import models
from alws.auth import get_active_verified_user, get_current_user
from alws.auth.dependencies import get_jwt_strategy
from alws.auth.user_manager import UserManager
from alws.constants import DEFAULT_PRODUCT
from alws.crud.user import get_user
from alws.dependencies import get_async_db_key, get_async_db_session
from alws.perms import actions
from alws.perms.authorization import has_team_action
from alws.perms.enforcement import deny, is_enforced

__all__ = [
    'has_system_action',
    'is_service_websocket',
    'require_build_node',
    'require_errata_admin',
    'require_platform_admin',
    'require_service',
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
require_service = require_system_action(actions.ActAsService)


# How often to warn that a build node uses the token of a superuser
SUPERUSER_NODE_WARNING_INTERVAL = 600
_superuser_node_warnings: typing.Dict[int, float] = {}


def _warn_superuser_node(user: models.User):
    now = time.monotonic()
    last = _superuser_node_warnings.get(user.id)
    if last is not None and now - last < SUPERUSER_NODE_WARNING_INTERVAL:
        return
    _superuser_node_warnings[user.id] = now
    logging.warning(
        'A build node uses the token of superuser %s (id %d). Issue '
        'a build node token with scripts/build_node_token.py and replace '
        'it, a superuser token gives the node full access to the API',
        user.username or user.email,
        user.id,
    )


async def require_build_node(
    user: models.User = Depends(get_active_verified_user),
    db: AsyncSession = Depends(
        AsyncSessionDependency(key=get_async_db_key())
    ),
) -> models.User:
    if user.is_build_node:
        return user
    if user.is_superuser:
        _warn_superuser_node(user)
    # Older node credentials use the upstream service permission check.
    return await require_service(user=user, db=db)


async def is_service_websocket(websocket: WebSocket) -> bool:
    """
    Tells if a websocket was opened by a service account.

    The HTTP authentication dependencies need a Request and can't be used
    for a websocket, so the bearer token is checked here by hand: the user
    must be active and verified, as get_current_user requires, and must be
    allowed to act as a service.
    """
    scheme, _, token = websocket.headers.get('authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not token.strip():
        return _allow_service_websocket(False, None)
    async with get_async_db_session() as db:
        user_manager = UserManager(
            SQLAlchemyUserDatabase(
                db,
                models.User,
                oauth_account_table=models.UserOauthAccount,
            )
        )
        user = await get_jwt_strategy().read_token(token.strip(), user_manager)
        if user and user.is_build_node:
            return False
        if not user or not user.is_active or not user.is_verified:
            return _allow_service_websocket(False, user.id if user else None)
        allowed = await has_system_action(db, user, actions.ActAsService)
        return _allow_service_websocket(allowed, user.id)


def _allow_service_websocket(
    allowed: bool, user_id: typing.Optional[int]
) -> bool:
    if not allowed and not is_enforced():
        deny('', check=actions.ActAsService.name, user_id=user_id)
        return True
    return allowed
