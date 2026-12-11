import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws import models
from alws.perms.roles import RolesList
from tests.mock_classes import BaseAsyncTestCase
from tests.test_api.test_ownership_permissions import (
    get_or_create_team,
    get_or_create_user,
)

MEMBER_USER_ID = 9101


async def get_user_role_names(session: AsyncSession, user_id: int) -> set:
    session.expire_all()
    user = (
        (
            await session.execute(
                select(models.User)
                .where(models.User.id == user_id)
                .options(selectinload(models.User.roles))
            )
        )
        .unique()
        .scalars()
        .one()
    )
    return {role.name for role in user.roles}


class TestTeamMembers(BaseAsyncTestCase):
    async def test_removed_member_loses_all_team_roles(
        self,
        async_session: AsyncSession,
    ):
        team_id = await get_or_create_team(async_session, 'members-team')
        member = await get_or_create_user(async_session, MEMBER_USER_ID)
        payload = {
            'members_to_update': [
                {'id': member.id, 'username': member.username},
            ],
        }
        response = await self.make_request(
            'post', f'/api/v1/teams/{team_id}/members/add/', json=payload
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, (
            response.text
        )

        # Grant the member every role of the team, so that the roles
        # to remove are next to each other in the member's role list
        team = (
            await async_session.execute(
                select(models.Team)
                .where(models.Team.id == team_id)
                .options(selectinload(models.Team.roles))
            )
        ).scalars().one()
        team_role_names = {role.name for role in team.roles}
        assert len(team_role_names) == len(RolesList)
        user = (
            (
                await async_session.execute(
                    select(models.User)
                    .where(models.User.id == MEMBER_USER_ID)
                    .options(selectinload(models.User.roles))
                )
            )
            .unique()
            .scalars()
            .one()
        )
        for role in team.roles:
            if role not in user.roles:
                user.roles.append(role)
        await async_session.commit()
        assert team_role_names <= await get_user_role_names(
            async_session, MEMBER_USER_ID
        )

        response = await self.make_request(
            'post', f'/api/v1/teams/{team_id}/members/remove/', json=payload
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, (
            response.text
        )
        remaining = await get_user_role_names(async_session, MEMBER_USER_ID)
        assert not remaining & team_role_names, remaining

    async def test_member_without_contributor_role_is_removed(
        self,
        async_session: AsyncSession,
    ):
        team_id = await get_or_create_team(
            async_session, 'members-no-contributor-team'
        )
        member = await get_or_create_user(async_session, MEMBER_USER_ID)
        payload = {
            'members_to_update': [
                {'id': member.id, 'username': member.username},
            ],
        }
        response = await self.make_request(
            'post', f'/api/v1/teams/{team_id}/members/add/', json=payload
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, (
            response.text
        )

        # Take the contributor role of the team away from the member
        team = (
            await async_session.execute(
                select(models.Team)
                .where(models.Team.id == team_id)
                .options(selectinload(models.Team.roles))
            )
        ).scalars().one()
        team_role_names = {role.name for role in team.roles}
        user = (
            (
                await async_session.execute(
                    select(models.User)
                    .where(models.User.id == MEMBER_USER_ID)
                    .options(selectinload(models.User.roles))
                )
            )
            .unique()
            .scalars()
            .one()
        )
        for role in list(user.roles):
            if role in team.roles:
                user.roles.remove(role)
        await async_session.commit()
        assert not team_role_names & await get_user_role_names(
            async_session, MEMBER_USER_ID
        )

        response = await self.make_request(
            'post', f'/api/v1/teams/{team_id}/members/remove/', json=payload
        )
        assert response.status_code == self.status_codes.HTTP_200_OK, (
            response.text
        )
        session_team = (
            await async_session.execute(
                select(models.Team)
                .where(models.Team.id == team_id)
                .options(selectinload(models.Team.members))
            )
        ).scalars().one()
        await async_session.refresh(session_team, ['members'])
        assert MEMBER_USER_ID not in {m.id for m in session_team.members}


class TestTeamsListing(BaseAsyncTestCase):
    async def test_teams_require_page_number(self):
        self.headers = {}
        response = await self.make_request("get", "/api/v1/teams/")
        message = f"Unpaginated team list was served:\n{response.text}"
        assert (
            response.status_code
            == self.status_codes.HTTP_422_UNPROCESSABLE_ENTITY
        ), message

    @pytest.mark.parametrize("page_number", [1, 0, -5])
    async def test_teams_page(self, page_number: int):
        self.headers = {}
        response = await self.make_request(
            "get",
            f"/api/v1/teams/?pageNumber={page_number}",
        )
        message = f"Cannot retrieve teams:\n{response.text}"
        assert response.status_code == self.status_codes.HTTP_200_OK, message
        payload = response.json()
        assert payload["current_page"] == 1
        assert len(payload["teams"]) <= 10
