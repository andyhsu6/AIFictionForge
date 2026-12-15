"""Phase 4：实发 Prompt 透视台（Prompt Inspector）测试。

覆盖：Token 唯一换算、分块等式、预算三态、5 场景组装、告警正反例与零网络。
测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.core.errors import ApiError
from app.database import Base
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.outline import Outline
from app.models.project import Project
from app.models.project_default_style import ProjectDefaultStyle
from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.models.project_style_anchor import ProjectStyleAnchor
from app.models.prompt_template import PromptTemplate
from app.models.settings import Settings
from app.models.writing_style import WritingStyle
from app.schemas.prompt_inspector import (
    PromptAnomaly,
    PromptBlockStat,
    PromptInspectRequest,
)
from app.services.agent_prompt_budget import CHARS_PER_TOKEN, estimate_tokens
from app.services.prompt_service import PromptService
from app.services.prompt_inspector_service import (
    DEFAULT_INSPECTOR_FULL_BOOK_BUDGET_CHARS,
    _load_outline_for_chapter,
    detect_prompt_anomalies,
    inspect_prompt,
)

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from app.api import prompt_inspector as prompt_inspector_api
from app.core.errors import register_exception_handlers
from app.database import get_db

USER_ID = "user-phase4-inspector"
PROJECT_ID = "proj-phase4-inspector"

STYLE_TEXT = "文笔克制，多用短句与动作推进；避免华丽形容词与长段抒情。"
HARD_LIMIT = "【硬红线】\n不得出现现代火器与电子设备。"
CHAPTER1_CONTENT = "开端段落。" + "他沿着长街向北走。" * 80
ANCHOR_TEXT = CHAPTER1_CONTENT[:60]
CHAPTER2_CONTENT = ""
OUTLINE2_CONTENT = "第2章：人物甲在长街尽头发现线索。"


@asynccontextmanager
async def _db(tmp_path):
    db_path = tmp_path / "phase4_inspector.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


async def _seed_project(db, *, with_outlines: bool = True, with_style: bool = True):
    db.add(
        Project(
            id=PROJECT_ID,
            user_id=USER_ID,
            title="占位项目",
            genre="通用",
            theme="占位主题",
            narrative_perspective="third_person",
            world_rules=HARD_LIMIT,
            outline_mode="one-to-many",
        )
    )
    ch1 = Chapter(
        id="chap-1",
        project_id=PROJECT_ID,
        chapter_number=1,
        title="第1章",
        content=CHAPTER1_CONTENT,
        word_count=len(CHAPTER1_CONTENT),
        summary="第1章概要",
    )
    ch2 = Chapter(
        id="chap-2",
        project_id=PROJECT_ID,
        chapter_number=2,
        title="第2章",
        content=CHAPTER2_CONTENT,
        word_count=0,
        expansion_plan=json.dumps(
            {"character_focus": ["人物甲"], "key_events": ["发现线索"]},
            ensure_ascii=False,
        ),
    )
    db.add_all([ch1, ch2])
    db.add(
        Character(
            id="char-1",
            project_id=PROJECT_ID,
            name="人物甲",
            role_type="主角",
            personality="谨慎",
        )
    )

    if with_outlines:
        db.add_all(
            [
                Outline(
                    id="outline-1",
                    project_id=PROJECT_ID,
                    order_index=1,
                    title="第1章",
                    content="第1章：人物甲出场。",
                ),
                Outline(
                    id="outline-2",
                    project_id=PROJECT_ID,
                    order_index=2,
                    title="第2章",
                    content=OUTLINE2_CONTENT,
                ),
            ]
        )

    if with_style:
        db.add(
            WritingStyle(
                id=1,
                user_id=USER_ID,
                name="占位风格",
                style_type="custom",
                prompt_content=STYLE_TEXT,
            )
        )
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=1))

    db.add(
        ProjectStyleAnchor(
            project_id=PROJECT_ID,
            chapter_id="chap-1",
            start_offset=0,
            end_offset=len(ANCHOR_TEXT),
            text_hash=hashlib.sha256(ANCHOR_TEXT.encode("utf-8")).hexdigest(),
            order_index=0,
        )
    )
    for scope, title in (
        ("chapter_generation", "占位规则"),
        ("chapter_rewrite", "重写占位规则"),
        ("plot_analysis", "分析占位规则"),
        ("outline", "大纲占位规则"),
    ):
        db.add(
            ProjectPromptOverlay(
                project_id=PROJECT_ID,
                user_id=USER_ID,
                scope=scope,
                title=title,
                content="保持章节内的空间位置一致。",
            )
        )
    await db.commit()


def _blocks(response, target=None):
    return [b for b in response.blocks if target is None or b.target == target]


def _assert_blocks_close(response):
    for target, prompt in (
        ("system", response.system_prompt),
        ("user", response.user_prompt),
    ):
        assert sum(b.char_count for b in _blocks(response, target)) == len(prompt)


# ============================ 纯函数 ============================


def test_estimate_tokens_uses_single_source_constant():
    assert estimate_tokens(None) == 0
    assert estimate_tokens("") == 0
    assert estimate_tokens("a" * 1900) == int(1900 / CHARS_PER_TOKEN) + (
        1 if 1900 % CHARS_PER_TOKEN else 0
    )
    assert estimate_tokens("a" * 1900) == 1900


def test_detect_anomalies_over_budget_and_duplicate_rules():
    duplicate_line = (
        "这是一段长度超过四十个字符并且在不同块中重复出现的占位文本内容，"
        "用于验证跨块重复检测能够命中同一条非空白行。"
    )
    blocks = [
        PromptBlockStat(key="base_template", target="user", char_count=20_000, estimated_tokens=20_000, ratio=0.2),
        PromptBlockStat(key="characters", target="user", char_count=60_000, estimated_tokens=60_000, ratio=0.6),
        PromptBlockStat(key="outline", target="user", char_count=20_000, estimated_tokens=20_000, ratio=0.2),
        PromptBlockStat(key="full_book_context", target="user", char_count=95_000, estimated_tokens=95_000, ratio=0.94),
        PromptBlockStat(key="style_content", target="user", char_count=1_000, estimated_tokens=1_000, ratio=0.01),
        PromptBlockStat(key="style_tail", target="user", char_count=1_000, estimated_tokens=1_000, ratio=0.01),
        PromptBlockStat(key="previous_context", target="user", char_count=1_000, estimated_tokens=1_000, ratio=0.01),
        PromptBlockStat(key="continuity_anchor", target="user", char_count=1_000, estimated_tokens=1_000, ratio=0.01),
        PromptBlockStat(key="world_context", target="user", char_count=1_000, estimated_tokens=1_000, ratio=0.01),
        PromptBlockStat(key="world_hard_limits", target="user", char_count=1_000, estimated_tokens=1_000, ratio=0.01),
    ]
    texts = {
        "characters": duplicate_line,
        "outline": duplicate_line,
        "style_content": duplicate_line,
        "style_tail": duplicate_line,
        "previous_context": duplicate_line,
        "continuity_anchor": duplicate_line,
        "world_context": duplicate_line,
        "world_hard_limits": duplicate_line,
    }
    anomalies = detect_prompt_anomalies(
        scene="chapter_generation",
        blocks=blocks,
        block_texts=texts,
        system_prompt="",
        user_prompt="x" * 100_000,
        budget_chars=100_000,
    )
    codes = {a.code for a in anomalies}
    assert "over_budget_block" in codes
    assert "full_book_budget_usage" in codes
    assert "total_prompt_large" not in codes
    duplicate_pairs = {
        tuple(sorted(a.block_keys)) for a in anomalies if a.code == "duplicate_content"
    }
    assert ("characters", "outline") in duplicate_pairs
    assert ("style_content", "style_tail") not in duplicate_pairs
    assert ("previous_context", "continuity_anchor") not in duplicate_pairs
    assert ("world_context", "world_hard_limits") not in duplicate_pairs


def test_duplicate_ignores_separator_lines():
    long_dashes = "-" * 60
    blocks = [
        PromptBlockStat(key="characters", target="user", char_count=100, estimated_tokens=100, ratio=0.5),
        PromptBlockStat(key="outline", target="user", char_count=100, estimated_tokens=100, ratio=0.5),
    ]
    anomalies = detect_prompt_anomalies(
        scene="chapter_generation",
        blocks=blocks,
        block_texts={"characters": long_dashes, "outline": long_dashes},
        system_prompt="",
        user_prompt="x" * 200,
        budget_chars=1_000,
    )
    assert not [a for a in anomalies if a.code == "duplicate_content"]


# ============================ 章节生成 ============================


@pytest.mark.anyio
async def test_inspect_chapter_generation_reuses_real_blocks_and_counts_match(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
                style_id=1,
            ),
        )

    assert response.resolved_template_key == "CHAPTER_GENERATION"
    assert response.system_prompt
    assert STYLE_TEXT in response.system_prompt
    assert response.user_prompt.count(STYLE_TEXT) == 0
    assert "<project_overlays" in response.user_prompt
    assert ANCHOR_TEXT in response.user_prompt
    assert HARD_LIMIT.splitlines()[-1] in response.user_prompt

    user_keys = {b.key for b in _blocks(response, "user")}
    assert "previous_context" in user_keys
    assert "reference_knowledge" in user_keys
    assert "base_template" in user_keys
    assert "style_content" not in user_keys
    assert "recent_chapters_context" not in user_keys
    reference = next(b for b in _blocks(response, "user") if b.key == "reference_knowledge")
    assert reference.is_reserved and reference.is_empty and reference.char_count == 0
    assert "style_content" in {b.key for b in _blocks(response, "system")}

    _assert_blocks_close(response)
    assert response.budget_source == "assumed_min_window"
    assert response.full_book_budget_chars == DEFAULT_INSPECTOR_FULL_BOOK_BUDGET_CHARS
    assert response.window_tokens is None


@pytest.mark.anyio
async def test_chapter_generation_memories_block_marks_skipped_in_dry_run(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
                style_id=1,
            ),
        )

    blocks_by_key = {b.key: b for b in response.blocks}
    memories = blocks_by_key["memories"]
    assert memories.is_empty is True
    assert memories.skipped_in_dry_run is True
    for key in ("outline", "characters", "base_template"):
        assert blocks_by_key[key].skipped_in_dry_run is False
    assert "memory_service_disabled" in response.notes


@pytest.mark.anyio
async def test_chapter_generation_falls_back_to_project_default_style(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
            ),
        )

    assert response.system_chars > 0
    assert STYLE_TEXT in response.system_prompt
    assert "style_content" in {b.key for b in _blocks(response, "system")}
    assert "style_fallback_to_project_default" in response.notes
    assert "system_prompt_empty" not in response.notes
    _assert_blocks_close(response)


@pytest.mark.anyio
async def test_chapter_generation_without_default_style_no_fallback_note(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db, with_style=False)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
            ),
        )

    assert response.system_chars == 0
    assert "system_prompt_empty" in response.notes
    assert "style_fallback_to_project_default" not in response.notes


@pytest.mark.anyio
async def test_chapter_generation_blank_default_style_no_fallback_note(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        style = (
            await db.execute(select(WritingStyle).where(WritingStyle.id == 1))
        ).scalar_one()
        style.prompt_content = "   \n"
        await db.commit()

        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
            ),
        )

    assert "style_fallback_to_project_default" not in response.notes
    assert "system_prompt_empty" in response.notes


@pytest.mark.anyio
async def test_chapter_generation_explicit_style_id_no_fallback_note(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
                style_id=1,
            ),
        )

    assert STYLE_TEXT in response.system_prompt
    assert "style_fallback_to_project_default" not in response.notes
    assert "system_prompt_empty" not in response.notes


@pytest.mark.anyio
async def test_generation_never_touches_ai_or_memory(tmp_path, monkeypatch):
    from app.services import ai_service as ai_module

    def _boom(*args, **kwargs):
        raise AssertionError("inspector must not call AI")

    monkeypatch.setattr(ai_module.AIService, "generate_text_stream", _boom)

    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
                style_id=1,
            ),
        )
    assert response.user_prompt


@pytest.mark.anyio
async def test_source_not_injected_when_custom_template_misses_placeholder(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        db.add(
            PromptTemplate(
                user_id=USER_ID,
                template_key="CHAPTER_GENERATION",
                template_name="占位模板",
                template_content=(
                    "# 占位\n{project_title}\n{chapter_outline}\n"
                    "{previous_context_block}\n{reference_knowledge_block}"
                ),
                is_active=True,
            )
        )
        await db.commit()

        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
                style_id=1,
            ),
        )

    characters = [b for b in response.blocks if b.key == "characters"]
    assert characters and characters[0].char_count == 0
    assert any(a.code == "source_not_injected" and "characters" in a.block_keys for a in response.anomalies)


@pytest.mark.anyio
async def test_budget_prefers_cached_window_when_available(tmp_path):
    key = "openai|https://example.invalid|deepseek-v4"
    async with _db(tmp_path) as db:
        await _seed_project(db)
        db.add(
            Settings(
                user_id=USER_ID,
                llm_model="deepseek-v4",
                preferences=json.dumps(
                    {
                        "model_context_windows": {
                            key: {
                                "result": "qualified",
                                "source": "probe",
                                "context_window_tokens": 1_000_000,
                            }
                        }
                    }
                ),
            )
        )
        await db.commit()

        cached = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="partial_continue",
                project_id=PROJECT_ID,
                chapter_id="chap-1",
                selected_text="他沿着长街向北走。",
            ),
        )

        settings = (await db.execute(select(Settings))).scalar_one()
        settings.preferences = json.dumps(
            {
                "model_context_windows": {
                    key: {"result": "inconclusive", "source": "probe"}
                }
            }
        )
        await db.commit()

        fallback = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="partial_continue",
                project_id=PROJECT_ID,
                chapter_id="chap-1",
                selected_text="他沿着长街向北走。",
            ),
        )

    assert cached.budget_source == "cached_window"
    assert cached.window_tokens == 1_000_000
    assert cached.full_book_budget_chars == 600_000
    assert fallback.budget_source == "assumed_min_window"
    assert fallback.window_tokens is None
    assert fallback.full_book_budget_chars == DEFAULT_INSPECTOR_FULL_BOOK_BUDGET_CHARS


# ============================ 其余场景 ============================


@pytest.mark.anyio
async def test_inspect_chapter_rewrite(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_rewrite",
                project_id=PROJECT_ID,
                chapter_id="chap-1",
                modification_instructions="把开头改得更紧凑。",
            ),
        )
        empty = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_rewrite",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
            ),
        )

    assert response.user_prompt.startswith("<system>")
    assert "【重写任务】" in response.user_prompt
    assert STYLE_TEXT in response.system_prompt
    assert STYLE_TEXT not in response.user_prompt
    assert "## 📖 原始章节信息" in response.user_prompt
    assert "## 🌍 项目背景信息" in response.user_prompt
    # 第 1 章无前置语感锚点，User 端不再重复注入风格块
    assert "## 🎨 写作风格要求" not in response.user_prompt
    assert "style_content" in {b.key for b in _blocks(response, "system")}
    assert "style_content" not in {b.key for b in _blocks(response, "user")}
    assert "style_anchors" not in {b.key for b in _blocks(response, "user")}
    _assert_blocks_close(response)
    original = next(b for b in _blocks(response, "user") if b.key == "original_content")
    assert original.char_count == len(CHAPTER1_CONTENT)

    # 第 2 章有来自第 1 章的语感锚点：System 仅含风格本体，User 仅含语感锚点
    assert empty.system_prompt
    assert STYLE_TEXT in empty.system_prompt
    assert ANCHOR_TEXT not in empty.system_prompt
    assert STYLE_TEXT not in empty.user_prompt
    assert ANCHOR_TEXT in empty.user_prompt
    assert "## 🎨 写作风格要求" in empty.user_prompt
    anchor_block_stat = next(b for b in _blocks(empty, "user") if b.key == "style_anchors")
    assert anchor_block_stat.char_count > 0
    _assert_blocks_close(empty)
    empty_original = next(b for b in empty.blocks if b.key == "original_content")
    assert empty_original.is_empty
    assert any(a.code == "empty_block" and a.block_keys == ["original_content"] for a in empty.anomalies)


def test_normalize_character_filter_names_handles_dicts_and_strings():
    from app.services.chapter_context_service import normalize_character_filter_names

    assert normalize_character_filter_names(None) == []
    assert normalize_character_filter_names([]) == []
    assert normalize_character_filter_names(
        [
            {"name": "人物甲", "type": "character"},
            " 人物乙 ",
            {"name": "人物甲", "type": "character"},
            {"name": "", "type": "character"},
            {"type": "organization"},
            123,
            "人物丙",
        ]
    ) == ["人物甲", "人物乙", "人物丙"]
    assert normalize_character_filter_names({"name": "人物丁"}) == ["人物丁"]
    assert normalize_character_filter_names(" 人物戊 ") == ["人物戊"]


@pytest.mark.anyio
async def test_rewrite_filters_dict_characters_in_one_to_one_mode(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        project = (await db.execute(select(Project))).scalar_one()
        project.outline_mode = "one-to-one"
        db.add(
            Character(
                id="char-2",
                project_id=PROJECT_ID,
                name="人物乙",
                role_type="配角",
                personality="沉稳",
            )
        )
        outline1 = (
            await db.execute(select(Outline).where(Outline.id == "outline-1"))
        ).scalar_one()
        outline1.structure = json.dumps(
            {
                "summary": "第1章概要",
                "characters": [{"name": "人物甲", "type": "character"}],
            },
            ensure_ascii=False,
        )
        ch1 = (
            await db.execute(select(Chapter).where(Chapter.id == "chap-1"))
        ).scalar_one()
        ch1.outline_id = "outline-1"
        await db.commit()

        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_rewrite",
                project_id=PROJECT_ID,
                chapter_id="chap-1",
            ),
        )

    assert "## 👥 角色信息" in response.user_prompt
    assert "人物甲" in response.user_prompt
    assert "人物乙" not in response.user_prompt
    _assert_blocks_close(response)


@pytest.mark.anyio
async def test_rewrite_matches_real_chain_null_fields_and_style_gate(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db, with_style=False)
        project = (await db.execute(select(Project))).scalar_one()
        project.genre = None
        project.theme = None
        project.narrative_perspective = None
        project.world_time_period = None
        project.world_location = None
        project.world_atmosphere = None
        await db.commit()

        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_rewrite",
                project_id=PROJECT_ID,
                chapter_id="chap-1",
            ),
        )

    # 真实链把可空字段原样交给模板，模板渲染出 None；透视台不得擅自兜底。
    assert "**题材**：None" in response.user_prompt
    assert "- 时代背景：None" in response.user_prompt
    # 无风格时真实链不追加语感锚点（chapter_regenerator.py:101-110）。
    assert response.system_prompt == ""
    assert "【本书原文语感锚点" not in response.user_prompt
    assert "style_content" not in {b.key for b in response.blocks}
    assert "style_anchors" not in {b.key for b in response.blocks}
    assert "system_prompt_empty" in response.notes
    # 重写请求默认目标字数为 3000，不取章节现有字数。
    assert "目标字数约3000字" in response.user_prompt


@pytest.mark.anyio
async def test_inspect_partial_continue(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="partial_continue",
                project_id=PROJECT_ID,
                chapter_id="chap-1",
                target_chars=800,
            ),
        )

    assert "<system>" in response.user_prompt
    assert "【续写任务】" in response.user_prompt
    assert "selection_defaulted_to_placeholder" in response.notes
    assert "segment_budget_assumed" in response.notes
    keys = {b.key for b in response.blocks}
    assert {"selected_text", "context_before", "context_after", "style_content", "style_tail"} <= keys
    _assert_blocks_close(response)


@pytest.mark.anyio
async def test_inspect_plot_analysis_truncates_and_derives_characters(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        chapter = (await db.execute(select(Chapter).where(Chapter.id == "chap-2"))).scalar_one()
        chapter.content = "段落。" * 3000
        chapter.word_count = len(chapter.content)
        await db.commit()

        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="plot_analysis",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
            ),
        )

    assert response.system_prompt == ""
    body = next(b for b in response.blocks if b.key == "analysis_body")
    assert body.char_count == len(chapter.content)
    assert not any(a.code == "content_truncated" for a in response.anomalies)
    assert "人物甲" in response.user_prompt
    assert "<project_overlays" in response.user_prompt
    assert response.user_prompt.index("<project_overlays") < response.user_prompt.index("<output")
    _assert_blocks_close(response)


@pytest.mark.anyio
async def test_inspect_plot_analysis_over_60k_emits_content_truncated_and_matches_segment_header(
    tmp_path,
):
    from app.services.plot_analyzer import (
        format_plot_analysis_segment,
        split_plot_analysis_chunks,
    )

    async with _db(tmp_path) as db:
        await _seed_project(db)
        chapter = (await db.execute(select(Chapter).where(Chapter.id == "chap-2"))).scalar_one()
        chapter.content = "段落。" * 25_000
        chapter.word_count = len(chapter.content)
        await db.commit()

        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="plot_analysis",
                project_id=PROJECT_ID,
                chapter_id="chap-2",
            ),
        )

    chunks = split_plot_analysis_chunks(chapter.content)
    expected_body = format_plot_analysis_segment(chunks[0], 1, len(chunks))
    assert len(chunks) == 2
    assert expected_body in response.user_prompt
    body = next(b for b in response.blocks if b.key == "analysis_body")
    assert body.char_count == len(expected_body)
    anomaly = next(a for a in response.anomalies if a.code == "content_truncated")
    assert anomaly.severity == "warning"
    assert anomaly.block_keys == ["analysis_body"]
    assert anomaly.detail == f"{len(chunks[0])}/{len(chapter.content)}"
    assert {"content_truncated", "over_budget_block"} <= {
        item.code for item in response.anomalies
    }
    assert "plot_analysis_chunked_preview" in response.notes
    _assert_blocks_close(response)


@pytest.mark.anyio
async def test_inspect_outline_continue_and_zero_outline_guard(tmp_path):
    async with _db(tmp_path) as db:
        await _seed_project(db)
        response = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="outline_continue",
                project_id=PROJECT_ID,
                outline_chapter_count=3,
            ),
        )

    assert response.system_prompt == ""
    assert "【最近2章大纲详情】" in response.user_prompt
    assert any(b.key == "recent_outlines" and b.char_count > 0 for b in response.blocks)
    _assert_blocks_close(response)

    async with _db(tmp_path / "empty") as db:
        await _seed_project(db, with_outlines=False)
        with pytest.raises(ApiError) as exc:
            await inspect_prompt(
                db,
                user_id=USER_ID,
                req=PromptInspectRequest(
                    scene="outline_continue",
                    project_id=PROJECT_ID,
                ),
            )
    assert exc.value.code == "validation.outline_continue_requires_existing"


# ============================ API 路由 ============================


@asynccontextmanager
async def _api_client(tmp_path, *, authenticated: bool = True, user_id: str = USER_ID):
    db_path = tmp_path / "phase4_inspector_api.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def override_get_db():
        async with Session() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(prompt_inspector_api.router, prefix="/api")
    app.dependency_overrides[get_db] = override_get_db

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        if authenticated:
            request.state.user_id = user_id
        return await call_next(request)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, Session
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.anyio
async def test_api_requires_authentication(tmp_path):
    async with _api_client(tmp_path, authenticated=False) as (client, Session):
        async with Session() as db:
            await _seed_project(db)
        response = await client.post(
            "/api/prompt-inspector/inspect",
            json={
                "scene": "chapter_generation",
                "project_id": PROJECT_ID,
                "chapter_id": "chap-2",
            },
        )
    assert response.status_code == 401
    assert response.json()["code"] == "auth.unauthorized"


@pytest.mark.anyio
async def test_api_cross_user_project_is_404(tmp_path):
    async with _api_client(tmp_path, user_id="intruder") as (client, Session):
        async with Session() as db:
            await _seed_project(db)
        response = await client.post(
            "/api/prompt-inspector/inspect",
            json={
                "scene": "chapter_generation",
                "project_id": PROJECT_ID,
                "chapter_id": "chap-2",
            },
        )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found.project_or_forbidden"


@pytest.mark.anyio
async def test_api_chapter_required_and_chapter_ownership(tmp_path):
    async with _api_client(tmp_path) as (client, Session):
        async with Session() as db:
            await _seed_project(db)
            db.add(
                Project(
                    id="other-project",
                    user_id=USER_ID,
                    title="其他占位项目",
                    outline_mode="one-to-many",
                )
            )
            db.add(
                Chapter(
                    id="foreign-chapter",
                    project_id="other-project",
                    chapter_number=1,
                    title="外部章节",
                    content="占位正文",
                )
            )
            await db.commit()

        missing = await client.post(
            "/api/prompt-inspector/inspect",
            json={"scene": "chapter_generation", "project_id": PROJECT_ID},
        )
        foreign = await client.post(
            "/api/prompt-inspector/inspect",
            json={
                "scene": "chapter_generation",
                "project_id": PROJECT_ID,
                "chapter_id": "foreign-chapter",
            },
        )
    assert missing.status_code == 400
    assert missing.json()["code"] == "validation.inspector_chapter_required"
    assert foreign.status_code == 404
    assert foreign.json()["code"] == "not_found.chapter"


@pytest.mark.anyio
async def test_api_valid_request_and_outline_continue(tmp_path):
    async with _api_client(tmp_path) as (client, Session):
        async with Session() as db:
            await _seed_project(db)

        ok = await client.post(
            "/api/prompt-inspector/inspect",
            json={
                "scene": "chapter_generation",
                "project_id": PROJECT_ID,
                "chapter_id": "chap-2",
                "style_id": 1,
            },
        )
        outline = await client.post(
            "/api/prompt-inspector/inspect",
            json={"scene": "outline_continue", "project_id": PROJECT_ID},
        )

    assert ok.status_code == 200
    payload = ok.json()
    for field in (
        "system_prompt",
        "user_prompt",
        "blocks",
        "anomalies",
        "budget_source",
        "full_book_budget_chars",
    ):
        assert field in payload
    assert outline.status_code == 200
    assert outline.json()["scene"] == "outline_continue"



# ---------------------------------------------------------------------------
# 跨块重复：全书块与语感锚点的预期重叠（issue #404 上游误报修复）
# ---------------------------------------------------------------------------


def _two_block_anomalies(first: str, second: str):
    duplicate_line = (
        "这是一段长度超过四十个字符并且在不同块中重复出现的占位文本内容，"
        "用于验证跨块重复检测的预期重叠豁免。"
    )
    blocks = [
        PromptBlockStat(
            key=first, target="user", char_count=len(duplicate_line),
            estimated_tokens=len(duplicate_line), ratio=0.5,
        ),
        PromptBlockStat(
            key=second, target="user", char_count=len(duplicate_line),
            estimated_tokens=len(duplicate_line), ratio=0.5,
        ),
    ]
    return detect_prompt_anomalies(
        scene="chapter_generation",
        blocks=blocks,
        block_texts={first: duplicate_line, second: duplicate_line},
        system_prompt="",
        user_prompt="x" * (len(duplicate_line) * 2),
        budget_chars=1_000,
    )


def test_full_book_context_overlap_with_style_tail_is_not_flagged():
    """语感锚点逐字取自前序章节，而前序章节在全书块内：这是预期重叠。"""
    anomalies = _two_block_anomalies("full_book_context", "style_tail")
    assert not [a for a in anomalies if a.code == "duplicate_content"]


def test_full_book_context_overlap_with_continuity_anchor_still_flagged():
    """上一章正文已从全书块排除；二者重复是真实问题，不得整类豁免。"""
    anomalies = _two_block_anomalies("full_book_context", "continuity_anchor")
    assert [a for a in anomalies if a.code == "duplicate_content"]


@pytest.mark.parametrize("prior_block", ["continuity_anchor", "previous_context"])
@pytest.mark.parametrize("style_block", ["style_tail", "style_anchors"])
def test_style_block_overlap_with_prior_context_is_not_flagged(
    prior_block: str, style_block: str
):
    """语感锚点/尾块复用上一章原文或摘要，不应报重复注入。"""
    anomalies = _two_block_anomalies(prior_block, style_block)
    assert not [a for a in anomalies if a.code == "duplicate_content"]


# ---------------------------------------------------------------------------
# OUTLINE_CONTINUE 接入 {foreshadow_reminders}（issue #419）
# ---------------------------------------------------------------------------


def _outline_continue_kwargs(**overrides):
    kwargs = {
        "title": "占位书名",
        "theme": "占位主题",
        "genre": "占位题材",
        "narrative_perspective": "第三人称",
        "chapter_count": 2,
        "time_period": "占位时代",
        "location": "占位地点",
        "atmosphere": "占位氛围",
        "rules": "占位规则",
        "recent_outlines": "占位前文大纲",
        "characters_info": "占位角色",
        "current_chapter_count": 3,
        "plot_stage_instruction": "占位阶段",
        "start_chapter": 4,
        "end_chapter": 5,
        "story_direction": "占位方向",
        "requirements": "无",
    }
    kwargs.update(overrides)
    return kwargs


def test_outline_continue_template_includes_foreshadow_reminders_and_metadata_matches():
    template = PromptService.OUTLINE_CONTINUE
    assert "{foreshadow_reminders}" in template
    assert "<foreshadow_reminders" in template
    assert "foreshadow_reminders" in PromptService.OPTIONAL_TEMPLATE_PLACEHOLDERS

    params = PromptService.get_system_template_info("OUTLINE_CONTINUE")["parameters"]
    assert "recent_outlines" in params
    assert "characters_info" in params
    assert "foreshadow_reminders" in params
    for deprecated in ("all_chapters_brief", "recent_plot", "memory_context"):
        assert deprecated not in params


def test_outline_continue_format_prompt_handles_missing_foreshadow_and_custom_template():
    # 缺参时兜底为空串：不抛 ValueError，也不留字面占位符
    rendered = PromptService.format_prompt(
        PromptService.OUTLINE_CONTINUE, **_outline_continue_kwargs()
    )
    assert "{foreshadow_reminders}" not in rendered
    assert "<foreshadow_reminders" in rendered

    rendered_with = PromptService.format_prompt(
        PromptService.OUTLINE_CONTINUE,
        **_outline_continue_kwargs(foreshadow_reminders="占位伏笔：一条待回收。"),
    )
    assert "占位伏笔：一条待回收。" in rendered_with

    # 旧自定义模板省略 {foreshadow_reminders}：仍校验通过且可正常渲染
    old_template = "\n".join(
        line
        for line in PromptService.OUTLINE_CONTINUE.splitlines()
        if "{foreshadow_reminders}" not in line
    )
    assert "{foreshadow_reminders}" not in old_template
    validation = PromptService.validate_template_placeholders(
        "OUTLINE_CONTINUE", old_template
    )
    assert validation["valid"] is True, validation

    custom_rendered = PromptService.format_prompt(
        old_template, **_outline_continue_kwargs()
    )
    assert "占位前文大纲" in custom_rendered


# ---------------------------------------------------------------------------
# 跨项目 outline_id 隔离与重复 order_index 兜底（issue #431）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_load_outline_for_chapter_rejects_cross_project_outline_id(tmp_path):
    async with _db(tmp_path) as db:
        db.add_all(
            [
                Project(id="proj-a", user_id="user-a", title="Project A"),
                Project(
                    id="proj-b",
                    user_id="user-b",
                    title="Project B",
                    outline_mode="one-to-one",
                ),
                Outline(
                    id="out-a",
                    project_id="proj-a",
                    title="他项目机密大纲",
                    content="绝密大纲正文TOKEN",
                    structure=json.dumps({"characters": ["人物乙"]}, ensure_ascii=False),
                    order_index=1,
                ),
                Character(id="char-b1", project_id="proj-b", name="人物乙"),
                Character(id="char-b2", project_id="proj-b", name="人物丙"),
                Chapter(
                    id="ch-b",
                    project_id="proj-b",
                    chapter_number=1,
                    title="第1章",
                    content="占位正文",
                    word_count=4,
                    outline_id="out-a",
                ),
                Outline(
                    id="out-b-same-order",
                    project_id="proj-b",
                    title="第1章",
                    content="本项目同章号大纲TOKEN",
                    order_index=1,
                ),
            ]
        )
        await db.commit()

        chapter = (
            await db.execute(select(Chapter).where(Chapter.id == "ch-b"))
        ).scalar_one()
        assert await _load_outline_for_chapter(db, chapter) is None

        generation = await inspect_prompt(
            db,
            user_id="user-b",
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id="proj-b",
                chapter_id="ch-b",
            ),
        )
        assert "绝密大纲正文TOKEN" not in generation.user_prompt
        assert "本项目同章号大纲TOKEN" not in generation.user_prompt

        rewrite = await inspect_prompt(
            db,
            user_id="user-b",
            req=PromptInspectRequest(
                scene="chapter_rewrite",
                project_id="proj-b",
                chapter_id="ch-b",
            ),
        )
        assert "绝密大纲正文TOKEN" not in rewrite.user_prompt
        assert "本项目同章号大纲TOKEN" not in rewrite.user_prompt
        assert "人物乙" in rewrite.user_prompt
        assert "人物丙" in rewrite.user_prompt

        analysis = await inspect_prompt(
            db,
            user_id="user-b",
            req=PromptInspectRequest(
                scene="plot_analysis",
                project_id="proj-b",
                chapter_id="ch-b",
            ),
        )
        assert "人物乙" in analysis.user_prompt
        assert "人物丙" in analysis.user_prompt


@pytest.mark.anyio
async def test_load_outline_for_chapter_and_inspect_handle_duplicate_order_index(tmp_path):
    async with _db(tmp_path) as db:
        db.add_all(
            [
                Project(id="proj-dup", user_id="user-dup", title="Project Dup"),
                Character(id="char-dup", project_id="proj-dup", name="人物甲"),
                Outline(
                    id="out-dup-b",
                    project_id="proj-dup",
                    title="第2章 B",
                    content="重复大纲B",
                    order_index=2,
                ),
                Outline(
                    id="out-dup-a",
                    project_id="proj-dup",
                    title="第2章 A",
                    content="重复大纲A",
                    order_index=2,
                ),
                Chapter(
                    id="ch-dup",
                    project_id="proj-dup",
                    chapter_number=2,
                    title="第2章",
                    content="占位正文",
                    word_count=4,
                    outline_id=None,
                ),
            ]
        )
        await db.commit()

        chapter = (
            await db.execute(select(Chapter).where(Chapter.id == "ch-dup"))
        ).scalar_one()
        outline = await _load_outline_for_chapter(db, chapter)
        assert outline is not None and outline.id == "out-dup-a"

        response = await inspect_prompt(
            db,
            user_id="user-dup",
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id="proj-dup",
                chapter_id="ch-dup",
            ),
        )
        assert "重复大纲A" in response.user_prompt
