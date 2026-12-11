"""档案重算 API 接线测试（M2）：estimate / preview / apply。

钉死契约：
(a) estimate 只算不调模型，候选数与水位语义与 service 层一致；
(b) preview 建后台任务并产出 `task_result.plan`，列表态只回 summary、详情态给全量；
(c) apply 正常回放计划且不删任务；
(d) 计划过期 / 章节信号变化 → conflict.profile_plan_stale；
(e) 预览进行中再 preview / apply → conflict.profile_refresh_running；
(f) 非项目所有者 → 404。

夹具与断言文本全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.database as database_module
from app.api.projects import router as projects_router
from app.api.tasks import router as tasks_router
from app.core.errors import register_exception_handlers
from app.database import Base, get_db
from app.models.background_task import BackgroundTask
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.project import Project
from app.services.background_task_service import background_task_service
from app.services.character_profile_sync_service import (
    CharacterProfileSyncService,
    character_profile_sync_service,
)

USER_ID = "user-pr-api"
OTHER_USER_ID = "user-pr-other"
PROJECT_ID = "proj-pr-api"
QUOTE = "占位正文甲。占位正文乙"

pytestmark = pytest.mark.anyio


class FakeAIService:
    """记录调用次数的最小 AI 桩。"""

    def __init__(self, response=None):
        self.response = response
        self.calls: list[dict] = []

    async def call_with_json_retry(self, *, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        return self.response


class Harness:
    def __init__(self, app: FastAPI, session_factory, ai: FakeAIService):
        self.app = app
        self.session_factory = session_factory
        self.ai = ai

    def client(self) -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")


@pytest.fixture(autouse=True)
def _clear_reentry_guard():
    CharacterProfileSyncService._in_progress.clear()
    CharacterProfileSyncService._world_in_progress.clear()
    yield
    CharacterProfileSyncService._in_progress.clear()
    CharacterProfileSyncService._world_in_progress.clear()


@pytest.fixture(autouse=True)
def _isolate_task_queues():
    """后台队列是进程级单例：每测试换新队列，避免上个测试的 worker 抢走本测试的任务。"""
    background_task_service._user_queues.clear()
    background_task_service._user_workers.clear()
    yield
    background_task_service._user_queues.clear()
    background_task_service._user_workers.clear()


@pytest.fixture
async def harness(monkeypatch):
    db_path = f"/tmp/test_profile_refresh_api_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    # 后台任务用 get_engine(user_id) 开独立会话：把共享引擎缓存指向本测试库
    monkeypatch.setitem(database_module._engine_cache, "shared_sqlite", engine)

    ai = FakeAIService()

    async def _fake_ai_service(user_id, db):
        return ai

    monkeypatch.setattr(
        CharacterProfileSyncService, "_resolve_ai_service", staticmethod(_fake_ai_service)
    )

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(projects_router)
    app.include_router(tasks_router)
    app.dependency_overrides[get_db] = override_get_db

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user_id = request.headers.get("x-test-user", USER_ID)
        return await call_next(request)

    try:
        yield Harness(app, session_factory, ai)
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)


async def _seed(session_factory, *, chapters, characters) -> None:
    async with session_factory() as db:
        db.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目", genre="通用"))
        for spec in characters:
            db.add(Character(project_id=PROJECT_ID, **spec))
        for number, content in chapters:
            db.add(
                Chapter(
                    project_id=PROJECT_ID,
                    chapter_number=number,
                    title=f"占位章节标题{number}",
                    content=content,
                    word_count=len(content),
                )
            )
        await db.commit()


def _fields_payload(name: str, **fields) -> dict:
    return {
        "characters": [
            {
                "name": name,
                "fields": {
                    "personality": fields.get("personality"),
                    "background": fields.get("background"),
                    "appearance": fields.get("appearance"),
                    "current_state": fields.get("current_state"),
                },
                "organizations": [],
            }
        ]
    }


async def _wait_for_task(client: AsyncClient, task_id: str, *, timeout: float = 10.0) -> dict:
    """轮询任务直到终态（后台队列在同一个事件循环里跑）。"""
    deadline = asyncio.get_event_loop().time() + timeout
    body: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        body = (await client.get(f"/tasks/{task_id}")).json()
        if body.get("status") in ("completed", "failed", "cancelled"):
            return body
        await asyncio.sleep(0.05)
    raise AssertionError(f"任务未在 {timeout}s 内结束: {body}")


async def _preview(harness: Harness, client: AsyncClient, **body) -> dict:
    resp = await client.post(f"/projects/{PROJECT_ID}/characters/refresh-preview", json=body)
    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["task_type"] == "profile_preview"
    task = await _wait_for_task(client, created["task_id"])
    assert task["status"] == "completed", task
    return task


# --- ① estimate 不调模型 ----------------------------------------------------


async def test_estimate_counts_candidates_without_calling_model(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[
            {"name": "角色甲"},
            {"name": "角色乙", "profile_synced_through_chapter": 5},
        ],
    )

    async with harness.client() as client:
        resp = await client.get(
            f"/projects/{PROJECT_ID}/characters/refresh-estimate",
            params={"mode": "full", "from_chapter": 1},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

    assert body["mode"] == "full"
    assert body["entities_total"] == 2
    assert body["candidates"] == 1, "全量模式忽略水位，但仍要求正文里出现过名称"
    assert body["no_mention"] == 1
    assert body["chunks"] == 1
    assert body["calls_min"] >= 1
    assert body["calls_max"] == body["calls_min"] * 3
    assert harness.ai.calls == [], "estimate 不得调用模型"


async def test_estimate_respects_watermark_in_incremental_mode(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲", "profile_synced_through_chapter": 5}],
    )

    async with harness.client() as client:
        resp = await client.get(
            f"/projects/{PROJECT_ID}/characters/refresh-estimate",
            params={"mode": "incremental"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["candidates"] == 0

    assert harness.ai.calls == []


# --- ② preview 建任务并产出计划 ---------------------------------------------


async def test_preview_creates_task_with_plan_and_list_returns_summary_only(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full", from_chapter=1)

        plan = task["task_result"]["plan"]
        assert plan["plan_version"] == 1
        assert plan["mode"] == "full"
        assert plan["from_chapter"] == 1
        assert plan["through_chapter"] == 1
        assert plan["created_at"]
        assert plan["project_signal"]["chapters_with_content"] == 1
        assert [entry["name"] for entry in plan["entities"]] == ["角色甲"]
        assert plan["summary"]["add"] == 1
        assert plan["summary"]["entities"] == 1
        assert plan["skipped"] == [], "全部批次成功时 skipped 为空数组（字段恒存在，前端可向后兼容）"
        assert task["progress_details"]["stage"] == "complete"
        assert task["status_code"] == "progress.profile_preview_ready"

        listed = await client.get("/tasks", params={"project_id": PROJECT_ID})
        assert listed.status_code == 200, listed.text
        item = next(i for i in listed.json()["items"] if i["id"] == task["id"])
        assert item["task_result"] == {"summary": plan["summary"]}, "列表态不得回传完整 plan"

    assert len(harness.ai.calls) >= 1
    # dry-run 不写库
    async with harness.session_factory() as db:
        character = (await db.get(Character, plan["entities"][0]["id"]))
        assert character.personality is None


async def test_preview_degrades_timed_out_batches_to_skipped(harness):
    """单批上游超时 → 重试 1 次后记 skipped，任务仍 completed 并产出部分计划。

    钉死：一次卡死的模型调用不能再毁掉整次预览（原缺陷：ReadTimeout 上抛 → 整单 failed）。
    """
    filler = "占位正文补充。"  # 每章 > 4000 字符 ⇒ 三章各占一个文本批（8000 预算）
    await _seed(
        harness.session_factory,
        chapters=[
            (number, f"角色甲登场。{QUOTE}。" + filler * 1200) for number in (1, 2, 3)
        ],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")
    original_call = harness.ai.call_with_json_retry
    timeout_attempts = {"count": 0}

    async def timeout_on_chapter_two(*, prompt, **kwargs):
        if "【第2章 " in prompt:
            timeout_attempts["count"] += 1
            raise asyncio.TimeoutError("simulated upstream stall")
        return await original_call(prompt=prompt, **kwargs)

    harness.ai.call_with_json_retry = timeout_on_chapter_two

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full", from_chapter=1)

    plan = task["task_result"]["plan"]
    assert plan["skipped"] == [
        {"chapter_numbers": [2], "code": "ai.timeout", "characters": ["角色甲"]}
    ], "超时批应以结构化 skipped 记录，而不是让整单失败"
    assert plan["summary"]["skipped_batches"] == 1
    assert [entry["name"] for entry in plan["entities"]] == ["角色甲"], "其余批次照常出差异"
    assert plan["summary"]["add"] == 1
    assert task["progress_details"]["stage"] == "complete"
    # 第 2 章批：首次超时 + 1 次重试超时 = 2 次尝试；第 1/3 章各 1 次成功调用
    assert timeout_attempts["count"] == 2
    assert len(harness.ai.calls) == 2
    async with harness.session_factory() as db:
        character = await db.get(Character, plan["entities"][0]["id"])
        assert character.personality is None, "dry-run 不写库"


# --- ③ apply 正常回放 -------------------------------------------------------


async def test_apply_replays_plan_and_keeps_task(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
        calls_after_preview = len(harness.ai.calls)

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "applied": 1,
            "fields_written": 1,
            "facts_merged": 0,
            "stale": [],
        }

        still_there = await client.get(f"/tasks/{task['id']}")
        assert still_there.status_code == 200, "apply 后不得删除预览任务"
        assert still_there.json()["task_result"]["apply_summary"]["fields_written"] == 1

    assert len(harness.ai.calls) == calls_after_preview, "apply 不得调用模型"
    async with harness.session_factory() as db:
        character = await db.get(Character, task["task_result"]["plan"]["entities"][0]["id"])
        assert character.personality == "占位新性格"


# --- ④ 计划过期 -------------------------------------------------------------


async def test_apply_rejects_plan_after_chapter_signal_changed(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")

        async with harness.session_factory() as db:
            db.add(
                Chapter(
                    project_id=PROJECT_ID,
                    chapter_number=2,
                    title="占位章节标题2",
                    content="角色甲再次登场。",
                    word_count=10,
                )
            )
            await db.commit()

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict.profile_plan_stale"

    async with harness.session_factory() as db:
        character = (await db.get(Character, task["task_result"]["plan"]["entities"][0]["id"]))
        await db.refresh(character)
        assert character.personality is None, "整单拒绝：不得部分写入"


async def test_apply_rejects_plan_older_than_ttl(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")

        expired = (
            datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=61)
        ).isoformat()
        async with harness.session_factory() as db:
            row = await db.get(BackgroundTask, task["id"])
            result = dict(row.task_result)
            result["plan"] = {**result["plan"], "created_at": expired}
            row.task_result = result
            await db.commit()

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict.profile_plan_stale"


async def test_apply_with_unknown_preview_task_returns_not_found(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )

    async with harness.client() as client:
        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": "missing-task"},
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "not_found.profile_plan"


# --- ⑤ 预览进行中 ----------------------------------------------------------


async def test_preview_and_apply_conflict_while_refresh_running(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")

        CharacterProfileSyncService._in_progress.add(PROJECT_ID)
        try:
            resp = await client.post(
                f"/projects/{PROJECT_ID}/characters/refresh-preview", json={"mode": "full"}
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["code"] == "conflict.profile_refresh_running"

            applied = await client.post(
                f"/projects/{PROJECT_ID}/characters/refresh-apply",
                json={"preview_task_id": task["id"]},
            )
            assert applied.status_code == 409, applied.text
            assert applied.json()["code"] == "conflict.profile_refresh_running"
        finally:
            CharacterProfileSyncService._in_progress.discard(PROJECT_ID)

        # 忙闲解除后可正常应用
        ok = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["fields_written"] == 1


# --- ⑦ 清理任务时保留新鲜的计划 --------------------------------------------


def _naive_utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def test_clear_project_tasks_keeps_fresh_profile_plans(harness):
    """豁免窗口与 apply 的 TTL 同基准（完成时刻），不是创建时刻。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")
    now = _naive_utc_now()

    async with harness.client() as client:
        fresh = await _preview(harness, client, mode="full")

        async with harness.session_factory() as db:
            # 跑了 70 分钟、10 分钟前才完成 → apply 仍可用，不得被清理
            long_run = BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="completed",
                progress=100,
                task_result={"summary": {}, "plan_available": True, "plan": {"x": 1}},
                created_at=now - timedelta(minutes=70),
                completed_at=now - timedelta(minutes=10),
            )
            # 完成于 70 分钟前 → 计划已过期，可清理
            expired = BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="completed",
                progress=100,
                task_result={"summary": {}, "plan_available": True, "plan": {"x": 1}},
                created_at=now - timedelta(minutes=120),
                completed_at=now - timedelta(minutes=70),
            )
            # 已完成但没有 completed_at（存量数据）：无法证明仍在窗口内，不豁免
            legacy = BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="completed",
                progress=100,
                task_result={"summary": {}, "plan_available": True, "plan": {"x": 1}},
                created_at=now - timedelta(minutes=5),
            )
            plain = BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="character_generate",
                status="completed",
                progress=100,
            )
            db.add_all([long_run, expired, legacy, plain])
            await db.commit()
            long_run_id, expired_id, legacy_id, plain_id = (
                long_run.id,
                expired.id,
                legacy.id,
                plain.id,
            )

        resp = await client.delete(f"/tasks/project/{PROJECT_ID}/clear")
        assert resp.status_code == 200, resp.text

        assert (await client.get(f"/tasks/{fresh['id']}")).status_code == 200, (
            "刚完成的预览计划必须保留"
        )
        assert (await client.get(f"/tasks/{long_run_id}")).status_code == 200, (
            "按完成时刻豁免：创建早但完成晚的计划仍可 apply"
        )
        assert (await client.get(f"/tasks/{expired_id}")).status_code == 404
        assert (await client.get(f"/tasks/{legacy_id}")).status_code == 404, (
            "completed_at 为空的已完成任务视为不可豁免"
        )
        assert (await client.get(f"/tasks/{plain_id}")).status_code == 404


# --- ⑥ 非项目所有者 --------------------------------------------------------


async def test_endpoints_reject_other_user(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )
    headers = {"x-test-user": OTHER_USER_ID}

    async with harness.client() as client:
        estimate = await client.get(
            f"/projects/{PROJECT_ID}/characters/refresh-estimate", headers=headers
        )
        preview = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-preview", json={}, headers=headers
        )
        applied = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": "task-x"},
            headers=headers,
        )

    for resp in (estimate, preview, applied):
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "not_found.project_or_forbidden"


# --- ⑧ 批次进度映射 -------------------------------------------------------


async def test_preview_maps_batch_progress_into_task_progress(harness, monkeypatch):
    """on_progress(done,total) → 20+70*done/total，且 batches_done/total 逐批递增。"""
    names = [f"角色{index}" for index in range(1, 7)]  # 6 实体 = 2 个 chunk
    await _seed(
        harness.session_factory,
        chapters=[(1, "、".join(names) + f"登场。{QUOTE}。")],
        characters=[{"name": name} for name in names],
    )
    harness.ai.response = {
        "characters": [
            {"name": name, "fields": {"personality": f"{name}占位性格"}, "organizations": []}
            for name in names
        ]
    }

    from app.services.background_task_service import TaskProgressTracker

    original_update = TaskProgressTracker._update_task
    updates: list[dict] = []

    async def spy_update(self, **kwargs):
        updates.append(dict(kwargs))
        return await original_update(self, **kwargs)

    monkeypatch.setattr(TaskProgressTracker, "_update_task", spy_update)

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
    assert len(task["task_result"]["plan"]["entities"]) == 6

    details = [
        update["progress_details"]
        for update in updates
        if isinstance(update.get("progress_details"), dict)
    ]
    batch_steps = [d for d in details if d["stage"] == "generating"]
    assert [(d["batches_done"], d["batches_total"]) for d in batch_steps] == [(1, 2), (2, 2)], (
        "批次进度应从 (1,total) 开始逐批递增"
    )
    for update in updates:
        detail = update.get("progress_details")
        if not isinstance(detail, dict) or detail["stage"] != "generating":
            continue
        done, total = detail["batches_done"], detail["batches_total"]
        assert update["progress"] == 20 + int(70 * done / max(total, 1))
        assert update["status_code"] == "progress.profile_previewing"

    # 三档仍在：preparing 20 → 批间递增 → saving 90 → complete 100
    stages = [d["stage"] for d in details]
    assert stages[0] == "init"
    assert "preparing" in stages and "saving" in stages and "complete" in stages
    saving = next(u for u in updates if (u.get("progress_details") or {}).get("stage") == "saving")
    assert saving["progress"] == 90
    assert saving["progress_details"]["batches_done"] == saving["progress_details"]["batches_total"] == 2


# --- ⑨ 预览中途取消 -------------------------------------------------------


async def test_preview_cancel_midway_marks_task_cancelled_without_plan(harness):
    names = [f"角色{index}" for index in range(1, 7)]  # 2 个 chunk，够在中途取消
    await _seed(
        harness.session_factory,
        chapters=[(1, "、".join(names) + f"登场。{QUOTE}。")],
        characters=[{"name": name} for name in names],
    )
    harness.ai.response = {
        "characters": [
            {"name": name, "fields": {"personality": f"{name}占位性格"}, "organizations": []}
            for name in names
        ]
    }

    original_call = harness.ai.call_with_json_retry

    async def cancel_on_first_batch(*, prompt, **kwargs):
        """第一批模型调用后置 cancel_requested：下一批开始前服务层应中断。"""
        async with harness.session_factory() as db:
            await db.execute(
                update(BackgroundTask)
                .where(
                    BackgroundTask.project_id == PROJECT_ID,
                    BackgroundTask.task_type == "profile_preview",
                )
                .values(cancel_requested=True)
            )
            await db.commit()
        return await original_call(prompt=prompt, **kwargs)

    harness.ai.call_with_json_retry = cancel_on_first_batch

    async with harness.client() as client:
        created = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-preview", json={"mode": "full"}
        )
        assert created.status_code == 200, created.text
        task = await _wait_for_task(client, created.json()["task_id"])

    assert task["status"] == "cancelled", task
    assert task["status_code"] == "task.cancelled"
    assert "plan" not in (task["task_result"] or {}), "取消不得产出计划"

    async with harness.session_factory() as db:
        characters = list((await db.execute(select(Character))).scalars())
        assert [c.name for c in characters]  # 夹具自证：确实存在实体
        for character in characters:
            assert character.personality is None
            assert character.ai_profile_snapshot is None
            assert character.profile_synced_through_chapter == 0


# --- ⑩ apply_plan 内部忙 → 409 ---------------------------------------------


async def test_apply_returns_conflict_when_apply_plan_reports_busy(harness, monkeypatch):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")

        async def _busy_apply(*, db, project_id, plan, selection=None, user_id=None):
            return {"applied": 0, "fields_written": 0, "stale": [], "busy": True}

        monkeypatch.setattr(character_profile_sync_service, "apply_plan", _busy_apply)

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict.profile_refresh_running"

        detail = await client.get(f"/tasks/{task['id']}")
        assert "applied_at" not in detail.json()["task_result"], "忙时不得写应用痕迹"
        assert "plan" in detail.json()["task_result"], "计划本身保留，可重试"

    async with harness.session_factory() as db:
        character = await db.get(Character, task["task_result"]["plan"]["entities"][0]["id"])
        assert character.personality is None


# --- ⑩b 写锁收口 -----------------------------------------------------------


def _write_lock_recorder(events: list, state: dict, phase: str):
    """记录加/解锁事件，并用 depth 追踪是否发生嵌套（不可重入锁）。"""

    @asynccontextmanager
    async def _recording_lock(user_id):
        state["depth"] += 1
        state["max_depth"] = max(state["max_depth"], state["depth"])
        events.append((phase, "enter", user_id))
        try:
            yield None
        finally:
            state["depth"] -= 1
            events.append((phase, "exit", user_id))

    return _recording_lock


async def test_apply_plan_acquires_db_write_lock_with_and_without_user_id(
    harness, monkeypatch
):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    events: list = []
    state = {"depth": 0, "max_depth": 0}
    monkeypatch.setattr(
        "app.services.character_profile_sync_service.db_write_lock",
        _write_lock_recorder(events, state, "apply_plan"),
    )

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
    plan = task["task_result"]["plan"]

    async with harness.session_factory() as db:
        await character_profile_sync_service.apply_plan(
            db=db, project_id=PROJECT_ID, plan=plan
        )
    assert events == [
        ("apply_plan", "enter", USER_ID),
        ("apply_plan", "exit", USER_ID),
    ], "未传 user_id 时应回查 Project.user_id 并以 USER_ID 加锁并释放"

    events.clear()
    async with harness.session_factory() as db:
        await character_profile_sync_service.apply_plan(
            db=db, project_id=PROJECT_ID, plan=plan, user_id=USER_ID
        )
    assert events == [
        ("apply_plan", "enter", USER_ID),
        ("apply_plan", "exit", USER_ID),
    ], "显式 user_id 时应直接以 USER_ID 加锁并释放"
    assert state["max_depth"] == 1, "写锁不可嵌套"


async def test_apply_endpoint_acquires_db_write_lock_for_plan_and_applied_at(
    harness, monkeypatch
):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")

    events: list = []
    state = {"depth": 0, "max_depth": 0}
    monkeypatch.setattr(
        "app.services.character_profile_sync_service.db_write_lock",
        _write_lock_recorder(events, state, "apply_plan"),
    )
    monkeypatch.setattr(
        "app.api.projects.db_write_lock",
        _write_lock_recorder(events, state, "applied_at"),
    )

    async with harness.client() as client:
        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert resp.status_code == 200, resp.text
        detail = await client.get(f"/tasks/{task['id']}")

    assert events == [
        ("apply_plan", "enter", USER_ID),
        ("apply_plan", "exit", USER_ID),
        ("applied_at", "enter", USER_ID),
        ("applied_at", "exit", USER_ID),
    ], "apply_plan 与 applied_at 回写应各自以 USER_ID 加锁并串行释放"
    assert state["max_depth"] == 1, "两段写锁不得嵌套（锁不可重入）"
    assert "applied_at" in detail.json()["task_result"], "applied_at 应成功落库"


# --- ⑪ estimate 的 mode 受校验 ----------------------------------------------

async def test_estimate_rejects_unknown_mode(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )

    async with harness.client() as client:
        resp = await client.get(
            f"/projects/{PROJECT_ID}/characters/refresh-estimate", params={"mode": "FULL"}
        )

    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["code"].startswith("errors.validation."), body
    assert "candidates" not in body, "不得静默按增量算"


# --- ⑫ 预览未完成时 apply → 409 --------------------------------------------


async def test_apply_on_pending_preview_returns_conflict(harness):
    """预览还在跑：报 409，而不是让用户白跑一次预览的 404。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )

    async with harness.session_factory() as db:
        pending = BackgroundTask(
            user_id=USER_ID,
            project_id=PROJECT_ID,
            task_type="profile_preview",
            status="pending",
            progress=0,
            task_input={"mode": "full", "from_chapter": 1},
        )
        db.add(pending)
        await db.commit()
        pending_id = pending.id

    async with harness.client() as client:
        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": pending_id},
        )

    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "conflict.profile_refresh_running"


# --- ⑬ apply 回报合并的事实条数 --------------------------------------------


async def test_apply_reports_facts_merged(harness):
    quotes = ["占位正文甲。占位正文乙", "占位正文丙。占位正文丁", "占位正文戊。占位正文己"]
    content = "角色甲登场。角色乙登场。" + "。".join(quotes) + "。"
    await _seed(
        harness.session_factory,
        chapters=[(1, content)],
        characters=[{"name": "角色甲"}, {"name": "角色乙"}],
    )
    facts = [
        {
            "field": "personality",
            "claim": f"占位特质{index}",
            "quote": quote,
            "chapter_number": 1,
            "inferred": False,
        }
        for index, quote in enumerate(quotes, start=1)
    ]
    harness.ai.response = {
        "characters": [
            {"name": "角色甲", "profile_facts": facts},
            {"name": "角色乙", "fields": {"personality": "占位乙性格"}, "organizations": []},
        ]
    }

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
        plan = task["task_result"]["plan"]
        entry = next(e for e in plan["entities"] if e["name"] == "角色甲")
        assert len(entry["facts_delta"]) == 3, "预览计划应带 3 条事实"

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["facts_merged"] == 3, "无 facts 的实体不计入"

    async with harness.session_factory() as db:
        character = await db.get(Character, entry["id"])
        assert len(json.loads(character.profile_facts)) == 3


# --- ⑭ selection：按字段应用（API 接线） ------------------------------------


async def _selection_preview(harness, client) -> tuple[dict, str]:
    """两个档案字段都有旧值的计划：返回 (task, entity_id)。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。占位正文甲。")],
        characters=[
            {
                "name": "角色甲",
                "personality": "占位旧性格",
                "background": "占位旧背景",
                "ai_profile_snapshot": json.dumps(
                    {"personality": "占位旧性格", "background": "占位旧背景"},
                    ensure_ascii=False,
                ),
            }
        ],
    )
    harness.ai.response = _fields_payload(
        "角色甲", personality="占位新性格", background="占位新背景"
    )
    task = await _preview(harness, client, mode="full")
    entity_id = task["task_result"]["plan"]["entities"][0]["id"]
    return task, entity_id


async def test_apply_with_selection_writes_only_selected_fields(harness):
    async with harness.client() as client:
        task, entity_id = await _selection_preview(harness, client)

        first = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={
                "preview_task_id": task["id"],
                "selection": [{"entity_id": entity_id, "fields": ["personality"]}],
            },
        )
        assert first.status_code == 200, first.text
        assert first.json() == {
            "applied": 1,
            "fields_written": 1,
            "facts_merged": 0,
            "stale": [],
        }

        # 同一计划再应用另一个字段：第一次部分应用改了快照/更新时间，第二次仍须成功
        second = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={
                "preview_task_id": task["id"],
                "selection": [{"entity_id": entity_id, "fields": ["background"]}],
            },
        )
        assert second.status_code == 200, second.text
        assert second.json() == {
            "applied": 1,
            "fields_written": 1,
            "facts_merged": 0,
            "stale": [],
        }

        detail = await client.get(f"/tasks/{task['id']}")
        assert detail.json()["task_result"]["apply_summary"] == second.json()

        # 不传 selection：回到整单口径（实体级 fingerprint），此处已被部分应用改过
        whole = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert whole.status_code == 200, whole.text
        assert whole.json() == {
            "applied": 0,
            "fields_written": 0,
            "facts_merged": 0,
            "stale": [{"id": entity_id, "name": "角色甲"}],
        }, "旧行为保持：不传 selection 时用实体级 fingerprint 判 stale"

    async with harness.session_factory() as db:
        character = await db.get(Character, entity_id)
        assert character.personality == "占位新性格"
        assert character.background == "占位新背景"
        assert json.loads(character.ai_profile_snapshot) == {
            "personality": "占位新性格",
            "background": "占位新背景",
        }


async def test_apply_empty_selection_writes_nothing(harness):
    async with harness.client() as client:
        task, entity_id = await _selection_preview(harness, client)

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"], "selection": []},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "applied": 0,
            "fields_written": 0,
            "facts_merged": 0,
            "stale": [],
        }, "空列表 = 什么都不写"

        detail = await client.get(f"/tasks/{task['id']}")
        assert detail.json()["task_result"]["apply_summary"] == resp.json()

    async with harness.session_factory() as db:
        character = await db.get(Character, entity_id)
        assert character.personality == "占位旧性格"
        assert character.background == "占位旧背景"
        assert json.loads(character.ai_profile_snapshot) == {
            "personality": "占位旧性格",
            "background": "占位旧背景",
        }


async def test_apply_selection_ignores_unknown_entity_and_field(harness):
    async with harness.client() as client:
        task, entity_id = await _selection_preview(harness, client)

        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={
                "preview_task_id": task["id"],
                "selection": [
                    {"entity_id": "missing-entity", "fields": ["personality"]},
                    {"entity_id": entity_id, "fields": ["unknown_field"]},
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "applied": 0,
            "fields_written": 0,
            "facts_merged": 0,
            "stale": [],
        }, "未知实体/字段一律忽略，不进 stale、不写库"

    async with harness.session_factory() as db:
        character = await db.get(Character, entity_id)
        assert character.personality == "占位旧性格"
        assert character.background == "占位旧背景"
        assert json.loads(character.ai_profile_snapshot) == {
            "personality": "占位旧性格",
            "background": "占位旧背景",
        }


# --- ⑮ refresh-plan/latest：关闭页面后恢复未应用的差异预览 -------------------


def _stored_plan(
    *,
    created_at: str,
    project_signal: dict,
    mode: str = "full",
    from_chapter: int = 1,
    through_chapter: int = 1,
) -> dict:
    """直接落库的计划桩：只保留端点判定需要的字段。"""
    return {
        "plan_version": 1,
        "mode": mode,
        "from_chapter": from_chapter,
        "through_chapter": through_chapter,
        "created_at": created_at,
        "project_signal": project_signal,
        "summary": {
            "add": 1,
            "change": 0,
            "preserved": 0,
            "rejected": 0,
            "same": 0,
            "entities": 1,
            "no_mention": 0,
            "skipped_batches": 0,
        },
        "skipped": [],
        "entities": [
            {
                "id": "e1",
                "name": "占位实体",
                "kind": "character",
                "fingerprint": "fp",
                "fields": [],
                "facts_delta": None,
                "stats": {},
            }
        ],
    }


async def test_latest_plan_returns_null_without_preview(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.client() as client:
        resp = await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        assert resp.status_code == 200, resp.text
        assert resp.json() is None


async def test_latest_plan_prefers_active_task(harness):
    """预览还在跑时先让前端接管轮询，而不是提示「重新估算」。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        db.add(
            BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="running",
                progress=20,
                task_input={"mode": "full", "from_chapter": 3},
            )
        )
        await db.commit()

    async with harness.client() as client:
        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    assert body["status"] == "running"
    assert body["resumable"] is True
    assert body["mode"] == "full"
    assert body["from_chapter"] == 3
    assert body["summary"] is None, "进行中的任务还没有计划"


async def test_latest_plan_marks_fresh_plan_resumable(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    plan = task["task_result"]["plan"]
    assert body["task_id"] == task["id"]
    assert body["status"] == "completed"
    assert body["resumable"] is True
    assert body["applied_at"] is None
    assert body["stale_reason"] is None
    assert body["mode"] == "full"
    assert body["through_chapter"] == 1
    assert body["summary"] == plan["summary"]
    assert "entities" not in body, "轻量端点不得回传计划正文"

    created = datetime.fromisoformat(body["plan_created_at"])
    expires = datetime.fromisoformat(body["expires_at"])
    assert (expires - created).total_seconds() == 3600


async def test_latest_plan_reports_expired_plan(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    created = (_naive_utc_now() - timedelta(hours=2)).isoformat()
    plan = _stored_plan(
        created_at=created,
        project_signal={"chapters_max_updated_at": None, "chapters_with_content": 1},
    )
    async with harness.session_factory() as db:
        db.add(
            BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="completed",
                progress=100,
                task_result={"summary": plan["summary"], "plan_available": True, "plan": plan},
                completed_at=_naive_utc_now() - timedelta(hours=2),
            )
        )
        await db.commit()

    async with harness.client() as client:
        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    assert body["stale_reason"] == "expired"
    assert body["resumable"] is False


async def test_latest_plan_reports_project_changed_after_chapter_edit(harness):
    """预览后正文变动：TTL 内也会失效，必须明确告知「章节已变化」。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
        plan_created = datetime.fromisoformat(task["task_result"]["plan"]["created_at"])

        async with harness.session_factory() as db:
            chapter = (
                await db.execute(select(Chapter).where(Chapter.project_id == PROJECT_ID))
            ).scalars().first()
            chapter.content = f"{chapter.content}补写正文。"
            # 显式推进更新时间：SQLite CURRENT_TIMESTAMP 只有秒级精度，
            # 不显式设置会让「预览后立刻编辑」落在同一秒，测试不稳定。
            chapter.updated_at = plan_created + timedelta(minutes=1)
            await db.commit()

        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    assert body["stale_reason"] == "project_changed"
    assert body["resumable"] is False


async def test_applied_plan_is_not_resumable_and_list_exposes_applied_at(harness):
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。占位正文甲。")],
        characters=[
            {
                "name": "角色甲",
                "personality": "占位旧性格",
                "ai_profile_snapshot": json.dumps(
                    {"personality": "占位旧性格"}, ensure_ascii=False
                ),
            }
        ],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
        applied = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-apply",
            json={"preview_task_id": task["id"]},
        )
        assert applied.status_code == 200, applied.text

        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()
        listed = await client.get("/tasks", params={"project_id": PROJECT_ID})
        item = next(i for i in listed.json()["items"] if i["id"] == task["id"])

    assert body["applied_at"]
    assert body["resumable"] is False
    assert item["task_result"]["applied_at"] == body["applied_at"]
    assert "plan" not in item["task_result"], "列表态仍不得回传完整 plan"


async def test_latest_plan_marks_stalled_active_task_not_resumable(harness):
    """孤儿 pending/running（长时间无进度更新）不能被接管，否则弹窗会永久卡住。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        db.add(
            BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="running",
                progress=20,
                task_input={"mode": "full", "from_chapter": 1},
                updated_at=_naive_utc_now() - timedelta(minutes=20),
            )
        )
        await db.commit()

    async with harness.client() as client:
        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    assert body["status"] == "running"
    assert body["stale_reason"] == "stalled"
    assert body["resumable"] is False


async def test_latest_plan_reports_missing_plan_separately_from_expiry(harness):
    """计划正文缺失不能用「超过 1 小时」解释，必须给出独立原因。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        db.add(
            BackgroundTask(
                user_id=USER_ID,
                project_id=PROJECT_ID,
                task_type="profile_preview",
                status="completed",
                progress=100,
                task_result={"summary": {"add": 1}, "plan_available": True},
                completed_at=_naive_utc_now(),
            )
        )
        await db.commit()

    async with harness.client() as client:
        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    assert body["stale_reason"] == "plan_missing"
    assert body["resumable"] is False
    assert body["plan_created_at"] is None


async def test_latest_plan_falls_back_to_usable_plan_when_active_task_stalled(harness):
    """停摆的孤儿任务不能遮蔽更早那份仍在窗口内的计划。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[{"name": "角色甲"}],
    )
    harness.ai.response = _fields_payload("角色甲", personality="占位新性格")

    async with harness.client() as client:
        task = await _preview(harness, client, mode="full")
        async with harness.session_factory() as db:
            db.add(
                BackgroundTask(
                    user_id=USER_ID,
                    project_id=PROJECT_ID,
                    task_type="profile_preview",
                    status="running",
                    progress=20,
                    task_input={"mode": "full", "from_chapter": 1},
                    updated_at=_naive_utc_now() - timedelta(minutes=20),
                )
            )
            await db.commit()

        body = (
            await client.get(f"/projects/{PROJECT_ID}/characters/refresh-plan/latest")
        ).json()

    assert body["task_id"] == task["id"], "应回退到可恢复的 completed 计划"
    assert body["status"] == "completed"
    assert body["resumable"] is True


def test_profile_plan_summary_counts_preserved_no_snapshot():
    """_profile_plan_summary 精确统计 preserved_no_snapshot，旧格式行不报错且计为 0。"""
    from app.api.projects import _profile_plan_summary

    entities = [
        {
            "id": "c1",
            "fields": [
                {"field": "personality", "action": "preserved", "preserved_reason": "no_snapshot"},
                {"field": "background", "action": "preserved", "preserved_reason": "user_edited"},
                {"field": "appearance", "action": "preserved"},
                {"field": "preferences", "action": "add"},
            ],
        }
    ]
    summary = _profile_plan_summary(entities, no_mention=0, skipped_batches=0)
    assert summary["preserved"] == 3
    assert summary["preserved_no_snapshot"] == 1
    assert summary["add"] == 1


# --- ⑯ issue #375 PR 2：单字段 AI 融合端点 refresh-merge-field ----------------


async def test_merge_field_returns_merged_text_without_mutating_character(harness):
    """正常返回 merged_text，且不修改数据库中的角色字段或快照。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, f"角色甲登场。{QUOTE}。")],
        characters=[
            {
                "name": "角色甲",
                "personality": "占位旧性格",
                "ai_profile_snapshot": json.dumps(
                    {"personality": "占位旧性格"}, ensure_ascii=False
                ),
            }
        ],
    )
    async with harness.session_factory() as db:
        char = (await db.execute(select(Character).where(Character.name == "角色甲"))).scalar_one()
        char_id = char.id

    harness.ai.response = {"merged_text": "  融合后性格描述  "}
    async with harness.client() as client:
        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
            json={
                "entity_id": char_id,
                "field": "personality",
                "old_value": "占位旧性格",
                "new_value": "占位新性格",
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"merged_text": "融合后性格描述"}
    assert len(harness.ai.calls) == 1

    async with harness.session_factory() as db:
        char = await db.get(Character, char_id)
        assert char.personality == "占位旧性格"
        assert json.loads(char.ai_profile_snapshot) == {"personality": "占位旧性格"}


async def test_merge_field_rejects_both_blank_values_with_422(harness):
    """RF3：old_value 与 new_value 同时为空或纯空白时返回 422。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        char_id = (
            await db.execute(select(Character.id).where(Character.name == "角色甲"))
        ).scalar_one()

    async with harness.client() as client:
        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
            json={
                "entity_id": char_id,
                "field": "personality",
                "old_value": "   ",
                "new_value": "",
            },
        )
    assert resp.status_code == 422, resp.text
    assert harness.ai.calls == []


async def test_merge_field_returns_404_for_missing_cross_project_or_other_user(harness):
    """RF3：不存在实体、跨项目实体或跨用户请求均返回 404。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        db.add(Project(id="proj-other", user_id=USER_ID, title="他项目", genre="通用"))
        other_char = Character(project_id="proj-other", name="他项目角色")
        db.add(other_char)
        await db.commit()
        other_char_id = other_char.id
        char_id = (
            await db.execute(select(Character.id).where(Character.name == "角色甲"))
        ).scalar_one()

    async with harness.client() as client:
        missing = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
            json={
                "entity_id": "nonexistent-id",
                "field": "background",
                "old_value": "旧背景",
                "new_value": "新背景",
            },
        )
        assert missing.status_code == 404, missing.text
        assert missing.json()["code"] == "not_found.character"

        cross_proj = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
            json={
                "entity_id": other_char_id,
                "field": "background",
                "old_value": "旧背景",
                "new_value": "新背景",
            },
        )
        assert cross_proj.status_code == 404, cross_proj.text
        assert cross_proj.json()["code"] == "not_found.character"

        other_user = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
            json={
                "entity_id": char_id,
                "field": "background",
                "old_value": "旧背景",
                "new_value": "新背景",
            },
            headers={"x-test-user": OTHER_USER_ID},
        )
        assert other_user.status_code == 404, other_user.text
        assert other_user.json()["code"] == "not_found.project_or_forbidden"


async def test_merge_field_returns_400_for_org_excluded_field(harness):
    """RF3：组织实体请求 personality 或 preferences 返回 400（validation.error）。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, "占位组织登场。")],
        characters=[{"name": "占位组织", "is_organization": True}],
    )
    async with harness.session_factory() as db:
        org_id = (
            await db.execute(select(Character.id).where(Character.name == "占位组织"))
        ).scalar_one()

    async with harness.client() as client:
        for field in ("personality", "preferences"):
            resp = await client.post(
                f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
                json={
                    "entity_id": org_id,
                    "field": field,
                    "old_value": "旧值",
                    "new_value": "新值",
                },
            )
            assert resp.status_code == 400, resp.text
            assert resp.json()["code"] == "validation.error"
    assert harness.ai.calls == []


async def test_merge_field_returns_504_on_timeout(harness):
    """RF3：模型超时返回 504 且 code == 'ai.merge_timeout'。"""
    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        char_id = (
            await db.execute(select(Character.id).where(Character.name == "角色甲"))
        ).scalar_one()

    async def _raise_timeout(*, prompt, **kwargs):
        raise asyncio.TimeoutError("simulated merge timeout")

    harness.ai.call_with_json_retry = _raise_timeout

    async with harness.client() as client:
        resp = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field",
            json={
                "entity_id": char_id,
                "field": "background",
                "old_value": "旧背景",
                "new_value": "新背景",
            },
        )
    assert resp.status_code == 504, resp.text
    body = resp.json()
    assert body["code"] == "ai.merge_timeout"
    assert "AI 融合响应超时" in body["detail"]


async def test_merge_field_rejects_empty_or_invalid_ai_output(harness):
    """RF3：AI 返回空 merged_text、非 dict 或抛 ValueError 返回 502 ai.merge_empty；
    上游 ApiError（如 ai.content_filtered）原样透传不被吞为 502。"""
    from app.core.errors import ApiError

    await _seed(
        harness.session_factory,
        chapters=[(1, "角色甲登场。")],
        characters=[{"name": "角色甲"}],
    )
    async with harness.session_factory() as db:
        char_id = (
            await db.execute(select(Character.id).where(Character.name == "角色甲"))
        ).scalar_one()

    payload = {
        "entity_id": char_id,
        "field": "background",
        "old_value": "旧背景",
        "new_value": "新背景",
    }

    async with harness.client() as client:
        # 1) 空字符串 merged_text
        harness.ai.response = {"merged_text": "   "}
        r1 = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field", json=payload
        )
        assert r1.status_code == 502, r1.text
        assert r1.json()["code"] == "ai.merge_empty"

        # 2) 非 dict 返回
        harness.ai.response = ["unexpected"]
        r2 = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field", json=payload
        )
        assert r2.status_code == 502, r2.text
        assert r2.json()["code"] == "ai.merge_empty"

        # 3) call_with_json_retry 抛 ValueError（空输出/JSON 解析耗尽）
        async def _raise_value_error(*, prompt, **kwargs):
            raise ValueError("JSON 解析失败")

        harness.ai.call_with_json_retry = _raise_value_error
        r3 = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field", json=payload
        )
        assert r3.status_code == 502, r3.text
        assert r3.json()["code"] == "ai.merge_empty"

        # 4) 上游抛 ApiError(ai.content_filtered) 原样透传
        async def _raise_content_filtered(*, prompt, **kwargs):
            raise ApiError(code="ai.content_filtered")

        harness.ai.call_with_json_retry = _raise_content_filtered
        r4 = await client.post(
            f"/projects/{PROJECT_ID}/characters/refresh-merge-field", json=payload
        )
        assert r4.status_code == 400, r4.text
        assert r4.json()["code"] == "ai.content_filtered"
