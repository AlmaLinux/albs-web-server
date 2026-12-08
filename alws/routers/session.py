"""
The frontend session: the HttpOnly cookie set at the OAuth login.

Scripts on the frontend pages can't read the token in it, so the frontend
asks here who is logged in and until when, and logs out here.
"""

import typing

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi import status as http_status
from fastapi_users.jwt import decode_jwt
from pydantic import BaseModel

from alws.auth import get_current_user
from alws.auth.transport import (
    CSRF_HEADER,
    get_session_token,
    get_session_transport,
    has_csrf_header,
)
from alws.config import settings
from alws.models import User

public_router = APIRouter(prefix='/auth/session', tags=['auth'])


class Session(BaseModel):
    user_id: int
    # when the token expires, seconds since the epoch
    expires_at: typing.Optional[int] = None


def _token_expiry(request: Request, user: User) -> typing.Optional[int]:
    """
    Expiry of the token that authenticated the user. A request may carry
    a stale token in one place and a valid one in another: take the one
    that is valid and belongs to the user.
    """
    scheme, _, header_token = request.headers.get(
        'authorization', ''
    ).partition(' ')
    candidates = [get_session_token(request)]
    if scheme.lower() == 'bearer':
        candidates.insert(0, header_token)
    for token in filter(None, candidates):
        try:
            payload = decode_jwt(
                token, settings.jwt_secret, ['fastapi-users:auth']
            )
        except jwt.PyJWTError:
            continue
        if payload.get('sub') == str(user.id) and 'exp' in payload:
            return int(payload['exp'])
    return None


@public_router.get('/', response_model=Session)
async def get_session(
    request: Request,
    user: User = Depends(get_current_user),
) -> Session:
    return Session(user_id=user.id, expires_at=_token_expiry(request, user))


@public_router.post(
    '/logout/',
    status_code=http_status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def logout(request: Request) -> Response:
    # Clearing the cookie needs no login: an expired session must be
    # clearable too. The CSRF header keeps other sites from logging
    # the user out.
    if not has_csrf_header(request):
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail=f'The {CSRF_HEADER} header is missing',
        )
    return await get_session_transport().get_logout_response()
