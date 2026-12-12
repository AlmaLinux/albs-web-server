import importlib.util
import typing

import pytest

pytestmark = pytest.mark.anyio

_spec = importlib.util.spec_from_file_location(
    'gitea_models',
    'alws/scripts/albs-gitea-listener/gitea_models.py',
)
gitea_models = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gitea_models)

USER = {
    'id': 1,
    'login': 'user',
    'full_name': 'User',
    'email': 'user@example.com',
    'avatar_url': '',
    'username': 'user',
}


def make_event(clone_url: str, secret: typing.Optional[str] = None):
    return gitea_models.PushedEvent(
        secret=secret,
        ref='refs/tags/1.0',
        commits=[],
        repository={
            'id': 1,
            'owner': USER,
            'name': 'pkg',
            'full_name': 'rpms/pkg',
            'description': None,
            'private': False,
            'fork': False,
            'html_url': clone_url,
            'ssh_url': clone_url,
            'clone_url': clone_url,
            'website': None,
            'stars_count': 0,
            'forks_count': 0,
            'watchers_count': 0,
            'open_issues_count': 0,
            'default_branch': 'main',
            'created_at': '2024-01-01T00:00:00',
            'updated_at': '2024-01-01T00:00:00',
        },
        pusher=USER,
        sender=USER,
    )


def make_config(**kwargs):
    return gitea_models.GiteaListenerConfig(
        mqtt_queue_host='mosquitto',
        mqtt_queue_port=1883,
        mqtt_queue_topic_unmodified='unmodified',
        mqtt_queue_topic_modified='modified',
        mqtt_queue_qos=2,
        mqtt_client_id='test',
        mqtt_queue_clean_session=False,
        albs_address='http://web_server:8000',
        **kwargs,
    )


@pytest.mark.parametrize(
    'clone_url, trusted',
    [
        ('https://git.almalinux.org/rpms/pkg.git', True),
        ('https://git.almalinux.org.example.com/rpms/pkg.git', False),
        ('https://user@example.com/git.almalinux.org/pkg.git', False),
        ('http://git.almalinux.org/rpms/pkg.git', False),
        ('file:///etc/passwd', False),
    ],
)
async def test_clone_url_allow_list(clone_url: str, trusted: bool):
    assert (
        gitea_models.is_trusted_event(make_event(clone_url), make_config())
        is trusted
    )


@pytest.mark.parametrize(
    'secret, trusted',
    [('s3cret', True), ('wrong', False), (None, False)],
)
async def test_webhook_secret(secret, trusted: bool):
    config = make_config(webhook_secret='s3cret')
    event = make_event('https://git.almalinux.org/rpms/pkg.git', secret)
    assert gitea_models.is_trusted_event(event, config) is trusted
