"""Phase 2：底座模板收口、共享护栏与统一上下文组装器的契约测试。

本文件刻意只依赖 app.services.*（不 import app.api.chapters / app.api.outlines），
以便进入 CI 精选子集：那两个模块在模块级 import memory_service，会加载 ONNX
embedding 模型（仓库内无模型，CI 直接 collection error）。
"""
from app.services.prompt_guardrails import (
    CONTINUITY_GUARDRAILS,
    PLANNING_GUARDRAILS,
    PROSE_OUTPUT_HYGIENE_GUARDRAILS,
    PROSE_STYLE_AND_RULE_GUARDRAILS,
    compose_guardrails,
)
from app.services.prompt_service import PromptService

import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---------------------------------------------------------------------------
# 1. 共享护栏单一真源
# ---------------------------------------------------------------------------


def test_guardrails_single_source_covers_core_rules():
    assert "称谓" in PROSE_STYLE_AND_RULE_GUARDRAILS
    assert "原句照抄" in PROSE_STYLE_AND_RULE_GUARDRAILS
    # 同时覆盖 world_rules 与未来 reference_knowledge
    assert "参考资料" in PROSE_STYLE_AND_RULE_GUARDRAILS
    assert "震惊体" in PROSE_STYLE_AND_RULE_GUARDRAILS
    assert "章节标题" in PROSE_OUTPUT_HYGIENE_GUARDRAILS
    assert "时间倒流" in CONTINUITY_GUARDRAILS
    assert "接上回" in CONTINUITY_GUARDRAILS
    assert "原句照抄" in PLANNING_GUARDRAILS


def test_compose_guardrails_skips_empty_sections():
    assert compose_guardrails("A", "", "  ", "B") == "A\n\nB"
    assert compose_guardrails() == ""
    assert compose_guardrails("", None) == ""


def test_rewrite_continue_and_outline_templates_include_shared_guardrails():
    assert PROSE_STYLE_AND_RULE_GUARDRAILS in PromptService.PARTIAL_REGENERATE
    assert PROSE_STYLE_AND_RULE_GUARDRAILS in PromptService.PARTIAL_CONTINUE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_CREATE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_CONTINUE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_EXPAND_SINGLE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_EXPAND_MULTI
    # 重写链路保留"自然文学化改写 / 不粗暴删光"这一对条件约束
    assert "自然文学化改写" in PromptService.CHAPTER_REGENERATION_SYSTEM
    assert "粗暴删光" in PromptService.CHAPTER_REGENERATION_SYSTEM


# ---------------------------------------------------------------------------
# 2. 4 套 CHAPTER_GENERATION_* 收口为 1 套条件区块模板
# ---------------------------------------------------------------------------


def test_system_templates_consolidate_four_chapter_templates_into_one():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert "CHAPTER_GENERATION" in keys
    for legacy in PromptService.LEGACY_CHAPTER_GENERATION_KEYS:
        assert legacy not in keys, f"系统目录不应再注册旧模板 {legacy}"
        assert not hasattr(PromptService, legacy), "旧模板常量必须删除，否则双份口径继续存在"


def test_unified_template_reuses_shared_guardrails_and_preview_path_works():
    assert PROSE_STYLE_AND_RULE_GUARDRAILS in PromptService.CHAPTER_GENERATION
    assert PROSE_OUTPUT_HYGIENE_GUARDRAILS in PromptService.CHAPTER_GENERATION
    # 衔接护栏只在"有前文"时注入，静态模板里不应出现（否则首章也带上"时间倒流"约束）
    assert CONTINUITY_GUARDRAILS not in PromptService.CHAPTER_GENERATION
    assert CONTINUITY_GUARDRAILS in PromptService.build_chapter_previous_context_block(
        outline_mode="one-to-many",
        continuation_point="尾段",
        previous_chapter_summary="摘要",
        recent_chapters_context=None,
    )
    assert PromptService.build_chapter_previous_context_block(
        outline_mode="one-to-many",
        continuation_point=None,
        previous_chapter_summary=None,
        recent_chapters_context=None,
    ) == ""

    # /preview 按注册的 parameters 让用户逐个填值：内部条件区块不得出现在参数表里，
    # 但必须能被 format_prompt 兜底，否则预览必挂。
    info = PromptService.get_system_template_info("CHAPTER_GENERATION")
    assert "previous_context_block" not in info["parameters"]
    assert "reference_knowledge_block" not in info["parameters"]
    assert "story_skeleton" not in info["parameters"]
    kwargs = {name: "占位" for name in info["parameters"]}
    rendered = PromptService.format_prompt(PromptService.CHAPTER_GENERATION, **kwargs)
    assert "占位" in rendered
    assert "<previous_context" not in rendered
    assert "<reference_knowledge" not in rendered


@pytest.mark.anyio
async def test_render_chapter_generation_first_vs_next_and_reference_knowledge():
    first_prompt = await PromptService.render_chapter_generation_prompt(
        outline_mode="one-to-many",
        project_title="测试书",
        genre="武侠",
        chapter_number=1,
        chapter_title="初入江湖",
        chapter_outline="大纲A",
        target_word_count=2500,
        narrative_perspective="第三人称",
        characters_info="角色甲",
        reference_knowledge=None,
    )
    # 首章不得出现任何"承接上一章"的标签空壳，也不得注入衔接硬规则
    assert "<continuation" not in first_prompt
    assert "<previous_context" not in first_prompt
    assert "<recent_context" not in first_prompt
    assert "<reference_knowledge" not in first_prompt
    assert "时间倒流" not in first_prompt
    assert "第1章《初入江湖》" in first_prompt

    next_prompt = await PromptService.render_chapter_generation_prompt(
        outline_mode="one-to-one",
        project_title="测试书",
        genre="武侠",
        chapter_number=2,
        chapter_title="夜雨客栈",
        chapter_outline="大纲B",
        target_word_count=2500,
        narrative_perspective="第三人称",
        characters_info="角色甲",
        continuation_point="上一章尾段",
        previous_chapter_summary="上一章摘要",
        recent_chapters_context="近期摘要",
        reference_knowledge="外部参考卡片：官制条目",
    )
    assert "上一章尾段" in next_prompt
    assert "上一章摘要" in next_prompt
    assert "近期摘要" in next_prompt
    assert "时间倒流" in next_prompt
    assert "<reference_knowledge" in next_prompt
    assert "外部参考卡片：官制条目" in next_prompt
    # 非空参考卡片不得产生嵌套/重复标签
    assert next_prompt.count("<reference_knowledge") == 1


@pytest.mark.anyio
async def test_reference_knowledge_whitespace_is_dropped():
    prompt = await PromptService.render_chapter_generation_prompt(
        outline_mode="one-to-many",
        project_title="测试书",
        genre="武侠",
        chapter_number=1,
        chapter_title="第一章",
        chapter_outline="大纲",
        target_word_count=2000,
        narrative_perspective="第三人称",
        characters_info="角色甲",
        reference_knowledge="   \n  ",
    )
    assert "<reference_knowledge" not in prompt


# ---------------------------------------------------------------------------
# 3. 旧自定义 key 运行时只读 fallback
# ---------------------------------------------------------------------------


def _legacy_db():
    """独立内存 SQLite（只建 prompt_templates 表），避免依赖 app 全量 metadata。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.models.prompt_template import PromptTemplate

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(PromptTemplate.__table__.create)
        return async_sessionmaker(engine, expire_on_commit=False)

    return engine, _init


@pytest.mark.anyio
async def test_legacy_custom_one_to_many_next_template_still_renders():
    from app.models.prompt_template import PromptTemplate

    engine, init = _legacy_db()
    Session = await init()
    async with Session() as db:
        db.add(
            PromptTemplate(
                user_id="u1",
                template_key="CHAPTER_GENERATION_ONE_TO_MANY_NEXT",
                template_name="旧自定义",
                template_content="旧模板:{chapter_number}|锚点:{continuation_point}|摘要:{previous_chapter_summary}",
                is_active=True,
            )
        )
        await db.commit()

        prompt = await PromptService.render_chapter_generation_prompt(
            outline_mode="one-to-many",
            project_title="测试书",
            genre="武侠",
            chapter_number=3,
            chapter_title="第三章",
            chapter_outline="大纲",
            target_word_count=2000,
            narrative_perspective="第三人称",
            characters_info="角色甲",
            continuation_point="尾段X",
            previous_chapter_summary="摘要Y",
            user_id="u1",
            db=db,
        )
    await engine.dispose()
    assert prompt.startswith("旧模板:3")
    assert "尾段X" in prompt
    assert "摘要Y" in prompt


@pytest.mark.anyio
async def test_legacy_custom_one_to_one_next_receives_previous_chapter_content():
    from app.models.prompt_template import PromptTemplate

    engine, init = _legacy_db()
    Session = await init()
    async with Session() as db:
        db.add(
            PromptTemplate(
                user_id="u1",
                template_key="CHAPTER_GENERATION_ONE_TO_ONE_NEXT",
                template_name="旧自定义1-1",
                template_content="旧1-1:{previous_chapter_content}",
                is_active=True,
            )
        )
        await db.commit()

        prompt = await PromptService.render_chapter_generation_prompt(
            outline_mode="one-to-one",
            project_title="测试书",
            genre="武侠",
            chapter_number=2,
            chapter_title="第二章",
            chapter_outline="大纲",
            target_word_count=2000,
            narrative_perspective="第三人称",
            characters_info="角色甲",
            continuation_point="上一章正文",
            user_id="u1",
            db=db,
        )
    await engine.dispose()
    assert prompt == "旧1-1:上一章正文"


@pytest.mark.anyio
async def test_render_with_summary_only_still_uses_previous_context_block():
    """上一章无正文锚点但有规划概要时，也必须按"有前文"渲染并选 NEXT 模板。"""
    prompt = await PromptService.render_chapter_generation_prompt(
        outline_mode="one-to-many",
        project_title="测试书",
        genre="武侠",
        chapter_number=4,
        chapter_title="第四章",
        chapter_outline="大纲D",
        target_word_count=2000,
        narrative_perspective="第三人称",
        characters_info="角色甲",
        previous_chapter_summary="上一章只有规划概要",
    )
    assert "<previous_context" in prompt
    assert "上一章只有规划概要" in prompt
    assert "<continuation" not in prompt, "没有锚点时不应出现衔接锚点空壳"
    assert "时间倒流" in prompt
