from fastapi_users import FastAPIUsers

from alws.auth.backend import (
    BearerBackend,
    OptionalJWTBackend,
    SessionBackend,
)
from alws.auth.user_manager import get_user_manager

__all__ = [
    'AuthRoutes',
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

get_current_user = AuthRoutes.current_user(active=True, verified=True)
get_current_superuser = AuthRoutes.current_user(
    active=True, verified=True, superuser=True
)

# For public endpoints that show more to authenticated callers: resolves
# to None instead of failing when nobody is logged in.
get_optional_user = AuthRoutes.current_user(
    active=True, verified=True, optional=True
)
