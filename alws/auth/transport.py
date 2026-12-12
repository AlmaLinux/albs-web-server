from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from fastapi import Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from fastapi_users.authentication import CookieTransport, Transport
from fastapi_users.authentication.transport import (
    TransportLogoutNotSupportedError,
)
from fastapi_users.authentication.transport.bearer import (
    BearerResponse,
    BearerTransport,
)
from fastapi_users.openapi import OpenAPIResponseType
from fastapi_users.schemas import model_dump

from alws.config import settings

__all__ = [
    'CSRF_HEADER',
    'CSRF_HEADER_VALUE',
    'SESSION_COOKIE_NAME',
    'get_bearer_transport',
    'get_cookie_transport',
    'get_optional_jwt_transport',
    'get_session_token',
    'get_session_transport',
    'has_csrf_header',
]

SESSION_COOKIE_NAME = 'albs_session'
# Another site, even a sibling subdomain SameSite doesn't stop, can make a
# browser send the session cookie, but cannot add a custom header to the
# request without a CORS preflight the API refuses
CSRF_HEADER = 'X-Requested-With'
CSRF_HEADER_VALUE = 'XMLHttpRequest'


class JWTBearer(HTTPBearer):
    async def __call__(self, request: Request):
        # fastapi-users architecture requires the authorization schema
        # to return only token while HTTPBearer class returns an object
        # with the token and schema name. We catch that response and get
        # only token from it for further work.
        creds = await super().__call__(request)
        if creds is None:
            # Only reachable with auto_error=False: no Authorization header.
            return None
        return creds.credentials


class JWTransport(Transport):
    def __init__(self, auto_error: bool = True):
        self.scheme = JWTBearer(auto_error=auto_error)

    def get_login_response(self, token: str) -> Any:
        response = BearerResponse(access_token=token, token_type='bearer')
        return JSONResponse(model_dump(response))

    async def get_logout_response(self) -> Any:
        raise TransportLogoutNotSupportedError()

    @staticmethod
    def get_openapi_login_responses_success() -> OpenAPIResponseType:
        return {
            status.HTTP_200_OK: {
                "model": BearerResponse,
                "content": {
                    "application/json": {
                        "example": {
                            "access_token": (
                                "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJ1"
                                "c2VyX2lkIjoiOTIyMWZmYzktNjQwZi00MzcyLTg2Z"
                                "DMtY2U2NDJjYmE1NjAzIiwiYXVkIjoiZmFzdGFwaS"
                                "11c2VyczphdXRoIiwiZXhwIjoxNTcxNTA0MTkzfQ."
                                "M10bjOe45I5Ncu_uXvOmVV8QxnL-nZfcH96U90JaocI"
                            ),
                            "token_type": "bearer",
                        }
                    }
                },
            },
        }

    @staticmethod
    def get_openapi_logout_responses_success() -> OpenAPIResponseType:
        return {}


def has_csrf_header(request: Request) -> bool:
    return request.headers.get(CSRF_HEADER) == CSRF_HEADER_VALUE


def get_session_token(request: Request) -> Optional[str]:
    """
    The token of the session cookie, if the request carries the CSRF header:
    without it the cookie is ignored, as if the request came from another
    site. That goes for reads too, as some of them change state (handing
    out test tasks), and the frontend sends the header with every request.
    """
    if not has_csrf_header(request):
        return None
    return request.cookies.get(SESSION_COOKIE_NAME) or None


class SessionCookie:
    """Reads the token from the session cookie, see get_session_token"""

    async def __call__(self, request: Request) -> Optional[str]:
        return get_session_token(request)


class SessionCookieTransport(CookieTransport):
    """
    The frontend session: an HttpOnly cookie scripts on the page can't read,
    sent only along with requests the frontend itself makes to the API.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.scheme = SessionCookie()


class RedirectCookieTransport(CookieTransport):
    """
    Ends the OAuth login: sets the HttpOnly session cookie and sends the
    browser back to the frontend. No cookie scripts can read is set.
    """

    async def get_login_response(self, token: str) -> Response:
        redirect_url = urljoin(settings.frontend_baseurl, 'auth/login/finished')
        response = Response(
            status_code=status.HTTP_302_FOUND,
            headers={'Location': redirect_url},
        )
        get_session_transport()._set_login_cookie(response, token)
        return response


def _cookie_secure() -> bool:
    return urlparse(settings.frontend_baseurl).scheme != 'http'


_session_transport = None


def get_session_transport() -> SessionCookieTransport:
    global _session_transport
    if _session_transport is None:
        _session_transport = SessionCookieTransport(
            cookie_name=SESSION_COOKIE_NAME,
            # the token itself expires in a day
            cookie_max_age=86400,
            cookie_path='/api/v1',
            cookie_secure=_cookie_secure(),
            cookie_httponly=True,
            cookie_samesite='strict',
        )
    return _session_transport


def get_cookie_transport(
    # The transport of the OAuth login routes. Its own cookie is no longer
    # set: the login hands the token over only in the session cookie, see
    # RedirectCookieTransport. The settings below apply to the logout
    # response of the transport, which no route uses.
    cookie_max_age: int = 300,
    cookie_name: str = 'albs',
):
    return RedirectCookieTransport(
        cookie_max_age=cookie_max_age,
        cookie_name=cookie_name,
        cookie_secure=_cookie_secure(),
        cookie_httponly=True,
    )


def get_optional_jwt_transport() -> JWTransport:
    # A missing header must not end the request with 403 before
    # fastapi-users gets to treat the caller as anonymous.
    return JWTransport(auto_error=False)


def get_bearer_transport() -> BearerTransport:
    return BearerTransport(tokenUrl='auth/login')
