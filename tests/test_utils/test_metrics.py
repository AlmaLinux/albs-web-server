import httpx
import pytest
from fastapi import FastAPI

from alws.utils.metrics import HTTP_REQUEST_TOTAL, PrometheusMiddleware

pytestmark = pytest.mark.anyio

app = FastAPI()
app.add_middleware(PrometheusMiddleware)


@app.get('/metrics-test/{item_id}/')
async def get_item(item_id: int):
    return {'id': item_id}


def _recorded_labels():
    return {
        (sample.labels['method'], sample.labels['endpoint'])
        for metric in HTTP_REQUEST_TOTAL.collect()
        for sample in metric.samples
        if sample.name == 'http_requests_total'
    }


async def test_labels_are_bounded():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url='http://test',
    ) as client:
        assert (await client.get('/metrics-test/1/')).status_code == 200
        response = await client.request('QABCDEF', '/metrics-test/1/')
        assert response.status_code == 405
        await client.request('QABCDEG', '/no-such-path/12345/')

    labels = _recorded_labels()
    assert ('GET', '/metrics-test/{item_id}/') in labels
    assert ('other', '/metrics-test/{item_id}/') in labels
    assert ('other', '__unmatched__') in labels
    assert not any(method.startswith('QABC') for method, _ in labels)
    assert not any('12345' in endpoint for _, endpoint in labels)
