import pytest
from starlette.requests import Request

from alws.utils.metrics import _method_label

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    'method, label',
    [
        ('GET', 'GET'),
        ('POST', 'POST'),
        ('DELETE', 'DELETE'),
        ('PROPFIND', 'other'),
        ('GETX1234', 'other'),
        ('get', 'other'),
    ],
)
async def test_method_label(method: str, label: str):
    request = Request({'type': 'http', 'method': method, 'path': '/'})
    assert _method_label(request) == label
