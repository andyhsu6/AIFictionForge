"""实发 Prompt 透视台（Prompt Inspector）的 dry-run 组装服务。

Phase 4：直接复用真实生成链的组装函数，输出 system/user prompt、按来源分块的
字符/估算 Token 占比与异常告警。硬约束：

- 不调用任何 LLM / Embedding / 模型能力探测网络接口；
- 不写库、不 flush、不产生后台任务；
- 记忆检索固定禁用（`memory_service=None`）；
- 响应中的 `detail` 只允许数字、块 key 与告警码，禁止回传 prompt 原文。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.outline import Outline
from app.models.project import Project
from app.models.settings import Settings
from app.schemas.prompt_inspector import (
    PromptAnomaly,
    PromptBlockStat,
    PromptInspectRequest,
    PromptInspectResponse,
)
from app.services.agent_prompt_budget import estimate_tokens_for_chars
from app.services.chapter_context_service import (
    OneToManyContextBuilder,
    OneToOneContextBuilder,
    _build_world_context,
    build_previous_chapters_summary,
    extract_world_hard_limits,
    normalize_character_filter_names,
)
from app.services.foreshadow_service import foreshadow_service
from app.services.language_resolver import resolve_user_generation_language
from app.services.model_capability_probe import get_effective_context_window
from app.services.partial_rewrite_helpers import (
    _append_hard_limits_tail,
    _append_partial_tail_blocks,
    _append_style_tail,
    _extract_anchor_block,
    strip_anchor_block,
)
from app.services.prompt_names import build_established_names_block
from app.services.prompt_overlay_service import load_project_overlays_block
from app.services.prompt_service import PromptService, WritingStyleManager
from app.services.style_anchors import append_project_style_anchors

#: 全书注入预算与窗口的比例（与 `ai_service._FULL_BOOK_BUDGET_RATIO` 同值）。
_FULL_BOOK_BUDGET_RATIO = 0.6
#: 产品窗口下限（与 `model_capability_probe.MIN_CONTEXT_WINDOW_TOKENS` 同值）。
_ASSUMED_MIN_WINDOW_TOKENS = 900_000
DEFAULT_INSPECTOR_FULL_BOOK_BUDGET_CHARS = int(
    _ASSUMED_MIN_WINDOW_TOKENS * _FULL_BOOK_BUDGET_RATIO
)

_OVER_BUDGET_RATIO = 0.5
_OVER_BUDGET_MIN_CHARS = 50_000
_FULL_BOOK_USAGE_RATIO = 0.95
_DUPLICATE_MIN_LINE_CHARS = 40

DUPLICATE_EXEMPT_GROUPS = (
    frozenset({"style_content", "style_anchors", "style_tail"}),
    # 语感锚点可能取自已写章节（含上一章）的原文，而衔接锚点/前文承接块也会
    # 重复携带上一章尾部或摘要：这属于“同一段原文被复用为风格/衔接示例”，
    # 不是可修的重复注入。
    frozenset({"previous_context", "continuity_anchor", "style_anchors", "style_tail"}),
    frozenset({"world_context", "world_hard_limits"}),
    # 全书块与语感锚点的预期重叠；上一章正文已从全书块排除，因此
    # 不把 previous_context / continuity_anchor 并入本组，避免掩盖真实重复。
    frozenset({"full_book_context", "style_anchors", "style_tail"}),
)

_EMPTY_BLOCK_KEYS = {
    "chapter_generation": ("characters", "outline"),
    "chapter_rewrite": ("original_content",),
    "partial_continue": ("selected_text",),
    "plot_analysis": ("analysis_body",),
    "outline_continue": (),
}

_SEPARATOR_LINE = re.compile(r"^[<>/\-—=*_\s#`]+$")


@dataclass
class _Collector:
    """块计量收集器：只保存字符数与来源文本，不保存渲染后的 prompt。"""

    blocks: list[dict[str, Any]] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    extra_anomalies: list[PromptAnomaly] = field(default_factory=list)

    def add(
        self,
        key: str,
        target: str,
        char_count: int,
        *,
        text: Optional[str] = None,
        is_empty: bool = False,
        is_reserved: bool = False,
        skipped_in_dry_run: bool = False,
    ) -> None:
        self.blocks.append(
            {
                "key": key,
                "target": target,
                "char_count": max(0, int(char_count)),
                "is_empty": is_empty,
                "is_reserved": is_reserved,
                "skipped_in_dry_run": skipped_in_dry_run,
            }
        )
        if text:
            self.texts[key] = text

    def add_source(
        self,
        key: str,
        target: str,
        rendered: str,
        source: Optional[str],
        *,
        is_empty: bool = False,
        is_reserved: bool = False,
        skipped_in_dry_run: bool = False,
    ) -> int:
        """模板注入型块：`count(source) * len(source)`。空来源不产出块。"""
        if not source:
            return 0
        count = rendered.count(source)
        count = min(count, 1)
        char_count = count * len(source)
        self.add(
            key,
            target,
            char_count,
            text=source,
            is_empty=is_empty,
            is_reserved=is_reserved,
            skipped_in_dry_run=skipped_in_dry_run,
        )
        if count == 0:
            self.missing.append(key)
        return char_count


def _append_delta(
    collector: _Collector,
    key: str,
    before: str,
    after: str,
    *,
    text: Optional[str] = None,
    is_empty: bool = False,
) -> str:
    collector.add(key, "user", len(after) - len(before), text=text, is_empty=is_empty)
    return after


async def _load_project(db: AsyncSession, project_id: str) -> Project:
    project = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    if project is None:
        raise ApiError(code="not_found.project")
    return project


async def _load_chapter(db: AsyncSession, chapter_id: str) -> Chapter:
    chapter = (
        await db.execute(select(Chapter).where(Chapter.id == chapter_id))
    ).scalar_one_or_none()
    if chapter is None:
        raise ApiError(code="not_found.chapter")
    return chapter


async def _resolve_budget(
    db: AsyncSession,
    user_id: str,
    req: PromptInspectRequest,
    notes: list[str],
) -> tuple[int, str, Optional[int]]:
    """预算解析：请求值 → 只读缓存窗口 × 0.6 → 900k 下限 × 0.6。全程零网络。"""
    if req.full_book_budget_chars:
        return req.full_book_budget_chars, "request", None

    try:
        row = (
            await db.execute(select(Settings).where(Settings.user_id == user_id))
        ).scalar_one_or_none()
        model = ((row.llm_model if row is not None else "") or "").strip()
        if model:
            window = await get_effective_context_window(user_id, model, db)
            budget = int(window * _FULL_BOOK_BUDGET_RATIO)
            if budget > 0:
                return budget, "cached_window", window
    except Exception:
        # 未配置、无合格结论、多义命中、缓存不完整都按「假设值」处理。
        pass

    notes.append("budget_assumed_from_min_window")
    return DEFAULT_INSPECTOR_FULL_BOOK_BUDGET_CHARS, "assumed_min_window", None


async def _load_outline_for_chapter(
    db: AsyncSession, chapter: Chapter
) -> Optional[Outline]:
    if chapter.outline_id:
        result = await db.execute(
            select(Outline).where(
                Outline.id == chapter.outline_id,
                Outline.project_id == chapter.project_id,
            )
        )
        return result.scalar_one_or_none()
    result = await db.execute(
        select(Outline)
        .where(
            Outline.project_id == chapter.project_id,
            Outline.order_index == chapter.chapter_number,
        )
        .order_by(Outline.id)
    )
    return result.scalars().first()


async def _load_characters(db: AsyncSession, project_id: str) -> list[Character]:
    result = await db.execute(select(Character).where(Character.project_id == project_id))
    return list(result.scalars().all())


def _character_filter_for_rewrite(
    chapter: Chapter, outline: Optional[Outline], outline_mode: str
) -> Optional[list[str]]:
    """重写链的角色筛选：1-1 读 outline.structure，1-N 读 expansion_plan（互斥，与真实链一致）。"""
    if outline_mode == "one-to-one":
        if not chapter.outline_id or outline is None or not outline.structure:
            return None
        try:
            structure = json.loads(outline.structure)
        except (json.JSONDecodeError, TypeError):
            return None
        names = normalize_character_filter_names(structure.get("characters"))
        return names or None

    if not chapter.expansion_plan:
        return None
    try:
        plan = json.loads(chapter.expansion_plan)
    except (json.JSONDecodeError, TypeError):
        return None
    focus = normalize_character_filter_names(plan.get("character_focus"))
    return focus or None


async def _inspect_chapter_generation(
    db: AsyncSession,
    user_id: str,
    project: Project,
    chapter: Chapter,
    req: PromptInspectRequest,
    budget: int,
    notes: list[str],
) -> tuple[str, str, _Collector, Optional[str]]:
    from app.api.chapters import (
        _append_full_book_context,
        _append_generation_context_blocks,
        _append_generation_tail_blocks,
        _append_volume_context,
        _append_world_context,
        _append_continuity_anchor,
        _build_generation_system_prompt,
        _resolve_project_style_content,
    )

    collector = _Collector()
    generation_language = await resolve_user_generation_language(
        db, user_id, req.content_language
    )
    target_word_count = req.target_word_count or 3000
    outline_mode = project.outline_mode or "one-to-many"
    outline = await _load_outline_for_chapter(db, chapter)

    style_content = await _resolve_project_style_content(
        db,
        project,
        chapter.chapter_number,
        req.style_id,
        user_id,
        use_project_default=True,
    )
    if req.style_id is None and (style_content or "").strip():
        notes.append("style_fallback_to_project_default")
    styled = await append_project_style_anchors(
        db,
        project=project,
        style_content=style_content,
        before_chapter_number=chapter.chapter_number,
    )

    if outline_mode == "one-to-one":
        builder = OneToOneContextBuilder(
            memory_service=None,
            foreshadow_service=foreshadow_service,
            full_book_budget_chars=budget,
        )
        context = await builder.build(
            chapter=chapter,
            project=project,
            outline=outline,
            user_id=user_id,
            db=db,
            target_word_count=target_word_count,
        )
    else:
        builder = OneToManyContextBuilder(
            memory_service=None,
            foreshadow_service=foreshadow_service,
            full_book_budget_chars=budget,
        )
        context = await builder.build(
            chapter=chapter,
            project=project,
            outline=outline,
            user_id=user_id,
            db=db,
            style_content=style_content,
            target_word_count=target_word_count,
            temp_narrative_perspective=None,
        )

    notes.append("memory_service_disabled")

    characters_info = context.chapter_characters or "暂无角色信息"
    foreshadow_text = context.foreshadow_reminders or "暂无需要关注的伏笔"
    memories_text = context.relevant_memories or "暂无相关记忆"

    base_prompt = await PromptService.render_chapter_generation_prompt(
        outline_mode=outline_mode,
        project_title=project.title,
        genre=project.genre or "未设定",
        chapter_number=chapter.chapter_number,
        chapter_title=chapter.title,
        chapter_outline=context.chapter_outline,
        target_word_count=target_word_count,
        narrative_perspective=(
            project.narrative_perspective or "第三人称"
        ),
        characters_info=characters_info,
        foreshadow_reminders=foreshadow_text,
        relevant_memories=memories_text,
        continuation_point=context.continuation_point,
        previous_chapter_summary=context.previous_chapter_summary,
        recent_chapters_context=context.recent_chapters_context,
        reference_knowledge=getattr(context, "reference_knowledge", None),
        user_id=user_id,
        db=db,
        content_language=generation_language,
    )

    prompt = base_prompt
    if style_content:
        prompt = WritingStyleManager.apply_style_to_prompt(prompt, style_content)

    template, resolved_key = await PromptService.get_chapter_generation_template(
        outline_mode,
        bool((context.continuation_point or "").strip() or (context.previous_chapter_summary or "").strip()),
        user_id,
        db,
    )

    collector.add_source("characters", "user", prompt, characters_info, is_empty=characters_info.strip() in ("暂无角色信息",))
    collector.add_source("outline", "user", prompt, context.chapter_outline, is_empty=context.chapter_outline.strip() in ("暂无大纲", ""))
    collector.add_source("foreshadows", "user", prompt, foreshadow_text, is_empty=not context.foreshadow_reminders)
    collector.add_source(
        "memories",
        "user",
        prompt,
        memories_text,
        is_empty=not context.relevant_memories,
        skipped_in_dry_run=True,
    )

    if resolved_key == "CHAPTER_GENERATION":
        previous_block = PromptService.build_chapter_previous_context_block(
            outline_mode=outline_mode,
            continuation_point=context.continuation_point,
            previous_chapter_summary=context.previous_chapter_summary,
            recent_chapters_context=context.recent_chapters_context,
        )
        collector.add_source(
            "previous_context",
            "user",
            prompt,
            previous_block,
            is_empty=not previous_block,
        )
        reference_block = PromptService.build_reference_knowledge_block(
            getattr(context, "reference_knowledge", None)
        )
        collector.add(
            "reference_knowledge",
            "user",
            prompt.count(reference_block) * len(reference_block) if reference_block else 0,
            text=getattr(context, "reference_knowledge", None),
            is_reserved=True,
            is_empty=not reference_block,
        )
    else:
        notes.append("legacy_template_blocks")
        anchor = (context.continuation_point or "").strip()
        summary = (context.previous_chapter_summary or "").strip()
        legacy_chars = prompt.count(anchor) * len(anchor) if anchor else 0
        legacy_chars += prompt.count(summary) * len(summary) if summary else 0
        collector.add(
            "previous_context",
            "user",
            legacy_chars,
            text="\n".join(part for part in (anchor, summary) if part),
        )

    # 上下文块：逐个调用既有 helper 取长度差，并与聚合函数逐字节对齐。
    after = _append_full_book_context(prompt, context.full_book_context)
    after = _append_delta(collector, "full_book_context", prompt, after, text=context.full_book_context)
    prompt = after

    after = _append_volume_context(prompt, context.volume_context)
    after = _append_delta(collector, "volume_context", prompt, after, text=context.volume_context)
    prompt = after

    after = _append_world_context(prompt, context.world_context)
    after = _append_delta(collector, "world_context", prompt, after, text=context.world_context)
    prompt = after

    after = _append_continuity_anchor(
        prompt,
        context.continuation_point,
        chapter_number=chapter.chapter_number,
        language=generation_language,
    )
    after = _append_delta(collector, "continuity_anchor", prompt, after, text=context.continuation_point)
    prompt = after

    aggregated = base_prompt
    if style_content:
        aggregated = WritingStyleManager.apply_style_to_prompt(aggregated, style_content)
    aggregated = _append_generation_context_blocks(
        aggregated,
        context,
        chapter_number=chapter.chapter_number,
        language=generation_language,
    )
    if aggregated != prompt:
        raise RuntimeError("prompt_inspector: generation context blocks mismatch")

    system_prompt = _build_generation_system_prompt(styled) or ""
    if not system_prompt:
        notes.append("system_prompt_empty")
    stripped_style = strip_anchor_block(styled)
    if stripped_style and system_prompt:
        style_hits = system_prompt.count(stripped_style)
        collector.add(
            "style_content",
            "system",
            style_hits * len(stripped_style),
            text=stripped_style,
        )
        if style_hits == 0:
            collector.missing.append("style_content")

    # 尾块：established_names → overlays → hard_limits → style_tail。
    established_names = await build_established_names_block(
        db, project=project, chapter_number=chapter.chapter_number
    )
    overlays = await load_project_overlays_block(db, project.id, "chapter_generation")

    if established_names:
        after = f"{prompt}\n{established_names}"
        after = _append_delta(collector, "established_names", prompt, after, text=established_names)
        prompt = after

    after = PromptService.inject_project_overlays(prompt, overlays)
    after = _append_delta(collector, "project_overlays", prompt, after, text=overlays)
    prompt = after

    after = _append_hard_limits_tail(prompt, extract_world_hard_limits(getattr(project, "world_rules", None)))
    after = _append_delta(
        collector,
        "world_hard_limits",
        prompt,
        after,
        text=extract_world_hard_limits(getattr(project, "world_rules", None)),
    )
    prompt = after

    after = _append_style_tail(prompt, styled, target_word_count)
    after = _append_delta(collector, "style_tail", prompt, after, text=styled)
    prompt = after

    aggregated_tail = _append_generation_tail_blocks(
        aggregated,
        established_names=established_names,
        world_rules=getattr(project, "world_rules", None),
        style_content=styled,
        target_chars=target_word_count,
        project_overlays_block=overlays,
    )
    if aggregated_tail != prompt:
        raise RuntimeError("prompt_inspector: generation tail blocks mismatch")

    from app.services.chapter_generation_guard import should_resume

    if should_resume(chapter.status, chapter.content):
        notes.append("resume_block_not_modeled")

    return system_prompt, prompt, collector, resolved_key


async def _inspect_chapter_rewrite(
    db: AsyncSession,
    user_id: str,
    project: Project,
    chapter: Chapter,
    req: PromptInspectRequest,
    notes: list[str],
) -> tuple[str, str, _Collector, None]:
    from app.api.chapters import (
        _build_world_context as _chapter_world_context,
        _resolve_project_style_content,
        build_characters_info,
    )

    collector = _Collector()
    if req.content_language:
        notes.append("content_language_ignored")
    generation_language = await resolve_user_generation_language(db, user_id)

    style_content = await _resolve_project_style_content(
        db,
        project,
        chapter.chapter_number,
        req.style_id,
        user_id,
        use_project_default=True,
    )
    # 真实链仅在解析到风格正文时才追加语感锚点（chapter_regenerator.py）。
    styled = style_content
    if style_content:
        styled = await append_project_style_anchors(
            db,
            project=project,
            style_content=style_content,
            before_chapter_number=chapter.chapter_number,
        )
    stripped_style = strip_anchor_block(styled)
    anchor_block = _extract_anchor_block(styled)

    outline = await _load_outline_for_chapter(db, chapter)
    characters = await _load_characters(db, project.id)
    filter_names = _character_filter_for_rewrite(
        chapter, outline, project.outline_mode or "one-to-many"
    )
    characters_info = await build_characters_info(
        db=db,
        project_id=project.id,
        characters=characters,
        filter_character_names=filter_names,
        target_chapter=chapter.chapter_number,
    )
    previous_context = await build_previous_chapters_summary(
        db, project.id, chapter.chapter_number
    )
    world_rules = (_chapter_world_context(project) or "") if project else ""
    content = chapter.content or ""
    chapter_outline = outline.content if outline else chapter.summary or "暂无大纲"

    if req.modification_instructions:
        modification = req.modification_instructions
    else:
        modification = "（透视模式：无修改指令）"
        notes.append("modification_instructions_placeholder")

    target_word_count = req.target_word_count or 3000
    overlays = await load_project_overlays_block(db, project.id, "chapter_rewrite")

    # 与 chapters.py:6507-6519 逐字段同源：可空字段保留 None，模板自己会渲染成 None，
    # 透视台不得「顺手」补默认值，否则与实发 prompt 不一致。
    project_context = {
        "project_title": project.title if project else "未知",
        "genre": project.genre if project else "未设定",
        "theme": project.theme if project else "未设定",
        "narrative_perspective": project.narrative_perspective if project else "第三人称",
        "time_period": project.world_time_period if project else "未设定",
        "location": project.world_location if project else "未设定",
        "atmosphere": project.world_atmosphere if project else "未设定",
        "world_rules": world_rules,
        "characters_info": characters_info,
        "chapter_outline": chapter_outline,
        "previous_context": previous_context,
    }

    prompt = await PromptService.get_chapter_regeneration_prompt(
        chapter_number=chapter.chapter_number,
        title=chapter.title,
        word_count=chapter.word_count,
        content=content,
        modification_instructions=modification,
        project_context=project_context,
        style_content=anchor_block,
        target_word_count=target_word_count,
        user_id=user_id,
        db=db,
        content_language=generation_language,
        project_overlays_block=overlays,
    )

    if content:
        collector.add_source("original_content", "user", prompt, content)
    else:
        collector.add("original_content", "user", 0, is_empty=True)
    collector.add_source("characters", "user", prompt, characters_info, is_empty=not characters)
    collector.add_source("outline", "user", prompt, chapter_outline, is_empty=not outline and not chapter.summary)
    collector.add_source("previous_context", "user", prompt, previous_context, is_empty=not previous_context)
    collector.add_source("world_context", "user", prompt, world_rules, is_empty=not world_rules)
    if anchor_block:
        collector.add_source("style_anchors", "user", prompt, anchor_block)
    collector.add_source("project_overlays", "user", prompt, overlays, is_empty=not overlays)

    system_prompt = ""
    if stripped_style:
        system_prompt = (
            "【🎨 写作风格要求 - 最高优先级】\n\n"
            f"{stripped_style}\n\n"
            "⚠️ 请严格遵循上述写作风格要求进行重写，这是最重要的指令！\n"
            "确保在整个章节重写过程中始终保持风格的一致性。"
        )
        collector.add(
            "style_content",
            "system",
            system_prompt.count(stripped_style) * len(stripped_style),
            text=stripped_style,
        )
    else:
        notes.append("system_prompt_empty")

    return system_prompt, prompt, collector, None


async def _inspect_partial_continue(
    db: AsyncSession,
    user_id: str,
    project: Project,
    chapter: Chapter,
    req: PromptInspectRequest,
    notes: list[str],
) -> tuple[str, str, _Collector, None]:
    from app.api.chapters import _resolve_project_style_content  # noqa: F401  (保持与真实链同源说明)
    from app.models.project_default_style import ProjectDefaultStyle
    from app.models.writing_style import WritingStyle

    collector = _Collector()
    if req.content_language:
        notes.append("content_language_ignored")
    generation_language = await resolve_user_generation_language(db, user_id)

    content = chapter.content or ""
    if req.selected_text:
        selected_text = req.selected_text
    else:
        # 真实续写链缺省用占位符而不是正文尾部（chapters.py:7040 附近）。
        selected_text = "（续写起点）"
        notes.append("selection_defaulted_to_placeholder")

    start = req.start_position if req.start_position is not None else len(content)
    end = req.end_position if req.end_position is not None else len(content)

    context_before = content[max(0, start - 3000):start] or "（这是章节开头）"
    context_after = content[end:min(len(content), end + 1200)] or "（这是章节结尾）"
    seg_chars = req.target_chars or 1000
    notes.append("segment_budget_assumed")

    style_content = ""
    style_id = req.style_id
    if not style_id:
        default_style_result = await db.execute(
            select(ProjectDefaultStyle.style_id).where(
                ProjectDefaultStyle.project_id == chapter.project_id
            )
        )
        style_id = default_style_result.scalar_one_or_none()
    if style_id:
        style_result = await db.execute(
            select(WritingStyle).where(WritingStyle.id == style_id)
        )
        style = style_result.scalar_one_or_none()
        if style and (style.user_id is None or style.user_id == user_id):
            style_content = style.prompt_content or ""

    template = await PromptService.get_template("PARTIAL_CONTINUE", user_id, db)
    if not template:
        template = PromptService.PARTIAL_CONTINUE

    overlays = await load_project_overlays_block(db, project.id, "chapter_rewrite")
    style_arg = style_content or "保持与原文一致的叙事风格"
    prompt = PromptService.format_prompt(
        template,
        context_before=context_before,
        anchor_text=selected_text,
        context_after=context_after,
        target_chars=seg_chars,
        user_instructions=req.user_instructions or "",
        style_content=style_arg,
        content_language=generation_language,
        project_overlays_block=overlays,
    )

    if selected_text:
        collector.add_source("selected_text", "user", prompt, selected_text)
    else:
        collector.add("selected_text", "user", 0, is_empty=True)
    collector.add_source("context_before", "user", prompt, context_before, is_empty=context_before == "（这是章节开头）")
    collector.add_source("context_after", "user", prompt, context_after, is_empty=context_after == "（这是章节结尾）")
    collector.add_source("style_content", "user", prompt, style_arg, is_empty=not style_content)
    collector.add_source("project_overlays", "user", prompt, overlays, is_empty=not overlays)

    after = _append_partial_tail_blocks(
        prompt,
        world_rules=getattr(project, "world_rules", None),
        style_content=style_content,
    )

    # 拆分 tail：hard_limits → style_tail（与聚合函数同顺序）。
    hard_limits = extract_world_hard_limits(getattr(project, "world_rules", None))
    mid = _append_hard_limits_tail(prompt, hard_limits)
    mid = _append_delta(collector, "world_hard_limits", prompt, mid, text=hard_limits)
    tail = _append_style_tail(mid, style_content)
    tail = _append_delta(collector, "style_tail", mid, tail, text=style_content)
    if tail != after:
        raise RuntimeError("prompt_inspector: partial tail blocks mismatch")

    return "", after, collector, None


async def _inspect_plot_analysis(
    db: AsyncSession,
    user_id: str,
    project: Project,
    chapter: Chapter,
    req: PromptInspectRequest,
    notes: list[str],
) -> tuple[str, str, _Collector, None]:
    from app.api.chapters import _build_world_context as _chapter_world_context, build_characters_info
    from app.services.plot_analyzer import (
        PlotAnalyzer,
        format_plot_analysis_segment,
        split_plot_analysis_chunks,
    )

    collector = _Collector()
    content = chapter.content or ""
    chunks = split_plot_analysis_chunks(content)
    analysis_content = format_plot_analysis_segment(chunks[0], 1, len(chunks))
    if len(chunks) > 1:
        collector.extra_anomalies.append(
            PromptAnomaly(
                code="content_truncated",
                severity="warning",
                block_keys=["analysis_body"],
                detail=f"{len(chunks[0])}/{len(content)}",
            )
        )
        notes.append("plot_analysis_chunked_preview")

    filter_names: Optional[list[str]] = None
    if req.filter_character_names:
        filter_names = req.filter_character_names
        notes.append("filter_character_names_override")
    else:
        if chapter.expansion_plan:
            try:
                plan = json.loads(chapter.expansion_plan)
                focus = plan.get("character_focus") or []
                if focus:
                    filter_names = focus
            except (json.JSONDecodeError, TypeError):
                pass
        if not filter_names and chapter.outline_id:
            outline = await _load_outline_for_chapter(db, chapter)
            if outline is not None and outline.structure:
                try:
                    structure = json.loads(outline.structure)
                    raw = structure.get("characters") or []
                    if raw:
                        filter_names = [
                            item["name"] if isinstance(item, dict) else item for item in raw
                        ]
                except (json.JSONDecodeError, TypeError):
                    pass

    characters_query = select(Character).where(Character.project_id == project.id)
    if filter_names:
        characters_query = characters_query.where(Character.name.in_(filter_names))
    characters = list((await db.execute(characters_query)).scalars().all())
    if not characters and filter_names:
        characters = await _load_characters(db, project.id)
        filter_names = None

    characters_info = await build_characters_info(
        db=db,
        project_id=project.id,
        characters=characters,
        filter_character_names=filter_names,
        target_chapter=chapter.chapter_number,
    )
    world_context = (_chapter_world_context(project) or "") if project else ""
    previous_context = await build_previous_chapters_summary(
        db, project.id, chapter.chapter_number
    )
    foreshadows = await foreshadow_service.get_planted_foreshadows_for_analysis(
        db=db,
        project_id=project.id,
        current_chapter_number=chapter.chapter_number,
    )
    foreshadows_text = PlotAnalyzer.__new__(PlotAnalyzer)._format_existing_foreshadows(foreshadows)

    template = await PromptService.get_template("PLOT_ANALYSIS", user_id, db) or PromptService.PLOT_ANALYSIS
    overlays = await load_project_overlays_block(db, project.id, "plot_analysis")
    characters_arg = characters_info if characters_info else "（暂无角色信息）"
    world_arg = world_context if world_context else "（暂无世界观设定）"
    previous_arg = previous_context if previous_context else "（暂无前文摘要）"

    prompt = PromptService.format_prompt(
        template,
        chapter_number=chapter.chapter_number,
        title=chapter.title,
        word_count=chapter.word_count or len(content),
        content=analysis_content,
        existing_foreshadows=foreshadows_text,
        characters_info=characters_arg,
        world_context=world_arg,
        previous_context=previous_arg,
        project_overlays_block=overlays,
        overlays_before_marker="<output",
    )

    collector.add("analysis_body", "user", len(analysis_content), text=analysis_content, is_empty=not analysis_content)
    collector.add_source("characters", "user", prompt, characters_arg, is_empty=not characters)
    collector.add_source("world_context", "user", prompt, world_arg, is_empty=not world_context)
    collector.add_source("previous_context", "user", prompt, previous_arg, is_empty=not previous_context)
    collector.add_source("foreshadows", "user", prompt, foreshadows_text, is_empty=not foreshadows)
    collector.add_source("project_overlays", "user", prompt, overlays, is_empty=not overlays)

    return "", prompt, collector, None


async def _inspect_outline_continue(
    db: AsyncSession,
    user_id: str,
    project: Project,
    req: PromptInspectRequest,
    notes: list[str],
) -> tuple[str, str, _Collector, None]:
    from app.api.outlines import _build_outline_continue_context, _merge_volume_requirements

    collector = _Collector()
    result = await db.execute(
        select(Outline)
        .where(Outline.project_id == project.id)
        .order_by(Outline.order_index)
    )
    latest_outlines = list(result.scalars().all())
    if not latest_outlines:
        raise ApiError(code="validation.outline_continue_requires_existing")

    characters = await _load_characters(db, project.id)
    current_start_chapter = latest_outlines[-1].order_index + 1

    context = await _build_outline_continue_context(
        project=project,
        latest_outlines=latest_outlines,
        characters=characters,
        chapter_count=req.outline_chapter_count,
        plot_stage=req.plot_stage,
        story_direction=req.story_direction,
        requirements=req.requirements,
        db=db,
        volume_id=None,
    )

    foreshadow_reminders_text = "暂无需要关注的伏笔"
    foreshadow_context = await foreshadow_service.build_chapter_context(
        db=db,
        project_id=project.id,
        chapter_number=current_start_chapter,
        include_pending=False,
        include_overdue=True,
        lookahead=10,
    )
    if foreshadow_context and foreshadow_context.get("context_text"):
        foreshadow_reminders_text = foreshadow_context["context_text"]
        foreshadow_stats = await foreshadow_service.get_stats(db, project.id)
        if foreshadow_stats:
            planted = foreshadow_stats.get("planted", 0)
            resolved = foreshadow_stats.get("resolved", 0)
            partial = foreshadow_stats.get("partially_resolved", 0)
            pending = foreshadow_stats.get("pending", 0)
            foreshadow_reminders_text += (
                f"\n【📊 伏笔统计】已埋设:{planted} 已回收:{resolved} "
                f"部分回收:{partial} 待埋入:{pending}"
            )

    stage_instructions = {
        "development": "继续展开情节，深化角色关系，推进主线冲突",
        "climax": "进入故事高潮，矛盾激化，关键冲突爆发",
        "ending": "解决主要冲突，收束伏笔，给出结局",
    }
    stage_instruction = stage_instructions.get(req.plot_stage, "")
    generation_language = await resolve_user_generation_language(
        db, user_id, req.content_language
    )
    template = await PromptService.get_template("OUTLINE_CONTINUE", user_id, db)
    overlays = await load_project_overlays_block(db, project.id, "outline")

    prompt = PromptService.format_prompt(
        template,
        title=project.title,
        theme=project.theme or "未设定",
        genre=project.genre or "通用",
        narrative_perspective=project.narrative_perspective or "第三人称",
        time_period=project.world_time_period or "未设定",
        location=project.world_location or "未设定",
        atmosphere=project.world_atmosphere or "未设定",
        rules=project.world_rules or "未设定",
        recent_outlines=context["recent_outlines"],
        characters_info=context["characters_info"],
        foreshadow_reminders=foreshadow_reminders_text,
        chapter_count=req.outline_chapter_count,
        start_chapter=current_start_chapter,
        end_chapter=current_start_chapter + req.outline_chapter_count - 1,
        current_chapter_count=len(latest_outlines),
        plot_stage_instruction=stage_instruction,
        story_direction=req.story_direction,
        requirements=_merge_volume_requirements(
            req.requirements, context.get("volume_context")
        ),
        content_language=generation_language,
        project_overlays_block=overlays,
        overlays_before_marker="<output",
    )

    collector.add_source("recent_outlines", "user", prompt, context.get("recent_outlines"), is_empty=not context.get("recent_outlines"))
    collector.add_source("characters", "user", prompt, context.get("characters_info"), is_empty=not characters)
    collector.add_source("foreshadows", "user", prompt, foreshadow_reminders_text, is_empty=foreshadow_reminders_text == "暂无需要关注的伏笔")
    collector.add_source("project_overlays", "user", prompt, overlays, is_empty=not overlays)

    return "", prompt, collector, None


def _finalize_blocks(
    collector: _Collector, system_prompt: str, user_prompt: str
) -> list[PromptBlockStat]:
    stats: list[PromptBlockStat] = []
    for target, prompt in (("system", system_prompt), ("user", user_prompt)):
        target_len = len(prompt)
        used = sum(
            block["char_count"] for block in collector.blocks if block["target"] == target
        )
        residual = target_len - used
        if residual < 0:
            raise RuntimeError(
                f"prompt_inspector: block accounting exceeds {target} prompt "
                f"(used={used}, total={target_len})"
            )
        rows = [block for block in collector.blocks if block["target"] == target]
        # base_template 恒为残差块：模板骨架 + apply_style 固定句 + 语言指令等。
        rows.append(
            {
                "key": "base_template",
                "target": target,
                "char_count": residual,
                "is_empty": False,
                "is_reserved": False,
                "skipped_in_dry_run": False,
            }
        )
        for block in rows:
            char_count = block["char_count"]
            stats.append(
                PromptBlockStat(
                    key=block["key"],
                    target=target,
                    char_count=char_count,
                    estimated_tokens=estimate_tokens_for_chars(char_count),
                    ratio=(char_count / target_len) if target_len else 0.0,
                    is_empty=block["is_empty"],
                    is_reserved=block["is_reserved"],
                    skipped_in_dry_run=bool(block.get("skipped_in_dry_run", False)),
                )
            )
    return stats


def _iter_lines(text: str) -> set[str]:
    lines: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if len(line) < _DUPLICATE_MIN_LINE_CHARS:
            continue
        if _SEPARATOR_LINE.fullmatch(line):
            continue
        if line.startswith("<") and line.endswith(">"):
            continue
        lines.add(line)
    return lines


def _same_exempt_group(a: str, b: str) -> bool:
    return any(a in group and b in group for group in DUPLICATE_EXEMPT_GROUPS)


def detect_prompt_anomalies(
    *,
    scene: str,
    blocks: list[PromptBlockStat],
    block_texts: dict[str, str],
    system_prompt: str,
    user_prompt: str,
    budget_chars: int,
) -> list[PromptAnomaly]:
    """基于中性数据（块字符数/key）产出告警；只输出数字与 key，不接触 prompt 原文。"""
    anomalies: list[PromptAnomaly] = []
    by_target: dict[str, int] = {
        "system": len(system_prompt),
        "user": len(user_prompt),
    }
    lookup = {block.key: block for block in blocks}

    required = _EMPTY_BLOCK_KEYS.get(scene, ())
    for key in required:
        block = lookup.get(key)
        if block is not None and block.is_empty:
            anomalies.append(
                PromptAnomaly(
                    code="empty_block",
                    severity="info",
                    block_keys=[key],
                    detail="0",
                )
            )

    for block in blocks:
        if block.is_reserved or block.key == "full_book_context":
            continue
        target_len = by_target.get(block.target, 0)
        if (
            target_len
            and block.char_count >= _OVER_BUDGET_MIN_CHARS
            and block.char_count >= target_len * _OVER_BUDGET_RATIO
        ):
            anomalies.append(
                PromptAnomaly(
                    code="over_budget_block",
                    severity="warning",
                    block_keys=[block.key],
                    detail=f"{block.char_count}/{target_len}",
                )
            )

    full_book = lookup.get("full_book_context")
    if (
        budget_chars > 0
        and full_book is not None
        and full_book.char_count >= budget_chars * _FULL_BOOK_USAGE_RATIO
    ):
        anomalies.append(
            PromptAnomaly(
                code="full_book_budget_usage",
                severity="info",
                block_keys=["full_book_context"],
                detail=f"{full_book.char_count}/{budget_chars}",
            )
        )

    # 跨块重复：同一 target、不同块、非豁免组、>=40 字符的完全相同行。
    lines_by_key = {
        key: _iter_lines(text)
        for key, text in block_texts.items()
        if key in lookup and text
    }
    keys = sorted(lines_by_key)
    for i, first in enumerate(keys):
        for second in keys[i + 1:]:
            if first == second or _same_exempt_group(first, second):
                continue
            if lookup[first].target != lookup[second].target:
                continue
            shared = lines_by_key[first] & lines_by_key[second]
            if shared:
                anomalies.append(
                    PromptAnomaly(
                        code="duplicate_content",
                        severity="warning",
                        block_keys=[first, second],
                        detail=str(len(shared)),
                    )
                )

    return anomalies


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


async def inspect_prompt(
    db: AsyncSession,
    *,
    user_id: str,
    req: PromptInspectRequest,
) -> PromptInspectResponse:
    notes: list[str] = []
    project = await _load_project(db, req.project_id)
    budget, budget_source, window_tokens = await _resolve_budget(db, user_id, req, notes)

    resolved_template_key: Optional[str] = None
    if req.scene == "outline_continue":
        system_prompt, user_prompt, collector, resolved_template_key = await _inspect_outline_continue(
            db, user_id, project, req, notes
        )
    else:
        if not req.chapter_id:
            raise ApiError(code="validation.inspector_chapter_required")
        chapter = await _load_chapter(db, req.chapter_id)
        if chapter.project_id != project.id:
            raise ApiError(code="not_found.chapter")

        if req.scene == "chapter_generation":
            system_prompt, user_prompt, collector, resolved_template_key = await _inspect_chapter_generation(
                db, user_id, project, chapter, req, budget, notes
            )
        elif req.scene == "chapter_rewrite":
            system_prompt, user_prompt, collector, resolved_template_key = await _inspect_chapter_rewrite(
                db, user_id, project, chapter, req, notes
            )
        elif req.scene == "partial_continue":
            system_prompt, user_prompt, collector, resolved_template_key = await _inspect_partial_continue(
                db, user_id, project, chapter, req, notes
            )
        else:  # plot_analysis
            system_prompt, user_prompt, collector, resolved_template_key = await _inspect_plot_analysis(
                db, user_id, project, chapter, req, notes
            )

    system_prompt = system_prompt or ""
    notes.append("estimated_tokens_approximate")

    blocks = _finalize_blocks(collector, system_prompt, user_prompt)

    missing_keys = [key for key in collector.missing if key]
    anomalies = detect_prompt_anomalies(
        scene=req.scene,
        blocks=blocks,
        block_texts=collector.texts,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        budget_chars=budget,
    )
    for key in _dedupe(missing_keys):
        if not any(item.code == "source_not_injected" and item.block_keys == [key] for item in anomalies):
            anomalies.append(
                PromptAnomaly(
                    code="source_not_injected",
                    severity="info",
                    block_keys=[key],
                    detail="0",
                )
            )
    anomalies.extend(collector.extra_anomalies)

    system_chars = len(system_prompt)
    user_chars = len(user_prompt)
    return PromptInspectResponse(
        scene=req.scene,
        resolved_template_key=resolved_template_key,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        blocks=blocks,
        anomalies=anomalies,
        system_chars=system_chars,
        user_chars=user_chars,
        total_chars=system_chars + user_chars,
        total_estimated_tokens=estimate_tokens_for_chars(system_chars + user_chars),
        full_book_budget_chars=budget,
        budget_source=budget_source,
        window_tokens=window_tokens,
        notes=_dedupe(notes),
    )
