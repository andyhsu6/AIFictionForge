"""ToolProfile 分层与已删工具隔离回归测试。"""
import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.project import Project
from app.services.project_agent_tools import (
    ProjectAgentToolRegistry,
    WEB_ADVISOR_HIDDEN_TOOLS,
)

EXPECTED_HIDDEN_TOOLS = {
    "manage_chapter",
    "start_project_task",
    "manage_writing_style",
    "manage_background_task",
    "repair_project_consistency",
    "import_outlines_json",
    "import_characters_json",
    "manage_story_memories",
    "manage_project_cover",
}
REMOVED_TOOLS = {"propose_plan", "replace_chapter_text"}


@pytest.fixture
async def db_session():
    db_path = f"/tmp/test_tool_profile_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()
    if os.path.exists(db_path):
        os.remove(db_path)


def _sample_project() -> Project:
    return Project(id="proj-profile-1", user_id="u-test", title="测试项目")


@pytest.mark.anyio
async def test_default_profile_is_full_and_excludes_removed_tools(db_session):
    registry = ProjectAgentToolRegistry(_sample_project(), db_session)
    names = {item["function"]["name"] for item in registry.definitions()}

    assert registry.profile == "full"
    assert WEB_ADVISOR_HIDDEN_TOOLS == EXPECTED_HIDDEN_TOOLS
    assert len(names) == 52
    assert EXPECTED_HIDDEN_TOOLS <= names
    assert REMOVED_TOOLS.isdisjoint(names)
    for removed in REMOVED_TOOLS:
        with pytest.raises(ValueError):
            registry.get(removed)


@pytest.mark.anyio
async def test_web_advisor_profile_hides_operational_writes_and_manage_chapter(db_session):
    registry = ProjectAgentToolRegistry(
        _sample_project(), db_session, profile="web_advisor"
    )
    names = {item["function"]["name"] for item in registry.definitions()}

    assert registry.profile == "web_advisor"
    assert len(names) == 43
    assert EXPECTED_HIDDEN_TOOLS.isdisjoint(names)
    assert REMOVED_TOOLS.isdisjoint(names)
    for blocked in EXPECTED_HIDDEN_TOOLS | REMOVED_TOOLS:
        with pytest.raises(ValueError):
            registry.get(blocked)


@pytest.mark.anyio
async def test_invalid_profile_raises_value_error(db_session):
    with pytest.raises(ValueError):
        ProjectAgentToolRegistry(_sample_project(), db_session, profile="unknown")  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_web_advisor_rejects_hidden_and_removed_tools_in_preview_and_execute(db_session):
    registry = ProjectAgentToolRegistry(
        _sample_project(), db_session, profile="web_advisor"
    )
    for blocked in ("manage_chapter", "start_project_task", "propose_plan", "replace_chapter_text"):
        with pytest.raises(ValueError):
            await registry.preview(blocked, {})
        with pytest.raises(ValueError):
            await registry.execute(blocked, {})


def test_agent_chat_request_ignores_legacy_plan_mode_and_keeps_auto_approve():
    from app.schemas.project_agent import AgentChatRequest

    req = AgentChatRequest(message="查一下大纲", plan_mode=True)  # type: ignore[call-arg]
    assert req.auto_approve is False
    assert not hasattr(req, "plan_mode")


@pytest.mark.anyio
async def test_project_agent_service_defaults_to_web_advisor_profile(db_session):
    from app.services.project_agent_service import ProjectAgentService, SYSTEM_PROMPT

    service = ProjectAgentService(
        db=db_session,
        ai_service=None,  # type: ignore[arg-type]
        project=_sample_project(),
        user_id="u-test",
    )
    assert service.tool_profile == "web_advisor"
    assert service.registry.profile == "web_advisor"
    assert len(service.registry.definitions()) == 43
    assert "propose_plan" not in SYSTEM_PROMPT
    assert "plan_mode" not in SYSTEM_PROMPT
    assert "随身责编" in SYSTEM_PROMPT

    full_service = ProjectAgentService(
        db=db_session,
        ai_service=None,  # type: ignore[arg-type]
        project=_sample_project(),
        user_id="u-test",
        tool_profile="full",
    )
    assert full_service.registry.profile == "full"
    assert len(full_service.registry.definitions()) == 52


def test_agent_plan_config_and_error_codes_removed():
    from app.config import settings
    from app.core.errors import ERROR_REGISTRY

    removed_config_keys = (
        "agent_plan_max_steps",
        "agent_plan_wall_clock_seconds",
        "agent_plan_step_poll_timeout_seconds",
        "agent_plan_poll_interval_seconds",
        "agent_plan_step_grace_seconds",
        "agent_plan_status_message_max_chars",
        "agent_plan_summary_max_chars",
        "agent_plan_running_guardrail_enabled",
        "agent_plan_round_budget",
    )
    for key in removed_config_keys:
        assert not hasattr(settings, key), f"Config key {key} should be removed"

    removed_error_codes = (
        "conflict.agent_plan_running",
        "internal.agent_plan_not_available",
        "internal.agent_plan_step_failed",
        "not_found.agent_plan",
        "validation.agent_plan_invalid",
        "validation.agent_plan_step_selection",
    )
    for code in removed_error_codes:
        assert code not in ERROR_REGISTRY, f"Error code {code} should be removed"

    assert "progress.agent_plan_interrupted" in ERROR_REGISTRY
