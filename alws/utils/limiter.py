from fastapi import Request
from fastapi_limiter import FastAPILimiter
from redis import asyncio as aioredis

from alws.config import settings


async def client_identifier(request: Request) -> str:
    """
    Keys the limits on the address of the client: the peer of the
    connection, or the address a trusted proxy (FORWARDED_ALLOW_IPS) put
    in X-Forwarded-For.
    """
    host = request.client.host if request.client else 'unknown'
    return f'{host}:{request.scope["path"]}'


async def limiter_startup():
    redis_connection = aioredis.from_url(settings.redis_url)
    await FastAPILimiter.init(redis_connection, identifier=client_identifier)


async def limiter_shutdown():
    await FastAPILimiter.close()
