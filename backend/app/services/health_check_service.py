"""「写作体检」与「大白话调教」的聚合服务。

设计约束（设计稿 v7）：
- ``quick`` / ``triggers`` / ``tune/apply`` 全程零 LLM；``deep`` / ``tune/plan``
  各只调用一次 AI（复用 ``AIService.call_with_json_retry``）。
- 零 LLM 端点只产出结构化 ``code`` + ``params``（``HealthCheckItem.title`` /
  ``detail`` 仅允许 ``deep_ai`` 来源携带模型生成的本地化文案）。
- 受限预算：快速体检复用 ``inspect_prompt`` 时固定 20,000 字全书预算，
  且**只用**与预算无关的告警码（``duplicate_content`` / ``source_not_injected``）；
  ``full_book_budget_usage``（阈值 ``budget×0.95``）与 ``over_budget_block``
  （50,000 字硬下限）在受限预算下会结构性误报或永不可达，禁止参与灯色判定。
- 写入只做增量：禁词写对象形态、红线只维护首个小节并清洗 ``【】``、
  规范按 ``(scope, content)`` 去重、文风四条条件全满足才追加。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.lexicon import ProjectLexiconConfig
from app.models.memory import PlotAnalysis
from app.models.outline import Outline
from app.models.project import Project
from app.models.project_default_style import ProjectDefaultStyle
from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.models.regeneration_task import RegenerationTask
from app.models.relationship import CharacterRelationship, RelationshipTypeLink
from app.models.writing_style import WritingStyle
from app.schemas.health_check import (
    DeepHealthCheckResponse,
    EvidenceChapterRef,
    EvidenceInspectorLink,
    EvidenceTermChapterRef,
    EvidenceTermRef,
    HealthCheckEvidence,
    HealthCheckItem,
    HealthCheckStats,
    HealthCleanupAction,
    HealthCleanupRequest,
    HealthCleanupResponse,
    HealthTriggerItem,
    HealthTriggersResponse,
    OverallHealthStatus,
    QuickHealthCheckResponse,
    TuneApplyRequest,
    TuneApplyResponse,
    TunePlanResponse,
    TuningApplyResult,
    TuningProposal,
    HealthSeverity,
    WorldFieldKey,
)
from app.schemas.prompt_inspector import PromptInspectRequest
from app.services.chapter_context_service import (
    WORLD_EXTRA_FIELD_INJECT_LIMIT,
    WORLD_HARD_LIMITS_HEADER,
    extract_world_hard_limits,
    normalize_character_filter_names,
)
from app.services.lexicon_service import (
    invalidate_lexicon_caches,
    scan_project_chapters,
)
from app.services.prompt_inspector_service import inspect_prompt
from app.services.style_profile import is_profile_preset_id
from app.services.world_facts import (
    MAX_WORLD_FACTS_PER_FIELD,
    MAX_WORLD_FACTS_TOTAL,
    WORLD_FACT_FIELDS,
    load_world_facts,
    looks_like_world_plot_log,
    merge_world_facts,
)
from app.services.relationship_service import (
    is_symmetric_relationship_type,
    normalize_relationship_type_set,
    relationship_display_names_batch,
    resolve_relationship_type_ids,
    sync_relationship_links,
)
from app.services.chapter_heading_detector import (
    detect_duplicate_paragraphs,
    detect_forum_noise_lines,
    detect_heading_blocks,
    is_forum_separator_line,
)

logger = get_logger(__name__)

#: 快速体检复用的全书注入预算（受限，避免大书构建 540,000 字 prompt）。
QUICK_FULL_BOOK_BUDGET_CHARS = 20_000
#: 写作禁区生效上限（与 ``extract_world_hard_limits`` 默认值一致）。
BAN_ZONE_LIMIT = 100
#: 写作禁区接近上限的提醒阈值。
BAN_ZONE_WARN = 85
#: 前端世界设定编辑框上限 / 上下文注入上限。
WORLD_RULES_FRONT_LIMIT = 1000
WORLD_RULES_INJECT_LIMIT = 1200
#: 单轮拆解最多保留的提案数。
MAX_PROPOSALS = 4
#: 深度体检最多回传的问题数。
MAX_DEEP_ITEMS = 8
#: 连续重写探测窗口（小时）。
REWRITE_WINDOW_HOURS = 24
#: 触发器优先级（数值越小越优先，每页只展示最高优先的一条）。
TRIGGER_PRIORITY: dict[str, int] = {
    "consecutive_rewrites": 1,
    "post_import": 2,
    "post_setup": 3,
    "milestone_chapters": 4,
}
#: 里程碑间隔（每多写 N 章提醒一次）。
MILESTONE_STEP = 5
#: 单章异常超长的提醒阈值 / 红灯阈值（按实时正文字数计算，不信任陈旧 word_count）。
OVERSIZED_CHAPTER_WARN_CHARS = 12_000
OVERSIZED_CHAPTER_RED_CHARS = 50_000

VALID_OVERLAY_SCOPES = (
    "chapter_generation",
    "chapter_rewrite",
    "plot_analysis",
    "outline",
)
VALID_TARGET_BUCKETS = (
    "lexicon_forbidden",
    "lexicon_exempt",
    "writing_ban_zone",
    "writing_rule",
    "writing_style",
)
#: 额外禁词的规范写入形态（与前端 ``ExtraTermItem`` 完全一致；禁止裸字符串）。
EXTRA_TERM_FIELDS = (
    "term",
    "match_mode",
    "category",
    "min_occurrences",
    "note",
    "exemptions",
    "enabled",
)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _item(
    code: str,
    severity: HealthSeverity,
    *,
    evidence: Optional[HealthCheckEvidence] = None,
    action_code: Optional[str] = None,
    action_path: Optional[str] = None,
    cleanup_action: Optional[HealthCleanupAction] = None,
    **params: Any,
) -> HealthCheckItem:
    return HealthCheckItem(
        code=code,
        severity=severity,
        params={key: value for key, value in params.items() if value is not None},
        evidence=evidence,
        action_code=action_code,
        action_path=action_path,
        cleanup_action=cleanup_action,
    )


def _naive_utcnow() -> datetime:
    """naive UTC：与 SQLite ``CURRENT_TIMESTAMP`` 同基准（禁止 tz-aware 参与比较）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _overall_status(items: Sequence[HealthCheckItem]) -> OverallHealthStatus:
    if any(item.severity == "red" for item in items):
        return "red"
    if any(item.severity == "yellow" for item in items):
        return "yellow"
    return "green"


_SEVERITY_RANK: dict[str, int] = {
    "red": 0,
    "yellow": 1,
    "info": 2,
    "green": 3,
}


def _raw_ban_zone_body(world_rules: Optional[str]) -> str:
    """取首个 ``【硬红线】`` 小节正文（**不做 100 字截断**，用于容量体检）。"""
    text = world_rules or ""
    index = text.find(WORLD_HARD_LIMITS_HEADER)
    if index < 0:
        return ""
    body = text[index + len(WORLD_HARD_LIMITS_HEADER):]
    next_section = body.find("【")
    if next_section >= 0:
        body = body[:next_section]
    return body.strip()


def sanitize_ban_zone_text(text: str) -> str:
    """把红线条目里的 ``【】`` 换成 ``「」``，防止 ``extract_world_hard_limits`` 被截断。"""
    return (text or "").replace("【", "「").replace("】", "」").strip()


def build_extra_term(term: str, *, note: str = "") -> dict[str, Any]:
    """构造规范 ``ExtraTermItem``（裸字符串会让「词库配置」页静默丢词）。"""
    return {
        "term": (term or "").strip(),
        "match_mode": "literal",
        "category": "",
        "min_occurrences": 1,
        "note": note or "",
        "exemptions": [],
        "enabled": True,
    }


def _coerce_extra_terms(raw: Any) -> list[dict[str, Any]]:
    """把 AI/前端给的词条统一成对象形态（兼容裸字符串输入）。"""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            term = entry.strip()
            if term:
                result.append(build_extra_term(term))
            continue
        if not isinstance(entry, dict):
            continue
        term = str(entry.get("term") or "").strip()
        if not term:
            continue
        item = build_extra_term(term, note=str(entry.get("note") or ""))
        mode = entry.get("match_mode")
        if mode in ("literal", "regex"):
            item["match_mode"] = mode
        count = entry.get("min_occurrences")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
            item["min_occurrences"] = count
        if isinstance(entry.get("category"), str):
            item["category"] = entry["category"]
        if isinstance(entry.get("enabled"), bool):
            item["enabled"] = entry["enabled"]
        result.append(item)
    return result


def merge_ban_zone(world_rules: Optional[str], entries: Sequence[str]) -> str:
    """把条目增量并进首个 ``【硬红线】`` 小节（无该小节则在末尾补建）。

    - 已存在的条目按“小节正文内包含”去重；
    - 已有小节时插到该小节末尾（下一个 ``【`` 之前），绝不写到整段 ``world_rules``
      末尾，避免错位进后续小节；
    - 绝不覆写或删改作者原有的其它规则文本。
    """
    text = world_rules or ""
    cleaned = [sanitize_ban_zone_text(entry) for entry in entries]
    cleaned = [entry for entry in cleaned if entry]
    cleaned = list(dict.fromkeys(cleaned))  # 同一 payload 的重复条目不写两遍
    if not cleaned:
        return text

    index = text.find(WORLD_HARD_LIMITS_HEADER)
    if index < 0:
        head = text.rstrip()
        block = "\n".join(cleaned)
        prefix = f"{head}\n\n" if head else ""
        return f"{prefix}{WORLD_HARD_LIMITS_HEADER}\n{block}"

    body_start = index + len(WORLD_HARD_LIMITS_HEADER)
    next_section = text.find("【", body_start)
    body_end = len(text) if next_section < 0 else next_section
    body = text[body_start:body_end]
    additions = [entry for entry in cleaned if entry not in body]
    if not additions:
        return text

    addition_block = "\n".join(additions)
    if next_section < 0:
        head = text[:body_end].rstrip()
        return f"{head}\n{addition_block}"
    head = text[:body_end].rstrip()
    tail = text[body_end:]
    return f"{head}\n{addition_block}\n\n{tail.lstrip()}"


def _parse_json_dict(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------


async def _load_project(db: AsyncSession, project_id: str) -> Project:
    project = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    if project is None:
        raise ApiError(code="not_found.project")
    return project


async def _load_project_fresh(db: AsyncSession, project_id: str) -> Project:
    """锁内重读：``populate_existing`` 绕过 ORM 身份映射，避免拿到陈旧快照。"""
    result = await db.execute(
        select(Project)
        .where(Project.id == project_id)
        .execution_options(populate_existing=True)
    )
    project = result.scalar_one_or_none()
    if project is None:
        raise ApiError(code="not_found.project")
    return project


async def _load_chapters(db: AsyncSession, project_id: str) -> list[Chapter]:
    result = await db.execute(
        select(Chapter)
        .where(Chapter.project_id == project_id)
        .order_by(Chapter.chapter_number)
    )
    return list(result.scalars().all())


def _written_chapters(chapters: Sequence[Chapter]) -> list[Chapter]:
    return [chapter for chapter in chapters if (chapter.content or "").strip()]


async def _load_outlines_for_chapters(
    db: AsyncSession, project_id: str, chapters: Sequence[Chapter]
) -> dict[str, Outline]:
    """批量加载窗口章节对应大纲（1-1 模式）：`outline_id` 优先，缺省按 `order_index` 匹配。

    单次查询消除逐章 N+1；`order_by(Outline.id)` 保证重复 `order_index` 时结果确定。
    """
    outline_ids = {ch.outline_id for ch in chapters if ch.outline_id}
    chapter_numbers = {int(ch.chapter_number) for ch in chapters if not ch.outline_id}
    conditions = []
    if outline_ids:
        conditions.append(Outline.id.in_(outline_ids))
    if chapter_numbers:
        conditions.append(Outline.order_index.in_(chapter_numbers))
    if not conditions:
        return {}
    rows = list(
        (
            await db.execute(
                select(Outline)
                .where(Outline.project_id == project_id, or_(*conditions))
                .order_by(Outline.id)
            )
        )
        .scalars()
        .all()
    )
    by_id = {row.id: row for row in rows}
    by_order: dict[int, Outline] = {}
    for row in rows:
        if row.order_index is not None:
            by_order.setdefault(int(row.order_index), row)
    mapped: dict[str, Outline] = {}
    for ch in chapters:
        outline = (
            by_id.get(ch.outline_id)
            if ch.outline_id
            else by_order.get(int(ch.chapter_number))
        )
        if outline is not None:
            mapped[str(ch.id)] = outline
    return mapped


async def _load_config(
    db: AsyncSession, project_id: str, *, fresh: bool = False
) -> Optional[ProjectLexiconConfig]:
    statement = select(ProjectLexiconConfig).where(
        ProjectLexiconConfig.project_id == project_id
    )
    if fresh:
        statement = statement.execution_options(populate_existing=True)
    return (await db.execute(statement)).scalar_one_or_none()


async def _has_outline(db: AsyncSession, project_id: str) -> bool:
    total = (
        await db.execute(
            select(func.count(Outline.id)).where(Outline.project_id == project_id)
        )
    ).scalar_one()
    return bool(total)


async def _load_characters(db: AsyncSession, project_id: str) -> list[Character]:
    result = await db.execute(
        select(Character).where(Character.project_id == project_id)
    )
    return list(result.scalars().all())


async def _default_style_row(
    db: AsyncSession, project_id: str, *, fresh: bool = False
) -> tuple[Optional[str], Optional[WritingStyle]]:
    """返回 (绑定关系是否存在, 文风行)；绑定关系存在但行缺失时行返回 None。"""
    bind_statement = select(ProjectDefaultStyle.style_id).where(
        ProjectDefaultStyle.project_id == project_id
    )
    if fresh:
        bind_statement = bind_statement.execution_options(populate_existing=True)
    style_id = (await db.execute(bind_statement)).scalar_one_or_none()
    if style_id is None:
        return False, None
    style_statement = select(WritingStyle).where(WritingStyle.id == style_id)
    if fresh:
        style_statement = style_statement.execution_options(populate_existing=True)
    style = (await db.execute(style_statement)).scalar_one_or_none()
    return True, style


async def _active_overlays(
    db: AsyncSession, project_id: str, *, fresh: bool = False
) -> list[ProjectPromptOverlay]:
    statement = (
        select(ProjectPromptOverlay)
        .where(
            ProjectPromptOverlay.project_id == project_id,
            ProjectPromptOverlay.is_active.is_(True),
        )
        .order_by(ProjectPromptOverlay.scope, ProjectPromptOverlay.sort_order)
    )
    if fresh:
        statement = statement.execution_options(populate_existing=True)
    result = await db.execute(statement)
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# 快速体检（零 LLM）
# ---------------------------------------------------------------------------


def _chapter_evidence(
    summaries: Sequence[dict[str, Any]],
    *,
    count_key: str,
    sample_key: Optional[str] = None,
    sample_builder: Optional[Any] = None,
) -> tuple[list[EvidenceChapterRef], int]:
    """按命中数降序取前 5 章，样例最多 3 条；返回 (证据章列表, 剩余章数)。"""
    rows = [row for row in summaries if int(row.get(count_key) or 0) > 0]
    rows.sort(
        key=lambda row: (
            -int(row.get(count_key) or 0),
            int(row.get("chapter_number") or 0),
        )
    )
    chapters: list[EvidenceChapterRef] = []
    for row in rows[:5]:
        samples: list[str] = []
        if sample_key and sample_builder is not None:
            for hit in list(row.get(sample_key) or []):
                try:
                    value = str(sample_builder(hit) or "")
                except (TypeError, AttributeError):
                    value = ""
                if value and value not in samples:
                    samples.append(value)
                if len(samples) >= 3:
                    break
        chapters.append(
            EvidenceChapterRef(
                chapter_id=str(row.get("chapter_id") or ""),
                chapter_number=int(row.get("chapter_number") or 0),
                title=str(row.get("title") or ""),
                hit_count=int(row.get(count_key) or 0),
                samples=samples,
            )
        )
    return chapters, max(0, len(rows) - 5)


def _term_evidence(
    report: dict[str, Any], limit: int = 5
) -> tuple[list[EvidenceTermRef], int]:
    """从 ``top_terms`` 取前 N 个词条；more_chapters 用截断前的章数计算。"""
    terms: list[EvidenceTermRef] = []
    for entry in list(report.get("top_terms") or [])[:limit]:
        refs: list[EvidenceTermChapterRef] = []
        for ref in list(entry.get("chapter_refs") or [])[:5]:
            chapter_id = str(ref.get("chapter_id") or "")
            if not chapter_id:
                continue
            refs.append(
                EvidenceTermChapterRef(
                    chapter_id=chapter_id,
                    chapter_number=int(ref.get("chapter_number") or 0),
                )
            )
        chapter_count = int(
            entry.get("chapter_count") or len(entry.get("chapters") or [])
        )
        terms.append(
            EvidenceTermRef(
                term=str(entry.get("term") or ""),
                count=int(entry.get("count") or 1),
                chapters=refs,
                more_chapters=max(0, chapter_count - len(refs)),
            )
        )
    more_terms = max(0, int(report.get("total_hit_terms") or 0) - len(terms))
    return terms, more_terms


async def _lexicon_items(
    db: AsyncSession,
    user_id: str,
    project: Project,
    chapters: Sequence[Chapter],
    config: Optional[ProjectLexiconConfig],
) -> list[HealthCheckItem]:
    report = await scan_project_chapters(
        user_id,
        project,
        chapters,
        db,
        include_chapter_samples=True,
    )
    items: list[HealthCheckItem] = []
    applied_rules = list(report.get("applied_rules") or [])
    has_extra_terms = bool(
        config is not None and (config.extra_forbidden_terms or [])
    )

    if not applied_rules and not has_extra_terms:
        items.append(
            _item(
                "lexicon.rules_not_enabled",
                "yellow",
                evidence=HealthCheckEvidence(
                    missing_target="lexicon_rules",
                    genre=(project.genre or None),
                ),
                action_code="actions.open_lexicon_config",
                action_path="lexicon-config",
            )
        )

    if not chapters:
        return items

    summaries = list(report.get("chapters") or [])

    hard_hits = int(report.get("total_hard_hits") or 0)
    if hard_hits:
        ev_chapters, more_chapters = _chapter_evidence(
            summaries,
            count_key="hard_hit_count",
            sample_key="sample_hits",
            sample_builder=lambda hit: hit.get("matched_text") or hit.get("term"),
        )
        terms, more_terms = _term_evidence(report)
        items.append(
            _item(
                "lexicon.genre_hits",
                "red",
                evidence=HealthCheckEvidence(
                    chapters=ev_chapters,
                    more_chapters=more_chapters,
                    terms=terms,
                    more_terms=more_terms,
                ),
                action_code="actions.open_lexicon_config",
                action_path="lexicon-config",
                total=hard_hits,
                chapters=int(report.get("hard_hit_chapters") or 0),
            )
        )

    script_hits = int(report.get("total_script_hits") or 0)
    if script_hits:
        ev_chapters, more_chapters = _chapter_evidence(
            summaries,
            count_key="script_hit_count",
            sample_key="sample_script_hits",
            sample_builder=lambda hit: (
                f"{hit.get('char')}→{hit.get('suggested')}"
                if hit.get("char") and hit.get("suggested")
                else ""
            ),
        )
        items.append(
            _item(
                "lexicon.script_mixed",
                "yellow",
                evidence=HealthCheckEvidence(
                    chapters=ev_chapters,
                    more_chapters=more_chapters,
                ),
                action_code="actions.open_lexicon_config",
                action_path="lexicon-config",
                total=script_hits,
            )
        )

    warnings = int(report.get("total_warnings") or 0)
    if warnings:
        ev_chapters, more_chapters = _chapter_evidence(
            summaries,
            count_key="warning_count",
            sample_key="sample_warnings",
            sample_builder=lambda hit: hit.get("term"),
        )
        items.append(
            _item(
                "lexicon.style_warnings",
                "yellow",
                evidence=HealthCheckEvidence(
                    chapters=ev_chapters,
                    more_chapters=more_chapters,
                ),
                action_code="actions.open_lexicon_config",
                action_path="lexicon-config",
                total=warnings,
                chapters=int(report.get("warning_chapters") or 0),
            )
        )
    return items


def _character_focus_names(
    chapter: Chapter, outline: Optional[Outline], outline_mode: str
) -> list[str]:
    """1-1 读 ``outline.structure.characters``；1-N 读 ``chapter.expansion_plan.character_focus``。"""
    if outline_mode == "one-to-one":
        structure = _parse_json_dict(outline.structure if outline else None)
        return normalize_character_filter_names(structure.get("characters"))
    plan = _parse_json_dict(chapter.expansion_plan)
    return normalize_character_filter_names(plan.get("character_focus"))


async def _character_item(
    db: AsyncSession,
    project: Project,
    chapters: Sequence[Chapter],
    written: Sequence[Chapter],
    characters: Sequence[Character],
) -> Optional[HealthCheckItem]:
    """角色聚焦体检：仅扫描「前 5 章待写（升序）+ 最近 5 章已写（降序）」。

    待写章优先于近写章（最早待写章最紧迫）；历史早期已写章缺焦不再告警，
    因为结构化大纲通常只覆盖近期章节。
    """
    if not chapters:
        return None
    outline_mode = project.outline_mode or "one-to-many"
    written_ids = {str(ch.id) for ch in written}
    unwritten_window = sorted(
        [ch for ch in chapters if str(ch.id) not in written_ids],
        key=lambda c: (int(c.chapter_number), str(c.id)),
    )[:5]
    recent_written_window = sorted(
        written,
        key=lambda c: (int(c.chapter_number), str(c.id)),
        reverse=True,
    )[:5]
    window = unwritten_window + recent_written_window
    outlines_by_chapter: dict[str, Outline] = {}
    if outline_mode == "one-to-one":
        outlines_by_chapter = await _load_outlines_for_chapters(db, project.id, window)
    known = {item.name.strip() for item in characters if (item.name or "").strip()}

    missing_focus_chapters: list[Chapter] = []
    unmatched_chapters: list[tuple[Chapter, list[str]]] = []
    match_counts: dict[str, tuple[int, int]] = {}
    for chapter in window:
        names = _character_focus_names(
            chapter, outlines_by_chapter.get(str(chapter.id)), outline_mode
        )
        if not names:
            missing_focus_chapters.append(chapter)
            continue
        missing = list(dict.fromkeys(name for name in names if name not in known))
        if len(missing) == len(names):
            unmatched_chapters.append((chapter, missing))
        else:
            match_counts[str(chapter.id)] = (len(names) - len(missing), len(names))

    if missing_focus_chapters:
        primary = missing_focus_chapters[0]
        chapter_id = str(primary.id)
        if outline_mode == "one-to-one":
            action_code = "actions.open_outline"
            action_path = "outline"
        else:
            action_code = "actions.open_chapters"
            action_path = f"chapters?chapterId={chapter_id}&open=plan"
        return _item(
            "characters.focus_missing",
            "yellow",
            evidence=HealthCheckEvidence(
                chapter_id=chapter_id,
                chapter_number=int(primary.chapter_number),
            ),
            action_code=action_code,
            action_path=action_path,
            chapter_number=int(primary.chapter_number),
        )

    if unmatched_chapters:
        primary = unmatched_chapters[0][0]
        aggregated = list(
            dict.fromkeys(
                name for _, missing_names in unmatched_chapters for name in missing_names
            )
        )
        return _item(
            "characters.not_in_library",
            "yellow",
            evidence=HealthCheckEvidence(
                chapter_id=str(primary.id),
                chapter_number=int(primary.chapter_number),
                names=aggregated[:5],
                more_names=max(0, len(aggregated) - 5),
            ),
            action_code="actions.open_characters",
            action_path="characters",
            chapter_number=int(primary.chapter_number),
            names="、".join(aggregated[:5]),
        )

    rep = recent_written_window[0] if recent_written_window else unwritten_window[0]
    matched, total = match_counts.get(str(rep.id), (0, 0))
    return _item(
        "characters.ok",
        "green",
        evidence=HealthCheckEvidence(
            chapter_id=str(rep.id),
            chapter_number=int(rep.chapter_number),
        ),
        chapter_number=int(rep.chapter_number),
        matched=matched,
        total=total,
    )


def _dedupe_strings(values: Sequence[str], limit: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = (value or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= limit:
            break
    return out


def _inspector_path(project_id: str, chapter_id: str) -> str:
    return (
        "/prompt-templates?tab=inspector"
        f"&projectId={project_id}&chapterId={chapter_id}"
        "&scene=chapter_generation&autoRun=1"
    )


async def _prompt_items(
    db: AsyncSession, user_id: str, project: Project, chapter: Chapter
) -> list[HealthCheckItem]:
    """复用 ``inspect_prompt``（零 LLM），只翻译与预算无关的告警码。"""
    request = PromptInspectRequest(
        scene="chapter_generation",
        project_id=project.id,
        chapter_id=chapter.id,
        full_book_budget_chars=QUICK_FULL_BOOK_BUDGET_CHARS,
    )
    # 说明：这里的宽 except 只兜「透视链路自身不可用」，会产出显式条目而不是静默降级；
    # 冷启动分支由调用方用“是否存在章节”判定，绝不靠吞 inspector_chapter_required。
    chapter_id = str(chapter.id)
    try:
        response = await inspect_prompt(db, user_id=user_id, req=request)
    except Exception as exc:  # noqa: BLE001 - 体检项不可用必须显式可见
        logger.warning("health_check: inspect_prompt 失败，跳过 prompt 类体检项: %s", exc)
        return [
            _item(
                "prompt.inspect_unavailable",
                "info",
                evidence=HealthCheckEvidence(
                    reason="inspector_error",
                    chapter_id=chapter_id,
                    chapter_number=int(chapter.chapter_number),
                ),
            )
        ]

    inspector = EvidenceInspectorLink(
        project_id=project.id,
        chapter_id=chapter_id,
        scene="chapter_generation",
    )
    action_path = _inspector_path(project.id, chapter_id)
    items: list[HealthCheckItem] = []

    duplicates = [item for item in response.anomalies if item.code == "duplicate_content"]
    if duplicates:
        pairs: list[tuple[str, str]] = []
        seen_pairs: set[tuple[str, str]] = set()
        flattened: list[str] = []
        for item in duplicates:
            keys = [key for key in item.block_keys if key]
            if len(keys) >= 2:
                pair = (keys[0], keys[1])
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    pairs.append(pair)
            flattened.extend(keys)
        items.append(
            _item(
                "prompt.duplicate_content",
                "info",
                evidence=HealthCheckEvidence(
                    pairs=pairs[:5],
                    block_keys=_dedupe_strings(flattened, 6),
                    inspector=inspector,
                ),
                action_code="actions.open_prompt_inspector",
                action_path=action_path,
            )
        )

    missing_sources = [
        item for item in response.anomalies if item.code == "source_not_injected"
    ]
    if missing_sources:
        items.append(
            _item(
                "prompt.source_not_injected",
                "info",
                evidence=HealthCheckEvidence(
                    block_keys=_dedupe_strings(
                        [key for item in missing_sources for key in item.block_keys], 6
                    ),
                    inspector=inspector,
                ),
                action_code="actions.open_prompt_inspector",
                action_path=action_path,
            )
        )
    return items


def _ban_zone_evidence_lines(project: Project) -> list[str]:
    """把禁区正文拆成可核对的条目预览（≤5 条，单行 >60 字截断）。"""
    body = _raw_ban_zone_body(project.world_rules)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines and body.strip():
        lines = [body.strip()]
    unique = list(dict.fromkeys(lines))
    return [line if len(line) <= 60 else f"{line[:60]}…" for line in unique[:5]]


def _ban_zone_items(project: Project) -> list[HealthCheckItem]:
    used = len(_raw_ban_zone_body(project.world_rules))
    world_rules_chars = len((project.world_rules or "").strip())
    items: list[HealthCheckItem] = []
    if used > BAN_ZONE_LIMIT:
        items.append(
            _item(
                "ban_zone.over_limit",
                "red",
                evidence=HealthCheckEvidence(
                    ban_zone_lines=_ban_zone_evidence_lines(project),
                    excess_chars=max(0, used - BAN_ZONE_LIMIT),
                ),
                action_code="actions.open_world_setting",
                action_path="world-setting",
                used=used,
                limit=BAN_ZONE_LIMIT,
            )
        )
    elif used > BAN_ZONE_WARN:
        items.append(
            _item(
                "ban_zone.near_limit",
                "yellow",
                evidence=HealthCheckEvidence(
                    ban_zone_lines=_ban_zone_evidence_lines(project),
                ),
                action_code="actions.open_world_setting",
                action_path="world-setting",
                used=used,
                limit=BAN_ZONE_LIMIT,
            )
        )
    if world_rules_chars > WORLD_RULES_FRONT_LIMIT:
        items.append(
            _item(
                "world_rules.too_long",
                "yellow",
                evidence=HealthCheckEvidence(
                    excess_chars=max(0, world_rules_chars - WORLD_RULES_FRONT_LIMIT),
                ),
                action_code="actions.open_world_setting",
                action_path="world-setting",
                chars=world_rules_chars,
                limit=WORLD_RULES_FRONT_LIMIT,
                inject_limit=WORLD_RULES_INJECT_LIMIT,
            )
        )
    over_fields = [
        (field, length)
        for field in ("world_time_period", "world_location", "world_atmosphere")
        if (length := len((getattr(project, field, None) or "").strip()))
        > WORLD_EXTRA_FIELD_INJECT_LIMIT
    ]
    if over_fields:
        max_chars = max(length for _, length in over_fields)
        items.append(
            _item(
                "world_fields.truncated",
                "yellow",
                evidence=HealthCheckEvidence(
                    world_fields=[field for field, _ in over_fields],
                    excess_chars=max_chars - WORLD_EXTRA_FIELD_INJECT_LIMIT,
                ),
                action_code="actions.open_world_setting",
                action_path="world-setting",
                total=len(over_fields),
                max_chars=max_chars,
                limit=WORLD_EXTRA_FIELD_INJECT_LIMIT,
            )
        )
    return items


@dataclass(frozen=True)
class _SymmetricDuplicateGroup:
    pair: tuple[str, str]
    rows: list[CharacterRelationship]
    types_by_id: dict[str, list[str]]
    primary: CharacterRelationship
    redundant: list[CharacterRelationship]


async def _collect_symmetric_duplicate_groups(
    db: AsyncSession,
    project_id: str,
    *,
    fresh: bool = False,
) -> list[_SymmetricDuplicateGroup]:
    """收集同角色对内可合并的纯对称重复关系组（隔离非对称行与全 manual 组）。"""
    stmt = select(CharacterRelationship).where(
        CharacterRelationship.project_id == project_id
    )
    if fresh:
        stmt = stmt.execution_options(populate_existing=True)
    rels = list((await db.execute(stmt)).scalars().all())
    if not rels:
        return []
    raw_types = await relationship_display_names_batch(db, rels)
    grouped: dict[tuple[str, str], list[tuple[CharacterRelationship, list[str]]]] = {}
    for rel in rels:
        from_id = str(rel.character_from_id)
        to_id = str(rel.character_to_id)
        if from_id == to_id:
            continue
        names = raw_types.get(rel.id) or []
        if not names and rel.relationship_name:
            names = [
                n.strip()
                for n in rel.relationship_name.split("、")
                if n.strip()
            ]
        types = normalize_relationship_type_set(names)
        if not (
            types and all(is_symmetric_relationship_type(t) for t in types)
        ):
            continue
        pair = tuple(sorted((from_id, to_id)))
        grouped.setdefault(pair, []).append((rel, types))

    groups: list[_SymmetricDuplicateGroup] = []
    for pair in sorted(grouped):
        entries = grouped[pair]
        sym_rows = [rel for rel, _ in entries]
        if len(sym_rows) < 2:
            continue
        if not any(rel.source != "manual" for rel in sym_rows):
            continue
        types_by_id = {rel.id: types for rel, types in entries}
        manual_rows = [rel for rel in sym_rows if rel.source == "manual"]
        if manual_rows:
            primary = min(
                manual_rows,
                key=lambda rel: (rel.created_at or datetime.max, rel.id),
            )
            redundant = [rel for rel in sym_rows if rel.source != "manual"]
        else:
            sorted_rows = sorted(
                sym_rows,
                key=lambda rel: (
                    0 if (rel.description or "").strip() else 1,
                    -len(types_by_id[rel.id]),
                    0 if rel.intimacy_level is not None else 1,
                    -(rel.intimacy_level or 0),
                    rel.created_at or datetime.max,
                    rel.id,
                ),
            )
            primary = sorted_rows[0]
            redundant = sorted_rows[1:]
        groups.append(
            _SymmetricDuplicateGroup(
                pair=pair,
                rows=sym_rows,
                types_by_id=types_by_id,
                primary=primary,
                redundant=redundant,
            )
        )
    return groups


def _world_plot_log_item(project: Project) -> Optional[HealthCheckItem]:
    hit_fields: list[str] = []
    for field in WORLD_FACT_FIELDS:
        value = getattr(project, field, None)
        if looks_like_world_plot_log(value):
            hit_fields.append(field)
    if not hit_fields:
        return None
    return _item(
        "world.plot_log_detected",
        "yellow",
        evidence=HealthCheckEvidence(world_fields=hit_fields),
        action_code="actions.open_world_setting",
        action_path="world-setting",
        total=len(hit_fields),
    )


def _world_facts_bloated_item(project: Project) -> Optional[HealthCheckItem]:
    existing = load_world_facts(project.world_facts)
    if not existing:
        return None
    valid_counts = {field: 0 for field in WORLD_FACT_FIELDS}
    for fact in existing:
        field = fact.get("field")
        if field in valid_counts:
            valid_counts[field] += 1
    if (
        all(count <= MAX_WORLD_FACTS_PER_FIELD for count in valid_counts.values())
        and len(existing) <= MAX_WORLD_FACTS_TOTAL
    ):
        return None
    compacted = merge_world_facts(existing, [])
    if len(compacted) >= len(existing):
        return None
    over_fields = [
        field
        for field in WORLD_FACT_FIELDS
        if valid_counts.get(field, 0) > MAX_WORLD_FACTS_PER_FIELD
    ]
    if not over_fields:
        over_fields = [
            field
            for field in sorted(
                WORLD_FACT_FIELDS, key=lambda f: -valid_counts.get(f, 0)
            )
            if valid_counts.get(field, 0) > 0
        ]
    if not over_fields:
        over_fields = list(WORLD_FACT_FIELDS)
    return _item(
        "world_facts.bloated",
        "info",
        evidence=HealthCheckEvidence(world_fields=over_fields),
        cleanup_action="compact_world_facts",
        total=len(existing),
        per_field_limit=MAX_WORLD_FACTS_PER_FIELD,
        limit=MAX_WORLD_FACTS_TOTAL,
        after_compact=len(compacted),
    )


async def _symmetric_duplicate_relationships_item(
    db: AsyncSession,
    project_id: str,
    characters: Sequence[Character],
) -> Optional[HealthCheckItem]:
    groups = await _collect_symmetric_duplicate_groups(db, project_id)
    if not groups:
        return None
    char_name_map = {
        str(character.id): (character.name or "").strip()
        for character in characters
    }
    all_names: list[str] = []
    seen_names: set[str] = set()
    for group in groups:
        for cid in group.pair:
            name = char_name_map.get(cid) or cid[:8]
            if name and name not in seen_names:
                seen_names.add(name)
                all_names.append(name)
    if not all_names:
        all_names = [group.pair[0][:8] for group in groups]
    more_names = max(0, len(all_names) - 5)
    redundant_total = sum(len(group.redundant) for group in groups)
    return _item(
        "relationships.symmetric_duplicates",
        "yellow",
        evidence=HealthCheckEvidence(
            names=all_names[:5],
            more_names=more_names,
        ),
        action_code="actions.open_characters",
        action_path="characters",
        cleanup_action="dedup_symmetric_relationships",
        pairs=len(groups),
        redundant=redundant_total,
    )


def _world_is_empty(project: Project) -> bool:
    return not any(
        (getattr(project, field, None) or "").strip()
        for field in ("world_time_period", "world_location", "world_atmosphere", "world_rules")
    )


def _oversized_chapter_item(written: Sequence[Chapter]) -> Optional[HealthCheckItem]:
    """单章篇幅异常过长：按实时正文字数判定，绝不信陈旧 ``word_count``。"""
    rows: list[tuple[int, Chapter]] = []
    for chapter in written:
        chars = len((chapter.content or "").strip())
        if chars > OVERSIZED_CHAPTER_WARN_CHARS:
            rows.append((chars, chapter))
    if not rows:
        return None
    rows.sort(key=lambda row: (-row[0], int(row[1].chapter_number)))
    max_chars = rows[0][0]
    severity: HealthSeverity = (
        "red" if max_chars > OVERSIZED_CHAPTER_RED_CHARS else "yellow"
    )
    threshold = (
        OVERSIZED_CHAPTER_RED_CHARS
        if severity == "red"
        else OVERSIZED_CHAPTER_WARN_CHARS
    )
    return _item(
        "chapters.oversized",
        severity,
        evidence=HealthCheckEvidence(
            chapters=[
                EvidenceChapterRef(
                    chapter_id=str(chapter.id),
                    chapter_number=int(chapter.chapter_number),
                    title=chapter.title or "",
                    hit_count=0,
                    char_count=chars,
                    samples=[],
                )
                for chars, chapter in rows[:5]
            ],
            more_chapters=max(0, len(rows) - 5),
        ),
        action_code="actions.open_oversized_chapters",
        action_path=f"chapters?chapterId={rows[0][1].id}&open=split",
        total=len(rows),
        max_chars=max_chars,
        threshold=threshold,
    )


def _embedded_heading_item(
    written: Sequence[Chapter],
) -> Optional[HealthCheckItem]:
    """正文中混入未切分的章头（第 0 份章首残留不计）。"""
    rows: list[tuple[int, Chapter, list[str]]] = []
    for chapter in written:
        hits = [
            block
            for block in detect_heading_blocks(
                chapter.content or "",
                min_chars_before_split=200,
                include_separator_only=False,
            )
            if not block.is_leading_header
        ]
        if not hits:
            continue
        samples = _dedupe_strings([block.raw_heading[:30] for block in hits], 3)
        rows.append((len(hits), chapter, samples))
    if not rows:
        return None
    rows.sort(key=lambda row: (-row[0], int(row[1].chapter_number)))
    return _item(
        "chapters.embedded_heading",
        "yellow",
        evidence=HealthCheckEvidence(
            chapters=[
                EvidenceChapterRef(
                    chapter_id=str(chapter.id),
                    chapter_number=int(chapter.chapter_number),
                    title=chapter.title or "",
                    hit_count=hit_count,
                    char_count=None,
                    samples=samples,
                )
                for hit_count, chapter, samples in rows[:5]
            ],
            more_chapters=max(0, len(rows) - 5),
        ),
        action_code="actions.open_split_chapter",
        action_path=f"chapters?chapterId={rows[0][1].id}&open=split",
        total=len(rows),
        hits=sum(row[0] for row in rows),
    )


def _import_noise_item(
    written: Sequence[Chapter],
) -> Optional[HealthCheckItem]:
    """残留发帖分隔行 / 元信息行与整章重复段落（零 LLM）。"""
    rows: list[tuple[int, Chapter, list[str]]] = []
    for chapter in written:
        content = chapter.content or ""
        lines = content.splitlines()
        raw_samples: list[str] = []
        hit_count = 0

        noise_lines = detect_forum_noise_lines(content)
        index = 0
        while index < len(noise_lines):
            group = [noise_lines[index]]
            while index + 1 < len(noise_lines):
                prev_line = noise_lines[index]
                next_line = noise_lines[index + 1]
                if any(
                    lines[between].strip()
                    for between in range(prev_line + 1, next_line)
                ):
                    break
                index += 1
                group.append(noise_lines[index])
            hit_count += 1
            sample = ""
            for line_idx in group:
                line = lines[line_idx].strip()
                if is_forum_separator_line(line):
                    sample = line[:30]
                    break
            if not sample and group:
                sample = lines[group[0]].strip()[:30]
            if sample:
                raw_samples.append(sample)
            index += 1

        dup_stats = detect_duplicate_paragraphs(content)
        hit_count += dup_stats.duplicate_count
        raw_samples.extend(dup_stats.samples)

        if hit_count < 1:
            continue
        rows.append((hit_count, chapter, _dedupe_strings(raw_samples, 3)))

    if not rows:
        return None
    rows.sort(key=lambda row: (-row[0], int(row[1].chapter_number)))
    return _item(
        "chapters.import_noise",
        "yellow",
        evidence=HealthCheckEvidence(
            chapters=[
                EvidenceChapterRef(
                    chapter_id=str(chapter.id),
                    chapter_number=int(chapter.chapter_number),
                    title=chapter.title or "",
                    hit_count=hit_count,
                    char_count=None,
                    samples=samples,
                )
                for hit_count, chapter, samples in rows[:5]
            ],
            more_chapters=max(0, len(rows) - 5),
        ),
        action_code="actions.open_chapter_editor",
        action_path=f"chapters?chapterId={rows[0][1].id}",
        total=len(rows),
        hits=sum(row[0] for row in rows),
    )


def _has_character_traits(raw: Optional[str]) -> bool:
    text = (raw or "").strip()
    if not text:
        return False
    if text.startswith("[") or text.startswith("{") or text.lower() == "null":
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return bool(text)
        if isinstance(parsed, list):
            return any(
                isinstance(item, str) and item.strip() for item in parsed
            )
        if isinstance(parsed, dict):
            return bool(parsed)
        if parsed is None:
            return False
        return bool(parsed)
    return True


def _missing_traits_item(
    characters: Sequence[Character],
    written: Sequence[Chapter],
    analyzed_character_names: set[str],
) -> Optional[HealthCheckItem]:
    """重要或已出场角色缺少性格特征标签（info，不拉低总览灯色）。"""
    missing: list[str] = []
    seen: set[str] = set()
    for character in characters:
        if bool(character.is_organization):
            continue
        name = (character.name or "").strip()
        if not name:
            continue
        role_type = (character.role_type or "").strip().lower()
        eligible = (
            role_type in ("protagonist", "antagonist")
            or name in analyzed_character_names
            or (
                len(name) >= 2
                and any(name in (chapter.content or "") for chapter in written)
            )
        )
        if not eligible:
            continue
        if _has_character_traits(character.traits):
            continue
        if name in seen:
            continue
        seen.add(name)
        missing.append(name)
    if not missing:
        return None
    return _item(
        "characters.missing_traits",
        "info",
        evidence=HealthCheckEvidence(
            names=missing[:5],
            more_names=max(0, len(missing) - 5),
        ),
        action_code="actions.open_characters",
        action_path="characters",
        total=len(missing),
    )


def _analysis_coverage_item(
    written: Sequence[Chapter], analyzed_ids: set[str]
) -> Optional[HealthCheckItem]:
    """已写章节的剧情分析覆盖滞后判定（零 LLM）。"""
    written_count = len(written)
    if written_count < 5:
        return None
    unanalyzed = [ch for ch in written if str(ch.id) not in analyzed_ids]
    recent_five = sorted(
        written,
        key=lambda ch: (int(ch.chapter_number), str(ch.id)),
        reverse=True,
    )[:5]
    ratio_triggered = len(unanalyzed) >= 3 and len(unanalyzed) / written_count >= 0.25
    tail_triggered = all(str(ch.id) not in analyzed_ids for ch in recent_five)
    if not (ratio_triggered or tail_triggered):
        return None
    ordered = sorted(
        unanalyzed,
        key=lambda ch: (int(ch.chapter_number), str(ch.id)),
        reverse=True,
    )
    ev_chapters = [
        EvidenceChapterRef(
            chapter_id=str(ch.id),
            chapter_number=int(ch.chapter_number),
            title=ch.title or "",
            hit_count=0,
            char_count=len((ch.content or "").strip()),
            samples=[],
        )
        for ch in ordered[:5]
    ]
    return _item(
        "analysis.coverage_lagging",
        "yellow",
        evidence=HealthCheckEvidence(
            chapters=ev_chapters,
            more_chapters=max(0, len(ordered) - 5),
        ),
        action_code="actions.open_chapters_analysis",
        action_path="chapters",
        analyzed=written_count - len(unanalyzed),
        written=written_count,
        missing=len(unanalyzed),
    )


def _style_profile_stale_item(
    written: Sequence[Chapter], style: Optional[WritingStyle]
) -> Optional[HealthCheckItem]:
    """全书画像采样章节明显落后于当前进度时给出 info 提示（零 LLM）。"""
    if (
        style is None
        or not is_profile_preset_id(style.preset_id)
        or not (style.profile_json or "").strip()
        or len(written) < 10
    ):
        return None
    parsed = _parse_json_dict(style.profile_json)
    raw_chapters = parsed.get("evidence_chapters")
    if not isinstance(raw_chapters, list):
        return None
    evidence_chapters = [
        item
        for item in raw_chapters
        if isinstance(item, int) and not isinstance(item, bool) and item > 0
    ]
    if not evidence_chapters:
        return None
    sampled_max = max(evidence_chapters)
    max_written = max((int(ch.chapter_number) for ch in written), default=0)
    if (
        max_written <= 0
        or (max_written - sampled_max) < 10
        or (sampled_max / max_written) > 0.5
    ):
        return None
    return _item(
        "style.profile_stale",
        "info",
        evidence=HealthCheckEvidence(missing_target="stale_style_profile"),
        action_code="actions.open_writing_styles",
        action_path="writing-styles",
        sampled_max_chapter=sampled_max,
        max_written_chapter=max_written,
        written_chapters=len(written),
    )


def _is_generic_preset_style(style: Optional[WritingStyle]) -> bool:
    """``_style_write_gate`` 拒绝 ``preset`` 的文风在读取侧的镜像判定。

    与 gate 的差别仅在于判定顺序（gate 先看 preset 条件，这里先看画像/画像行）：
    当前两者对同一批行等价；若未来 gate 调整顺序，需同步复核本函数。
    """
    if style is None:
        return False
    if (style.profile_json or "").strip():
        return False
    if is_profile_preset_id(style.preset_id):
        return False
    return style.user_id is None or (style.style_type or "") == "preset"


async def build_quick_report(
    db: AsyncSession, user_id: str, project: Project
) -> QuickHealthCheckResponse:
    chapters = await _load_chapters(db, project.id)
    written = _written_chapters(chapters)
    analysis_rows = (
        await db.execute(
            select(PlotAnalysis.chapter_id, PlotAnalysis.character_states).where(
                PlotAnalysis.project_id == project.id
            )
        )
    ).all()
    written_id_set = {str(ch.id) for ch in written}
    analyzed_ids = {
        str(cid)
        for cid, _ in analysis_rows
        if cid is not None and str(cid) in written_id_set
    }
    analyzed_character_names: set[str] = set()
    for _, states in analysis_rows:
        if isinstance(states, str):
            try:
                states = json.loads(states)
            except (TypeError, ValueError):
                states = None
        if not isinstance(states, list):
            continue
        for entry in states:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("character_name") or "").strip()
            if name:
                analyzed_character_names.add(name)
    config = await _load_config(db, project.id)
    characters = await _load_characters(db, project.id)
    notes: list[str] = []
    items: list[HealthCheckItem] = []

    # 1. 词库体检：无正文时只做“规则是否启用”判定，不做命中统计。
    items.extend(await _lexicon_items(db, user_id, project, written, config))

    # 2. 出场人物核对（近窗：前 5 章待写 + 最近 5 章已写；零章节冷启动跳过）。
    target_chapter = written[-1] if written else (chapters[-1] if chapters else None)
    if chapters:
        character_item = await _character_item(
            db, project, chapters, written, characters
        )
        if character_item is not None:
            items.append(character_item)

    # 3. 规则重复 / 上下文拥挤度（仅存在章节时；受限于 20k 预算）。
    if target_chapter is not None:
        prompt_items = await _prompt_items(db, user_id, project, target_chapter)
        items.extend(prompt_items)
        if any(item.code == "prompt.inspect_unavailable" for item in prompt_items):
            notes.append("inspector_unavailable")

    # 4. 写作禁区容量与世界规则总长。
    items.extend(_ban_zone_items(project))

    # 4a. 零 LLM 存量结构巡检（流水账 / 膨胀事实 / 对称重复关系）。
    plot_log_item = _world_plot_log_item(project)
    if plot_log_item is not None:
        items.append(plot_log_item)
    bloated_item = _world_facts_bloated_item(project)
    if bloated_item is not None:
        items.append(bloated_item)
    symmetric_item = await _symmetric_duplicate_relationships_item(
        db, project.id, characters
    )
    if symmetric_item is not None:
        items.append(symmetric_item)

    # 4b. 异常超长章节（按实时正文字数，不信任陈旧 word_count）。
    oversized = _oversized_chapter_item(written)
    if oversized is not None:
        items.append(oversized)

    embedded_heading = _embedded_heading_item(written)
    if embedded_heading is not None:
        items.append(embedded_heading)

    import_noise = _import_noise_item(written)
    if import_noise is not None:
        items.append(import_noise)

    missing_traits = _missing_traits_item(
        characters, written, analyzed_character_names
    )
    if missing_traits is not None:
        items.append(missing_traits)

    # 4c. 剧情分析覆盖滞后。
    coverage = _analysis_coverage_item(written, analyzed_ids)
    if coverage is not None:
        items.append(coverage)

    # 5. 设定完整度。
    if _world_is_empty(project):
        items.append(
            _item(
                "setup.world_missing",
                "yellow",
                evidence=HealthCheckEvidence(missing_target="world_setting"),
                action_code="actions.open_world_setting",
                action_path="world-setting",
            )
        )
    if not _raw_ban_zone_body(project.world_rules):
        items.append(
            _item(
                "setup.ban_zone_missing",
                "yellow",
                evidence=HealthCheckEvidence(missing_target="ban_zone"),
                action_code="actions.open_world_setting",
                action_path="world-setting",
            )
        )
    active_overlays = await _active_overlays(db, project.id)
    has_style, style = await _default_style_row(db, project.id)
    if not has_style or style is None:
        items.append(
            _item(
                "setup.style_missing",
                "yellow",
                evidence=HealthCheckEvidence(missing_target="writing_style"),
                action_code="actions.open_writing_styles",
                action_path="writing-styles",
            )
        )
    elif written and _is_generic_preset_style(style) and not active_overlays:
        items.append(
            _item(
                "setup.style_is_preset",
                "info",
                evidence=HealthCheckEvidence(missing_target="custom_writing_style"),
                action_code="actions.open_writing_styles",
                action_path="writing-styles",
            )
        )
    stale_profile = _style_profile_stale_item(written, style)
    if stale_profile is not None:
        items.append(stale_profile)
    if not characters:
        items.append(
            _item(
                "setup.characters_missing",
                "yellow",
                evidence=HealthCheckEvidence(missing_target="characters"),
                action_code="actions.open_characters",
                action_path="characters",
            )
        )
    has_outline = await _has_outline(db, project.id)
    if not has_outline:
        items.append(
            _item(
                "setup.outline_missing",
                "yellow",
                evidence=HealthCheckEvidence(missing_target="outline"),
                action_code="actions.open_outline",
                action_path="outline",
            )
        )

    mode = "cold_start" if not written else "normal"
    if mode == "cold_start":
        notes.append("cold_start_no_written_chapter")

    items.sort(key=lambda item: _SEVERITY_RANK.get(item.severity, 99))

    stats = HealthCheckStats(
        written_chapters=len(written),
        total_chapters=len(chapters),
        analyzed_chapters=len(analyzed_ids),
        ban_zone_used=len(_raw_ban_zone_body(project.world_rules)),
        ban_zone_limit=BAN_ZONE_LIMIT,
        world_rules_chars=len((project.world_rules or "").strip()),
        world_rules_limit=WORLD_RULES_FRONT_LIMIT,
        active_overlays=len(active_overlays),
        characters=len(characters),
        has_outline=has_outline,
        has_default_style=bool(has_style and style is not None),
        genre=project.genre or "",
    )
    return QuickHealthCheckResponse(
        overall_status=_overall_status(items),
        mode=mode,
        items=items,
        stats=stats,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 深度冲突体检（1 次 AI）
# ---------------------------------------------------------------------------

_DEEP_SYSTEM_PROMPT = (
    "你是网络小说创作规则审校助手。只输出 JSON，不输出任何解释性前后缀。"
)

_DEEP_PROMPT_TEMPLATE = """请检查下面这本小说的创作规则之间是否存在冲突或难以执行之处。

【本次界面语言】{language}
（所有 title / detail 必须使用该语言书写，不要混入其他语言。）

【文风与语感（精简）】
{style}

【写作禁区与世界观规则】
{world_rules}

【写作规范（按生效范围）】
{overlays}

【禁词与避讳摘要】
{lexicon}

请只输出如下 JSON：
{{
  "items": [
    {{
      "code": "style_rule_conflict" | "vague_instruction" | "other",
      "severity": "yellow" | "red",
      "scope": "style" | "world_rules" | "overlays" | "lexicon",
      "title": "不超过 40 字的结论标题",
      "detail": "不超过 160 字的说明，指出具体哪两条规则打架或哪句要求太虚"
    }}
  ],
  "checked_scopes": ["style", "world_rules", "overlays", "lexicon"]
}}

要求：
1. 只报真实存在的问题，最多 {max_items} 条；没有问题时 items 返回空数组。
2. 不要复述原文长句，不要给出改写后的规则全文。
3. `scope` 用于标注该结论所属的作用域；若一条结论跨多个维度或无法归入上述四类，可直接省略该字段。
4. 不要输出任何 JSON 之外的字符。
"""


def _format_language(ui_language: str) -> str:
    return "中文" if ui_language == "zh" else "English"


def _deep_validator(data: Any) -> None:
    if not isinstance(data, dict):
        raise ValueError("顶层必须是对象")
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("items 必须是数组")
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{index}] 必须是对象")
        if item.get("severity") not in ("yellow", "red"):
            raise ValueError(f"items[{index}].severity 必须是 yellow/red")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise ValueError(f"items[{index}].title 缺失或超长")


def _format_style_block(style: Optional[WritingStyle]) -> str:
    if style is None or not (style.prompt_content or "").strip():
        return "（未配置文风）"
    return (style.prompt_content or "").strip()[:1200]


def _format_overlay_block(overlays: Sequence[ProjectPromptOverlay]) -> str:
    if not overlays:
        return "（未配置写作规范）"
    lines = []
    for overlay in overlays:
        content = (overlay.content or "").strip()
        if not content:
            continue
        lines.append(f"- [{overlay.scope}] {overlay.title}：{content[:300]}")
    return "\n".join(lines) or "（未配置写作规范）"


def _format_lexicon_block(
    config: Optional[ProjectLexiconConfig], applied_rules: Sequence[str]
) -> str:
    parts = []
    if applied_rules:
        parts.append(f"生效规则：{'、'.join(applied_rules[:10])}")
    if config is not None:
        forbidden = [
            str(entry.get("term") or "")
            for entry in (config.extra_forbidden_terms or [])
            if isinstance(entry, dict) and entry.get("term")
        ]
        if forbidden:
            parts.append(f"本书额外禁词：{'、'.join(forbidden[:20])}")
        exempt = [str(term) for term in (config.exempt_terms or []) if str(term).strip()]
        if exempt:
            parts.append(f"本书放行词：{'、'.join(exempt[:20])}")
    return "\n".join(parts) or "（未配置禁词）"


_DEEP_SCOPE_ACTIONS: dict[str, tuple[str, str]] = {
    "world_rules": ("actions.open_world_setting", "world-setting"),
    "style": ("actions.open_writing_styles", "writing-styles"),
    "lexicon": ("actions.open_lexicon_config", "lexicon-config"),
}


def _deep_scope_action(
    scope: Any, project_id: str
) -> tuple[Optional[str], Optional[str]]:
    """把深度体检结论的 ``scope`` 按白名单映射为直达动作；未知或非字符串一律回退 None。"""
    if not isinstance(scope, str):
        return None, None
    key = scope.strip().lower()
    if key == "overlays":
        return (
            "actions.open_writing_rules",
            f"/prompt-templates?tab=overlays&projectId={project_id}",
        )
    return _DEEP_SCOPE_ACTIONS.get(key, (None, None))


async def build_deep_report(
    db: AsyncSession,
    user_id: str,
    project: Project,
    ai_service: Any,
    ui_language: str = "zh",
) -> DeepHealthCheckResponse:
    _, style = await _default_style_row(db, project.id)
    overlays = await _active_overlays(db, project.id)
    config = await _load_config(db, project.id)
    report = await scan_project_chapters(user_id, project, [], db)
    prompt = _DEEP_PROMPT_TEMPLATE.format(
        language=_format_language(ui_language),
        style=_format_style_block(style),
        world_rules=(project.world_rules or "（未配置世界观规则）")[:1200],
        overlays=_format_overlay_block(overlays),
        lexicon=_format_lexicon_block(config, list(report.get("applied_rules") or [])),
        max_items=MAX_DEEP_ITEMS,
    )
    try:
        payload = await ai_service.call_with_json_retry(
            prompt=prompt,
            system_prompt=_DEEP_SYSTEM_PROMPT,
            expected_type="object",
            validator=_deep_validator,
            max_retries=2,
            temperature=0.2,
            reasoning_effort="low",
        )
    except Exception as exc:  # noqa: BLE001 - 统一转成注册错误码，绝不 500
        raise ApiError(
            code="ai.health_check_parse_failed",
            raw=str(exc)[:500],
        ) from exc

    items: list[HealthCheckItem] = []
    for entry in (payload.get("items") or [])[:MAX_DEEP_ITEMS]:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code") or "other")
        severity = entry.get("severity")
        action_code, action_path = _deep_scope_action(entry.get("scope"), project.id)
        items.append(
            HealthCheckItem(
                code=f"deep.{code}",
                severity="red" if severity == "red" else "yellow",
                source="deep_ai",
                title=str(entry.get("title") or "").strip()[:200] or None,
                detail=str(entry.get("detail") or "").strip()[:500] or None,
                action_code=action_code,
                action_path=action_path,
                params={},
            )
        )
    scopes = payload.get("checked_scopes")
    checked = [str(scope) for scope in scopes] if isinstance(scopes, list) else []
    return DeepHealthCheckResponse(
        items=items,
        checked_scopes=checked or ["style", "world_rules", "overlays", "lexicon"],
        notes=["deep_ai_single_call"],
    )


# ---------------------------------------------------------------------------
# 白话调教：单轮拆解（1 次 AI）
# ---------------------------------------------------------------------------

_TUNE_SYSTEM_PROMPT = "你是小说写作规则整理助手。只输出 JSON，不输出任何解释性前后缀。"

_TUNE_PROMPT_TEMPLATE = """作者用日常语言提了一条写作意见，请把它拆成最多 {max_proposals} 条可落库的定向修改。

【本次界面语言】{language}
（title / summary / payload 内的说明文字必须使用该语言。）

【作者原话】
{feedback}

【补充上下文】
{context_hint}

【本书现状摘要】
文风：{style}
写作禁区：{ban_zone}
写作规范条数：{overlay_count}
本书额外禁词：{forbidden_terms}

请只输出如下 JSON：
{{
  "proposals": [
    {{
      "target_bucket": "lexicon_forbidden" | "lexicon_exempt" | "writing_ban_zone" | "writing_rule" | "writing_style",
      "title": "不超过 30 字的标题",
      "summary": "一句话说明为什么要放在这里",
      "payload": {{ }},
      "before_preview": "变更前（可为空字符串）",
      "after_preview": "变更后"
    }}
  ],
  "unmapped_note": "无法映射到上述五类时的说明，否则为空字符串"
}}

各落点的 payload 形状（必须严格遵守）：
- lexicon_forbidden: {{"entries":[{{"term":"词","match_mode":"literal","category":"","min_occurrences":1,"note":"","exemptions":[],"enabled":true}}]}}
- lexicon_exempt:    {{"terms":["词"]}}
- writing_ban_zone:  {{"entries":["一句不超过 40 字的禁区；不要使用【】符号"]}}
- writing_rule:      {{"scope":"chapter_generation|chapter_rewrite|plot_analysis|outline","title":"不超过 60 字","content":"不超过 300 字的具体要求"}}
- writing_style:     {{"append_text":"一到两句可追加到文风里的描述"}}

要求：
1. 只做作者明确要求的修改，不要顺手加别的规则。
2. 意见无法落到上述五类时，proposals 返回空数组并说明 unmapped_note。
3. 不要输出任何 JSON 之外的字符。
"""


def _tune_validator(data: Any) -> None:
    if not isinstance(data, dict):
        raise ValueError("顶层必须是对象")
    proposals = data.get("proposals")
    if not isinstance(proposals, list):
        raise ValueError("proposals 必须是数组")
    for index, item in enumerate(proposals):
        if not isinstance(item, dict):
            raise ValueError(f"proposals[{index}] 必须是对象")
        if item.get("target_bucket") not in VALID_TARGET_BUCKETS:
            raise ValueError(f"proposals[{index}].target_bucket 非法")
        if not isinstance(item.get("payload"), dict):
            raise ValueError(f"proposals[{index}].payload 必须是对象")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"proposals[{index}].title 缺失")


async def _style_write_gate(
    db: AsyncSession, project_id: str
) -> tuple[bool, Optional[str]]:
    """文风落点四条条件；返回 (是否允许追加, 拒绝原因码)。"""
    bound, style = await _default_style_row(db, project_id)
    if not bound or style is None:
        return False, "unbound"
    if style.user_id is None or (style.style_type or "") == "preset":
        return False, "preset"
    shared = (
        await db.execute(
            select(func.count(ProjectDefaultStyle.project_id)).where(
                ProjectDefaultStyle.style_id == style.id
            )
        )
    ).scalar_one()
    if int(shared or 0) > 1:
        return False, "shared"
    if (style.profile_json or "").strip():
        return False, "profiled"
    preset_id = style.preset_id
    if is_profile_preset_id(preset_id):
        return False, "profile_row"
    return True, None


def _normalize_proposal(
    entry: dict[str, Any], index: int
) -> Optional[TuningProposal]:
    bucket = entry.get("target_bucket")
    if bucket not in VALID_TARGET_BUCKETS:
        return None
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    title = str(entry.get("title") or "").strip()[:200]
    summary = str(entry.get("summary") or "").strip()[:400]
    if not title:
        return None

    if bucket == "lexicon_forbidden":
        entries = _coerce_extra_terms(payload.get("entries") or payload.get("terms"))
        if not entries:
            return None
        payload = {"entries": entries}
    elif bucket == "lexicon_exempt":
        terms = payload.get("terms")
        terms = [terms] if isinstance(terms, str) else terms
        cleaned = [
            str(term).strip() for term in (terms or []) if str(term).strip()
        ][:20]
        if not cleaned:
            return None
        payload = {"terms": cleaned}
    elif bucket == "writing_ban_zone":
        entries = payload.get("entries")
        entries = [entries] if isinstance(entries, str) else entries
        cleaned = [
            sanitize_ban_zone_text(str(item))[:80]
            for item in (entries or [])
            if str(item).strip()
        ][:5]
        if not cleaned:
            return None
        payload = {"entries": cleaned}
    elif bucket == "writing_rule":
        scope = payload.get("scope")
        scope = scope if scope in VALID_OVERLAY_SCOPES else "chapter_generation"
        content = str(payload.get("content") or "").strip()[:800]
        rule_title = str(payload.get("title") or title).strip()[:200]
        if not content:
            return None
        payload = {"scope": scope, "title": rule_title, "content": content}
    else:  # writing_style
        append_text = str(payload.get("append_text") or "").strip()[:600]
        if not append_text:
            return None
        payload = {"append_text": append_text}

    return TuningProposal(
        proposal_id=f"p{index + 1}",
        target_bucket=bucket,
        title=title,
        summary=summary,
        payload=payload,
        before_preview=str(entry.get("before_preview") or "")[:400],
        after_preview=str(entry.get("after_preview") or "")[:400],
    )


async def build_tune_plan(
    db: AsyncSession,
    project: Project,
    ai_service: Any,
    feedback: str,
    context_hint: Optional[str] = None,
    ui_language: str = "zh",
) -> TunePlanResponse:
    _, style = await _default_style_row(db, project.id)
    overlays = await _active_overlays(db, project.id)
    config = await _load_config(db, project.id)
    forbidden_terms = [
        str(entry.get("term") or "")
        for entry in (config.extra_forbidden_terms or []) if isinstance(entry, dict)
    ][:20] if config is not None else []
    prompt = _TUNE_PROMPT_TEMPLATE.format(
        max_proposals=MAX_PROPOSALS,
        language=_format_language(ui_language),
        feedback=(feedback or "").strip()[:1000],
        context_hint=(context_hint or "").strip()[:1000] or "（无）",
        style=_format_style_block(style)[:600],
        ban_zone=_raw_ban_zone_body(project.world_rules)[:200] or "（未设置写作禁区）",
        overlay_count=len(overlays),
        forbidden_terms="、".join(forbidden_terms) or "（无）",
    )
    try:
        payload = await ai_service.call_with_json_retry(
            prompt=prompt,
            system_prompt=_TUNE_SYSTEM_PROMPT,
            expected_type="object",
            validator=_tune_validator,
            max_retries=2,
            temperature=0.3,
            reasoning_effort="low",
        )
    except Exception as exc:  # noqa: BLE001 - 统一转成注册错误码，绝不 500
        raise ApiError(
            code="ai.health_check_parse_failed",
            raw=str(exc)[:500],
        ) from exc

    proposals: list[TuningProposal] = []
    for index, entry in enumerate((payload.get("proposals") or [])[:MAX_PROPOSALS]):
        if not isinstance(entry, dict):
            continue
        proposal = _normalize_proposal(entry, index)
        if proposal is None:
            continue
        if proposal.target_bucket == "writing_style":
            allowed, reason = await _style_write_gate(db, project.id)
            if not allowed:
                proposal = _downgrade_style_proposal(proposal, reason or "unbound")
        if proposal.target_bucket == "writing_ban_zone":
            merged = merge_ban_zone(
                project.world_rules, list(proposal.payload.get("entries") or [])
            )
            if len(_raw_ban_zone_body(merged)) > BAN_ZONE_LIMIT:
                proposal = proposal.model_copy(
                    update={
                        "safety_note_code": "safety.ban_zone_over_limit",
                        "safety_note_params": {
                            "limit": BAN_ZONE_LIMIT,
                            "used": len(_raw_ban_zone_body(merged)),
                        },
                    }
                )
        proposals.append(proposal)

    unmapped = payload.get("unmapped_note")
    unmapped_note = str(unmapped).strip()[:400] if isinstance(unmapped, str) else None
    if not proposals and not unmapped_note:
        unmapped_note = "tune_unmapped_default"
    return TunePlanResponse(
        proposals=proposals, unmapped_note=unmapped_note or None
    )


def _downgrade_style_proposal(
    proposal: TuningProposal, reason: str
) -> TuningProposal:
    """文风不可写时降级为「写作规范」，保留原意图文本。"""
    append_text = str(proposal.payload.get("append_text") or "").strip()
    return proposal.model_copy(
        update={
            "target_bucket": "writing_rule",
            "downgraded_from": "writing_style",
            "safety_note_code": f"safety.style_downgraded.{reason}",
            "safety_note_params": {},
            "payload": {
                "scope": "chapter_generation",
                "title": proposal.title[:200],
                "content": append_text[:800],
            },
            "after_preview": append_text[:400],
        }
    )


# ---------------------------------------------------------------------------
# 白话调教：落库（零 LLM，锁内重读 + 幂等）
# ---------------------------------------------------------------------------


class _Rejected(Exception):
    def __init__(self, code: str, **params: Any):
        super().__init__(code)
        self.code = code
        self.params = params


async def _apply_lexicon_forbidden(
    db: AsyncSession, project_id: str, payload: dict[str, Any]
) -> None:
    entries = _coerce_extra_terms(payload.get("entries"))
    if not entries:
        raise _Rejected("reject.empty_payload")
    config = await _load_config(db, project_id, fresh=True)
    if config is None:
        config = ProjectLexiconConfig(
            project_id=project_id,
            enabled_rule_keys=None,
            disabled_ban_refs=[],
            extra_ban_refs=[],
            extra_forbidden_terms=[],
            exempt_terms=[],
            script_mode="zh-Hans",
            enable_style_warnings=True,
        )
        db.add(config)
    # 历史数据可能含裸字符串（旧 PUT 允许 List[Any]，扫描器也接受）；这里必须
    # **转换**成对象而不是丢弃，否则采纳一条新词会把作者已有的禁词静默删掉。
    current: list[dict[str, Any]] = []
    for item in config.extra_forbidden_terms or []:
        if isinstance(item, dict) and str(item.get("term") or "").strip():
            current.append(dict(item))
        elif isinstance(item, str) and item.strip():
            current.append(build_extra_term(item))
    existing = {str(item.get("term") or "") for item in current}
    added: list[dict[str, Any]] = []
    for entry in entries:
        if entry["term"] in existing:
            continue
        existing.add(entry["term"])  # 同一 payload 内的重复条目也压掉
        added.append(entry)
    if not added:
        raise _Rejected("reject.already_exists")
    # JSON 列必须赋新 list 才会触发变更检测。
    config.extra_forbidden_terms = current + added


async def _apply_lexicon_exempt(
    db: AsyncSession, project_id: str, payload: dict[str, Any]
) -> None:
    terms = payload.get("terms")
    terms = [terms] if isinstance(terms, str) else list(terms or [])
    cleaned = [str(term).strip() for term in terms if str(term).strip()]
    if not cleaned:
        raise _Rejected("reject.empty_payload")
    config = await _load_config(db, project_id, fresh=True)
    if config is None:
        config = ProjectLexiconConfig(
            project_id=project_id,
            enabled_rule_keys=None,
            disabled_ban_refs=[],
            extra_ban_refs=[],
            extra_forbidden_terms=[],
            exempt_terms=[],
            script_mode="zh-Hans",
            enable_style_warnings=True,
        )
        db.add(config)
    current = [str(term) for term in (config.exempt_terms or [])]
    added = [term for term in dict.fromkeys(cleaned) if term not in current]
    if not added:
        raise _Rejected("reject.already_exists")
    config.exempt_terms = current + added


async def _apply_ban_zone(
    db: AsyncSession, project: Project, payload: dict[str, Any]
) -> None:
    entries = payload.get("entries")
    entries = [entries] if isinstance(entries, str) else list(entries or [])
    cleaned = [sanitize_ban_zone_text(str(entry)) for entry in entries if str(entry).strip()]
    if not cleaned:
        raise _Rejected("reject.empty_payload")

    merged = merge_ban_zone(project.world_rules, cleaned)
    if merged == (project.world_rules or ""):
        raise _Rejected("reject.already_exists")
    used = len(_raw_ban_zone_body(merged))
    if used > BAN_ZONE_LIMIT:
        # 源码是静默截断（1..100 生效），超限必须前置硬拒绝，避免作者误以为全量生效。
        raise _Rejected("reject.ban_zone_over_limit", used=used, limit=BAN_ZONE_LIMIT)
    if len(merged.strip()) > WORLD_RULES_FRONT_LIMIT:
        raise _Rejected(
            "reject.world_rules_too_long",
            chars=len(merged.strip()),
            limit=WORLD_RULES_FRONT_LIMIT,
        )
    project.world_rules = merged


async def _apply_writing_rule(
    db: AsyncSession, project_id: str, user_id: str, payload: dict[str, Any]
) -> None:
    scope = payload.get("scope")
    scope = scope if scope in VALID_OVERLAY_SCOPES else "chapter_generation"
    content = str(payload.get("content") or "").strip()
    title = str(payload.get("title") or "").strip()[:200]
    if not content:
        raise _Rejected("reject.empty_payload")
    if len(content) > 800:
        raise _Rejected("reject.content_too_long", limit=800, chars=len(content))
    if not title:
        title = content[:30]

    existing = [
        item
        for item in await _active_overlays(db, project_id, fresh=True)
        if item.scope == scope and (item.content or "").strip() == content
    ]
    if existing:
        raise _Rejected("reject.already_exists")

    max_order = (
        await db.execute(
            select(func.max(ProjectPromptOverlay.sort_order)).where(
                ProjectPromptOverlay.project_id == project_id,
                ProjectPromptOverlay.scope == scope,
            )
        )
    ).scalar_one_or_none()
    db.add(
        ProjectPromptOverlay(
            project_id=project_id,
            user_id=user_id,
            scope=scope,
            title=title,
            content=content,
            is_active=True,
            sort_order=(max_order if max_order is not None else -1) + 1,
        )
    )
    await db.flush()


async def _apply_writing_style(
    db: AsyncSession,
    project_id: str,
    payload: dict[str, Any],
    user_id: str,
) -> None:
    append_text = str(payload.get("append_text") or "").strip()
    if not append_text:
        raise _Rejected("reject.empty_payload")
    allowed, reason = await _style_write_gate(db, project_id)
    if not allowed:
        raise _Rejected(f"reject.style_gate.{reason}")
    _, style = await _default_style_row(db, project_id, fresh=True)
    if style is None:
        raise _Rejected("reject.style_missing")
    current = (style.prompt_content or "").rstrip()
    if append_text in current:
        raise _Rejected("reject.already_exists")
    style.prompt_content = f"{current}\n{append_text}" if current else append_text


async def apply_tuning(
    db: AsyncSession,
    user_id: str,
    project_id: str,
    request: TuneApplyRequest,
) -> TuneApplyResponse:
    results: list[TuningApplyResult] = []
    affected: set[str] = set()
    applied_count = 0

    prepared: list[tuple[str, dict[str, Any]]] = []
    for entry in request.proposals:
        if entry.target_bucket not in VALID_TARGET_BUCKETS:
            results.append(
                TuningApplyResult(
                    target_bucket=entry.target_bucket,
                    status="rejected",
                    code="reject.unknown_target",
                )
            )
            continue
        prepared.append((entry.target_bucket, entry.payload))

    if not prepared:
        return TuneApplyResponse(applied_count=0, results=results, affected_resources=[])

    # 写锁不可重入：临界区内只做 service 层的直接读改写，
    # 禁止调用 add_lexicon_exempt / update_lexicon_config 这类自带写锁的函数。
    async with db_write_lock(user_id):
        project = await _load_project_fresh(db, project_id)
        touched_lexicon = False
        for bucket, payload in prepared:
            try:
                if bucket == "lexicon_forbidden":
                    await _apply_lexicon_forbidden(db, project_id, payload)
                    touched_lexicon = True
                elif bucket == "lexicon_exempt":
                    await _apply_lexicon_exempt(db, project_id, payload)
                    touched_lexicon = True
                elif bucket == "writing_ban_zone":
                    await _apply_ban_zone(db, project, payload)
                elif bucket == "writing_rule":
                    await _apply_writing_rule(db, project_id, user_id, payload)
                elif bucket == "writing_style":
                    await _apply_writing_style(db, project_id, payload, user_id)
            except _Rejected as rejected:
                results.append(
                    TuningApplyResult(
                        target_bucket=bucket,
                        status="rejected",
                        code=rejected.code,
                        params=rejected.params,
                    )
                )
                continue
            results.append(TuningApplyResult(target_bucket=bucket, status="applied"))
            applied_count += 1
            if bucket.startswith("lexicon_"):
                affected.add("lexicons")
            if bucket in ("writing_ban_zone", "writing_rule", "writing_style"):
                affected.add("projects")

        await db.commit()
        if touched_lexicon:
            invalidate_lexicon_caches()

    return TuneApplyResponse(
        applied_count=applied_count,
        results=results,
        affected_resources=sorted(affected),
    )


def _compact_world_facts_counts(
    existing: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool, int, int]:
    compacted = merge_world_facts(existing, [])
    changed = len(compacted) < len(existing)
    removed = len(existing) - len(compacted) if changed else 0
    return compacted, changed, len(existing), removed


async def run_health_cleanup(
    db: AsyncSession,
    user_id: str,
    project_id: str,
    request: HealthCleanupRequest,
) -> HealthCleanupResponse:
    """零 LLM 存量结构自愈：干跑预览或加写锁执行合并/精简。"""
    action = request.action

    if action == "compact_world_facts":
        if request.dry_run:
            project = await _load_project(db, project_id)
            existing = load_world_facts(project.world_facts)
            compacted, changed, before_count, removed_count = (
                _compact_world_facts_counts(existing)
            )
            return HealthCleanupResponse(
                action=action,
                dry_run=True,
                changed=changed,
                before_count=before_count,
                after_count=len(compacted) if changed else before_count,
                removed_count=removed_count,
                affected_resources=["projects"] if changed else [],
            )

        async with db_write_lock(user_id):
            project = await _load_project_fresh(db, project_id)
            existing = load_world_facts(project.world_facts)
            compacted, changed, before_count, removed_count = (
                _compact_world_facts_counts(existing)
            )
            if changed:
                project.world_facts = json.dumps(compacted, ensure_ascii=False)
                await db.commit()
            return HealthCleanupResponse(
                action=action,
                dry_run=False,
                changed=changed,
                before_count=before_count,
                after_count=len(compacted) if changed else before_count,
                removed_count=removed_count,
                affected_resources=["projects"] if changed else [],
            )

    # action == "dedup_symmetric_relationships"
    if request.dry_run:
        groups = await _collect_symmetric_duplicate_groups(
            db, project_id, fresh=False
        )
        before_count = sum(len(group.rows) for group in groups)
        removed_count = sum(len(group.redundant) for group in groups)
        changed = removed_count > 0
        return HealthCleanupResponse(
            action=action,
            dry_run=True,
            changed=changed,
            before_count=before_count,
            after_count=before_count - removed_count,
            removed_count=removed_count,
            affected_resources=["relationships"] if changed else [],
        )

    async with db_write_lock(user_id):
        groups = await _collect_symmetric_duplicate_groups(
            db, project_id, fresh=True
        )
        if not groups:
            return HealthCleanupResponse(
                action=action,
                dry_run=False,
                changed=False,
                before_count=0,
                after_count=0,
                removed_count=0,
                affected_resources=[],
            )
        for group in groups:
            merged_types = normalize_relationship_type_set(
                [
                    type_name
                    for rel in [group.primary, *group.redundant]
                    for type_name in group.types_by_id[rel.id]
                ]
            )
            type_ids = await resolve_relationship_type_ids(
                db,
                project_id,
                merged_types,
                source="ai",
                max_auto_types=None,
            )
            await sync_relationship_links(
                db, group.primary, type_ids, merge=True
            )
            if group.primary.source == "manual":
                if (
                    not (group.primary.relationship_name or "").strip()
                    and merged_types
                ):
                    group.primary.relationship_name = "、".join(merged_types)[:100]
            else:
                if merged_types:
                    group.primary.relationship_name = "、".join(merged_types)[:100]
                intimacy_values = [
                    rel.intimacy_level
                    for rel in [group.primary, *group.redundant]
                    if rel.intimacy_level is not None
                ]
                if intimacy_values:
                    average = sum(intimacy_values) / len(intimacy_values)
                    group.primary.intimacy_level = max(
                        -100, min(100, round(average))
                    )
                lines: list[str] = []
                seen_lines: set[str] = set()
                for rel in [group.primary, *group.redundant]:
                    for line in (rel.description or "").splitlines():
                        cleaned = line.strip()
                        if cleaned and cleaned not in seen_lines:
                            seen_lines.add(cleaned)
                            lines.append(cleaned)
                group.primary.description = "\n".join(lines)

        redundant_ids = [
            rel.id for group in groups for rel in group.redundant
        ]
        await db.execute(
            delete(RelationshipTypeLink).where(
                RelationshipTypeLink.relationship_id.in_(redundant_ids)
            )
        )
        await db.execute(
            delete(CharacterRelationship).where(
                CharacterRelationship.id.in_(redundant_ids)
            )
        )
        await db.commit()

        before_count = sum(len(group.rows) for group in groups)
        removed_count = sum(len(group.redundant) for group in groups)
        changed = removed_count > 0
        return HealthCleanupResponse(
            action=action,
            dry_run=False,
            changed=changed,
            before_count=before_count,
            after_count=before_count - removed_count,
            removed_count=removed_count,
            affected_resources=["relationships"] if changed else [],
        )


# ---------------------------------------------------------------------------
# 关键节点触发探测（零 LLM）
# ---------------------------------------------------------------------------


async def _recent_completed_rewrites(
    db: AsyncSession, project_id: str
) -> list[RegenerationTask]:
    cutoff = _naive_utcnow() - timedelta(hours=REWRITE_WINDOW_HOURS)
    result = await db.execute(
        select(RegenerationTask)
        .where(
            RegenerationTask.project_id == project_id,
            RegenerationTask.status == "completed",
            RegenerationTask.created_at >= cutoff,
        )
        .order_by(RegenerationTask.created_at.desc())
    )
    return list(result.scalars().all())


async def build_triggers(
    db: AsyncSession, project: Project
) -> HealthTriggersResponse:
    chapters = await _load_chapters(db, project.id)
    written = _written_chapters(chapters)
    triggers: list[HealthTriggerItem] = []

    tasks = await _recent_completed_rewrites(db, project.id)
    per_chapter: dict[str, list[RegenerationTask]] = {}
    for task in tasks:
        per_chapter.setdefault(task.chapter_id, []).append(task)

    repeated = [items for items in per_chapter.values() if len(items) >= 2]
    if repeated or len(tasks) >= 3:
        latest = tasks[0] if tasks else None
        instructions = []
        for task in tasks:
            text = (task.custom_instructions or "").strip()
            if text and text not in instructions:
                instructions.append(text[:120])
            if len(instructions) >= 3:
                break
        triggers.append(
            HealthTriggerItem(
                key="consecutive_rewrites",
                priority=TRIGGER_PRIORITY["consecutive_rewrites"],
                fingerprint=str(latest.id) if latest is not None else "none",
                params={
                    "attempts": max((len(items) for items in per_chapter.values()), default=len(tasks)),
                    "total": len(tasks),
                    "instructions": instructions,
                },
            )
        )

    world_empty = _world_is_empty(project)
    if not written and not world_empty and (
        not _raw_ban_zone_body(project.world_rules)
        and not await _active_overlays(db, project.id)
    ):
        triggers.append(
            HealthTriggerItem(
                key="post_setup",
                priority=TRIGGER_PRIORITY["post_setup"],
                fingerprint="setup",
                params={},
            )
        )

    if len(written) >= MILESTONE_STEP:
        bucket = len(written) // MILESTONE_STEP
        triggers.append(
            HealthTriggerItem(
                key="milestone_chapters",
                priority=TRIGGER_PRIORITY["milestone_chapters"],
                fingerprint=f"milestone:{bucket}",
                params={"written": len(written), "step": MILESTONE_STEP},
            )
        )

    triggers.sort(key=lambda item: item.priority)
    return HealthTriggersResponse(triggers=triggers, written_chapters=len(written))
