import logging
from typing import Optional

import jwt
from fastapi import Depends, Request
from fastapi_users import exceptions, models
from fastapi_users.db import SQLAlchemyUserDatabase
from fastapi_users.manager import BaseUserManager, IntegerIDMixin

from alws.config import settings
from alws.utils.github import get_github_user_emails, get_github_user_info

from .dependencies import get_user_db

__all__ = [
    'get_user_manager',
    'UserManager',
]


class UserManager(IntegerIDMixin, BaseUserManager):
    reset_password_token_secret = settings.jwt_secret
    verification_token_secret = settings.jwt_secret

    @staticmethod
    async def is_oauth_email_verified(
        oauth_name: str,
        access_token: str,
        account_email: str,
    ) -> bool:
        """
        Tells if the identity provider says the account owns the e-mail:
        GitHub lists it as verified, the AlmaLinux IdP sets email_verified.
        """
        if not account_email:
            return False
        email = account_email.lower()
        try:
            if oauth_name == 'github':
                return any(
                    str(item.get('email', '')).lower() == email
                    and item.get('verified') is True
                    for item in await get_github_user_emails(access_token)
                )
            # openid: the token comes straight from the IdP token endpoint,
            # as in oauth_callback below
            claims = jwt.decode(
                access_token,
                options={'verify_signature': False},
            )
        except Exception:
            logging.exception('Cannot check the e-mail of %s', oauth_name)
            return False
        return (
            str(claims.get('email', '')).lower() == email
            and claims.get('email_verified') is True
        )

    async def oauth_callback(
        self: "BaseUserManager[models.UOAP, models.ID]",
        oauth_name: str,
        access_token: str,
        account_id: str,
        account_email: str,
        expires_at: Optional[int] = None,
        refresh_token: Optional[str] = None,
        request: Optional[Request] = None,
        *,
        associate_by_email: bool = False,
        is_verified_by_default: bool = False,
    ) -> models.UOAP:
        if associate_by_email:
            # An identity provider account is linked to the existing user
            # with the same e-mail only if the provider has verified that
            # the account owns it. Otherwise fastapi-users refuses the
            # login, as the e-mail is taken.
            try:
                await self.get_by_oauth_account(oauth_name, account_id)
            except exceptions.UserNotExists:
                associate_by_email = await self.is_oauth_email_verified(
                    oauth_name, access_token, account_email
                )
        user = await super().oauth_callback(
            oauth_name,
            access_token,
            account_id,
            account_email,
            expires_at=expires_at,
            refresh_token=refresh_token,
            request=request,
            associate_by_email=associate_by_email,
            is_verified_by_default=is_verified_by_default,
        )
        token = None
        for existing_oauth_account in user.oauth_accounts:
            if (
                existing_oauth_account.account_id == account_id
                and existing_oauth_account.oauth_name == oauth_name
            ):
                token = existing_oauth_account.access_token
        try:
            if oauth_name == 'github':
                username = (await get_github_user_info(token)).get('login')
            else:  # openid
                # Don't we trust the token we just got?
                # If we really don't, then we need to set up a JWKS endpoint on
                # accounts.almalinux.org in order to properly fetch the public key
                # and decode the JWT with it.
                decoded_jwt = jwt.decode(
                    token,
                    options={'verify_signature': False},
                )
                username = decoded_jwt.get('preferred_username')
            update_dict = {'username': username}
            await self.user_db.update(user, update_dict)
        except Exception:
            username = user.email.split('@')[0]
            update_dict = {'username': username}
            await self.user_db.update(user, update_dict)
        return user


async def get_user_manager(
    user_db: SQLAlchemyUserDatabase = Depends(get_user_db),
) -> UserManager:
    yield UserManager(user_db)
