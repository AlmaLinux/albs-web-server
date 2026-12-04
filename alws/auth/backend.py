from fastapi_users.authentication import AuthenticationBackend

from alws.auth.dependencies import get_jwt_strategy
from alws.auth.transport import (
    get_bearer_transport,
    get_cookie_transport,
    get_jwt_transport,
    get_optional_jwt_transport,
)


__all__ = [
    'CookieBackend',
    'JWTBackend',
    'BearerBackend',
    'OptionalJWTBackend',
]


CookieBackend = AuthenticationBackend(
    name='cookie',
    transport=get_cookie_transport(),
    get_strategy=get_jwt_strategy,
)

JWTBackend = AuthenticationBackend(
    name='jwt',
    transport=get_jwt_transport(),
    get_strategy=get_jwt_strategy,
)

BearerBackend = AuthenticationBackend(
    name='bearer_jwt',
    transport=get_bearer_transport(),
    get_strategy=get_jwt_strategy,
)

# Same as JWTBackend, but lets requests without a token through as
# anonymous. Used only for endpoints with optional authentication.
OptionalJWTBackend = AuthenticationBackend(
    name='jwt',
    transport=get_optional_jwt_transport(),
    get_strategy=get_jwt_strategy,
)
