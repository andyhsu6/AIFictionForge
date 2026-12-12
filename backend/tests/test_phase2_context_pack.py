"""Phase 2：统一项目上下文组装器（ProjectContextPack）与大纲展开世界规则接线。"""
from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import CharacterRelationship
from app.services.chapter_context_service import OneToManyContext, OneToOneContext
from app.services.context_pack_types import ProjectContextPack
from app.services.project_context_pack import ProjectContextPackBuilder
from app.services.prompt_service import PromptService

PROJECT_ID = "p-pack"
USER_ID = "u-pack"


def test_context_pack_blocks_include_reference_knowledge_only_when_present():
    empty_pack = ProjectContextPack(world_summary="时代：明代", characters_summary="甲")
    assert all(b.key != "reference_knowledge" for b in empty_pack.blocks())

    rich_pack = ProjectContextPack(
        world_summary="时代：明代",
        characters_summary="甲",
        reference_knowledge="外部卡片：卫所制度",
    )
    keys = [b.key for b in rich_pack.blocks()]
    assert "reference_knowledge" in keys
    rk_block = next(b for b in rich_pack.blocks() if b.key == "reference_knowledge")
    assert rk_block.char_count == len("外部卡片：卫所制度")
    assert rich_pack.total_chars() == sum(b.char_count for b in rich_pack.blocks())


def test_blank_blocks_are_skipped():
    pack = ProjectContextPack(world_summary="  ", characters_summary="", reference_knowledge="\n")
    assert pack.blocks() == []
    assert pack.total_chars() == 0


def test_chapter_contexts_export_to_project_context_pack():
    ctx_1n = OneToManyContext(
        world_context="世界A",
        chapter_characters="角色A",
        reference_knowledge="卡片A",
    )
    pack = ctx_1n.to_context_pack()
    assert pack.reference_knowledge == "卡片A"
    assert ctx_1n.get_total_context_length() >= len("卡片A")

    ctx_11 = OneToOneContext(world_context="世界B", chapter_characters="角色B")
    # 字段是 Optional[str] = None，导出时归一为空串
    assert ctx_11.to_context_pack().reference_knowledge == ""


def test_outline_expand_template_carries_world_rules_with_preview_fallback():
    info = PromptService.get_system_template_info("OUTLINE_EXPAND_SINGLE")
    kwargs = {name: "占位" for name in info["parameters"]}
    # 预览只传注册参数时也必须能渲染（新增占位符兜底为"未设定"）
    rendered = PromptService.format_prompt(PromptService.OUTLINE_EXPAND_SINGLE, **kwargs)
    assert "世界规则：未设定" in rendered

    rendered_with_rules = PromptService.format_prompt(
        PromptService.OUTLINE_EXPAND_SINGLE, project_world_rules="规则甲", **kwargs
    )
    assert "世界规则：规则甲" in rendered_with_rules


def _run(scenario) -> None:
    async def wrapper() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(bind=engine, expire_on_commit=False)
            async with factory() as session:
                await scenario(session)
        finally:
            await engine.dispose()

    asyncio.run(wrapper())


def test_build_characters_block_includes_active_relationships_only():
    async def scenario(session):
        session.add(
            Project(
                id=PROJECT_ID,
                user_id=USER_ID,
                title="占位项目",
                outline_mode="one-to-many",
                world_rules="【硬红线】力量上限不可突破。\n其他规则",
                world_time_period="架空纪元",
            )
        )
        session.add_all(
            [
                Character(id="a", project_id=PROJECT_ID, name="甲", role_type="protagonist",
                          personality="沉稳", current_state="负伤"),
                Character(id="b", project_id=PROJECT_ID, name="乙", role_type="supporting"),
                Character(id="c", project_id=PROJECT_ID, name="丙", role_type="supporting"),
            ]
        )
        session.add_all(
            [
                CharacterRelationship(
                    id="r1", project_id=PROJECT_ID, character_from_id="a", character_to_id="b",
                    relationship_name="盟友", status="active", description="[第2章] 并肩作战",
                    intimacy_level=88,
                ),
                CharacterRelationship(
                    id="r2", project_id=PROJECT_ID, character_from_id="a", character_to_id="c",
                    relationship_name="宿敌", status="past", description="[第1章] 已了结",
                ),
            ]
        )
        await session.commit()

        block = await ProjectContextPackBuilder.build_characters_block(session, project_id=PROJECT_ID)
        assert "并肩作战" in block
        assert "宿敌" not in block
        assert "亲密度" not in block
        assert "负伤" in block

        world_summary, hard_limits = ProjectContextPackBuilder.build_world_block(
            await session.get(Project, PROJECT_ID)
        )
        assert "架空纪元" in world_summary
        assert hard_limits and "力量上限不可突破" in hard_limits

        overview = ProjectContextPackBuilder.build_project_overview_text(
            await session.get(Project, PROJECT_ID), "\n已有角色：\n- 甲"
        )
        assert "书名：占位项目" in overview
        assert "已有角色：" in overview

    _run(scenario)
