"""
Report-only mode for the permission checks added to the node, errata,
platform, build and test repository endpoints.

With settings.permissions_enforce disabled such a check doesn't reject
the request, it logs what it would have denied and lets it through. The
log line carries only the user ID, the check, the HTTP method and the path:
no emails, names, tokens, query strings or request bodies.
"""

import contextvars
import logging
import typing

from alws.config import settings
from alws.errors import PermissionDenied

__all__ = [
    'RequestPathMiddleware',
    'deny',
    'is_enforced',
]

logger = logging.getLogger('alws.permissions')

_request_line: contextvars.ContextVar[str] = contextvars.ContextVar(
    'permissions_request_line', default='-'
)


class RequestPathMiddleware:
    """Keeps the method and path of the current request for the log."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            method = scope.get('method', 'WEBSOCKET')
            # The path comes percent-decoded: escape the line breaks and
            # other control characters it may hold, so that it can't
            # fake log lines
            path = scope.get('path', '').encode('unicode_escape')
            token = _request_line.set(f'{method} {path.decode("ascii")}')
            try:
                await self.app(scope, receive, send)
            finally:
                _request_line.reset(token)
            return
        await self.app(scope, receive, send)


def is_enforced() -> bool:
    return settings.permissions_enforce


def deny(message: str, check: str, user_id: typing.Optional[int]):
    """
    Rejects the request with PermissionDenied, or in report-only mode
    logs the denial and returns, letting the request through.
    """
    if is_enforced():
        raise PermissionDenied(message)
    logger.warning(
        'permission check would deny: check=%s user_id=%s request=%s',
        check,
        user_id if user_id is not None else '-',
        _request_line.get(),
    )
