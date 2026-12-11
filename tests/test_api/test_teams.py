import pytest

from tests.mock_classes import BaseAsyncTestCase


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
