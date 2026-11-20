import typing

from fastapi import Depends, HTTPException, status
from fastapi_users import FastAPIUsers

from alws.auth.backend import (
    BearerBackend,
    OptionalJWTBackend,
    SessionBackend,
)
from alws.auth.user_manager import get_user_manager
from alws.models import User

__all__ = [
    'AuthRoutes',
    'check_build_node_name',
    'get_active_verified_user',
    'get_current_superuser',
    'get_current_user',
    'get_optional_user',
]

# API clients send the token in the Authorization header. The frontend
# relies on the HttpOnly session cookie set at the OAuth login, which is
# accepted only along with the CSRF header.
# The 'albs' cookie of the OAuth login (CookieBackend) is not accepted.
#
# The JWT transport must not reject a request without the header by itself:
# the session cookie may authenticate it. A request with neither gets 401.
AuthRoutes = FastAPIUsers(
    get_user_manager=get_user_manager,
    auth_backends=(OptionalJWTBackend, BearerBackend, SessionBackend),
)

get_active_verified_user = AuthRoutes.current_user(
    active=True, verified=True
)
_current_superuser = AuthRoutes.current_user(
    active=True, verified=True, superuser=True
)


def _reject_build_node(user: User):
    # The token of a build node is good for /build_node/* only,
    # whatever else the user is
    if user.is_build_node:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='The token of a build node gives access to '
            '/build_node/* only',
        )


async def get_current_user(
    user: User = Depends(get_active_verified_user),
) -> User:
    _reject_build_node(user)
    return user


async def get_current_superuser(
    user: User = Depends(_current_superuser),
) -> User:
    _reject_build_node(user)
    return user


# Public endpoints still return their anonymous response for build nodes.
_optional_user = AuthRoutes.current_user(
    active=True, verified=True, optional=True
)


async def get_optional_user(
    user: typing.Optional[User] = Depends(_optional_user),
) -> typing.Optional[User]:
    if user is not None and user.is_build_node:
        return None
    return user


def check_build_node_name(user: User, node_name: typing.Optional[str]):
    """Reject a token bound to a node used for another node."""
    if not user.is_build_node or not user.build_node_name:
        return
    if node_name != user.build_node_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f'The token is bound to build node '
            f'{user.build_node_name}',
        )
