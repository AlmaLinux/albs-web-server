import logging

import dramatiq
from fastapi_sqla import open_async_session
from sqlalchemy import delete, or_
from sqlalchemy.future import select

from alws import models
from alws.constants import DRAMATIQ_TASK_TIMEOUT
from alws.crud import build as build_crud
from alws.dependencies import get_async_db_key
from alws.dramatiq._event_loop import event_loop
from alws.utils.fastapi_sqla_setup import setup_all
from alws.utils.sentry import sentry_init

__all__ = ['perform_user_removal']

logger = logging.getLogger(__name__)


sentry_init()


async def _perform_user_removal(user_id: int):
    pulp_repos = {}
    async with open_async_session(key=get_async_db_key()) as db:
        build_ids = (
            (
                await db.execute(
                    select(models.Build.id).where(
                        models.Build.owner_id == user_id
                    )
                )
            )
            .scalars()
            .all()
        )
        # remove_build_job() refuses these, check them all before
        # removing anything so that the user isn't removed by halves
        kept_build_ids = (
            (
                await db.execute(
                    select(models.Build.id)
                    .where(
                        models.Build.owner_id == user_id,
                        or_(
                            models.Build.released.is_(True),
                            models.Build.id.in_(
                                select(models.ProductBuilds.c.build_id)
                            ),
                        ),
                    )
                    .order_by(models.Build.id)
                )
            )
            .scalars()
            .all()
        )
        if kept_build_ids:
            logger.error(
                'User %d is not removed, nothing is: the builds %s are '
                'released or belong to products',
                user_id,
                ', '.join(str(build_id) for build_id in kept_build_ids),
            )
            return
        for build_id in build_ids:
            pulp_repos[build_id] = await build_crud.remove_build_data(
                db, build_id
            )
        await db.execute(delete(models.User).where(models.User.id == user_id))
        await db.commit()
    for build_id, repos in pulp_repos.items():
        build_crud.queue_pulp_repos_removal(build_id, repos)


@dramatiq.actor(max_retries=0, priority=0, time_limit=DRAMATIQ_TASK_TIMEOUT)
def perform_user_removal(user_id: int):
    event_loop.run_until_complete(setup_all())
    event_loop.run_until_complete(_perform_user_removal(user_id))
