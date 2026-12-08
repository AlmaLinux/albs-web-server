from fastapi_users.authentication import AuthenticationBackend

from alws.auth.dependencies import get_jwt_strategy
from alws.auth.transport import (
    get_bearer_transport,
    get_cookie_transport,
    get_optional_jwt_transport,
    get_session_transport,
)

__all__ = [
    'CookieBackend',
    'BearerBackend',
    'OptionalJWTBackend',
    'SessionBackend',
]


CookieBackend = AuthenticationBackend(
    name='cookie',
    transport=get_cookie_transport(),
    get_strategy=get_jwt_strategy,
)

BearerBackend = AuthenticationBackend(
    name='bearer_jwt',
    transport=get_bearer_transport(),
    get_strategy=get_jwt_strategy,
)

# The token in the Authorization header. A request without the header is
# left to the other backends, and is anonymous if none authenticates it.
OptionalJWTBackend = AuthenticationBackend(
    name='jwt',
    transport=get_optional_jwt_transport(),
    get_strategy=get_jwt_strategy,
)

# The frontend session: the HttpOnly cookie set at the OAuth login
SessionBackend = AuthenticationBackend(
    name='session',
    transport=get_session_transport(),
    get_strategy=get_jwt_strategy,
)
