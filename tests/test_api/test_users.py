import typing

import pydantic
import pytest

from alws.schemas import (
    build_schema,
    product_schema,
    release_schema,
    team_schema,
)
from tests.constants import ADMIN_USER_ID, CUSTOM_USER_ID
from tests.mock_classes import BaseAsyncTestCase

PRIVATE_USER_FIELDS = {'email', 'is_superuser', 'is_active'}


class TestAllUsers(BaseAsyncTestCase):
    async def get_all_users(self, token: typing.Optional[str]):
        old_token = self.headers.pop('Authorization', None)
        try:
            headers = {}
            if token:
                headers['Authorization'] = f'Bearer {token}'
            response = await self.make_request(
                'get',
                '/api/v1/users/all_users',
                headers=headers,
            )
        finally:
            if old_token is not None:
                self.headers['Authorization'] = old_token
        assert (
            response.status_code == self.status_codes.HTTP_200_OK
        ), response.text
        return {user['id']: user for user in response.json()}

    async def test_anonymous_sees_usernames_only(self):
        users = await self.get_all_users(token=None)
        assert {ADMIN_USER_ID, CUSTOM_USER_ID} <= users.keys()
        for user in users.values():
            assert set(user) == {'id', 'username'}, user

    async def test_regular_user_sees_only_own_superuser_flag(self):
        token = self.generate_jwt_token(str(CUSTOM_USER_ID))
        users = await self.get_all_users(token=token)
        assert users[CUSTOM_USER_ID] == {
            'id': CUSTOM_USER_ID,
            'username': 'user1',
            'is_superuser': False,
        }
        for user_id, user in users.items():
            if user_id != CUSTOM_USER_ID:
                assert set(user) == {'id', 'username'}, user

    async def test_superuser_sees_full_records(self):
        token = self.generate_jwt_token(str(ADMIN_USER_ID))
        users = await self.get_all_users(token=token)
        assert users[ADMIN_USER_ID]['email'] == 'admin@almalinux.com'
        assert users[ADMIN_USER_ID]['is_superuser'] is True
        assert users[CUSTOM_USER_ID]['email'] == 'user1@almalinux.com'
        assert users[CUSTOM_USER_ID]['is_superuser'] is False
        assert users[CUSTOM_USER_ID]['is_active'] is True

    async def test_invalid_token_is_treated_as_anonymous(self):
        users = await self.get_all_users(token='not-a-jwt')
        for user in users.values():
            assert set(user) == {'id', 'username'}, user


def _private_fields(model: typing.Type[pydantic.BaseModel], seen=None):
    """Walk a response model recursively, yield 'path.field' of private
    user fields found in any nested model."""
    seen = seen if seen is not None else set()
    if model in seen:
        return
    seen.add(model)
    for name, field in model.model_fields.items():
        if name in PRIVATE_USER_FIELDS:
            yield f'{model.__name__}.{name}'
        stack = [field.annotation]
        while stack:
            annotation = stack.pop()
            if isinstance(annotation, type) and issubclass(
                annotation, pydantic.BaseModel
            ):
                yield from _private_fields(annotation, seen)
            stack.extend(typing.get_args(annotation))


@pytest.mark.parametrize(
    'model',
    [
        build_schema.Build,
        build_schema.BuildsResponse,
        release_schema.Release,
        release_schema.ReleaseResponse,
        product_schema.Product,
        product_schema.ProductResponse,
        team_schema.Team,
        team_schema.TeamResponse,
    ],
)
def test_public_response_models_hide_private_user_fields(model):
    assert list(_private_fields(model)) == []
