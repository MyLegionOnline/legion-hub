"""Pipelines API against PostgreSQL (internal design notes E3).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_api_db.py
"""

from __future__ import annotations

import os
import uuid
from typing import AsyncGenerator

import pytest
import pytest_asyncio

from tests.test_pipeline_runs_db import _room, db, dispatched  # noqa: F401 — fixtures

DB_URL = os.environ.get("DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not DB_URL or "test" not in DB_URL.rsplit("/", 1)[-1],
    reason="needs DATABASE_URL pointing at a *test* database",
)
pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]


SPEC = {
    "input_schema": {"type": "object", "required": ["brief"],
                     "properties": {"brief": {"type": "string"}}},
    "roles": {"dev": {"description": "Builds"}},
    "nodes": [
        {"key": "build", "type": "agent", "role": "dev", "prompt": "Build {{input.brief}}"},
        {"key": "ok", "type": "approval", "depends_on": ["build"], "prompt": "Ship?"},
    ],
}


@pytest_asyncio.fixture
async def client(db) -> AsyncGenerator:  # noqa: F811
    import httpx
    from fastapi import FastAPI

    from app.api import deps
    from app.api.v1 import pipelines
    from app.db.session import get_session
    from app.models.user import User

    room_id, user_id, agent_id = await _room(db)
    from sqlalchemy import text

    await db.execute(text("INSERT INTO roomuserlink (room_id, user_id) VALUES (:r, :u)"),
                     {"r": str(room_id), "u": str(user_id)})
    await db.commit()
    user = await db.get(User, user_id)

    app = FastAPI()
    app.include_router(pipelines.router, prefix="/api/v1/rooms")

    async def session_override():
        yield db

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[deps.get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        c.room = f"/api/v1/rooms/{room_id}"
        c.agent_id = str(agent_id)
        yield c


async def test_template_lifecycle_and_run(client, dispatched):  # noqa: F811
    base = client.room

    bad = {**SPEC, "nodes": [{**SPEC["nodes"][0], "prompt": "{{input.breif}}"}]}
    res = await client.post(f"{base}/pipelines/validate", json={"spec": bad})
    assert res.status_code == 200 and not res.json()["ok"]
    assert any("input.breif" in e for e in res.json()["errors"])
    res = await client.post(f"{base}/pipelines", json={"name": "Ship", "spec": bad})
    assert res.status_code == 422
    assert res.json()["detail"]["errors"]

    res = await client.post(f"{base}/pipelines", json={"name": "Ship", "spec": SPEC})
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    assert res.json()["roles"] == {"dev": None} and res.json()["current_version"] == 1

    # An unbound role refuses the run.
    res = await client.post(f"{base}/pipelines/{pid}/runs", json={"input": {"brief": "x"}})
    assert res.status_code == 422
    assert res.json()["detail"]["errors"] == ["roles.dev: no agent is assigned to this role"]

    res = await client.put(f"{base}/pipelines/{pid}/roles", json={"dev": str(uuid.uuid4())})
    assert res.status_code == 422  # not an agent of the room
    res = await client.put(f"{base}/pipelines/{pid}/roles", json={"dev": client.agent_id})
    assert res.json() == {"dev": client.agent_id}

    # A new spec is a new version; an unchanged one is not.
    res = await client.patch(f"{base}/pipelines/{pid}", json={"spec": SPEC})
    assert res.json()["current_version"] == 1
    v2 = {**SPEC, "settings": {"final_review": False}}
    res = await client.patch(f"{base}/pipelines/{pid}", json={"spec": v2, "name": "Ship it"})
    assert res.json()["current_version"] == 2 and res.json()["name"] == "Ship it"
    assert res.json()["roles"] == {"dev": client.agent_id}
    res = await client.get(f"{base}/pipelines/{pid}/versions")
    assert [v["version"] for v in res.json()] == [2, 1]
    res = await client.get(f"{base}/pipelines/{pid}/versions/1")
    assert res.json()["spec"]["settings"]["final_review"] is True

    res = await client.post(f"{base}/pipelines/{pid}/runs", json={"input": {}})
    assert res.status_code == 422 and "input" in res.json()["detail"]["errors"][0]
    res = await client.post(f"{base}/pipelines/{pid}/runs", json={"input": {"brief": "a page"}})
    assert res.status_code == 201, res.text
    run = res.json()
    assert run["status"] == "running" and run["version"] == 2 and run["created"] is True

    res = await client.get(f"{base}/pipeline-runs/{run['id']}")
    tasks = res.json()["tasks"]
    assert [t["node_key"] for t in tasks] == ["build", "ok"]
    res = await client.get(f"{base}/pipelines")
    assert res.json()[0]["last_run"]["id"] == run["id"]
    res = await client.get(f"{base}/pipeline-runs", params={"status": "running"})
    assert [r["id"] for r in res.json()] == [run["id"]]

    res = await client.post(f"{base}/pipeline-runs/{run['id']}/cancel")
    assert res.json()["status"] == "cancelled"

    exported = (await client.get(f"{base}/pipelines/{pid}/export")).json()
    assert exported["format"] == "legion.pipeline/v1" and "roles" not in exported
    res = await client.post(f"{base}/pipelines/import", json={**exported, "name": "Copy"})
    assert res.status_code == 201 and res.json()["roles"] == {"dev": None}

    res = await client.delete(f"{base}/pipelines/{pid}")
    assert res.status_code == 204
    names = [p["name"] for p in (await client.get(f"{base}/pipelines")).json()]
    assert names == ["Copy"]


async def test_other_rooms_are_not_reachable(client, db):  # noqa: F811
    room_id, _user, _agent = await _room(db)
    res = await client.get(f"/api/v1/rooms/{room_id}/pipelines")
    assert res.status_code == 403
