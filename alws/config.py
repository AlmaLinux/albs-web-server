import urllib.parse
from typing import Annotated, List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

from alws.constants import RpmRepositoryLayout


class Settings(BaseSettings):
    pulp_host: str = 'http://pulp'
    pulp_user: str = 'admin'
    pulp_password: str = 'admin'
    pulp_export_path: str = '/srv/exports'
    # Package layout of the exportable (production and product) repositories.
    # Build repositories keep the pulp_rpm default.
    pulp_production_repo_layout: RpmRepositoryLayout = RpmRepositoryLayout.FLAT
    pulp_database_url: str = (
        'postgresql+psycopg2://postgres:password@pulp:5432/pulp'
    )
    pulp_async_database_url: str = (
        'postgresql+asyncpg://postgres:password@pulp:5432/pulp'
    )

    alts_host: str = 'http://alts-scheduler:8000'
    alts_token: str
    gitea_host: str = 'https://git.almalinux.org/api/v1/'

    # Tests config of a package is read from
    # <gitea>/<package_tests_org>/<package>@<package_tests_branch>, where
    # <package> is the name of the package repository in git.almalinux.org/rpms
    package_tests_enabled: bool = True
    package_tests_org: str = 'tests'
    package_tests_branch: str = 'main'
    package_tests_config_path: str = 'alts.yaml'
    package_tests_cache_ttl: int = 300  # seconds
    # The tmt section of the config is sent to ALTS only when tmt is
    # enabled, and only for the platforms and arches matching these
    # shell-style patterns (JSON lists in the environment); an empty list
    # matches nothing. Every AlmaLinux platform and every arch it's built
    # for by default, except i686 and riscv64. These settings affect
    # component test tasks only: package test tasks are created on every
    # arch as before.
    package_tests_tmt_enabled: bool = True
    package_tests_tmt_platforms: List[str] = [
        'AlmaLinux-8',
        'AlmaLinux-9',
        'AlmaLinux-10',
        'AlmaLinux-Kitten-10',
    ]
    package_tests_tmt_arches: List[str] = [
        'x86_64',
        'x86_64_v2',
        'aarch64',
        'ppc64le',
        's390x',
    ]

    package_beholder_enabled: bool = True
    beholder_host: str = 'http://beholder-web:5000'
    beholder_token: Optional[str] = None

    redis_url: str = 'redis://redis:6379'

    # Build nodes registry and balancing, all values are in seconds.
    # A node is shown as offline when it wasn't seen for this long
    build_node_offline_timeout: int = 120
    # Unfinished tasks of a node that wasn't seen for this long are handed
    # out to other nodes. Only the time when the server was working counts
    # (other nodes were coming all this time): after a downtime of the
    # server the nodes get this long to come back
    build_node_task_reclaim_timeout: int = 300
    # A task waiting for this long is handed out to any node with
    # a free slot, even if the node already has its fair share of tasks
    build_node_balancer_max_wait: int = 30
    # A task handed out to a node isn't returned to the queue for missing
    # from the node's ping during this time after it was claimed
    build_node_reconcile_grace: int = 60
    # A task taken by the nodes this many times without a result (a node
    # crashes on it, loses it, etc.) is failed instead of being handed out
    # again, 0 - no limit. Only the handouts the node confirmed are counted:
    # the task was in its ping or its build_done came. Not in seconds.
    build_node_task_max_dispatches: int = 5
    # How long get_task of a node waits while get_task of another node holds
    # the dispatch lock. The node gets no task then and asks again later,
    # so the waiting requests don't take all the database connections.
    build_node_dispatch_lock_timeout: float = 5

    database_url: str = 'postgresql+asyncpg://postgres:password@db/almalinux-bs'
    test_database_url: str = (
        'postgresql+asyncpg://postgres:password@db/test-almalinux-bs'
    )
    sync_database_url: str = (
        'postgresql+psycopg2://postgres:password@db/almalinux-bs'
    )

    fastapi_sqla__async__sqlalchemy_url: str = (
        'postgresql+asyncpg://postgres:password@db/almalinux-bs'
    )
    fastapi_sqla__async__sqlalchemy_echo_pool: bool = True
    fastapi_sqla__async__sqlalchemy_pool_pre_ping: bool = True
    fastapi_sqla__async__sqlalchemy_pool_recycle: int = 3600

    sqlalchemy_url: str = (
        'postgresql+psycopg2://postgres:password@db/almalinux-bs'
    )
    sqlalchemy_pool_pre_ping: bool = True
    sqlalchemy_pool_recycle: int = 3600

    fastapi_sqla__pulp__sqlalchemy_url: str = (
        'postgresql+psycopg2://postgres:password@pulp:5432/pulp'
    )
    fastapi_sqla__pulp__sqlalchemy_pool_pre_ping: bool = True
    fastapi_sqla__pulp__sqlalchemy_pool_recycle: int = 3600

    fastapi_sqla__pulp_async__sqlalchemy_url: str = (
        'postgresql+asyncpg://postgres:password@pulp:5432/pulp'
    )
    fastapi_sqla__pulp_async__sqlalchemy_echo_pool: bool = True
    fastapi_sqla__pulp_async__sqlalchemy_pool_pre_ping: bool = True
    fastapi_sqla__pulp_async__sqlalchemy_pool_recycle: int = 3600

    github_client: str
    github_client_secret: str

    almalinux_client: str = 'secret'
    almalinux_client_secret: str = 'secret'

    jwt_secret: str
    jwt_algorithm: str = 'HS256'

    immudb_username: Optional[str] = None
    immudb_password: Optional[str] = None
    immudb_database: Optional[str] = None
    immudb_address: Optional[str] = None
    immudb_public_key_file: Optional[str] = None

    rabbitmq_default_user: str = 'test-system'
    rabbitmq_default_pass: str = 'test-system'
    rabbitmq_default_host: str = 'rabbitmq'
    rabbitmq_default_vhost: str = 'test_system'

    albs_api_url: Optional[str] = 'http://web_server:8000/api/v1/'
    albs_jwt_token: Optional[str] = None

    sign_server_api_url: Optional[str] = 'http://sign_file:8000/'
    sign_server_username: Optional[str] = None
    sign_server_password: Optional[str] = None
    test_sign_key_id: Optional[str] = None

    documentation_path: str = 'alws/documentation/'

    # When False, the Swagger UI "Try it out" button is removed from /docs so
    # that endpoints can't be executed against the live server. Enable it only
    # on dev/local environments.
    swagger_try_it_out_enabled: bool = False

    # When False, the permission checks added for the node, errata, platform
    # and build endpoints only log the requests they would deny, see
    # alws.perms.enforcement. Meant for a short rollout period, so that the
    # users relying on the former access can be found before it's cut off.
    permissions_enforce: bool = True

    logging_level: Optional[str] = 'INFO'

    frontend_baseurl: Annotated[str, Field(validate_default=True)] = (
        'http://localhost:8080'
    )
    github_callback_endpoint: str = 'api/v1/auth/github/callback'
    almalinux_callback_endpoint: str = 'api/v1/auth/almalinux/callback'

    sentry_environment: str = 'dev'
    sentry_dsn: Optional[str] = None
    sentry_traces_sample_rate: float = 0.2

    github_integration_enabled: bool = False
    github_app_id: Optional[str] = None
    path_to_github_app_pem: Optional[str] = None
    github_installation_id: Optional[str] = None
    github_token: Optional[str] = None
    github_organization_name: str = 'AlmaLinux'
    github_project_number: Optional[int] = None
    github_default_repository_name: str = 'updates'

    @field_validator('frontend_baseurl')
    @classmethod
    def validate_frontend_url(cls, value: str) -> str:
        if not value.endswith('/'):
            value += '/'
        return value

    @property
    def codenotary_enabled(self) -> bool:
        return bool(self.immudb_username) and bool(self.immudb_password)

    @property
    def github_callback_url(self) -> str:
        return urllib.parse.urljoin(
            settings.frontend_baseurl,
            settings.github_callback_endpoint,
        )

    @property
    def almalinux_callback_url(self) -> str:
        return urllib.parse.urljoin(
            settings.frontend_baseurl,
            settings.almalinux_callback_endpoint,
        )


settings = Settings()
