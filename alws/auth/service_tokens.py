"""
Tokens of build nodes, sign nodes and the test system.

Such a token is a JWT of the service account, like the token of a user
session, plus a "jti" claim naming a row of the service_tokens table.
The token is accepted only while that row exists, is not revoked and
belongs to the account of the token. Tasks record the ID of the token
they were handed out to, and only that token can complete them, see
check_task_claim().

Tokens issued before this existed have no ID. They keep working for the
node endpoints until settings.service_token_required is turned on, but
can't complete a task taken with a token that has an ID.
"""

import datetime
import typing
import uuid

import jwt
from fastapi_users import models as fastapi_users_models
from fastapi_users.authentication.strategy import JWTStrategy
from fastapi_users.jwt import decode_jwt, generate_jwt
from fastapi_users.manager import BaseUserManager
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from alws import models
from alws.config import settings

__all__ = [
    'ServiceTokenJWTStrategy',
    'check_task_claim',
    'get_token_id',
    'issue_service_token',
    'revoke_service_token',
]

# Attribute of the User object the ID of the request's token is kept in
_TOKEN_ID_ATTR = '_service_token_id'


def get_token_id(user: models.User) -> typing.Optional[str]:
    """ID of the service token the user authenticated with, if any"""
    return getattr(user, _TOKEN_ID_ATTR, None)


async def is_service_token_valid(
    session: AsyncSession,
    token_id: str,
    user_id: int,
) -> bool:
    token = await session.get(models.ServiceToken, token_id)
    if token is None or token.user_id != user_id:
        return False
    if token.revoked_at is not None:
        return False
    if (
        token.expires_at is not None
        and token.expires_at <= datetime.datetime.utcnow()
    ):
        return False
    return True


class ServiceTokenJWTStrategy(JWTStrategy):
    """
    JWTStrategy that also checks the service token a JWT with a "jti"
    claim refers to, and tells which one it was through get_token_id().
    """

    async def read_token(
        self,
        token: typing.Optional[str],
        user_manager: BaseUserManager[
            fastapi_users_models.UP, fastapi_users_models.ID
        ],
    ) -> typing.Optional[fastapi_users_models.UP]:
        user = await super().read_token(token, user_manager)
        if user is None:
            return None
        # The signature, audience and expiry were checked just above
        try:
            data = decode_jwt(
                token,
                self.decode_key,
                self.token_audience,
                algorithms=[self.algorithm],
            )
        except jwt.PyJWTError:
            return None
        token_id = data.get('jti')
        if token_id is not None:
            if not isinstance(token_id, str) or not (
                await is_service_token_valid(
                    user_manager.user_db.session,
                    token_id,
                    user.id,
                )
            ):
                return None
        setattr(user, _TOKEN_ID_ATTR, token_id)
        return user


async def issue_service_token(
    session: AsyncSession,
    user: models.User,
    name: str,
    lifetime_seconds: typing.Optional[int],
) -> str:
    """Records a new service token of the user and returns the JWT"""
    token_id = str(uuid.uuid4())
    now = datetime.datetime.utcnow()
    expires_at = None
    if lifetime_seconds:
        expires_at = now + datetime.timedelta(seconds=lifetime_seconds)
    session.add(
        models.ServiceToken(
            id=token_id,
            name=name,
            user_id=user.id,
            created_at=now,
            expires_at=expires_at,
        )
    )
    await session.flush()
    return generate_jwt(
        {
            'sub': str(user.id),
            'aud': ['fastapi-users:auth'],
            'jti': token_id,
        },
        settings.jwt_secret,
        lifetime_seconds,
        # the algorithm of the strategy, see get_jwt_strategy()
        algorithm='HS256',
    )


async def revoke_service_token(
    session: AsyncSession,
    token_id: str,
) -> typing.Optional[models.ServiceToken]:
    token = await session.get(models.ServiceToken, token_id)
    if token is not None and token.revoked_at is None:
        token.revoked_at = datetime.datetime.utcnow()
        await session.flush()
    return token


def check_task_claim(
    claimed_by: typing.Optional[str],
    user: models.User,
) -> bool:
    """
    Tells if the caller may report the result of a task taken by the
    token claimed_by: only that token may, or any service token for a
    task taken with a token that has no ID, unless such tokens are no
    longer accepted.
    """
    token_id = get_token_id(user)
    if claimed_by is None:
        return not settings.service_token_required
    return token_id is not None and token_id == claimed_by
