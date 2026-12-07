"""通用确定性门禁引擎 L1（ChapterVerifyGate）。

纯规则实现，**全题材零硬编码**：不按 ``genre`` 分支、不内置任何题材词条，
只消费调用方注入的扫描结果、跨章复读命中与通用套话/结构标记统计。
返回的提示文本只描述「当前这一条命中」，绝不把整张词表拼进 ``reason``
（避免词表通过前端/日志外泄）。

运行期约束：

1. :func:`evaluate_chapter_l1` 为纯函数（只读输入、无副作用），可安全在
   生成主流程里同步调用；
2. :func:`run_chapter_verify_gate_l1` 只做只读查询，绝不获取数据库写锁；
   任何异常都降级为 ``available=False, passed=True``（门禁不可用不阻断生成），
   日志只记录异常类名，绝不打印章节正文。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import Organization
from app.models.writing_style import WritingStyle
from app.services.lexicon_service import from_cfl_lexicon_key, resolve_project_scanner
from app.services.repetition_detector import (
    detect_cross_chapter_repetitions,
    split_paragraphs_with_offsets,
)
from app.services.style_cliche_lexicon import (
    DEFAULT_CLICHE_PHRASES,
    STRUCTURAL_AI_MARKERS,
)
from app.services.style_profile import (
    extract_rendered_signature_words,
    profile_preset_id,
)

__all__ = [
    "SOURCE_PRIORITY",
    "GateThresholds",
    "GateReport",
    "PatchTarget",
    "evaluate_chapter_l1",
    "run_chapter_verify_gate_l1",
]

logger = get_logger(__name__)

_LEVEL = "L1"
_EM_DASH_MARKER = "——"

# 命中来源优先级：词库硬禁词最先修，套话提示最后修。
SOURCE_PRIORITY: dict[str, int] = {
    "lexicon": 0,
    "script": 1,
    "repetition": 2,
    "contract_l2": 3,
    "cliche_quota": 4,
}
_SOURCE_PRIORITY = SOURCE_PRIORITY

_WHITESPACE_RE = re.compile(r"\s+")
# 画像渲染行里的「作者高频语感词」是顿号/逗号/斜杠等分隔的自由文本。
_SIGNATURE_SPLIT_RE = re.compile(r"[、，,；;。.\s/｜|（）()【】\[\]：:]+")
# 别名/地点字段可能是 JSON 数组，也可能是分隔符字符串。
_ALIAS_SPLIT_RE = re.compile(r"[、，,；;/\|｜\n\r]+")

_MASK_CHAR = "\x00"

_DEFAULT_FIX_HINTS: dict[str, str] = {
    "lexicon": "替换为符合题材语境的通用表达",
    "script": "统一为同一字形体系中的对应写法",
    "repetition": "改写该片段，避免与近期章节逐字重复",
    "cliche_quota": "改写为具体动作、细节或场景描写，避免同类表达集中堆叠",
}


@dataclass
class GateThresholds:
    """L1 门禁阈值（默认值按中文长篇通行密度设定，调用方可整体覆盖）。"""

    cliche_min_count: int = 4
    cliche_min_per_10k: float = 8.0
    structural_marker_min_count: int = 3
    structural_marker_min_per_10k: float = 6.0
    em_dash_min_count: int = 8
    em_dash_min_per_10k: float = 20.0
    recent_chapter_window: int = 10


@dataclass
class PatchTarget:
    """一条需要修改的定位项。"""

    paragraph_index: int
    source: str
    severity: str
    reason: str
    fix_hint: str
    matched_text: str = ""
    source_chapters: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "paragraph_index": self.paragraph_index,
            "source": self.source,
            "severity": self.severity,
            "reason": self.reason,
            "fix_hint": self.fix_hint,
            "matched_text": self.matched_text,
            "source_chapters": list(self.source_chapters),
        }


@dataclass
class GateReport:
    """L1 门禁结果快照。"""

    available: bool
    passed: bool
    level: str
    hard_hit_count: int = 0
    script_hit_count: int = 0
    cliche_alert_count: int = 0
    repetition_hit_count: int = 0
    patch_targets: list[PatchTarget] = field(default_factory=list)
    elapsed_ms: float = 0.0
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "passed": self.passed,
            "level": self.level,
            "hard_hit_count": self.hard_hit_count,
            "script_hit_count": self.script_hit_count,
            "cliche_alert_count": self.cliche_alert_count,
            "repetition_hit_count": self.repetition_hit_count,
            "patch_targets": [target.to_dict() for target in self.patch_targets],
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _elapsed_ms(started_at: float) -> float:
    return round((time.perf_counter() - started_at) * 1000.0, 2)


def _field(value: Any, names: Sequence[str], default: Any = None) -> Any:
    """按键名/属性名读取字段，兼容 dataclass 报告与同类 dict。"""

    if value is None:
        return default
    if isinstance(value, dict):
        for name in names:
            if name in value:
                return value[name]
        return default
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _normalize_terms(terms: Iterable[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for term in terms or ():
        if not isinstance(term, str):
            continue
        value = term.strip()
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return normalized


def _locate_paragraph_index(
    offset: Any,
    paragraphs: Sequence[tuple[int, int, int, str]],
) -> int:
    """把字符偏移映射到自然段编号。

    优先 ``start <= offset < end``；``offset == end`` 归属该段（句末位置）。
    落在段间空白/换行或首尾之外时就近归属，距离相同取较前段落。
    """

    if not paragraphs:
        return 0
    if not isinstance(offset, int) or isinstance(offset, bool):
        return paragraphs[0][0]

    for index, start, end, _text in paragraphs:
        if start <= offset < end:
            return index
    for index, _start, end, _text in paragraphs:
        if offset == end:
            return index

    best_index = paragraphs[0][0]
    best_distance: Optional[int] = None
    for index, start, end, _text in paragraphs:
        if offset < start:
            distance = start - offset
        elif offset > end:
            distance = offset - end
        else:
            distance = 0
        if best_distance is None or distance < best_distance:
            best_index = index
            best_distance = distance
    return best_index


def _count_phrase_occurrences(
    paragraph: str,
    phrases: Sequence[str],
) -> dict[str, int]:
    """按词长降序匹配并用等长占位符抹除，避免子串重叠重复计数。"""

    counts: dict[str, int] = {}
    if not paragraph or not phrases:
        return counts
    masked = paragraph
    for phrase in phrases:
        count = masked.count(phrase)
        if not count:
            continue
        counts[phrase] = count
        masked = masked.replace(phrase, _MASK_CHAR * len(phrase))
    return counts


def _filter_phrase_list(
    phrases: Iterable[str],
    exempt_terms: set[str],
    excluded_terms: set[str],
) -> list[str]:
    """去重、剔除豁免词与归属其它分组的重叠词，返回按词长降序的列表。"""

    ordered = sorted(
        {phrase for phrase in phrases if isinstance(phrase, str) and phrase.strip()},
        key=len,
        reverse=True,
    )
    return [
        phrase
        for phrase in ordered
        if phrase not in exempt_terms and phrase not in excluded_terms
    ]


def _restore_sources(sources: Any) -> list[str]:
    restored: list[str] = []
    if isinstance(sources, str):
        sources = (sources,)
    for source in sources or ():
        if not isinstance(source, str) or not source.strip():
            continue
        try:
            key = from_cfl_lexicon_key(source)
        except Exception:  # 键还原失败不应影响门禁：保留原始键
            key = source
        if key not in restored:
            restored.append(key)
    return restored


# ---------------------------------------------------------------------------
# 核心评估
# ---------------------------------------------------------------------------


def evaluate_chapter_l1(
    content: str,
    *,
    scan_report: Optional[Any] = None,
    recent_chapters: Sequence[dict[str, Any]] = (),
    exempt_entities: Iterable[str] = (),
    author_exempt_terms: Iterable[str] = (),
    thresholds: Optional[GateThresholds] = None,
) -> GateReport:
    """对单章执行 L1 确定性门禁，返回只读报告。"""

    started_at = time.perf_counter()
    cfg = thresholds or GateThresholds()
    text = content if isinstance(content, str) else ""

    if not text.strip():
        return GateReport(
            available=True,
            passed=True,
            level=_LEVEL,
            elapsed_ms=_elapsed_ms(started_at),
        )

    paragraphs = split_paragraphs_with_offsets(text)
    patch_targets: list[PatchTarget] = []
    hard_hit_count = 0
    script_hit_count = 0
    cliche_alert_count = 0

    # ---- 信号 1：词库硬禁词 + 简繁混写 ----
    if scan_report is not None:
        hard_hits = _field(scan_report, ("hits", "hard_hits"), []) or []
        for hit in hard_hits:
            term = _field(hit, ("term",), "") or ""
            matched_text = _field(hit, ("matched_text",), "") or term
            paragraph_index = _locate_paragraph_index(
                _field(hit, ("start",)), paragraphs
            )
            sources = _restore_sources(_field(hit, ("sources",), ()))
            hard_hit_count += 1
            reason = f"命中硬禁词「{term}」"
            if sources:
                reason += "（来源：" + "、".join(sources) + "）"
            patch_targets.append(
                PatchTarget(
                    paragraph_index=paragraph_index,
                    source="lexicon",
                    severity="high",
                    reason=reason,
                    fix_hint=(_field(hit, ("note",), "") or "").strip()
                    or _DEFAULT_FIX_HINTS["lexicon"],
                    matched_text=str(matched_text),
                )
            )

        script_hits = _field(scan_report, ("script_hits",), []) or []
        for script_hit in script_hits:
            char = _field(script_hit, ("char",), "") or ""
            suggested = _field(script_hit, ("suggested",), "") or ""
            mode = _field(script_hit, ("mode",), "") or ""
            paragraph_index = _locate_paragraph_index(
                _field(script_hit, ("index",)), paragraphs
            )
            script_hit_count += 1
            reason = f"简繁混写：「{char}」应为「{suggested}」"
            if mode:
                reason += f"（{mode}）"
            patch_targets.append(
                PatchTarget(
                    paragraph_index=paragraph_index,
                    source="script",
                    severity="high",
                    reason=reason,
                    fix_hint=_DEFAULT_FIX_HINTS["script"],
                    matched_text=str(char),
                )
            )

    # ---- 信号 2：套话与结构标记双阈值（同段合并按词长降序统一掩码，防止跨组子串双报） ----
    effective_chars = len(_WHITESPACE_RE.sub("", text))
    author_terms = set(_normalize_terms(author_exempt_terms))
    structural_set = set(
        _filter_phrase_list(STRUCTURAL_AI_MARKERS, author_terms, set())
    )
    cliche_set = set(
        _filter_phrase_list(
            DEFAULT_CLICHE_PHRASES, author_terms, set(STRUCTURAL_AI_MARKERS)
        )
    )
    combined_phrases = sorted(structural_set | cliche_set, key=len, reverse=True)

    phrase_alerts: list[tuple[str, int, float, list[tuple[int, int]]]] = []
    if combined_phrases and effective_chars > 0:
        per_paragraph: list[tuple[int, dict[str, int]]] = []
        totals: dict[str, int] = {}
        for paragraph_index, _start, _end, paragraph_text in paragraphs:
            counts = _count_phrase_occurrences(paragraph_text, combined_phrases)
            per_paragraph.append((paragraph_index, counts))
            for phrase, count in counts.items():
                totals[phrase] = totals.get(phrase, 0) + count

        for phrase, total in totals.items():
            if phrase == _EM_DASH_MARKER:
                min_count = cfg.em_dash_min_count
                min_per_10k = cfg.em_dash_min_per_10k
            elif phrase in structural_set:
                min_count = cfg.structural_marker_min_count
                min_per_10k = cfg.structural_marker_min_per_10k
            else:
                min_count = cfg.cliche_min_count
                min_per_10k = cfg.cliche_min_per_10k
            if total < min_count:
                continue
            per_10k = total / effective_chars * 10000.0
            if per_10k < min_per_10k:
                continue
            distribution = sorted(
                (
                    (paragraph_index, counts[phrase])
                    for paragraph_index, counts in per_paragraph
                    if counts.get(phrase)
                ),
                key=lambda item: (-item[1], item[0]),
            )
            clustered = [item for item in distribution if item[1] >= 2]
            selected = clustered[:2] if len(clustered) >= 2 else distribution[:1]
            phrase_alerts.append((phrase, total, per_10k, selected))

    for phrase, total, per_10k, distribution in phrase_alerts:
        cliche_alert_count += 1
        reason = (
            f"套话/结构表达高频：「{phrase}」全章 {total} 次"
            f"（密度 {per_10k:.1f}/万字）"
        )
        for paragraph_index, _count in distribution:
            patch_targets.append(
                PatchTarget(
                    paragraph_index=paragraph_index,
                    source="cliche_quota",
                    severity="medium",
                    reason=reason,
                    fix_hint=_DEFAULT_FIX_HINTS["cliche_quota"],
                    matched_text=phrase,
                )
            )

    # ---- 信号 3：跨章复读 ----
    repetition_hits = detect_cross_chapter_repetitions(
        text,
        recent_chapters,
        exempt_terms=exempt_entities,
        max_recent_chapters=cfg.recent_chapter_window,
    )
    for hit in repetition_hits:
        chapters = [
            int(number)
            for number in (getattr(hit, "source_chapters", None) or [])
            if isinstance(number, int) and not isinstance(number, bool)
        ]
        matched_text = getattr(hit, "matched_text", "") or ""
        reason = f"跨章复读「{matched_text}」"
        if chapters:
            reason += "（见于第" + "、".join(str(number) for number in chapters) + "章）"
        patch_targets.append(
            PatchTarget(
                paragraph_index=int(getattr(hit, "paragraph_index", 0) or 0),
                source="repetition",
                severity="high",
                reason=reason,
                fix_hint=_DEFAULT_FIX_HINTS["repetition"],
                matched_text=matched_text,
                source_chapters=chapters,
            )
        )

    patch_targets.sort(
        key=lambda target: (
            _SOURCE_PRIORITY.get(target.source, len(_SOURCE_PRIORITY)),
            target.paragraph_index,
            target.matched_text,
        )
    )

    repetition_hit_count = len(repetition_hits)
    passed = (
        hard_hit_count == 0
        and script_hit_count == 0
        and cliche_alert_count == 0
        and repetition_hit_count == 0
    )

    return GateReport(
        available=True,
        passed=passed,
        level=_LEVEL,
        hard_hit_count=hard_hit_count,
        script_hit_count=script_hit_count,
        cliche_alert_count=cliche_alert_count,
        repetition_hit_count=repetition_hit_count,
        patch_targets=patch_targets,
        elapsed_ms=_elapsed_ms(started_at),
    )


# ---------------------------------------------------------------------------
# 运行期装配（只读数据库）
# ---------------------------------------------------------------------------


def _signature_words_from_profile_json(raw: Optional[str]) -> str:
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    fingerprint = data.get("fingerprint")
    if not isinstance(fingerprint, dict):
        return ""
    words = fingerprint.get("signature_words")
    if isinstance(words, str):
        return words
    if isinstance(words, list):
        return "、".join(
            word.strip() for word in words if isinstance(word, str) and word.strip()
        )
    return ""


def _split_signature_words(raw: str) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    return _normalize_terms(_SIGNATURE_SPLIT_RE.split(raw))


def _parse_alias_values(raw: Any) -> list[str]:
    """解析别名/地点字段：兼容 JSON 数组、JSON 字符串与分隔符字符串。"""

    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [
            value.strip()
            for value in raw
            if isinstance(value, str) and value.strip()
        ]
    if not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text:
        return []

    try:
        loaded = json.loads(text)
    except (TypeError, ValueError):
        loaded = None
    if isinstance(loaded, list):
        return [
            value.strip()
            for value in loaded
            if isinstance(value, str) and value.strip()
        ]
    if isinstance(loaded, str):
        return [loaded.strip()] if loaded.strip() else []

    return [part.strip() for part in _ALIAS_SPLIT_RE.split(text) if part.strip()]


async def _load_author_exempt_terms(
    db: Any,
    project: Any,
    style_content: Optional[str],
) -> list[str]:
    """提取原作者高频语感词：优先用本次注入的渲染文本，否则回查项目画像。"""

    if style_content:
        try:
            extracted = _split_signature_words(
                extract_rendered_signature_words(style_content)
            )
            if extracted:
                return extracted
        except Exception:
            pass

    project_id = getattr(project, "id", None)
    if not project_id:
        return []
    try:
        style = (
            await db.execute(
                select(WritingStyle).where(
                    WritingStyle.preset_id == profile_preset_id(str(project_id))
                )
            )
        ).scalar_one_or_none()
    except Exception:
        return []
    if style is None:
        return []

    raw = ""
    try:
        raw = extract_rendered_signature_words(
            getattr(style, "prompt_content", None) or ""
        )
    except Exception:
        raw = ""
    if not raw:
        raw = _signature_words_from_profile_json(
            getattr(style, "profile_json", None)
        )
    return _split_signature_words(raw)


async def _collect_exempt_entities(db: Any, project_id: Any) -> list[str]:
    """汇总项目内的角色名、别名、组织名与组织所在地作为复读豁免词。"""

    if not project_id:
        return []

    entities: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        if not isinstance(value, str):
            return
        text = value.strip()
        if len(text) < 2 or text in seen:
            return
        seen.add(text)
        entities.append(text)

    rows = (
        await db.execute(
            select(Character.name, Character.aliases).where(
                Character.project_id == project_id
            )
        )
    ).all()
    for name, aliases in rows:
        add(name)
        for alias in _parse_alias_values(aliases):
            add(alias)

    locations = (
        await db.execute(
            select(Organization.location).where(
                Organization.project_id == project_id
            )
        )
    ).all()
    for (location,) in locations:
        for part in _parse_alias_values(location):
            if len(part) <= 20:
                add(part)

    return entities


async def _load_recent_chapters(
    db: Any,
    project_id: Any,
    chapter: Any,
    window: int,
) -> list[dict[str, Any]]:
    """读取同项目最近 ``window`` 章（排除当前章、正向章号只取更早章节）。"""

    if not project_id or window <= 0:
        return []

    statement = select(Chapter.chapter_number, Chapter.content).where(
        Chapter.project_id == project_id,
        Chapter.content.isnot(None),
        func.length(func.trim(Chapter.content)) > 0,
    )
    chapter_id = getattr(chapter, "id", None)
    if chapter_id:
        statement = statement.where(Chapter.id != chapter_id)
    chapter_number = getattr(chapter, "chapter_number", None)
    if (
        isinstance(chapter_number, int)
        and not isinstance(chapter_number, bool)
        and chapter_number > 0
    ):
        statement = statement.where(Chapter.chapter_number < chapter_number)
    statement = statement.order_by(Chapter.chapter_number.desc()).limit(window)

    rows = (await db.execute(statement)).all()
    recent: list[dict[str, Any]] = []
    for number, content in rows:
        try:
            parsed_number = int(number)
        except (TypeError, ValueError):
            parsed_number = 0
        recent.append(
            {"chapter_number": parsed_number, "content": content or ""}
        )
    return recent


async def run_chapter_verify_gate_l1(
    db: AsyncSession,
    *,
    user_id: str,
    project: Project,
    chapter: Chapter,
    content: str,
    style_content: Optional[str] = None,
    thresholds: Optional[GateThresholds] = None,
) -> dict[str, Any]:
    """装配项目上下文后执行 L1 门禁；任何异常安全降级，绝不阻断生成。"""

    started_at = time.perf_counter()
    cfg = thresholds or GateThresholds()

    if db is None or project is None:
        return GateReport(
            available=False,
            passed=True,
            level=_LEVEL,
            elapsed_ms=_elapsed_ms(started_at),
        ).to_dict()

    try:
        text = content if isinstance(content, str) else ""
        if not text.strip():
            return GateReport(
                available=True,
                passed=True,
                level=_LEVEL,
                elapsed_ms=_elapsed_ms(started_at),
            ).to_dict()
        project_id = getattr(project, "id", None)

        author_terms = await _load_author_exempt_terms(db, project, style_content)
        entities = await _collect_exempt_entities(db, project_id)
        recent = await _load_recent_chapters(
            db, project_id, chapter, cfg.recent_chapter_window
        )

        scanner, _script_mode, _meta = await resolve_project_scanner(
            user_id, project, db
        )
        chapter_number = getattr(chapter, "chapter_number", None)
        title = getattr(chapter, "title", None) or ""
        label = f"第{chapter_number}章 {title}".strip() if chapter_number is not None else title
        scan_report = scanner.scan_text(text, label=label)

        report = evaluate_chapter_l1(
            text,
            scan_report=scan_report,
            recent_chapters=recent,
            exempt_entities=entities,
            author_exempt_terms=author_terms,
            thresholds=cfg,
        )
        report.elapsed_ms = _elapsed_ms(started_at)
        return report.to_dict()
    except Exception as exc:  # 门禁不可用不得阻断生成，也不得把正文写进日志或报告
        logger.warning("章节门禁 L1 降级：%s", type(exc).__name__)
        return GateReport(
            available=False,
            passed=True,
            level=_LEVEL,
            elapsed_ms=_elapsed_ms(started_at),
            error=type(exc).__name__,
        ).to_dict()
