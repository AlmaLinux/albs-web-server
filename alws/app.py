import importlib
import logging

from fastapi import FastAPI
from fastapi_sqla import setup as fastapi_sqla_setup
from sqlalchemy import event
from sqlalchemy.engine import Engine
from starlette.middleware.exceptions import ExceptionMiddleware

from alws import routers
from alws.auth import AuthRoutes
from alws.auth.backend import BearerBackend, CookieBackend
from alws.auth.oauth.almalinux import get_almalinux_oauth_client
from alws.auth.oauth.github import get_github_oauth_client
from alws.auth.schemas import UserRead
from alws.config import settings, warn_about_default_credentials
from alws.middlewares import handlers
from alws.perms.enforcement import RequestPathMiddleware
from alws.utils.limiter import limiter_shutdown, limiter_startup
from alws.utils.metrics import PrometheusMiddleware, metrics_app
from alws.utils.sentry import sentry_init

logging.basicConfig(level=settings.logging_level)
warn_about_default_credentials(logging.getLogger(__name__))

ROUTERS = [
    importlib.import_module(f'alws.routers.{module}')
    for module in routers.__all__
]
APP_PREFIX = '/api/v1'
AUTH_PREFIX = APP_PREFIX + '/auth'
AUTH_TAG = 'auth'

sentry_init()


# fastapi-sqla creates the engines from the environment, which has no way
# to pass connect_args, so give every connection of this process (and only
# of this process, see Settings.api_db_statement_timeout) a
# statement_timeout as a startup parameter
@event.listens_for(Engine, 'do_connect')
def set_statement_timeout(dialect, conn_rec, cargs, cparams):
    timeout = settings.api_db_statement_timeout
    if not timeout or dialect.name != 'postgresql':
        return
    if dialect.driver == 'asyncpg':
        server_settings = cparams.setdefault('server_settings', {})
        server_settings['statement_timeout'] = f'{timeout}s'
    elif dialect.driver == 'psycopg2':
        options = cparams.get('options', '')
        cparams['options'] = f'{options} -c statement_timeout={timeout}s'


# Unless explicitly enabled (dev/local), disable Swagger UI "Try it out" so that
# no endpoint (and especially no mutating one) can be executed against the live
# server from /docs. The schema stays fully browsable; it's just not callable.
swagger_ui_parameters = None
if not settings.swagger_try_it_out_enabled:
    swagger_ui_parameters = {"supportedSubmitMethods": []}

app = FastAPI(swagger_ui_parameters=swagger_ui_parameters)
app.add_event_handler("startup", limiter_startup)
app.add_event_handler("shutdown", limiter_shutdown)
app.add_middleware(ExceptionMiddleware, handlers=handlers)
app.add_middleware(PrometheusMiddleware)
app.add_middleware(RequestPathMiddleware)
app.mount("/metrics", metrics_app())
fastapi_sqla_setup(app)

for module in ROUTERS:
    for router_type in (
        'router',
        'public_router',
        'copr_router',
    ):
        router = getattr(module, router_type, None)
        if not router:
            continue
        router_params = {'router': router, 'prefix': APP_PREFIX}
        # for correct working COPR features,
        # we don't need prefix for this router
        if router_type == 'copr_router':
            router_params.pop('prefix')
        app.include_router(**router_params)

github_client = get_github_oauth_client(
    settings.github_client,
    settings.github_client_secret,
)
almalinux_client = get_almalinux_oauth_client(
    settings.almalinux_client,
    settings.almalinux_client_secret,
)

# We need to create endpoints for every auth id providers
app.include_router(
    AuthRoutes.get_oauth_router(
        github_client,
        CookieBackend,
        settings.jwt_secret,
        redirect_url=settings.github_callback_url,
        associate_by_email=True,
    ),
    prefix=AUTH_PREFIX + '/github',
    tags=[AUTH_TAG],
)
app.include_router(
    AuthRoutes.get_oauth_associate_router(
        github_client,
        UserRead,
        settings.jwt_secret,
        requires_verification=True,
    ),
    prefix=AUTH_PREFIX + '/associate/github',
    tags=[AUTH_TAG],
)

app.include_router(
    AuthRoutes.get_oauth_router(
        almalinux_client,
        CookieBackend,
        settings.jwt_secret,
        redirect_url=settings.almalinux_callback_url,
        associate_by_email=True,
    ),
    prefix=AUTH_PREFIX + '/almalinux',
    tags=[AUTH_TAG],
)
app.include_router(
    AuthRoutes.get_oauth_associate_router(
        almalinux_client,
        UserRead,
        settings.jwt_secret,
        requires_verification=True,
    ),
    prefix=AUTH_PREFIX + '/associate/almalinux',
    tags=[AUTH_TAG],
)
app.include_router(
    AuthRoutes.get_auth_router(BearerBackend),
    prefix=AUTH_PREFIX,
    tags=[AUTH_TAG],
)
