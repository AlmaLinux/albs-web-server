import pytest
from starlette.requests import Request

from alws.utils import limiter

pytestmark = pytest.mark.anyio


def _request(client, headers):
    return Request({
        'type': 'http',
        'method': 'GET',
        'path': '/api/v1/package_info/',
        'headers': headers,
        'client': client,
    })


async def test_identifier_ignores_forwarded_header():
    request = _request(
        ('10.0.0.5', 41000),
        [(b'x-forwarded-for', b'198.51.100.7')],
    )
    assert (
        await limiter.client_identifier(request)
        == '10.0.0.5:/api/v1/package_info/'
    )


async def test_limiter_uses_client_identifier(monkeypatch):
    calls = []

    async def init(redis, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(limiter.FastAPILimiter, 'init', init)
    await limiter.limiter_startup()
    assert calls == [{'identifier': limiter.client_identifier}]
