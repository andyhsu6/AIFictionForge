"""章节审校真实入口联调单测（临时文件 SQLite，测试后清理）。

覆盖：
1. ``_append_world_context`` / ``_append_hard_limits_tail`` 防照抄近因提醒；
2. ``memories.py`` ``analyze_chapter()`` 新增参数（伏笔章号、角色、世界观、前文、题材）；
3. ``chapters.py`` ``_analyze_chapter_background_impl()`` 新增参数；
4. ``chapters.py`` ``regenerate_chapter_stream()`` 重写链路规则与前情注入。

脱敏约束：所有样本仅使用虚构/中性代称，不含任何真实书目、角色或原文。
"""
import os
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.database as app_database
from app.database import Base
from app.models.analysis_task import AnalysisTask
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.memory import StoryMemory
from app.models.project import Project
from app.models.settings import Settings
from app.schemas.regeneration import ChapterRegenerateRequest
from app.api import chapters as chapters_api
from app.api import memories as memories_api
from app.services.chapter_regenerator import ChapterRegenerator
from app.services.foreshadow_service import foreshadow_service
from app.services.memory_service import memory_service
from app.services.plot_analyzer import PlotAnalyzer


CANNED_ANALYSIS = {
    "plot_stage": "发展",
    "conflict": {"level": 5, "types": ["人与人"]},
    "emotional_arc": {"primary_emotion": "紧张", "intensity": 5},
    "hooks": [],
    "foreshadows": [],
    "plot_points": [],
    "character_states": [],
    "organization_states": [],
    "scenes": [],
    "pacing": "moderate",
    "dialogue_ratio": 0.4,
    "description_ratio": 0.3,
    "scores": {"overall": 8, "pacing": 8, "engagement": 7, "coherence": 8},
    "suggestions": [],
    "editorial_issues": [],
}


@pytest.fixture
async def db_env():
    """临时文件 SQLite（避免 in-memory 多连接问题），测试后清理。"""
    db_path = f"/tmp/test_chapter_audit_entrypoints_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    session = Session()
    try:
        yield SimpleNamespace(
            engine=engine, Session=Session, session=session, path=db_path
        )
    finally:
        await session.close()
        await engine.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)


def _make_request(user_id: str):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id))


# ---------------------------------------------------------------------------
# 1. 近因尾块防照抄提醒
# ---------------------------------------------------------------------------


def test_append_world_context_keeps_guardrails_and_anchor():
    prompt = chapters_api._append_world_context("BASE-PROMPT", "世界规则与力量体系内容")
    assert prompt.startswith("BASE-PROMPT")
    assert '<world_rules priority="P0">' in prompt
    assert "隐性护栏" in prompt
    assert "原句照抄" in prompt
    assert "严禁" in prompt
    # 未提供上下文时严格原样返回
    assert chapters_api._append_world_context("BASE-PROMPT", None) == "BASE-PROMPT"


def test_append_hard_limits_tail_keeps_guardrails_and_anchor():
    prompt = chapters_api._append_hard_limits_tail("BASE-PROMPT", "【硬红线】力量上限")
    assert prompt.startswith("BASE-PROMPT")
    assert '<hard_limits priority="P0">' in prompt
    assert "【世界规则硬红线 - 严禁突破】" in prompt
    assert "隐性护栏" in prompt
    assert "原句照抄" in prompt
    assert chapters_api._append_hard_limits_tail("BASE-PROMPT", "  ") == "BASE-PROMPT"


# ---------------------------------------------------------------------------
# 2. memories.analyze_chapter 参数补齐
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_memories_analyze_chapter_passes_new_context(db_env, monkeypatch):
    db = db_env.session
    user_id = "user-mem"
    project_id = "proj-mem"

    project = Project(
        id=project_id,
        user_id=user_id,
        title="测试项目",
        genre="武侠",
        world_rules="【硬红线】严禁跨题材词。",
    )
    chapter_1 = Chapter(
        id="chap-mem-1",
        project_id=project_id,
        chapter_number=1,
        title="第一章",
        content="第一章正文甲某登场。",
        word_count=10,
    )
    chapter_2 = Chapter(
        id="chap-mem-2",
        project_id=project_id,
        chapter_number=2,
        title="第二章",
        content="第二章正文乙某出场。",
        word_count=10,
    )
    character = Character(id="char-mem", project_id=project_id, name="甲某")
    settings = Settings(
        id="set-mem",
        user_id=user_id,
        api_provider="openai",
        api_key="test-key",
        api_base_url="http://example.invalid/v1",
        llm_model="test-model",
    )
    memory = StoryMemory(
        id="mem-mem-1",
        project_id=project_id,
        chapter_id="chap-mem-1",
        memory_type="chapter_summary",
        content="第一章摘要：甲某遇见乙某。",
        story_timeline=1,
    )
    db.add_all([project, chapter_1, chapter_2, character, settings, memory])
    await db.commit()

    recorded = {}

    async def fake_get_planted(**kwargs):
        recorded["foreshadows"] = kwargs
        return []

    async def fake_analyze(self, **kwargs):
        recorded["analyze"] = kwargs
        return dict(CANNED_ANALYSIS)

    async def noop(**kwargs):
        return None

    monkeypatch.setattr(
        foreshadow_service, "get_planted_foreshadows_for_analysis", fake_get_planted
    )
    monkeypatch.setattr(PlotAnalyzer, "analyze_chapter", fake_analyze)
    monkeypatch.setattr(
        memories_api,
        "create_user_ai_service",
        lambda **kwargs: SimpleNamespace(user_id=kwargs.get("user_id")),
    )
    monkeypatch.setattr(memory_service, "delete_chapter_memories", noop)
    monkeypatch.setattr(memory_service, "add_memory", noop)

    response = await memories_api.analyze_chapter(
        project_id=project_id,
        chapter_id="chap-mem-2",
        request=_make_request(user_id),
        db=db,
    )

    assert response["success"] is True
    assert recorded["foreshadows"]["current_chapter_number"] == 2

    analyze_kwargs = recorded["analyze"]
    assert analyze_kwargs["user_id"] == user_id
    assert analyze_kwargs["db"] is db
    assert analyze_kwargs["genre"] == "武侠"
    assert "甲某" in analyze_kwargs["characters_info"]
    assert "严禁跨题材词" in analyze_kwargs["world_context"]
    assert "第一章摘要" in analyze_kwargs["previous_context"]


# ---------------------------------------------------------------------------
# 3. chapters._analyze_chapter_background_impl 参数补齐
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_analyze_chapter_background_impl_passes_new_context(db_env, monkeypatch):
    db = db_env.session
    user_id = "user-bg"
    project_id = "proj-bg"

    project = Project(
        id=project_id,
        user_id=user_id,
        title="测试项目",
        genre="武侠",
        world_rules="【硬红线】严禁跨题材词。",
    )
    chapter_1 = Chapter(
        id="chap-bg-1",
        project_id=project_id,
        chapter_number=1,
        title="第一章",
        content="第一章正文甲某登场。",
        word_count=10,
    )
    chapter_2 = Chapter(
        id="chap-bg-2",
        project_id=project_id,
        chapter_number=2,
        title="第二章",
        content="第二章正文乙某出场。",
        word_count=10,
    )
    character = Character(id="char-bg", project_id=project_id, name="甲某")
    task = AnalysisTask(
        id="task-bg",
        chapter_id="chap-bg-2",
        user_id=user_id,
        project_id=project_id,
        status="pending",
    )
    db.add_all([project, chapter_1, chapter_2, character, task])
    await db.commit()

    recorded = {}

    async def fake_get_engine(target_user_id):
        return db_env.engine

    async def fake_get_planted(**kwargs):
        recorded["foreshadows"] = kwargs
        return []

    async def fake_clean(**kwargs):
        return {"cleaned_count": 0}

    async def fake_batch(**kwargs):
        return len(kwargs.get("memories", []))

    async def fake_analyze(self, **kwargs):
        recorded["analyze"] = kwargs
        return dict(CANNED_ANALYSIS)

    # 被测函数内部 ``from app.database import get_engine`` 与模块级引用均需替换
    monkeypatch.setattr(app_database, "get_engine", fake_get_engine)
    monkeypatch.setattr(chapters_api, "get_engine", fake_get_engine)
    monkeypatch.setattr(
        foreshadow_service, "get_planted_foreshadows_for_analysis", fake_get_planted
    )
    monkeypatch.setattr(
        foreshadow_service,
        "clean_chapter_analysis_foreshadows",
        fake_clean,
    )
    monkeypatch.setattr(memory_service, "batch_add_memories", fake_batch)
    monkeypatch.setattr(PlotAnalyzer, "analyze_chapter", fake_analyze)

    ok = await chapters_api._analyze_chapter_background_impl(
        chapter_id="chap-bg-2",
        user_id=user_id,
        project_id=project_id,
        task_id="task-bg",
        ai_service=object(),
    )

    assert ok is True
    analyze_kwargs = recorded["analyze"]
    assert analyze_kwargs["user_id"] == user_id
    assert analyze_kwargs["db"] is not None
    assert analyze_kwargs["genre"] == "武侠"
    assert "严禁跨题材词" in analyze_kwargs["world_context"]
    assert "第一章正文" in analyze_kwargs["previous_context"]

    # 任务终态应被独立事务写入 completed
    refreshed = (
        await db.execute(select(AnalysisTask).where(AnalysisTask.id == "task-bg"))
    ).scalar_one()
    await db.refresh(refreshed)
    assert refreshed.status == "completed"


# ---------------------------------------------------------------------------
# 4. chapters.regenerate_chapter_stream 重写链路注入
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_regenerate_chapter_stream_injects_rules_and_previous_context(
    db_env, monkeypatch
):
    db = db_env.session
    user_id = "user-regen"
    project_id = "proj-regen"

    project = Project(
        id=project_id,
        user_id=user_id,
        title="测试项目",
        genre="武侠",
        world_rules="【硬红线】严禁跨题材词。",
    )
    chapter_1 = Chapter(
        id="chap-regen-1",
        project_id=project_id,
        chapter_number=1,
        title="第一章",
        content="第一章正文甲某登场。",
        word_count=10,
    )
    chapter_2 = Chapter(
        id="chap-regen-2",
        project_id=project_id,
        chapter_number=2,
        title="第二章",
        content="第二章正文需要重写。",
        word_count=12,
    )
    db.add_all([project, chapter_1, chapter_2])
    await db.commit()

    async def fake_get_db(request):
        async with db_env.Session() as session:
            yield session

    monkeypatch.setattr(chapters_api, "get_db", fake_get_db)
    # 依赖注入点（实际显式传入 user_ai_service，这里仅满足链路可替换性）
    monkeypatch.setattr(chapters_api, "get_user_ai_service", lambda *a, **k: object())

    captured = {}

    async def fake_regenerate(self, **kwargs):
        captured["project_context"] = kwargs.get("project_context")
        yield {"type": "chunk", "content": "改写后的章节正文"}

    monkeypatch.setattr(
        ChapterRegenerator, "regenerate_with_feedback", fake_regenerate
    )

    regenerate_request = ChapterRegenerateRequest(
        modification_source="custom",
        custom_instructions="请优化节奏",
        target_word_count=1000,
    )

    response = await chapters_api.regenerate_chapter_stream(
        chapter_id="chap-regen-2",
        request=_make_request(user_id),
        regenerate_request=regenerate_request,
        background_tasks=None,
        db=db,
        user_ai_service=object(),
    )

    # 消费 SSE 流，触发实际重写调用
    chunks = []
    async for piece in response.body_iterator:
        chunks.append(piece)
    assert chunks, "重写链路应产出 SSE 事件"

    project_context = captured["project_context"]
    assert "严禁跨题材词" in project_context["world_rules"]
    # 前文摘要不再是空串，且包含第 1 章内容
    assert project_context["previous_context"]
    assert "第一章正文" in project_context["previous_context"]
