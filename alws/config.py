import logging
import urllib.parse
from typing import Annotated, List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

from alws.constants import RpmRepositoryLayout


class Settings(BaseSettings):
    pulp_host: str = 'http://pulp'
    pulp_user: str = 'admin'
    pulp_password: str = 'admin'
    # Origin (scheme://host[:port]) Pulp serves repository content from, if
    # it isn't the origin of pulp_host. The Pulp credentials are sent only
    # to these two origins.
    pulp_content_origin: Optional[str] = None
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

    # statement_timeout (seconds, 0 disables) of every DB connection the
    # web API process opens, to the ALBS and to the Pulp database, so that
    # slow queries give their pooled connection back. Applied in
    # alws.app only: the dramatiq workers (releases, errata, ...) and the
    # scripts don't import it and keep running without a timeout.
    api_db_statement_timeout: int = 30
    # The build search by rpm_* fields gives a 400 when more Pulp packages
    # than this match, instead of matching all of them against the builds.
    builds_search_max_rpm_packages: int = 10000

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

    # When True, the node endpoints accept only service tokens with an ID
    # (issued by scripts/generate_token.py), and a task taken
    # with a token without one can't be completed. See
    # alws.auth.service_tokens. Turn it on once every node, sign node and
    # the test system has a token with an ID.
    service_token_required: bool = False

    # Minutes after which a sign task, or a community key generation task,
    # taken by a sign node and not completed is handed out again. Sign
    # nodes don't ping their tasks the way build nodes do, so the time
    # must cover the signing of the largest build, every package of which
    # a sign task downloads, signs and uploads in one go. Completing a sign
    # task pushes its time 2 hours ahead, for the processing of the
    # result. See alws.crud.sign_task.requeue_stale_sign_tasks().
    sign_task_timeout_minutes: int = 12 * 60
    gen_key_task_timeout_minutes: int = 2 * 60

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


# Settings whose defaults are credentials of the development setup
_DEFAULT_CREDENTIAL_SETTINGS = (
    'pulp_user',
    'pulp_password',
    'pulp_database_url',
    'pulp_async_database_url',
    'database_url',
    'sync_database_url',
    'fastapi_sqla__async__sqlalchemy_url',
    'sqlalchemy_url',
    'fastapi_sqla__pulp__sqlalchemy_url',
    'fastapi_sqla__pulp_async__sqlalchemy_url',
    'almalinux_client',
    'almalinux_client_secret',
    'rabbitmq_default_user',
    'rabbitmq_default_pass',
)


def get_default_credential_settings(
    current: Optional[Settings] = None,
) -> List[str]:
    """Names of the settings still holding a development credential"""
    current = current or settings
    return [
        name
        for name in _DEFAULT_CREDENTIAL_SETTINGS
        if getattr(current, name) == Settings.model_fields[name].default
    ]


_credentials_warned = False


def warn_about_default_credentials(logger: logging.Logger):
    """Logs, once per process, the settings left at a default credential"""
    global _credentials_warned
    if _credentials_warned:
        return
    _credentials_warned = True
    names = get_default_credential_settings()
    if names:
        logger.warning(
            'These settings are not configured and use the default '
            'credentials of the development setup, which must not be '
            'used in production: %s',
            ', '.join(names),
        )
