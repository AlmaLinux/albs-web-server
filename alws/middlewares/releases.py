from fastapi import Request, status
from fastapi.responses import JSONResponse

from alws.errors import PlatformMissingError, ReleaseStateError

__all__ = ['handlers']


async def incorrect_platform_error_handler(request: Request, exc):
    return JSONResponse(
        {'detail': str(exc)},
        status_code=status.HTTP_400_BAD_REQUEST,
    )


async def release_state_error_handler(request: Request, exc):
    return JSONResponse(
        {'detail': str(exc)},
        status_code=status.HTTP_409_CONFLICT,
    )


handlers = {
    PlatformMissingError: incorrect_platform_error_handler,
    ReleaseStateError: release_state_error_handler,
}
