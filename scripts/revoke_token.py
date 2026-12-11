import argparse
import asyncio
import datetime
import os
import sys
import typing

from fastapi_sqla import open_async_session
from sqlalchemy.future import select

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

from alws.auth.dependencies import get_async_db_key
from alws.auth.service_tokens import revoke_service_token
from alws.models import ServiceToken
from alws.utils.fastapi_sqla_setup import setup_all


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            'List or revoke the service tokens issued by generate_token.py'
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        '-l',
        '--list',
        action='store_true',
        help='List the issued tokens',
    )
    group.add_argument(
        '-r',
        '--revoke',
        type=str,
        metavar='TOKEN_ID',
        help='Revoke the token with this ID',
    )
    return parser.parse_args(sys.argv[1:])


def _format_time(value: typing.Optional[datetime.datetime]) -> str:
    return value.isoformat() if value else '-'


async def list_tokens():
    await setup_all()
    async with open_async_session(key=get_async_db_key()) as session:
        tokens = (
            (
                await session.execute(
                    select(ServiceToken).order_by(ServiceToken.created_at)
                )
            )
            .scalars()
            .all()
        )
        for token in tokens:
            print(
                token.id,
                token.name,
                f'user_id={token.user_id}',
                f'created_at={_format_time(token.created_at)}',
                f'expires_at={_format_time(token.expires_at)}',
                f'revoked_at={_format_time(token.revoked_at)}',
                sep='\t',
            )


async def revoke_token(token_id: str):
    await setup_all()
    async with open_async_session(key=get_async_db_key()) as session:
        token = await revoke_service_token(session, token_id)
        if token is None:
            raise ValueError(f'No token with ID {token_id}')
        print(f'Revoked {token.id} ({token.name})')


def main():
    arguments = parse_args()
    if arguments.list:
        asyncio.run(list_tokens())
    else:
        asyncio.run(revoke_token(arguments.revoke))


if __name__ == '__main__':
    main()
