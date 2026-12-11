import argparse
import asyncio
import os
import sys

from fastapi_sqla import open_async_session
from sqlalchemy.future import select

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

from alws.auth.dependencies import get_async_db_key
from alws.auth.service_tokens import issue_service_token
from alws.config import settings
from alws.models import User
from alws.utils.fastapi_sqla_setup import setup_all


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '-e',
        '--email',
        required=False,
        type=str,
        default=None,
        help='User e-mail',
    )
    parser.add_argument(
        '-u',
        '--username',
        required=False,
        type=str,
        default=None,
        help='User e-mail',
    )
    parser.add_argument(
        '-n',
        '--name',
        required=False,
        type=str,
        default=None,
        help=(
            'Name of the node or service the token is for, e.g. the host '
            'name (default: the user e-mail or name). Give each node its '
            'own token: a task can be completed only with the token it '
            'was handed out to.'
        ),
    )
    parser.add_argument(
        '-d',
        '--lifetime-days',
        required=False,
        type=int,
        default=365,
        help='Days the token is valid for (default: 365)',
    )
    parser.add_argument(
        '-s',
        '--secret',
        required=False,
        type=str,
        default=None,
        help='JWT secret (default: the jwt_secret setting)',
    )
    return parser.parse_args(sys.argv[1:])


async def gen_token(
    name: str,
    lifetime_days: int,
    email: str = None,
    username: str = None,
):
    """
    Issues a service token, which can be revoked with
    scripts/revoke_token.py, see alws.auth.service_tokens.
    """
    await setup_all()

    get_async_session_context = open_async_session(key=get_async_db_key())
    async with get_async_session_context as session:
        conds = []
        if email:
            conds.append(User.email == email)
        if username:
            conds.append(User.username == username)
        if not email and not username:
            raise ValueError("Need to specify either email or username")
        user = (
            (await session.execute(select(User).where(*conds)))
            .scalars()
            .first()
        )
        if not user:
            raise ValueError("User not found")
        token = await issue_service_token(
            session,
            user,
            name or email or username,
            lifetime_seconds=lifetime_days * 86400,
        )
        print(token)


def main():
    arguments = parse_args()
    if arguments.secret:
        settings.jwt_secret = arguments.secret
    asyncio.run(
        gen_token(
            arguments.name,
            arguments.lifetime_days,
            email=arguments.email,
            username=arguments.username,
        )
    )


if __name__ == '__main__':
    main()
