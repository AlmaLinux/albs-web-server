# -*- mode:python; coding:utf-8; -*-
# author: Mariia Boldyreva <mboldyreva@cloudlinux.com>
# created: 2021-09-03

"""
AlmaLinux Build System Gitea queue validation models.
"""

import hmac
import typing
from datetime import datetime

from pydantic import BaseModel

__all__ = [
    'GiteaListenerConfig',
    'ShortUser',
    'User',
    'PushedEvent',
    'Repository',
    'Commit',
    'is_trusted_event',
]


class GiteaListenerConfig(BaseModel):
    """Gitea queue listener configuration validation."""

    mqtt_queue_host: str
    mqtt_queue_port: int
    mqtt_queue_topic_unmodified: str
    mqtt_queue_topic_modified: str
    mqtt_queue_qos: int
    mqtt_client_id: str
    mqtt_queue_username: typing.Optional[str] = None
    mqtt_queue_password: typing.Optional[str] = None
    mqtt_queue_clean_session: bool
    albs_jwt_token: typing.Optional[str] = None
    albs_address: str
    redis_host: str = 'redis://redis:6379'
    redis_cache_key: str = 'gitea_cache'
    # Builds are created only for repositories whose clone URL starts
    # with one of these
    allowed_clone_url_prefixes: typing.List[str] = [
        'https://git.almalinux.org/',
    ]
    # When set, events must carry this webhook secret
    webhook_secret: typing.Optional[str] = None


class ShortUser(BaseModel):
    """Shorted Gitea user validation."""

    name: str
    email: str
    username: str


class User(BaseModel):
    """Gitea user validation."""

    id: int
    login: str
    full_name: str
    email: str
    avatar_url: str
    username: str


class Repository(BaseModel):
    """Gitea repository validation."""

    id: int
    owner: User
    name: str
    full_name: str
    description: typing.Optional[str]
    private: bool
    fork: bool
    html_url: str
    ssh_url: str
    clone_url: str
    website: typing.Optional[str]
    stars_count: int
    forks_count: int
    watchers_count: int
    open_issues_count: int
    default_branch: str
    created_at: datetime
    updated_at: datetime


class Commit(BaseModel):
    """Gitea commit validation."""

    id: str
    message: str
    url: str
    author: ShortUser
    committer: ShortUser
    timestamp: datetime


class PushedEvent(BaseModel):
    """Received MQTT event validation."""

    secret: typing.Optional[str]
    ref: str = ''
    before: str = ''
    after: str = ''
    compare_url: str = ''
    commits: typing.List[Commit]
    repository: Repository
    pusher: User
    sender: User


def is_trusted_event(event: PushedEvent, config: GiteaListenerConfig) -> bool:
    """
    Tells if an event may start a build: it must be about a repository
    of the configured Gitea and, if a webhook secret is configured,
    carry that secret.
    """
    clone_url = event.repository.clone_url
    if not any(
        prefix.endswith('/') and clone_url.startswith(prefix)
        for prefix in config.allowed_clone_url_prefixes
    ):
        return False
    if config.webhook_secret is not None:
        return hmac.compare_digest(
            (event.secret or '').encode(),
            config.webhook_secret.encode(),
        )
    return True
