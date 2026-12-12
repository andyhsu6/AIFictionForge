"""Phase 3：提示词管理重构的 schema 与级联清理测试（Task 1）。

覆盖：
1. `prompt_templates.base_content_hash` 列存在；
2. `project_prompt_overlays` 表字段与 `(project_id, scope, sort_order)` 索引；
3. `delete_project_children` 的差异化清理：覆盖导入保留、项目删除清空并计数。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.database import Base
from app.models.project import Project
from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.models.prompt_template import PromptTemplate
from app.services.cascade_cleanup import delete_project_children

USER_ID = "user-phase3-1"
PROJECT_ID = "proj-phase3-1"


@asynccontextmanager
async def _db(tmp_path):
    db_path = tmp_path / "phase3_overlays.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


def test_prompt_template_has_base_content_hash_column():
    assert "base_content_hash" in PromptTemplate.__table__.columns


def test_project_prompt_overlay_table_columns_and_index():
    columns = ProjectPromptOverlay.__table__.columns
    for name in (
        "id",
        "project_id",
        "user_id",
        "scope",
        "title",
        "content",
        "is_active",
        "sort_order",
        "created_at",
        "updated_at",
    ):
        assert name in columns, name

    index_names = {index.name for index in ProjectPromptOverlay.__table__.indexes}
    assert "idx_overlay_project_scope" in index_names


@pytest.mark.anyio
async def test_delete_project_children_respects_overwrite_import(tmp_path):
    async with _db(tmp_path) as db:
        db.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目"))
        for index in range(2):
            db.add(
                ProjectPromptOverlay(
                    project_id=PROJECT_ID,
                    user_id=USER_ID,
                    scope="chapter_generation",
                    title=f"占位规则{index}",
                    content=f"占位内容{index}",
                    is_active=True,
                    sort_order=index,
                )
            )
        await db.commit()

        # 覆盖导入：项目仍存活，项目级规则必须保留且计数为 0
        counts = await delete_project_children(
            db, PROJECT_ID, include_default_styles=False
        )
        await db.commit()
        assert counts["project_prompt_overlays"] == 0
        kept = (
            await db.execute(
                select(func.count())
                .select_from(ProjectPromptOverlay)
                .where(ProjectPromptOverlay.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert kept == 2

        # 项目删除：显式清理全部项目级规则并计数
        counts = await delete_project_children(
            db, PROJECT_ID, include_default_styles=True
        )
        await db.commit()
        assert counts["project_prompt_overlays"] == 2
        left = (
            await db.execute(
                select(func.count())
                .select_from(ProjectPromptOverlay)
                .where(ProjectPromptOverlay.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert left == 0


# ============================ Task 3：CRUD + 注入 ============================

from types import SimpleNamespace

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

import app.models  # noqa: E402,F401
from app.api import project_prompt_overlays as overlays_api
from app.api.chapters import _append_generation_tail_blocks
from app.core.errors import register_exception_handlers
from app.database import get_db
from app.services.language_resolver import LANGUAGE_INSTRUCTIONS
from app.services.partial_rewrite_helpers import build_partial_rewrite_prompt
from app.services.prompt_overlay_service import load_project_overlays_block
from app.services.prompt_service import PromptService

EN_INSTRUCTION = LANGUAGE_INSTRUCTIONS["en"]


class ApiHarness:
    def __init__(self, app, session_factory):
        self.app = app
        self.session_factory = session_factory

    def client(self):
        return AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        )


@pytest.fixture
async def overlay_api(tmp_path):
    db_path = tmp_path / "phase3_overlay_api.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(overlays_api.router, prefix="/api")
    app.dependency_overrides[get_db] = override_get_db

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user_id = request.headers.get("x-test-user", USER_ID)
        return await call_next(request)

    try:
        yield ApiHarness(app, session_factory)
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


async def _seed(session_factory, project_id: str, user_id: str = USER_ID):
    async with session_factory() as db:
        db.add(Project(id=project_id, user_id=user_id, title="占位项目"))
        await db.commit()


@pytest.mark.anyio
async def test_overlay_crud_reorder_and_validation(overlay_api):
    await _seed(overlay_api.session_factory, PROJECT_ID)
    await _seed(overlay_api.session_factory, "proj-phase3-2")
    await _seed(overlay_api.session_factory, "proj-phase3-other", "other-user")

    async with overlay_api.client() as client:
        first = await client.post(
            f"/api/projects/{PROJECT_ID}/prompt-overlays",
            json={
                "scope": "chapter_generation",
                "title": "视角纪律",
                "content": "保持第三人称限知视角",
                "is_active": True,
            },
        )
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["sort_order"] == 0

        second = await client.post(
            f"/api/projects/{PROJECT_ID}/prompt-overlays",
            json={
                "scope": "chapter_generation",
                "title": "节奏",
                "content": "每章至少两个场景转换",
            },
        )
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert second_body["sort_order"] == 1

        other_scope = await client.post(
            f"/api/projects/{PROJECT_ID}/prompt-overlays",
            json={
                "scope": "plot_analysis",
                "title": "审校",
                "content": "检查伏笔回收",
            },
        )
        assert other_scope.status_code == 200

        listing = (await client.get(f"/api/projects/{PROJECT_ID}/prompt-overlays")).json()
        assert len(listing) == 3
        filtered = (
            await client.get(
                f"/api/projects/{PROJECT_ID}/prompt-overlays",
                params={"scope": "plot_analysis"},
            )
        ).json()
        assert len(filtered) == 1

        updated = await client.put(
            f"/api/projects/{PROJECT_ID}/prompt-overlays/{first_body['id']}",
            json={"content": "保持第一人称限知视角", "is_active": False},
        )
        assert updated.status_code == 200
        assert updated.json()["is_active"] is False

        reorder = await client.put(
            f"/api/projects/{PROJECT_ID}/prompt-overlays/reorder",
            json={
                "scope": "chapter_generation",
                "overlay_ids": [second_body["id"], first_body["id"]],
            },
        )
        assert reorder.status_code == 200, reorder.text
        assert [row["sort_order"] for row in reorder.json()] == [0, 1]
        assert [row["id"] for row in reorder.json()] == [
            second_body["id"],
            first_body["id"],
        ]

        blank = await client.post(
            f"/api/projects/{PROJECT_ID}/prompt-overlays",
            json={"scope": "outline", "title": "空", "content": "   "},
        )
        assert blank.status_code == 422

        blank_title = await client.post(
            f"/api/projects/{PROJECT_ID}/prompt-overlays",
            json={"scope": "outline", "title": "   ", "content": "占位内容"},
        )
        assert blank_title.status_code == 422

        too_long = await client.post(
            f"/api/projects/{PROJECT_ID}/prompt-overlays",
            json={"scope": "outline", "title": "长", "content": "字" * 801},
        )
        assert too_long.status_code == 422

        forbidden = await client.get(
            "/api/projects/proj-phase3-other/prompt-overlays"
        )
        assert forbidden.status_code == 404
        assert forbidden.json()["code"] == "not_found.project_or_forbidden"

        cross_project = await client.put(
            f"/api/projects/proj-phase3-2/prompt-overlays/{first_body['id']}",
            json={"content": "越权"},
        )
        assert cross_project.status_code == 404
        assert cross_project.json()["code"] == "not_found.prompt_overlay"

        deleted = await client.delete(
            f"/api/projects/{PROJECT_ID}/prompt-overlays/{first_body['id']}"
        )
        assert deleted.status_code == 200
        assert deleted.json()["success"] is True


def _overlay_block() -> str:
    return PromptService.format_project_overlays_block(
        [SimpleNamespace(title="视角纪律", content="保持第三人称限知视角")]
    )


def test_chapter_generation_tail_places_overlays_after_context_and_before_hard_limits():
    block = _overlay_block()
    result = _append_generation_tail_blocks(
        "HEAD\n<world_context>W</world_context>",
        established_names="ESTABLISHED",
        world_rules="【硬红线】\n严禁越界",
        project_overlays_block=block,
    )
    assert (
        result.index("<world_context")
        < result.index("ESTABLISHED")
        < result.index("<project_overlays")
        < result.index("<hard_limits")
    )


def test_partial_rewrite_prompt_injects_overlays_before_language():
    block = _overlay_block()
    result = build_partial_rewrite_prompt(
        template=PromptService.PARTIAL_REGENERATE,
        context_before="前文",
        selected_text="原文",
        context_after="后文",
        user_instructions="改写",
        length_requirement="相近",
        world_rules="【硬红线】\n严禁越界",
        content_language="en",
        project_overlays_block=block,
    )
    assert result.index("<project_overlays") < result.index(EN_INSTRUCTION)
    assert result.index("<project_overlays") < result.index("<hard_limits")


@pytest.mark.anyio
async def test_chapter_regeneration_prompt_injects_overlays_before_language():
    block = _overlay_block()
    result = await PromptService.get_chapter_regeneration_prompt(
        chapter_number=1,
        title="占位标题",
        word_count=10,
        content="占位正文",
        modification_instructions="改写",
        project_context={},
        style_content="",
        target_word_count=100,
        content_language="en",
        project_overlays_block=block,
    )
    assert result.index("<project_overlays") < result.index(EN_INSTRUCTION)


def test_structured_templates_inject_overlays_before_output_block():
    block = _overlay_block()
    for key in ("OUTLINE_CREATE", "OUTLINE_EXPAND_SINGLE", "PLOT_ANALYSIS"):
        info = PromptService.get_system_template_info(key)
        kwargs = {name: "占位" for name in info["parameters"]}
        rendered = PromptService.format_prompt(
            info["content"],
            content_language="en",
            project_overlays_block=block,
            overlays_before_marker="<output",
            **kwargs,
        )
        assert rendered.index("<project_overlays") < rendered.index("<output"), key
        assert rendered.index("<output") < rendered.index(EN_INSTRUCTION), key


def test_empty_overlays_do_not_change_prompt_and_marker_falls_back_to_tail():
    info = PromptService.get_system_template_info("CHAPTER_GENERATION")
    kwargs = {name: "占位" for name in info["parameters"]}
    baseline = PromptService.format_prompt(info["content"], **kwargs)
    with_empty = PromptService.format_prompt(
        info["content"], project_overlays_block="", **kwargs
    )
    assert baseline == with_empty
    assert "<project_overlays" not in baseline

    block = _overlay_block()
    fallback = PromptService.inject_project_overlays(
        "plain prompt", block, before_marker="<not-present"
    )
    assert fallback.endswith("</project_overlays>")


@pytest.mark.anyio
async def test_inactive_overlays_do_not_pollute_prompt(overlay_api):
    await _seed(overlay_api.session_factory, PROJECT_ID)
    async with overlay_api.session_factory() as db:
        db.add(
            ProjectPromptOverlay(
                project_id=PROJECT_ID,
                user_id=USER_ID,
                scope="chapter_generation",
                title="停用规则",
                content="不应出现",
                is_active=False,
                sort_order=0,
            )
        )
        await db.commit()
        assert await load_project_overlays_block(db, PROJECT_ID, "chapter_generation") == ""
