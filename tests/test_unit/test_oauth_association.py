import jwt
import pytest
from fastapi_users import exceptions
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from alws import models
from alws.auth import user_manager as user_manager_module
from alws.auth.user_manager import UserManager
from tests.constants import CUSTOM_USER_ID

pytestmark = pytest.mark.anyio

EMAIL = 'user1@almalinux.com'


@pytest.fixture
def manager(async_session: AsyncSession) -> UserManager:
    return UserManager(
        SQLAlchemyUserDatabase(
            async_session,
            models.User,
            oauth_account_table=models.UserOauthAccount,
        )
    )


@pytest.fixture
def github_emails(monkeypatch):
    emails = []

    async def get_emails(token):
        return emails

    async def get_info(token):
        return {'login': 'user1'}

    monkeypatch.setattr(
        user_manager_module, 'get_github_user_emails', get_emails
    )
    monkeypatch.setattr(user_manager_module, 'get_github_user_info', get_info)
    return emails


async def oauth_accounts(session: AsyncSession):
    return (
        (
            await session.execute(
                select(models.UserOauthAccount).where(
                    models.UserOauthAccount.user_id == CUSTOM_USER_ID
                )
            )
        )
        .scalars()
        .all()
    )


async def remove_oauth_accounts(session: AsyncSession):
    await session.execute(
        delete(models.UserOauthAccount).where(
            models.UserOauthAccount.user_id == CUSTOM_USER_ID
        )
    )
    await session.commit()


@pytest.mark.parametrize('emails', [[], [{'email': EMAIL, 'verified': False}]])
async def test_github_unverified_email_not_associated(
    async_session: AsyncSession,
    manager: UserManager,
    github_emails: list,
    emails: list,
):
    github_emails.extend(emails)
    with pytest.raises(exceptions.UserAlreadyExists):
        await manager.oauth_callback(
            'github',
            'token',
            'github-id-1',
            EMAIL,
            associate_by_email=True,
        )
    await async_session.rollback()
    assert not await oauth_accounts(async_session)


async def test_github_verified_email_associated(
    async_session: AsyncSession,
    manager: UserManager,
    github_emails: list,
):
    github_emails.append({'email': EMAIL.upper(), 'verified': True})
    try:
        user = await manager.oauth_callback(
            'github',
            'token',
            'github-id-2',
            EMAIL,
            associate_by_email=True,
        )
        assert user.id == CUSTOM_USER_ID
        assert len(await oauth_accounts(async_session)) == 1
    finally:
        await remove_oauth_accounts(async_session)


@pytest.mark.parametrize(
    'claims',
    [
        {'email': EMAIL},
        {'email': EMAIL, 'email_verified': False},
        {'email': 'other@almalinux.com', 'email_verified': True},
    ],
)
async def test_openid_unverified_email_not_associated(
    async_session: AsyncSession,
    manager: UserManager,
    claims: dict,
):
    token = jwt.encode(
        {'preferred_username': 'user1', **claims}, 'idp-key', 'HS256'
    )
    with pytest.raises(exceptions.UserAlreadyExists):
        await manager.oauth_callback(
            'openid',
            token,
            'idp-id-1',
            EMAIL,
            associate_by_email=True,
        )
    await async_session.rollback()
    assert not await oauth_accounts(async_session)


async def test_openid_verified_email_associated(
    async_session: AsyncSession,
    manager: UserManager,
):
    token = jwt.encode(
        {
            'preferred_username': 'user1',
            'email': EMAIL,
            'email_verified': True,
        },
        'idp-key',
        'HS256',
    )
    try:
        user = await manager.oauth_callback(
            'openid',
            token,
            'idp-id-2',
            EMAIL,
            associate_by_email=True,
        )
        assert user.id == CUSTOM_USER_ID
        assert len(await oauth_accounts(async_session)) == 1
    finally:
        await remove_oauth_accounts(async_session)
