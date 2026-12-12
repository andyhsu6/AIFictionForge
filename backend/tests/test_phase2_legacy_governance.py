"""Phase 2：遗留模板治理与"大纲自动建实体"默认关闭（显式 opt-in）。

刻意不 import app.api.outlines / app.api.wizard_stream：两者模块级 import
memory_service（会加载 ONNX embedding 模型），导入它们会让本文件无法进入 CI 子集。
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.character import Character
from app.models.project import Project
from app.services.auto_entity_policy import auto_create_missing_entities_enabled
from app.services.prompt_service import PromptService


def test_dead_legacy_templates_removed_and_total_within_target():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    for removed in (
        "BOOK_IMPORT_STYLE_PROFILE",
        "AUTO_CHARACTER_ANALYSIS",
        "AUTO_ORGANIZATION_ANALYSIS",
    ):
        assert removed not in keys
        assert not hasattr(PromptService, removed)
    assert len(keys) == 22
    assert "BOOK_IMPORT_STYLE_PROFILE_V2" in keys
    assert "BOOK_IMPORT_STYLE_PROFILE_BATCH" in keys


def test_mcp_references_removed_from_system_templates_but_tolerated_in_legacy():
    for key in (
        "OUTLINE_CREATE",
        "OUTLINE_CONTINUE",
        "AUTO_CHARACTER_GENERATION",
        "AUTO_ORGANIZATION_GENERATION",
    ):
        template = getattr(PromptService, key)
        assert "{mcp_references}" not in template
        assert "<mcp_context" not in template, "整块删除，残留空标签同样算失败"
        info = PromptService.get_system_template_info(key)
        assert "mcp_references" not in info["parameters"]
    # 旧库自定义模板里仍可能出现该占位符：必须补空串而不是 KeyError
    assert PromptService.format_prompt("历史模板：{mcp_references}OK") == "历史模板：OK"


def test_auto_create_missing_entities_defaults_off_and_is_opt_in():
    assert auto_create_missing_entities_enabled({}) is False
    assert auto_create_missing_entities_enabled({"auto_create_missing_entities": None}) is False
    assert auto_create_missing_entities_enabled({"auto_create_missing_entities": False}) is False
    assert auto_create_missing_entities_enabled({"auto_create_missing_entities": True}) is True
    assert auto_create_missing_entities_enabled({"auto_create_missing_entities": "true"}) is True


@pytest.mark.anyio
async def test_detect_missing_characters_is_read_only():
    """只读检测：返回候选名且不写入 characters。"""
    from app.services.auto_character_service import AutoCharacterService

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            session.add(Project(id="p-1", user_id="u-1", title="占位项目", outline_mode="one-to-many"))
            session.add(Character(id="c1", project_id="p-1", name="已建档角色", role_type="supporting"))
            await session.commit()

            service = AutoCharacterService(ai_service=None)
            names = await service.detect_missing_characters(
                project_id="p-1",
                outline_data_list=[
                    {
                        "title": "第一节",
                        "summary": "占位摘要",
                        "characters": [
                            {"name": "已建档角色", "type": "character"},
                            {"name": "未建档角色", "type": "character"},
                            {"name": "某组织", "type": "organization"},
                        ],
                    }
                ],
                db=session,
            )
            assert names == ["未建档角色"]
            count = (await session.execute(select(func.count()).select_from(Character))).scalar_one()
            assert count == 1, "只读检测不得写入新角色"
    finally:
        await engine.dispose()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_collect_outline_entity_names_separates_roles_and_organizations():
    from app.services.outline_entity_extraction import collect_outline_entity_names

    data = [
        {
            "title": "第一节",
            "summary": "占位摘要",
            "characters": [
                {"name": "角色甲", "type": "character"},
                {"name": "组织甲", "type": "organization"},
                {"name": "角色乙"},
                "旧格式角色",
            ],
        }
    ]
    chars, char_ctx = collect_outline_entity_names(data, entity_type="character")
    assert chars == {"角色甲", "角色乙", "旧格式角色"}
    assert "占位摘要" in char_ctx["角色甲"][0]

    orgs, _ = collect_outline_entity_names(data, entity_type="organization")
    assert orgs == {"组织甲"}


@pytest.mark.anyio
async def test_opt_in_auto_create_still_writes_characters(monkeypatch):
    """显式 opt-in 时仍沿用原有自动创建行为（保证门控不是把功能改坏）。"""
    from app.services.auto_character_service import AutoCharacterService

    async def _fake_details(self, *, spec, project, existing_characters, db, user_id=None):
        return {"name": spec["name"], "role_type": "supporting"}

    monkeypatch.setattr(AutoCharacterService, "_generate_character_details", _fake_details)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            session.add(Project(id="p-2", user_id="u-2", title="占位项目", outline_mode="one-to-many"))
            await session.commit()

            service = AutoCharacterService(ai_service=None)
            result = await service.check_and_create_missing_characters(
                project_id="p-2",
                outline_data_list=[
                    {"title": "第一节", "summary": "占位", "characters": [{"name": "新角色", "type": "character"}]}
                ],
                db=session,
            )
            assert result["created_count"] == 1
            names = (await session.execute(select(Character.name))).scalars().all()
            assert names == ["新角色"]
    finally:
        await engine.dispose()
