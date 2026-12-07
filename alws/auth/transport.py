from typing import Any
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
    'get_bearer_transport',
    'get_cookie_transport',
    'get_jwt_transport',
    'get_optional_jwt_transport',
]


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


class RedirectCookieTransport(CookieTransport):
    async def get_login_response(self, token: str) -> Response:
        redirect_url = urljoin(
            settings.frontend_baseurl, 'auth/login/finished'
        )
        response = await super().get_login_response(token)
        response.status_code = status.HTTP_302_FOUND
        response.headers['Location'] = redirect_url
        return response


def get_cookie_transport(
    # The cookie only carries the token from the OAuth callback to the
    # frontend page that reads it right away, so it needn't outlive that.
    # It stays readable from JS (httponly off) because that page reads it.
    cookie_max_age: int = 300,
    cookie_name: str = 'albs',
):
    cookie_secure = True
    parsed_url = urlparse(settings.frontend_baseurl)
    if parsed_url.scheme == 'http':
        cookie_secure = False

    return RedirectCookieTransport(
        cookie_max_age=cookie_max_age,
        cookie_name=cookie_name,
        cookie_secure=cookie_secure,
        cookie_httponly=False,
    )


def get_jwt_transport() -> JWTransport:
    return JWTransport()


def get_optional_jwt_transport() -> JWTransport:
    # A missing header must not end the request with 403 before
    # fastapi-users gets to treat the caller as anonymous.
    return JWTransport(auto_error=False)


def get_bearer_transport() -> BearerTransport:
    return BearerTransport(tokenUrl='auth/login')
