import asyncio
from typing import List, Tuple

import pytest

from alws.utils.pulp_client import PulpClient
from tests.test_utils.pulp_utils import get_repo_href

TASK_HREF = '/pulp/api/v3/tasks/fd754c2e-3b6c-4d69-9417-6d7f5bdf1e28/'
# the autouse disable_pulp_requests fixture replaces it in every test
REAL_REQUEST = PulpClient.request


@pytest.fixture
def pulp_requests(monkeypatch) -> List[Tuple[str, str, dict]]:
    requests = []
    repo_href = get_repo_href()

    async def request(_, method, endpoint, json=None, **kwargs):
        requests.append((method, endpoint, json))
        if method == 'POST':
            return {'pulp_href': repo_href}
        return {'task': TASK_HREF}

    async def wait_for_task(_, task_href, **kwargs):
        return {'pulp_href': task_href, 'state': 'completed'}

    async def create_rpm_distro(_, name, repository, **kwargs):
        return f'http://pulp/pulp/content/prod/{name}/'

    monkeypatch.setattr(PulpClient, 'request', request)
    monkeypatch.setattr(PulpClient, 'wait_for_task', wait_for_task)
    monkeypatch.setattr(PulpClient, 'create_rpm_distro', create_rpm_distro)
    return requests


def make_pulp_client() -> PulpClient:
    return PulpClient('http://pulp', 'admin', 'admin')


@pytest.fixture
def task_polling(monkeypatch):
    """
    Serve a task that completes on the fifth poll and record how long
    wait_for_task sleeps between polls.
    """
    states = iter(['waiting', 'running', 'running', 'running', 'completed'])
    sleeps = []
    original_sleep = asyncio.sleep

    async def request(_, method, endpoint, **kwargs):
        assert (method, endpoint) == ('GET', TASK_HREF)
        return {'pulp_href': endpoint, 'state': next(states)}

    async def sleep(seconds):
        sleeps.append(seconds)
        await original_sleep(0)

    monkeypatch.setattr(PulpClient, 'request', request)
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    return sleeps


@pytest.mark.anyio
async def test_wait_for_task_polls_at_fixed_interval(task_polling):
    task = await make_pulp_client().wait_for_task(TASK_HREF, sleep_time=1.0)
    assert task['state'] == 'completed'
    assert task_polling == [1.0, 1.0, 1.0, 1.0]


@pytest.mark.anyio
async def test_wait_for_task_backs_off(task_polling):
    task = await make_pulp_client().wait_for_task(
        TASK_HREF, sleep_time=1.0, max_sleep_time=4.0
    )
    assert task['state'] == 'completed'
    assert task_polling == [1.0, 2.0, 4.0, 4.0]


@pytest.mark.anyio
async def test_create_rpm_repository_without_layout(pulp_requests):
    await make_pulp_client().create_rpm_repository('almalinux-9-baseos')
    method, endpoint, payload = pulp_requests[0]
    assert (method, endpoint) == ('POST', 'pulp/api/v3/repositories/rpm/rpm/')
    assert 'layout' not in payload


@pytest.mark.anyio
async def test_create_rpm_repository_with_layout(pulp_requests):
    await make_pulp_client().create_rpm_repository(
        'almalinux-9-baseos',
        base_path_start='prod',
        layout='flat',
    )
    _, _, payload = pulp_requests[0]
    assert payload['layout'] == 'flat'


@pytest.mark.anyio
async def test_update_rpm_repository(pulp_requests):
    repo_href = get_repo_href()
    task = await make_pulp_client().update_rpm_repository(
        repo_href,
        layout='flat',
    )
    assert pulp_requests == [('PATCH', repo_href, {'layout': 'flat'})]
    assert task['pulp_href'] == TASK_HREF


@pytest.mark.anyio
async def test_get_rpm_distro_matches_the_whole_name(monkeypatch):
    """
    A legacy product repository name is contained in the name of the
    same repository of another product with the ID prefix, which must
    not be taken for it.
    """
    distros = [
        {
            'name': '42-alice-tools-almalinux-8-x86_64-dr-distro',
            'base_url': 'http://pulp/content/copr/42-alice-tools/',
        },
    ]

    async def request(_, method, endpoint, params=None, **kwargs):
        # filters the way the Pulp API does
        params = params or {}
        results = [
            distro for distro in distros
            if ('name' not in params or distro['name'] == params['name'])
            and params.get('name__contains', '') in distro['name']
        ]
        return {'count': len(results), 'results': results}

    monkeypatch.setattr(PulpClient, 'request', request)
    pulp_client = make_pulp_client()

    assert await pulp_client.get_rpm_distro(
        'alice-tools-almalinux-8-x86_64-dr-distro'
    ) is None
    distro = await pulp_client.get_rpm_distro(
        '42-alice-tools-almalinux-8-x86_64-dr-distro'
    )
    assert distro == distros[0]


class FakeResponse:
    status = 200

    async def text(self):
        return '{}'

    async def json(self, **kwargs):
        return {}

    def raise_for_status(self):
        pass


class FakeRequest:
    def __init__(self, sent: list, url: str, auth):
        sent.append((url, auth))

    async def __aenter__(self):
        return FakeResponse()

    async def __aexit__(self, *args):
        return False


@pytest.fixture
def sent_requests(monkeypatch) -> List[Tuple[str, object]]:
    sent = []

    def request(method, url, auth=None, **kwargs):
        return FakeRequest(sent, url, auth)

    async def parse_json_response(response, url):
        return {}

    monkeypatch.setattr(PulpClient, 'request', REAL_REQUEST)
    monkeypatch.setattr('alws.utils.pulp_client.aiohttp.request', request)
    monkeypatch.setattr(
        'alws.utils.pulp_client.parse_json_response',
        parse_json_response,
    )
    return sent


@pytest.mark.parametrize(
    'endpoint, has_auth',
    [
        ('pulp/api/v3/tasks/', True),
        ('/pulp/api/v3/tasks/', True),
        ('http://pulp/pulp/api/v3/tasks/', True),
        ('http://pulp:80/pulp/api/v3/tasks/', True),
        ('http://evil.example.com/pulp/api/v3/tasks/', False),
        ('https://pulp/pulp/api/v3/tasks/', False),
        ('http://pulp:8080/pulp/api/v3/tasks/', False),
        ('//evil.example.com/pulp/api/v3/tasks/', False),
    ],
)
@pytest.mark.anyio
async def test_credentials_go_to_pulp_only(
    sent_requests: list,
    endpoint: str,
    has_auth: bool,
):
    await make_pulp_client().request('POST', endpoint)
    [(url, auth)] = sent_requests
    assert (auth is not None) == has_auth, url


def test_content_origin_gets_credentials(monkeypatch):
    monkeypatch.setattr(
        'alws.utils.pulp_client.settings.pulp_content_origin',
        'https://content.example.com',
    )
    client = make_pulp_client()
    assert client.get_auth('https://content.example.com:443/pulp/content/')
    assert client.get_auth('http://pulp/pulp/content/')
    assert client.get_auth('https://other.example.com/pulp/content/') is None
