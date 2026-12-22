import logging
import typing

import dramatiq
from fastapi_sqla import open_async_session

from alws.constants import DRAMATIQ_TASK_TIMEOUT
from alws.crud import release as r_crud
from alws.dependencies import get_async_db_key
from alws.dramatiq._event_loop import event_loop
from alws.dramatiq.errata import release_new_errata
from alws.utils.fastapi_sqla_setup import setup_all
from alws.utils.sentry import sentry_init

__all__ = ["execute_release_plan"]


sentry_init()


async def _commit_release(release_id, user_id, claim, claim_holder):
    async with open_async_session(key=get_async_db_key()) as db:
        errata_to_release = await r_crud.commit_release(
            db,
            release_id,
            user_id,
            claim,
            claim_holder,
        )
    # errata release reads committed packages statuses,
    # so it has to be started after the session is closed
    for record_id, platform_id in errata_to_release:
        release_new_errata.send(record_id, platform_id)


async def _revert_release(release_id, user_id, claim, claim_holder):
    async with open_async_session(key=get_async_db_key()) as db:
        await r_crud.revert_release(
            db,
            release_id,
            user_id,
            claim,
            claim_holder,
        )


async def _mark_release_failed(release_id, claim, message, claim_holder):
    async with open_async_session(key=get_async_db_key()) as db:
        await r_crud.mark_release_failed(
            db,
            release_id,
            claim,
            message,
            claim_holder,
        )


def _run(coroutine: typing.Coroutine):
    """
    Runs the coroutine in the event loop. An interrupt that lands in the
    loop, e.g. the task time limit, cancels the coroutine, so that it
    doesn't go on in the loop the next task of the worker runs.
    """
    task = event_loop.create_task(coroutine)
    try:
        event_loop.run_until_complete(task)
    except BaseException:
        if not task.done():
            task.cancel()
            try:
                event_loop.run_until_complete(task)
            except BaseException:
                pass
        raise


def _run_release_task(
    coroutine_function,
    release_id: int,
    user_id: int,
    claim: typing.Optional[str],
    action: str,
):
    """
    Runs a commit or revert, and marks the release failed if the task
    fails or is stopped, so it doesn't stay in progress.
    """
    # the task puts here the claim it takes when it starts
    claim_holder = {}
    try:
        _run(setup_all())
        _run(coroutine_function(release_id, user_id, claim, claim_holder))
    except BaseException as error:
        logging.exception("Cannot %s release %d", action, release_id)
        try:
            _run(
                _mark_release_failed(
                    release_id,
                    claim,
                    f"Cannot {action} release: {error!r}",
                    claim_holder,
                )
            )
        except BaseException:
            logging.exception("Cannot mark release %d failed", release_id)
        raise


@dramatiq.actor(
    max_retries=0,
    priority=0,
    queue_name="releases",
    time_limit=DRAMATIQ_TASK_TIMEOUT,
)
def execute_release_plan(
    release_id: int,
    user_id: int,
    claim: typing.Optional[str] = None,
):
    _run_release_task(_commit_release, release_id, user_id, claim, "commit")


@dramatiq.actor(
    max_retries=0,
    priority=0,
    queue_name="releases",
    time_limit=DRAMATIQ_TASK_TIMEOUT,
)
def revert_release(
    release_id: int,
    user_id: int,
    claim: typing.Optional[str] = None,
):
    _run_release_task(_revert_release, release_id, user_id, claim, "revert")
