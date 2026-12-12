import logging

import pytest

from alws import config
from alws.config import Settings, get_default_credential_settings

pytestmark = pytest.mark.anyio


async def test_default_credentials_are_reported():
    current = Settings(pulp_user='pulp-admin', pulp_password='not-default')
    names = get_default_credential_settings(current)
    assert 'pulp_user' not in names
    assert 'pulp_password' not in names
    assert 'rabbitmq_default_pass' in names


async def test_default_credentials_warning_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(config, '_credentials_warned', False)
    logger = logging.getLogger('test_config')
    with caplog.at_level(logging.WARNING, logger='test_config'):
        config.warn_about_default_credentials(logger)
        config.warn_about_default_credentials(logger)
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert 'rabbitmq_default_pass' in messages[0]
