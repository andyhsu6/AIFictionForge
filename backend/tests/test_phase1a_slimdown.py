"""Phase 1a platform slimdown regression tests."""

from app.schemas.chapter import BatchGenerateRequest, ChapterGenerateRequest
from app.services.prompt_service import PromptService


def test_system_templates_exclude_skills():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert not any(k.startswith("SKILL_") for k in keys)


def test_chapter_requests_ignore_legacy_skill_key():
    req = ChapterGenerateRequest(content_language="zh", skill_key="SKILL_STORY_LONG_WRITE")
    batch_req = BatchGenerateRequest(
        start_chapter_number=1,
        count=1,
        content_language="zh",
        skill_key="SKILL_STORY_LONG_WRITE",
    )
    assert not hasattr(req, "skill_key")
    assert not hasattr(batch_req, "skill_key")


def test_app_imports_cleanly_without_dead_modules():
    import app.main  # noqa: F401
    import app.database  # noqa: F401


def test_system_templates_exclude_inspiration():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert not any(k.startswith("INSPIRATION_") for k in keys)


def test_system_templates_exclude_mcp_client_templates():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert not any(k.startswith("MCP_") for k in keys)


def test_ai_service_has_no_auto_mcp_plumbing():
    import inspect
    from app.services.ai_service import AIService, create_user_ai_service

    assert not hasattr(AIService, "_prepare_mcp_tools")
    assert not hasattr(AIService, "clear_mcp_cache")
    for method_name in ("generate_text", "generate_text_stream", "generate_text_stream_full"):
        sig = inspect.signature(getattr(AIService, method_name))
        assert "auto_mcp" not in sig.parameters
        assert "mcp_max_rounds" not in sig.parameters
    factory_sig = inspect.signature(create_user_ai_service)
    assert "disable_thinking" in factory_sig.parameters


def test_chapter_generate_request_ignores_legacy_enable_mcp():
    req = ChapterGenerateRequest(content_language="zh", enable_mcp=True)
    assert not hasattr(req, "enable_mcp")


def test_legacy_mcp_references_placeholder_still_formats():
    rendered = PromptService.format_prompt("参考：{mcp_references}", mcp_references="")
    assert rendered == "参考："


import pytest


@pytest.mark.anyio
async def test_confirm_legacy_mcp_tool_call_returns_unavailable():
    from types import SimpleNamespace
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.api.project_agent import confirm_tool_call
    from app.core.errors import ApiError
    from app.database import Base
    from app.models.project import Project
    from app.models.project_agent import AgentConversation, AgentToolCall

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with Session() as db:
            project = Project(id="proj-legacy-mcp", user_id="u-legacy", title="测试项目")
            conv = AgentConversation(
                id="conv-legacy-mcp",
                user_id="u-legacy",
                project_id=project.id,
                title="遗留 MCP 会话",
            )
            tc = AgentToolCall(
                id="tc-legacy-mcp",
                conversation_id=conv.id,
                project_id=project.id,
                user_id="u-legacy",
                tool_name="legacy_mcp_search",
                arguments={"q": "test"},
                status="waiting_confirmation",
                preview={"entity_type": "mcp_tool", "label": "遗留 MCP 工具"},
            )
            db.add_all([project, conv, tc])
            await db.commit()

            req = SimpleNamespace(state=SimpleNamespace(user_id="u-legacy"))
            with pytest.raises(ApiError) as exc_info:
                await confirm_tool_call(
                    project_id=project.id,
                    tool_call_id=tc.id,
                    request=req,
                    db=db,
                )
            assert exc_info.value.code == "conflict.agent_tool_unavailable"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_ghost_custom_templates_are_filtered_from_read_and_export():
    from types import SimpleNamespace
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.api.prompt_templates import (
        export_templates,
        get_all_templates,
        get_templates_by_category,
    )
    from app.database import Base
    from app.models.prompt_template import PromptTemplate

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with Session() as db:
            db.add_all(
                [
                    PromptTemplate(
                        user_id="u-ghost",
                        template_key="SKILL_STORY_LONG_WRITE",
                        template_name="旧 Skill 模板",
                        template_content="legacy skill",
                        category="Skill·长篇",
                        is_active=True,
                    ),
                    PromptTemplate(
                        user_id="u-ghost",
                        template_key="INSPIRATION_TITLE_SYSTEM",
                        template_name="旧灵感模板",
                        template_content="legacy inspiration",
                        category="灵感模式",
                        is_active=True,
                    ),
                    PromptTemplate(
                        user_id="u-ghost",
                        template_key="MCP_TOOL_TEST",
                        template_name="旧 MCP 模板",
                        template_content="legacy mcp",
                        category="MCP测试",
                        is_active=True,
                    ),
                ]
            )
            await db.commit()

            req = SimpleNamespace(state=SimpleNamespace(user_id="u-ghost"))
            retired = {"SKILL_STORY_LONG_WRITE", "INSPIRATION_TITLE_SYSTEM", "MCP_TOOL_TEST"}

            all_resp = await get_all_templates(request=req, category=None, is_active=None, db=db)
            assert not ({t.template_key for t in all_resp.templates} & retired)
            assert "Skill·长篇" not in all_resp.categories
            assert "灵感模式" not in all_resp.categories
            assert "MCP测试" not in all_resp.categories

            cat_resp = await get_templates_by_category(request=req, db=db)
            cat_keys = {t.template_key for group in cat_resp for t in group.templates}
            assert not (cat_keys & retired)

            exp_resp = await export_templates(request=req, db=db)
            exp_keys = {t.template_key for t in exp_resp.templates}
            assert not (exp_keys & retired)
    finally:
        await engine.dispose()





