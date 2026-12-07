from fastapi_users import FastAPIUsers

from alws.auth.backend import (
    BearerBackend,
    JWTBackend,
    OptionalJWTBackend,
)
from alws.auth.user_manager import get_user_manager


__all__ = [
    'AuthRoutes',
    'get_current_superuser',
    'get_current_user',
    'get_optional_user',
]


# The 'albs' cookie only hands the token over to the frontend after an
# OAuth login (CookieBackend stays the login backend of the OAuth routers):
# the frontend reads it, drops it and sends the token in the Authorization
# header. It is not accepted as API credentials, so a request a browser
# sends with it on its own (CSRF) authenticates nobody.
AuthRoutes = FastAPIUsers(
    get_user_manager=get_user_manager,
    auth_backends=(JWTBackend, BearerBackend),
)

get_current_user = AuthRoutes.current_user(active=True, verified=True)
get_current_superuser = AuthRoutes.current_user(
    active=True, verified=True, superuser=True)

# For public endpoints that show more to authenticated callers: resolves
# to None instead of failing when nobody is logged in. It needs its own
# instance because JWTBackend's transport rejects a request without
# an Authorization header before fastapi-users sees optional=True.
_OptionalAuthRoutes = FastAPIUsers(
    get_user_manager=get_user_manager,
    auth_backends=(OptionalJWTBackend, BearerBackend),
)
get_optional_user = _OptionalAuthRoutes.current_user(
    active=True, verified=True, optional=True
)
