"""Phase 1b 回归守卫：后端 Careers（职业体系）模块已整块退役。

本文件钉死两条最小契约：
1. `Character` ORM 模型不再声明 `main_career_id` / `main_career_stage` / `sub_careers`
   三个遗留职业列（物理列仍保留在本地 SQLite 中以保持非破坏性，但不再映射）；
2. `CharacterCreate` / `CharacterUpdate` 静默忽略旧版前端或旧导出 JSON 传入的
   遗留职业字段，而不是抛出 422 校验错误。
"""

from app.models.character import Character
from app.schemas.character import CharacterCreate, CharacterUpdate


def test_character_model_has_no_career_columns():
    cols = set(Character.__table__.columns.keys())
    assert "main_career_id" not in cols
    assert "main_career_stage" not in cols
    assert "sub_careers" not in cols


def test_character_schemas_ignore_legacy_career_fields():
    create_req = CharacterCreate(
        project_id="p1",
        name="角色甲",
        main_career_id="legacy-id",
        main_career_stage=3,
        sub_careers="[]",
    )
    update_req = CharacterUpdate(
        name="角色甲",
        main_career_id="legacy-id",
        main_career_stage=3,
        sub_careers="[]",
    )
    assert not hasattr(create_req, "main_career_id")
    assert not hasattr(update_req, "main_career_id")


from app.schemas.book_import import BookImportApplyRequest, ProjectSuggestion
from app.schemas.import_export import ExportOptions, ProjectExportData


def test_import_export_schemas_ignore_legacy_career_fields():
    opts = ExportOptions(include_careers=True)
    assert not hasattr(opts, "include_careers")
    assert "careers" not in ProjectExportData.model_fields
    assert "character_careers" not in ProjectExportData.model_fields

    legacy_payload = {
        "version": "1.0.0",
        "export_time": "2026-01-01T00:00:00",
        "project": {"title": "测试项目", "description": "desc"},
        "careers": [{"name": "旧职业", "type": "main", "max_stage": 5}],
        "character_careers": [{"character_name": "角色甲", "career_name": "旧职业", "career_type": "main"}],
        "characters": [{"name": "角色甲", "main_career_id": "old-id", "main_career_stage": 2, "sub_careers": "[]"}],
    }
    parsed = ProjectExportData.model_validate(legacy_payload)
    assert parsed.project["title"] == "测试项目"
    assert len(parsed.characters) == 1
    assert not hasattr(parsed.characters[0], "main_career_id")


def test_book_import_apply_request_ignores_legacy_career_system_mode():
    req = BookImportApplyRequest(
        project_suggestion=ProjectSuggestion(title="测试项目"),
        chapters=[],
        career_system_mode="auto",
    )
    assert not hasattr(req, "career_system_mode")


from app.services.prompt_service import PromptService


def test_prompt_templates_exclude_career_system_and_sections():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert "CAREER_SYSTEM_GENERATION" not in keys
    assert not hasattr(PromptService, "CAREER_SYSTEM_GENERATION")
    assert not hasattr(PromptService, "strip_empty_career_section")
    for key in (
        "CHAPTER_GENERATION_ONE_TO_MANY",
        "CHAPTER_GENERATION_ONE_TO_MANY_NEXT",
        "CHAPTER_GENERATION_ONE_TO_ONE",
        "CHAPTER_GENERATION_ONE_TO_ONE_NEXT",
    ):
        tpl = getattr(PromptService, key)
        assert "{chapter_careers}" not in tpl
        assert "<careers" not in tpl
    assert "career_changes" not in PromptService.PLOT_ANALYSIS
    assert "career_info" not in PromptService.SINGLE_CHARACTER_GENERATION
    assert "career_info" not in PromptService.AUTO_CHARACTER_GENERATION


def test_format_prompt_tolerates_legacy_chapter_careers_placeholder():
    rendered = PromptService.format_prompt("角色：{characters_info}\n{chapter_careers}", characters_info="甲")
    assert rendered == "角色：甲\n"


from app.services.project_agent_tools import build_tool_catalog


def test_tool_catalog_excludes_career_tools():
    names = {t.name for t in build_tool_catalog("mcp_local")}
    for removed in ("list_careers", "get_career_detail", "get_character_careers", "manage_career"):
        assert removed not in names
    assert len(names) == 46


import pytest


@pytest.mark.anyio
async def test_confirm_legacy_manage_career_tool_call_returns_unavailable():
    """历史会话里遗留的 manage_career 待确认调用必须给出明确的「已下架」提示。"""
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
            project = Project(id="proj-legacy-career", user_id="u-career", title="测试项目")
            conv = AgentConversation(
                id="conv-legacy-career",
                user_id="u-career",
                project_id=project.id,
                title="遗留职业会话",
            )
            tc = AgentToolCall(
                id="tc-legacy-career",
                conversation_id=conv.id,
                project_id=project.id,
                user_id="u-career",
                tool_name="manage_career",
                arguments={"action": "update", "career_id": "c1"},
                status="waiting_confirmation",
                preview={"entity_type": "career", "label": "旧职业"},
            )
            db.add_all([project, conv, tc])
            await db.commit()

            req = SimpleNamespace(state=SimpleNamespace(user_id="u-career"))
            with pytest.raises(ApiError) as exc_info:
                await confirm_tool_call(
                    project_id=project.id,
                    tool_call_id=tc.id,
                    request=req,
                    db=db,
                )
            assert exc_info.value.code == "conflict.agent_tool_unavailable"
            assert exc_info.value.detail == "职业体系功能已下架"
    finally:
        await engine.dispose()
