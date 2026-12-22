"""
Dramatiq new tasks how-to:
    1. ALWAYS set max_retries to some value, since by default
       max_retries is infinity. That's probably not what you want by default
    2. If you wrote a new function tasks, you should import it here,
       dramatiq knows only about tasks imported in this __init__.py
    3. Try to think about task priority a bit. Default value is 0 (very high),
       and it's important for all tasks which involves user interaction
       to have priority 0.
    4. If you need to use async function in your dramatiq task - ALWAYS use
       event_loop from alws.dramatiq._event_loop, since creating multiple
       loops for tasks will break your tasks.
    5. Code that task modules import (e.g. alws.crud) must import tasks from
       their own modules (alws.dramatiq.build, ...), not from this package,
       or it creates an import cycle through this __init__.py.
"""

import logging

import dramatiq
from dramatiq.brokers.rabbitmq import RabbitmqBroker

from alws.config import settings, warn_about_default_credentials

warn_about_default_credentials(logging.getLogger(__name__))

rabbitmq_broker = RabbitmqBroker(
    url=f"amqp://"
    f"{settings.rabbitmq_default_user}:"
    f"{settings.rabbitmq_default_pass}@"
    f"{settings.rabbitmq_default_host}:5672/"
    f"{settings.rabbitmq_default_vhost}",
)
# Per-actor Prometheus metrics (duration/count/error/retry, served on :9191)
# are provided automatically by the dramatiq worker CLI's default Prometheus
# middleware whenever prometheus_client is installed — we do NOT add it here,
# since a second explicit registration duplicates the collectors and conflicts.
dramatiq.set_broker(rabbitmq_broker)

# Tasks import started from here
from alws.dramatiq.build import (
    build_done,
    remove_build_pulp_repos,
    sources_build_done,
    start_build,
)
from alws.dramatiq.errata import (
    bulk_errata_release,
    bulk_new_errata_release,
    create_errata,
    create_new_errata,
    release_errata,
    release_new_errata,
    reset_records_threshold,
    update_errata_references,
)

# dramatiq.user and dramatiq.products need to go before dramatiq.releases
from alws.dramatiq.products import perform_product_modification
from alws.dramatiq.releases import execute_release_plan, revert_release
from alws.dramatiq.sign_task import complete_sign_task
from alws.dramatiq.tests import complete_test_task
from alws.dramatiq.user import perform_user_removal
