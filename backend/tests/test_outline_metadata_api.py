"""大纲元数据后台补全接口测试（Issue #267）。

覆盖 `POST /api/outlines/complete-metadata-background` 的鉴权、项目归属、
outline_ids 参数校验，以及任务创建与派发参数。

夹具与断言文本全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import outlines
from app.api.settings import get_user_ai_service
from app.core.errors import register_exception_handlers
from app.database import Base, get_db
from app.models.project import Project
from app.services.background_task_service import background_task_service

ENDPOINT = "/api/outlines/complete-metadata-background"


@pytest.fixture
def api_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / f"outline_metadata_api_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            session.add_all(
                [
                    Project(
                        id="proj-1",
                        user_id="user-1",
                        title="placeholder project 1",
                    ),
                    Project(
                        id="proj-other",
                        user_id="user-2",
                        title="placeholder project 2",
                    ),
                ]
            )
            await session.commit()

    asyncio.run(_init())

    created_calls: list[dict] = []
    spawned_calls: list[tuple] = []

    async def fake_create_task(**kwargs):
        created_calls.append(kwargs)
        return SimpleNamespace(id="task-meta-1")

    async def fake_spawn_background_task(*args):
        spawned_calls.append(args)

    monkeypatch.setattr(background_task_service, "create_task", fake_create_task)
    monkeypatch.setattr(
        background_task_service, "spawn_background_task", fake_spawn_background_task
    )

    state = {"user_id": "user-1"}

    app = FastAPI()
    register_exception_handlers(app)

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        if state["user_id"] is not None:
            request.state.user_id = state["user_id"]
        return await call_next(request)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    async def override_ai_service():
        return SimpleNamespace(default_model="placeholder-default-model")

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_user_ai_service] = override_ai_service
    app.include_router(outlines.router, prefix="/api")

    with TestClient(app) as client:
        yield {
            "client": client,
            "app": app,
            "state": state,
            "created_calls": created_calls,
            "spawned_calls": spawned_calls,
        }

    asyncio.run(engine.dispose())


def test_complete_metadata_background_401_without_login(api_env):
    # 不覆盖 get_user_ai_service，走真实 require_login 依赖。
    api_env["app"].dependency_overrides.pop(get_user_ai_service, None)
    api_env["state"]["user_id"] = None

    resp = api_env["client"].post(ENDPOINT, json={"project_id": "proj-1"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "auth.unauthorized"
    assert api_env["created_calls"] == []
    assert api_env["spawned_calls"] == []


def test_complete_metadata_background_401_at_verify_project_access(api_env):
    # AI 服务已覆盖，但 handler 内 verify_project_access 检测到空 user_id。
    api_env["state"]["user_id"] = None

    resp = api_env["client"].post(ENDPOINT, json={"project_id": "proj-1"})

    assert resp.status_code == 401
    assert resp.json()["code"] == "auth.unauthorized"
    assert api_env["created_calls"] == []
    assert api_env["spawned_calls"] == []


def test_complete_metadata_background_404_for_other_users_project_or_missing_project(
    api_env,
):
    api_env["state"]["user_id"] = "user-1"

    for project_id in ("proj-other", "proj-missing"):
        resp = api_env["client"].post(ENDPOINT, json={"project_id": project_id})
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found.project_or_forbidden"

    assert api_env["created_calls"] == []
    assert api_env["spawned_calls"] == []


@pytest.mark.parametrize(
    ("outline_ids", "expected_detail"),
    [
        ([], "outline_ids 不能为空数组"),
        (["", "   "], "outline_ids 不能为空数组"),
        ("outline-1", "outline_ids 必须为大纲 ID 数组"),
        (123, "outline_ids 必须为大纲 ID 数组"),
        ({"id": "outline-1"}, "outline_ids 必须为大纲 ID 数组"),
    ],
)
def test_complete_metadata_background_400_for_empty_or_invalid_outline_ids(
    api_env, outline_ids, expected_detail
):
    api_env["state"]["user_id"] = "user-1"

    resp = api_env["client"].post(
        ENDPOINT, json={"project_id": "proj-1", "outline_ids": outline_ids}
    )

    assert resp.status_code == 400
    assert resp.json()["detail"] == expected_detail
    assert api_env["created_calls"] == []
    assert api_env["spawned_calls"] == []


def test_complete_metadata_background_omitted_outline_ids_runs_full_project(api_env):
    api_env["state"]["user_id"] = "user-1"

    resp = api_env["client"].post(ENDPOINT, json={"project_id": "proj-1"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["task_id"] == "task-meta-1"
    assert body["task_type"] == "outline_metadata"
    assert body["status"] == "pending"

    assert len(api_env["created_calls"]) == 1
    created = api_env["created_calls"][0]
    assert created["user_id"] == "user-1"
    assert created["project_id"] == "proj-1"
    assert created["task_type"] == "outline_metadata"
    task_input = created["task_input"]
    assert task_input["outline_ids"] is None
    assert task_input["model"] == "placeholder-default-model"

    assert len(api_env["spawned_calls"]) == 1
    spawned = api_env["spawned_calls"][0]
    assert spawned[0] == "task-meta-1"
    assert spawned[1] == "user-1"
    assert spawned[3]["outline_ids"] is None


def test_complete_metadata_background_explicit_outline_ids_trims_and_forwards_options(
    api_env,
):
    api_env["state"]["user_id"] = "user-1"

    resp = api_env["client"].post(
        ENDPOINT,
        json={
            "project_id": "proj-1",
            "outline_ids": [" o-1 ", "", "  ", "o-2"],
            "model": "placeholder-custom-model",
            "provider": "openai",
            "content_language": "zh",
        },
    )

    assert resp.status_code == 200
    task_input = api_env["created_calls"][0]["task_input"]
    assert task_input["outline_ids"] == ["o-1", "o-2"]
    assert task_input["model"] == "placeholder-custom-model"
    assert task_input["provider"] == "openai"
    assert task_input["content_language"] == "zh"
