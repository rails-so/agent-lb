from __future__ import annotations

import pytest

from app.db.access_models import TeamMember
from app.db.request_models import ApiKey
from app.db.session import SessionLocal
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.team.repository import TeamRepository

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("path", "body", "message"),
    [
        ("/api/api-keys/", {"name": "", "weeklyTokenLimit": 0}, "String should have at least 1 character"),
        ("/api/team/members", {"tokenCapDay": 0}, "Field required"),
    ],
)
async def test_the_first_wrong_field_is_the_one_named(client, path, body, message):
    response = await client.post(path, json=body)
    assert response.status_code == 422
    assert message in response.text


@pytest.mark.parametrize("column", ["id", "created_at", "no_such_column"])
async def test_an_update_refuses_columns_it_does_not_own(client, column):
    created = await client.post("/api/api-keys/", json={"name": "one"})
    assert created.status_code == 200
    async with SessionLocal() as db:
        with pytest.raises(ValueError, match="Unknown API key field"):
            await ApiKeysRepository(db).update(created.json()["id"], {column: "changed"})
        with pytest.raises(ValueError, match="Unknown team member field"):
            TeamRepository(db).apply_changes(TeamMember(), {column: "changed"})
        kept = await db.get(ApiKey, created.json()["id"])
        assert kept is not None and kept.name == "one"
