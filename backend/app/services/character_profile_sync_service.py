"""角色/组织档案同步服务（issue #174）。

档案此前「写一次就不再更新」：导入时生成，之后续写的章节不会回流。本服务把
新写出的章节里的信息回流到 `characters` 的档案字段，并且**不覆盖用户手改过的内容**：

- 水位：`profile_synced_through_chapter` 记录该档案已同步到的章节号，只处理
  `profile_synced_through_chapter < 章节号 <= through_chapter` 的新章节；
  没有新章节的角色不发起任何 AI 调用。
- 写回：逐字段比较「当前值」与 `ai_profile_snapshot` 里的旧值。两者相等说明
  字段没被手改过，允许覆盖并把新值写进快照；不相等说明用户改过，跳过该字段并
  计入 `fields_preserved`。快照缺失（首次同步）时允许覆盖。
- 幂等：同一 `through_chapter` 再跑一次是 no-op（水位已越过，零 AI 调用零写入）。
- 异常：`ai.content_filtered` 按「多章对半拆批 → 单章正文二分」降级重试（issue #193），
  降到最小粒度仍被拦才记入 `skipped`；`ai.output_truncated` 不重试、直接记 `skipped`；
  其余异常照常上抛。
- 超时：单次模型调用带看门狗 `_PROFILE_CALL_TIMEOUT_SECONDS`，超时/httpx 超时重试
  `_PROFILE_CALL_TIMEOUT_RETRIES` 次；仍超时则记 `ai.timeout` 到 `skipped` 并继续其余批
  （不二分、不上抛），水位停在该批之前。
- 大章：单章正文超过 `_MAX_SINGLE_CALL_CHARS` 时先按段落边界递归对半切到上限内，
  再按 `_PROMPT_CHAR_BUDGET` 归批；切片渲染带「第 x/y 段」标注。
- 水位只按连续覆盖推进：某章的切片全部成功才算 covered，水位停在该档案提及章节序列里
  「从起点连续成功的最长前缀」的最大章号，失败章节下一轮 `start = marker + 1` 会重新覆盖。
- 进度：`on_progress(done_batches, total_batches)` 按文本批回调（含已 skipped 的批），
  批总数与 `estimate_refresh()["calls_min"]` 同源同算法。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import Organization, OrganizationMember
from app.services.import_validators import looks_like_profile_narration
from app.services.profile_prompt_rules import (
    FACTS_FIELD_BOUNDARIES,
    PROSE_FIELD_BOUNDARIES,
)
from app.services.world_facts import (
    load_world_facts,
    merge_world_facts,
    validate_world_facts_claims,
)
from app.services.profile_facts import (
    ORG_EXCLUDED_FIELDS,
    PROFILE_FACTS_PROMPT_ENABLED,
    assess_field_diff_quality,
    filter_org_profile_values,
    merge_profile_facts,
    render_profile,
    resolve_profile_fields,
)

logger = get_logger(__name__)

# 允许 AI 回流的档案字段
PROFILE_FIELDS = ("personality", "background", "appearance", "preferences", "current_state")

# 允许 AI 回流的世界设定字段（title/theme/genre/description 不动）
WORLD_FIELDS = ("world_time_period", "world_location", "world_atmosphere", "world_rules")

# 不可重试的错误码：记入 skipped 后继续处理其他批次
# （`ai.timeout` 是看门狗耗尽重试后自产的降级码：不二分、不上抛、只记 skipped）
NON_RETRYABLE_CODES = frozenset({"ai.content_filtered", "ai.output_truncated", "ai.timeout"})

# 只有内容审核拦截允许降级重试；`ai.output_truncated` 语义不变（不重试）
CONTENT_FILTERED_CODE = "ai.content_filtered"
# 单次模型调用连续超时后的降级错误码
TIMEOUT_CODE = "ai.timeout"

# 单次模型调用的看门狗时限（秒）与超时重试次数（1 → 最多 2 次尝试）
_PROFILE_CALL_TIMEOUT_SECONDS = 180.0
_PROFILE_CALL_TIMEOUT_RETRIES = 1

# 单次 AI 调用最多覆盖的角色数，避免提示词里塞进整本项目
_CHARACTERS_PER_CALL = 5
# 单次 AI 调用的章节正文预算（字符）。超出的章节拆分到下一批，不截断正文。
_PROMPT_CHAR_BUDGET = 8000
# 单章正文超过该上限时先按段落边界对半切分（避免单次调用喂进 8 万字符卡死上游）
_MAX_SINGLE_CALL_CHARS = 24000
# 单章正文二分后的最小切片长度（字符）：短于等于该值不再切，直接记 skipped。
_MIN_SLICE_CHARS = 600

_SYSTEM_PROMPT = (
    "你是小说设定档案维护助手。只依据给定章节正文更新档案，不得臆造正文中"
    "没有出现的信息。输出严格 JSON，不要额外解释。\n"
    "档案字段硬约束：\n"
    "1. personality 只写稳定的性格特质（形容词或短句），禁止复述情节、对话、"
    "他人的评价事件；\n"
    "2. appearance 只写稳定的外貌与常驻装束，禁止写「被…之后露出」「曾在…时」"
    "这类一次性事件或状态变化；\n"
    "3. current_state 才是承载「最近发生了什么/当前处境」的字段；\n"
    "4. 正文确实没有描写时宁可留空（\"\"），不要拿情节凑数。\n"
) + "\n" + PROSE_FIELD_BOUNDARIES

_PROMPT_TEMPLATE = """请根据下列章节正文，更新角色/组织档案。

【待更新档案】
{profiles}

【章节正文】
{chapters}

输出 JSON（顶层对象）：
{{
  "characters": [
    {{
      "name": "档案名称（必须与上面列出的名称完全一致）",
      "fields": {{
        "personality": "稳定的性格特质（形容词/短句），无新信息填 null；组织不要输出该字段",
        "background": "背景故事，无新信息填 null",
        "appearance": "稳定的外貌与常驻装束，无新信息填 null",
        "preferences": "跨章稳定的习惯与偏好（香氛/饮食忌口/随身器物/固定习惯），无新信息填 null；组织不要输出该字段",
        "current_state": "当前处境与心理状态，无新信息填 null"
      }},
      "organizations": [
        {{"organization_name": "组织名称", "position": "职位", "status": "active"}}
      ]
    }}
  ]
}}

规则：
1. 只输出相对现有档案有实质变化的字段；没有变化或正文无依据的字段填 null。
2. 不要把现有档案原样复述一遍。
3. organizations 只列出本章新出现或发生变化的组织从属关系；没有则给空数组。
4. 未在上面列出名称的角色一律不要输出。
5. personality/appearance 只写稳定特质与常驻样貌；事件、对话、他人评价、状态变化
   写进 current_state 或 background，不要写进这两个字段。正文没有描写时宁可留空，
   不要用情节凑数。"""

# issue #190：facts 版模板。字段本体与引文规则必须与拆书导入的
# CHARACTERS_BATCH_GENERATION_FACTS 保持一致，否则两条写入路径会产出不同口径的档案。
_PROMPT_TEMPLATE_FACTS = """请根据下列章节正文，更新角色/组织档案。

【待更新档案】
{profiles}

【章节正文】
{chapters}

输出 JSON（顶层对象）：
{{
  "characters": [
    {{
      "name": "档案名称（必须与上面列出的名称完全一致）",
      "profile_facts": [
        {{
          "field": "personality",
          "claim": "性情沉稳",
          "quote": "他听完只是点了点头，没有说话",
          "chapter_number": 12,
          "inferred": false
        }}
      ],
      "organizations": [
        {{"organization_name": "组织名称", "position": "职位", "status": "active"}}
      ]
    }}
  ]
}}

""" + FACTS_FIELD_BOUNDARIES + """

规则：
1. 只输出相对现有档案有实质变化的事实；某角色没有新依据就返回空数组，不要复述现有档案。
2. quote 必须从【章节正文】里逐字复制，至少 8 个字；禁止改写、拼接、补字，禁止含省略号。
   正文找不到就只能不写。
3. chapter_number 必须是该引文实际所在的章号。
4. inferred 只有 personality 允许为 true，且只能极少量兜底（正文只有行为描写、没有直述性格词时最多 1-2 条）；
   其余字段必须 false。**优先输出 inferred: false 的直接证据特质**，严禁把同一性格换近义四字词反复输出。
5. 每条 claim 只表达一个特质或一个事实，不写成叙述句，不含句末标点。
6. 未在上面列出名称的角色一律不要输出。"""

_WORLD_SYSTEM_PROMPT = (
    "你是小说世界设定维护助手。只依据给定章节正文归纳世界设定，不得臆造正文中"
    "没有出现的信息。输出严格 JSON，不要额外解释。"
)

_WORLD_PROMPT_TEMPLATE = """请根据下列章节正文，归纳并更新这本书的世界设定。

【现有世界设定】
{profile}

【章节正文】
{chapters}

输出 JSON（顶层对象）：
{{
  "world": {{
    "world_time_period": "具体时代/时间线：写明年代、纪元或阶段，以及推动它的具体事件",
    "world_location": "具体地理：地名、区域、城邦、势力所在，必要时点出空间结构",
    "world_atmosphere": "基调：这本书特有的氛围与张力来源，结合具体场景与冲突",
    "world_rules": "跨章稳定的长期规则/制度/禁忌/力量体系边界（严禁写分章剧情流水账；若无新长期规则可留空或保持现有设定）"
  }},
  "facts": [
    {{
      "field": "world_rules",
      "text": "一条原子事实（一个事实一句，写具体专名）",
      "evidence": [{{"chapter": 1, "quote": "从该章正文逐字复制的引文"}}]
    }}
  ]
}}

规则：
1. world_time_period/world_location/world_atmosphere 须给出具体非空值（建议 40 字以上），写这本书**具体的专名、势力、地点、事件**；world_rules 仅记录跨章稳定的长期规则、制度或禁忌，**严禁写「第N章：发生了……」式分章剧情流水账**，无新长期规则时允许留空或保持现有值。
2. 严禁类型标签式空话（如「古代架空时代」「一个充满冒险的世界」「氛围紧张」），
   宁可写正文里出现的具体名词。
3. 如果正文提供了比现有设定更具体的信息，就把它合并进来；不要退回到更笼统的表述。
4. 正文没有涉及的方面，保留现有设定里已有的内容，不要清空；若现有 world_rules 包含「【硬红线】」小节，必须原样完整保留。
5. facts 只写正文有依据的事实：field 取 world_time_period/world_location/world_atmosphere/world_rules，
   text 一条只表达一个事实，evidence 的 chapter 必须是【章节正文】里出现的章号，
   quote 必须从该章正文逐字复制（8-60 字，不得改写、拼接、补字或加省略号）。
6. 正文找不到逐字依据的事实不要输出；没有新事实时 facts 输出空数组。"""


_WORLD_RULES_PLOT_LOG_CHAPTER_RE = re.compile(
    r"第\s*(?:\d+|[一二三四五六七八九十百千]+)\s*章\s*[:：]"
)
_WORLD_RULES_PLOT_LOG_RETAIN_RE = re.compile(
    r"保留第\s*\d+\s*[—\-~至到]\s*\d+\s*章"
)


def _looks_like_world_rules_plot_log(text: str) -> bool:
    """判定 world_rules 候选文本是否为分章剧情流水账（如「第32章：……」「保留第15—33章……」）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(
        _WORLD_RULES_PLOT_LOG_CHAPTER_RE.search(cleaned)
        or _WORLD_RULES_PLOT_LOG_RETAIN_RE.search(cleaned)
    )


def _preserve_ban_zone_in_world_rules(
    previous_rules: Optional[str],
    incoming_rules: str,
    *,
    max_chars: Optional[int] = None,
) -> str:
    """合并 world_rules 时完整保留原有【硬红线】小节，超限时仅裁切非红线正文。"""
    from app.services.chapter_context_service import WORLD_HARD_LIMITS_HEADER
    from app.services.health_check_service import (
        WORLD_RULES_FRONT_LIMIT,
        _raw_ban_zone_body,
        merge_ban_zone,
    )

    limit = max_chars if max_chars is not None else WORLD_RULES_FRONT_LIMIT
    incoming = (incoming_rules or "").strip()
    prev_ban_body = _raw_ban_zone_body(previous_rules)
    if not prev_ban_body:
        return incoming

    prev_lines = [line.strip() for line in prev_ban_body.splitlines() if line.strip()]
    if not prev_lines:
        return incoming

    merged = merge_ban_zone(incoming, prev_lines)
    if len(merged) <= limit:
        return merged

    merged_ban_body = _raw_ban_zone_body(merged)
    if not merged_ban_body:
        return merged[:limit].rstrip()

    marker_idx = merged.find(WORLD_HARD_LIMITS_HEADER)
    prefix = merged[:marker_idx].rstrip() if marker_idx >= 0 else ""
    ban_block = f"{WORLD_HARD_LIMITS_HEADER}\n{merged_ban_body}"
    if not prefix:
        return ban_block

    separator = "\n\n"
    prefix_budget = limit - len(separator) - len(ban_block)
    if prefix_budget <= 0:
        return ban_block
    return f"{prefix[:prefix_budget].rstrip()}{separator}{ban_block}"


@dataclass(frozen=True)
class _ChapterSlice:
    """喂给模型的一段正文：整章，或单章正文二分后的一片。

    切片保留原章节的 `id` 与 `chapter_number`，水位仍按章节身份计算；`part/parts`
    只在二分后出现，渲染时标注「第 x/y 段」，避免模型把两片当成两章。
    """

    id: str
    chapter_number: int
    title: Optional[str]
    content: str
    part: Optional[int] = None
    parts: Optional[int] = None


def _split_content(content: str) -> Optional[Tuple[str, str]]:
    """在段落边界把单章正文切成两片；正文不长于切片下限时返回 None（不再切）。"""
    if len(content) <= _MIN_SLICE_CHARS:
        return None
    mid = len(content) // 2
    newlines = [index for index, char in enumerate(content) if char == "\n"]
    if newlines:
        split_at = min(newlines, key=lambda index: abs(index - mid))
        left = content[:split_at].rstrip()
        right = content[split_at:].lstrip()
        if left and right:
            return left, right
    return content[:mid], content[mid:]


def _split_to_limit(content: str) -> List[str]:
    """把超过 `_MAX_SINGLE_CALL_CHARS` 的正文按段落边界递归对半切到上限内。

    `_split_content` 返回 None（已到最小粒度）即停止，保留原片段不再切。
    """
    if len(content) <= _MAX_SINGLE_CALL_CHARS:
        return [content]
    halves = _split_content(content)
    if halves is None:
        return [content]
    left, right = halves
    return _split_to_limit(left) + _split_to_limit(right)


def _chapter_slices(chapter: Chapter) -> List[_ChapterSlice]:
    """把一章转成喂给模型的一片或数片：超长章按段落边界切分并标注 part/parts。"""
    content = chapter.content or ""
    pieces = _split_to_limit(content)
    if len(pieces) <= 1:
        return [
            _ChapterSlice(
                id=chapter.id,
                chapter_number=chapter.chapter_number,
                title=chapter.title,
                content=content,
            )
        ]
    parts = len(pieces)
    return [
        _ChapterSlice(
            id=chapter.id,
            chapter_number=chapter.chapter_number,
            title=chapter.title,
            content=piece,
            part=index,
            parts=parts,
        )
        for index, piece in enumerate(pieces, start=1)
    ]


def _loads_json(raw: Optional[str], fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


def _character_names(character: Character) -> List[str]:
    """名称 + 别名（aliases 存 JSON 数组，也容忍逗号分隔）。"""
    names = [character.name or ""]
    aliases = _loads_json(character.aliases, [])
    if isinstance(aliases, str):
        aliases = [part.strip() for part in aliases.split(",")]
    if isinstance(aliases, list):
        names.extend(str(alias) for alias in aliases)
    return [name.strip() for name in names if name and len(name.strip()) >= 2]


def _mentioned_in(character: Character, content: str) -> bool:
    return any(name in content for name in _character_names(character))


def _batch_by_budget(chapters: List[Chapter]) -> List[List[_ChapterSlice]]:
    """按字符预算把章节切片归批。

    先按 `_MAX_SINGLE_CALL_CHARS` 把超大单章切到上限内，再按 `_PROMPT_CHAR_BUDGET`
    归批：单切片超预算时独占一批（不截断正文）。批次数与真实模型调用次数同源。
    """
    batches: List[List[_ChapterSlice]] = []
    current: List[_ChapterSlice] = []
    current_size = 0
    for chapter in chapters:
        for piece in _chapter_slices(chapter):
            size = len(piece.content)
            if current and current_size + size > _PROMPT_CHAR_BUDGET:
                batches.append(current)
                current, current_size = [], 0
            current.append(piece)
            current_size += size
    if current:
        batches.append(current)
    return batches


def _render_profiles(characters: Iterable[Character]) -> str:
    lines: List[str] = []
    for character in characters:
        kind = "组织" if character.is_organization else "角色"
        lines.append(f"- 名称：{character.name}（{kind}）")
        aliases = [name for name in _character_names(character) if name != character.name]
        if aliases:
            lines.append(f"  别名：{'、'.join(aliases)}")
        for field in PROFILE_FIELDS:
            # issue #210：组织不设 personality / preferences，存量值也不再喂回模型（否则 prompt 自相矛盾）
            if character.is_organization and field in ORG_EXCLUDED_FIELDS:
                continue
            value = getattr(character, field, None)
            if value:
                lines.append(f"  {field}：{value}")
    return "\n".join(lines)


def _render_chapters(chapters: Iterable[_ChapterSlice]) -> str:
    blocks: List[str] = []
    for chapter in chapters:
        part = chapter.part or 0
        parts = chapter.parts or 0
        marker = f"（第 {part}/{parts} 段）" if parts > 1 and part else ""
        blocks.append(
            f"【第{chapter.chapter_number}章 {chapter.title or ''}{marker}】\n{chapter.content or ''}"
        )
    return "\n\n".join(blocks)


def _ordered_mentions(chunk: List[tuple[Character, List[Chapter]]]) -> List[Chapter]:
    """一个实体批次涉及的去重章节，按章号升序（与 `_sync_chunk` 的喂法一致）。"""
    mentioned: Dict[str, Chapter] = {}
    for _, mentions in chunk:
        for chapter in mentions:
            mentioned[chapter.id] = chapter
    return sorted(mentioned.values(), key=lambda item: item.chapter_number)


def _iso(moment: Any) -> Optional[str]:
    if isinstance(moment, datetime):
        return moment.isoformat()
    if moment is None:
        return None
    return str(moment)


def profile_fingerprint(character: Character) -> str:
    """实体当前状态的指纹：计划预览时烘焙，apply 前比对，不一致就跳过该实体。"""
    payload: Dict[str, Any] = {
        "id": character.id,
        "personality": getattr(character, "personality", None),
        "background": getattr(character, "background", None),
        "appearance": getattr(character, "appearance", None),
        "preferences": getattr(character, "preferences", None),
        "current_state": getattr(character, "current_state", None),
        "profile_facts": character.profile_facts,
        "profile_facts_updated_at": _iso(character.profile_facts_updated_at),
        "profile_synced_through_chapter": character.profile_synced_through_chapter,
        "updated_at": _iso(character.updated_at),
    }
    raw = json.dumps(payload, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class ProfileDiffCollector:
    """dry-run 期间收集逐字段差异与 facts delta，供预览计划与 apply 回放。

    只记录「如果真写会怎样」，不落库；apply 按同一份计划回放写入。
    """

    def __init__(self) -> None:
        self.entities: Dict[str, Dict[str, Any]] = {}

    def entity_entry(self, character: Character) -> Dict[str, Any]:
        entry = self.entities.get(character.id)
        if entry is None:
            entry = {
                "id": character.id,
                "name": character.name,
                "kind": "organization" if getattr(character, "is_organization", False) else "character",
                "fingerprint": profile_fingerprint(character),
                "fields": [],
                "facts_delta": None,
                "stats": {},
            }
            self.entities[character.id] = entry
        return entry

    def record(
        self,
        target: Character,
        field: str,
        old: Any,
        new: Any,
        action: str,
        quality_warnings: Optional[List[str]] = None,
        preserved_reason: Optional[str] = None,
    ) -> None:
        entry = self.entity_entry(target)
        if action == "rejected":
            # 全量计数（收口不影响 rejected 统计）
            entry["stats"]["fields_rejected"] = entry["stats"].get("fields_rejected", 0) + 1

        def _row_dict() -> Dict[str, Any]:
            row: Dict[str, Any] = {
                "field": field,
                "old": old,
                "new": new,
                "action": action,
            }
            # 质量预警只挂在真实变更行上；无预警不写该键（保持旧行结构向后兼容）
            if action == "change" and quality_warnings:
                row["quality_warnings"] = list(quality_warnings)
            if action == "preserved" and preserved_reason:
                row["preserved_reason"] = preserved_reason
            return row

        rows = entry["fields"]
        index = next(
            (position for position, row in enumerate(rows) if row["field"] == field), None
        )
        if index is None:
            # 首次出现：占住该字段在计划里的位置
            rows.append(_row_dict())
            return

        previous_action = rows[index]["action"]
        if action in ("add", "change"):
            # 同一实体可能被多个文本批返回：后者胜出（与 apply 的顺序回放同终态）
            rows[index] = _row_dict()
            return
        # 其余动作（same/preserved/rejected）都不覆盖已有行：真实回放里它们不写字段值，
        # 保留首行既保证「同一字段只有一行」，也让已有的 add/change 可用值胜出。
        logger.debug(
            "同字段多批返回已收口: %s.%s 保留 %s，忽略 %s",
            entry["name"],
            field,
            previous_action,
            action,
        )

    def set_facts_delta(self, character: Character, facts: List[Dict[str, Any]]) -> None:
        if not facts:
            return
        entry = self.entity_entry(character)
        if entry["facts_delta"] is None:
            entry["facts_delta"] = []
        entry["facts_delta"].extend(facts)

    def set_replaced_chapters(self, character: Character, chapters: Iterable[int]) -> None:
        cleaned = sorted(
            {
                ch
                for ch in chapters
                if isinstance(ch, int) and not isinstance(ch, bool) and ch > 0
            }
        )
        if not cleaned:
            return
        entry = self.entity_entry(character)
        entry["replaced_chapters"] = cleaned

    def add_stats(self, character: Character, stats: Dict[str, int]) -> None:
        bucket = self.entity_entry(character)["stats"]
        for key, value in stats.items():
            if isinstance(value, int):
                bucket[key] = bucket.get(key, 0) + value


def _render_world_profile(project: Any) -> str:
    lines = [
        f"- {field}：{getattr(project, field)}"
        for field in WORLD_FIELDS
        if getattr(project, field, None)
    ]
    return "\n".join(lines) or "- （尚无设定，需要从正文归纳）"


def _diff_quality_warnings(
    collector: Optional[ProfileDiffCollector],
    field: str,
    old: Any,
    new: Any,
    action: str,
    facts_for_quality: Optional[List[Dict[str, Any]]],
) -> Optional[List[str]]:
    """issue #221：为差异行评估降级风险预警。

    仅在预览采集器存在且该行是真实变更（``action == "change"``）时评估：
    新增（旧值为空）与保留/同值行都不会「替换掉已有内容」，不构成降级。
    无风险时返回 ``None``，让 ``record`` 不写 ``quality_warnings`` 键。
    """
    if collector is None or action != "change":
        return None
    warnings = assess_field_diff_quality(field, old, new, facts_for_quality)
    return warnings or None


def _apply_profile_values(
    target: Any,
    values: Dict[str, Any],
    snapshot: Dict[str, Any],
    fields: Iterable[str],
    stats: Dict[str, Any],
    *,
    label: str,
    force: bool = False,
    dry_run: bool = False,
    collector: Optional[ProfileDiffCollector] = None,
    facts_for_quality: Optional[List[Dict[str, Any]]] = None,
    check_narration: bool = True,
) -> bool:
    """逐字段写回：默认保护历史值，只有确认是 AI 写入过的字段才允许覆盖。

    判定顺序：
    1. 模型返回空 → 跳过（不覆盖、不计数）；
    2. `force=True` → 整段覆盖并刷新快照；
    3. 有快照：当前值 == 快照值 → 覆盖；不相等 → 判定用户手改，保留并计 `fields_preserved`；
    4. 无快照（历史数据）：当前值非空 → 保留并计 `fields_preserved`
       （不写快照，将来 force 时仍能识别为旧值）；为空 → 填入。

    `dry_run=True` 只关副作用（不 `setattr`、快照写副本），判定仍走同一套分支，
    差异通过 `collector` 记录——预览与真实写入不允许出现两份判定实现。
    """
    changed = False
    if dry_run:
        snapshot = dict(snapshot)
    for field in fields:
        new_value = values.get(field)
        if not isinstance(new_value, str) or not new_value.strip():
            continue
        new_value = new_value.strip()
        # issue #188：角色档案字段不得是剧情复述/原文抄录（例如把「因为她和丈夫不仅是夫妻，
        # 还是师兄妹……」写进性格特点）。世界设定字段（check_narration=False）属客观设定段落，不适用该规则。
        if check_narration and looks_like_profile_narration(new_value):
            stats["fields_rejected"] = stats.get("fields_rejected", 0) + 1
            if collector is not None:
                collector.record(
                    target, field, getattr(target, field, None), new_value, "rejected"
                )
            logger.info("丢弃疑似剧情复述的档案字段: %s.%s", label, field)
            continue
        current = getattr(target, field, None)

        if force:
            if current != new_value:
                action = "change" if current else "add"
                if collector is not None:
                    collector.record(
                        target,
                        field,
                        current,
                        new_value,
                        action,
                        quality_warnings=_diff_quality_warnings(
                            collector, field, current, new_value, action, facts_for_quality
                        ),
                    )
                if not dry_run:
                    setattr(target, field, new_value)
                stats["fields_updated"] += 1
                changed = True
            elif collector is not None:
                collector.record(target, field, current, new_value, "same")
            snapshot[field] = new_value
            continue

        if field not in snapshot:
            if current:
                # 历史数据：没有 AI 快照可对照，无法证明是 AI 写的 → 保护用户值
                stats["fields_preserved"] += 1
                if collector is not None:
                    collector.record(
                        target,
                        field,
                        current,
                        new_value,
                        "preserved",
                        preserved_reason="no_snapshot",
                    )
                logger.debug("保留历史字段（无快照）: %s.%s", label, field)
                continue
            if collector is not None:
                collector.record(target, field, current, new_value, "add")
            if not dry_run:
                setattr(target, field, new_value)
            snapshot[field] = new_value
            stats["fields_updated"] += 1
            changed = True
            continue

        previous_ai = snapshot.get(field)
        if current != previous_ai:
            # 用户手改过该字段：保留用户值，也不动快照（否则下次会误判为 AI 值）
            stats["fields_preserved"] += 1
            if collector is not None:
                collector.record(
                    target,
                    field,
                    current,
                    new_value,
                    "preserved",
                    preserved_reason="user_edited",
                )
            logger.debug("保留用户手改字段: %s.%s", label, field)
            continue
        if current != new_value:
            action = "change" if current else "add"
            if collector is not None:
                collector.record(
                    target,
                    field,
                    current,
                    new_value,
                    action,
                    quality_warnings=_diff_quality_warnings(
                        collector, field, current, new_value, action, facts_for_quality
                    ),
                )
            if not dry_run:
                setattr(target, field, new_value)
            stats["fields_updated"] += 1
            changed = True
        elif collector is not None:
            collector.record(target, field, current, new_value, "same")
        snapshot[field] = new_value
    return changed


class CharacterProfileSyncService:
    """把新章节回流到角色/组织档案。"""

    # 同项目并发 sync 的防重入集合（键：project_id）
    _in_progress: set[str] = set()
    # 世界设定同步单独的防重入集合，避免与角色档案互相阻塞
    _world_in_progress: set[str] = set()

    async def sync(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project_id: str,
        through_chapter: Optional[int] = None,
        ai_service: Any = None,
        force: bool = False,
        bypass_watermark: bool = False,
        from_chapter: int = 1,
        dry_run: bool = False,
        collector: Optional[ProfileDiffCollector] = None,
        on_progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
        should_cancel: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> Dict[str, Any]:
        """同步至 `through_chapter`（默认取项目内已写正文的最大章节号）。

        `bypass_watermark=True` 忽略同步水位（全量重算），`from_chapter` 是章节下限；
        `dry_run=True` 只产出 `collector` 里的差异计划，不写库也不推进水位。
        `on_progress(done_batches, total_batches)` 由预览任务传入：每处理完一个文本批
        （含被 skipped 的批）回调一次，`total_batches` 与 `estimate_refresh()["calls_min"]`
        同源同算法，最后一次回调必定是 `(total_batches, total_batches)`；
        `should_cancel()` 在每批角色 chunk 之间检查，取消时本轮已累积的写入全部回滚（不落库）。
        """
        guard_key = project_id
        stats: Dict[str, Any] = {
            "characters_considered": 0,
            "characters_updated": 0,
            "fields_updated": 0,
            "fields_preserved": 0,
            "fields_rejected": 0,
            "skipped": [],
            "through_chapter": 0,
        }

        if guard_key in self._in_progress:
            logger.info("档案同步已在进行中，本次跳过: project=%s", project_id)
            stats["skipped"].append({"reason": "sync_in_progress", "project_id": project_id})
            return stats

        self._in_progress.add(guard_key)
        try:
            # issue #327：AI 调用期间禁止 autoflush。否则任一批次结束后的普通 SELECT
            # （如 read_verdict 的 Settings 查询）会把未提交 UPDATE 刷进库，占住 SQLite
            # 全库写锁跨多次网络 await，全库写入 30s 超时。
            with db.no_autoflush:
                return await self._sync(
                    db=db,
                    user_id=user_id,
                    project_id=project_id,
                    through_chapter=through_chapter,
                    ai_service=ai_service,
                    stats=stats,
                    force=force,
                    bypass_watermark=bypass_watermark,
                    from_chapter=from_chapter,
                    dry_run=dry_run,
                    collector=collector,
                    on_progress=on_progress,
                    should_cancel=should_cancel,
                )
        finally:
            self._in_progress.discard(guard_key)

    async def _sync(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project_id: str,
        through_chapter: Optional[int],
        ai_service: Any,
        stats: Dict[str, Any],
        force: bool = False,
        bypass_watermark: bool = False,
        from_chapter: int = 1,
        dry_run: bool = False,
        collector: Optional[ProfileDiffCollector] = None,
        on_progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
        should_cancel: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> Dict[str, Any]:
        through, chapters, characters = await self._scan_project(db, project_id, through_chapter)
        stats["through_chapter"] = int(through or 0)
        if not through:
            return stats
        if not chapters:
            return stats

        # 只挑「范围内且正文里确实出现过」的档案；匹配不上就跳过，不硬猜。
        candidates = self._select_candidates(
            characters,
            chapters,
            through=through,
            bypass_watermark=bypass_watermark,
            from_chapter=from_chapter,
        )

        stats["characters_considered"] = len(candidates)
        if not candidates:
            return stats

        service = ai_service or await self._resolve_ai_service(user_id, db)

        # 全量模式：档案文本必须由「全部批次的通过事实合并后」渲染一次。
        # 逐批渲染会让最后一批的片段覆盖整份档案（实测 56 字的性格被写成 9 字）。
        pending_facts: Optional[Dict[str, List[Dict[str, Any]]]] = (
            {} if bypass_watermark else None
        )
        # issue #375：全量重算记录每个实体成功覆盖的章号，收尾时仅替换已覆盖章节的旧事实。
        covered_chapters_by_char: Optional[Dict[str, set[int]]] = (
            {} if (bypass_watermark and PROFILE_FACTS_PROMPT_ENABLED) else None
        )
        # 全量模式下若模型返回 legacy fields 响应，登记实体 ID 避免被 _finalize_pending_facts 干扰。
        legacy_handled_ids: Optional[set[str]] = set() if bypass_watermark else None
        # issue #327：autoflush 关闭后，本会话内新增的成员行对后续 SELECT 不可见。
        # 去重集合必须是**本次运行级**（同一角色会出现在多个章节批次里），否则同一
        # 组织从属关系会被重复插入并重复累加 member_count。
        pending_org_members: set[tuple[str, str]] = set()

        chunks = [
            candidates[offset: offset + _CHARACTERS_PER_CALL]
            for offset in range(0, len(candidates), _CHARACTERS_PER_CALL)
        ]
        # 文本批总数与 estimate_refresh 用同一算法（含超大章节切分后的批），
        # 保证进度分母 == 预估 calls_min == 真实调用次数（忽略二分/超时重试）。
        total_batches = sum(
            len(_batch_by_budget(_ordered_mentions(chunk))) for chunk in chunks
        )
        done_batches = 0

        async def _on_batch() -> None:
            nonlocal done_batches
            done_batches += 1
            if on_progress is not None:
                await on_progress(done_batches, total_batches)

        for chunk in chunks:
            if should_cancel is not None and await should_cancel():
                # 取消：已完成的批次由下面的 rollback 一并丢弃（零写入）
                stats["cancelled"] = True
                break
            await self._sync_chunk(
                db=db,
                chunk=chunk,
                ai_service=service,
                stats=stats,
                force=force,
                dry_run=dry_run,
                collector=collector,
                pending_facts=pending_facts,
                covered_chapters_by_char=covered_chapters_by_char,
                legacy_handled_ids=legacy_handled_ids,
                pending_org_members=pending_org_members,
                on_batch=_on_batch,
            )

        if (
            bypass_watermark
            and not stats.get("cancelled")
            and (pending_facts or covered_chapters_by_char)
        ):
            await self._finalize_pending_facts(
                db=db,
                pending_facts=pending_facts or {},
                covered_chapters_by_char=covered_chapters_by_char,
                legacy_handled_ids=legacy_handled_ids,
                stats=stats,
                force=force,
                dry_run=dry_run,
                collector=collector,
            )

        if dry_run or stats.get("cancelled"):
            # 预览不落库；取消同样零写入（回滚兜底，防 autoflush 留下的脏写）
            await db.rollback()
        else:
            # issue #327：批量档案的落库同样走进程内写锁，避免与章节写入抢锁。
            # 若同步期间项目/角色已被用户删除（如删书重导），安全回滚退出而不是抛 StaleDataError。
            try:
                async with db_write_lock(user_id):
                    await db.commit()
            except StaleDataError:
                await db.rollback()
                stats["project_deleted"] = True
                stats["characters_updated"] = 0
                stats.pop("_updated_ids", None)
                logger.info("档案同步期间目标记录已被删除，安全忽略过时提交: project=%s", project_id)
                return stats
        stats["characters_updated"] = len(stats.pop("_updated_ids", ()))
        logger.info(
            "档案同步完成: project=%s through=%s 角色%s 更新%s 字段%s 保留%s 跳过%s",
            project_id,
            stats["through_chapter"],
            stats["characters_considered"],
            stats["characters_updated"],
            stats["fields_updated"],
            stats["fields_preserved"],
            len(stats["skipped"]),
        )
        return stats

    @staticmethod
    async def _scan_project(
        db: AsyncSession, project_id: str, through_chapter: Optional[int]
    ) -> Tuple[int, List[Chapter], List[Character]]:
        """取 through（有正文的最大章号）、范围内带正文的章节与项目内全部实体。"""
        through = through_chapter
        if through is None:
            max_number = await db.scalar(
                select(func.max(Chapter.chapter_number)).where(
                    Chapter.project_id == project_id,
                    Chapter.content.isnot(None),
                    Chapter.content != "",
                )
            )
            through = int(max_number or 0)
        through = int(through or 0)

        chapters: List[Chapter] = []
        if through:
            chapters = list(
                (
                    await db.execute(
                        select(Chapter)
                        .where(
                            Chapter.project_id == project_id,
                            Chapter.chapter_number <= through,
                            Chapter.content.isnot(None),
                            Chapter.content != "",
                        )
                        .order_by(Chapter.chapter_number)
                    )
                ).scalars()
            )

        characters = list(
            (await db.execute(select(Character).where(Character.project_id == project_id))).scalars()
        )
        return through, chapters, characters

    @staticmethod
    def _select_candidates(
        characters: Iterable[Character],
        chapters: List[Chapter],
        *,
        through: int,
        bypass_watermark: bool = False,
        from_chapter: int = 1,
    ) -> List[tuple[Character, List[Chapter]]]:
        """候选实体：范围内的章节中，正文逐字出现过名称/别名的档案。"""
        candidates: List[tuple[Character, List[Chapter]]] = []
        for character in characters:
            start = 1 if bypass_watermark else int(character.profile_synced_through_chapter or 0) + 1
            start = max(start, int(from_chapter or 1))
            if start > through:
                continue
            mentions = [
                chapter
                for chapter in chapters
                if chapter.chapter_number >= start and _mentioned_in(character, chapter.content or "")
            ]
            if mentions:
                candidates.append((character, mentions))
        return candidates

    @staticmethod
    def _count_unmentioned(
        characters: Iterable[Character], chapters: List[Chapter], *, from_chapter: int = 1
    ) -> int:
        """范围内正文一次都没出现名称/别名的实体数（忽略水位，用于暴露别名缺口）。"""
        start = max(1, int(from_chapter or 1))
        scoped = [chapter for chapter in chapters if chapter.chapter_number >= start]
        return sum(
            1
            for character in characters
            if not any(_mentioned_in(character, chapter.content or "") for chapter in scoped)
        )

    async def estimate_refresh(
        self,
        *,
        db: AsyncSession,
        project_id: str,
        mode: str = "incremental",
        from_chapter: int = 1,
    ) -> Dict[str, Any]:
        """真算重算成本：候选实体、文本批数与预计调用次数（不调模型）。"""
        through, chapters, characters = await self._scan_project(db, project_id, None)
        candidates = self._select_candidates(
            characters,
            chapters,
            through=through,
            bypass_watermark=mode == "full",
            from_chapter=from_chapter,
        )

        calls_min = 0
        for offset in range(0, len(candidates), _CHARACTERS_PER_CALL):
            chunk = candidates[offset: offset + _CHARACTERS_PER_CALL]
            calls_min += len(_batch_by_budget(_ordered_mentions(chunk)))

        return {
            "mode": mode,
            "through_chapter": through,
            "entities_total": len(characters),
            "candidates": len(candidates),
            # 正文里从未出现其名/别名（别名解析是 #201 §1，这里只暴露缺口）。
            # 与水位无关：水位已达标的实体不算「没提及」。
            "no_mention": self._count_unmentioned(
                characters, chapters, from_chapter=from_chapter
            ),
            "chunks": (len(candidates) + _CHARACTERS_PER_CALL - 1) // _CHARACTERS_PER_CALL,
            "calls_min": calls_min,
            # 内容审核二分的最坏倍数，仅用于展示区间
            "calls_max": calls_min * 3,
        }

    @classmethod
    def is_project_busy(cls, project_id: str) -> bool:
        return project_id in cls._in_progress

    @staticmethod
    async def project_signal(db: AsyncSession, project_id: str) -> Dict[str, Any]:
        """项目信号：章节最大更新时间 + 有正文章节数，用于判断计划是否过期。"""
        conditions = (
            Chapter.project_id == project_id,
            Chapter.content.isnot(None),
            Chapter.content != "",
        )
        max_updated = await db.scalar(select(func.max(Chapter.updated_at)).where(*conditions))
        count = await db.scalar(select(func.count()).select_from(Chapter).where(*conditions))
        return {
            "chapters_max_updated_at": max_updated.isoformat() if max_updated else None,
            "chapters_with_content": int(count or 0),
        }

    async def apply_plan(
        self,
        *,
        db: AsyncSession,
        project_id: str,
        plan: Dict[str, Any],
        selection: Optional[Iterable[Any]] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """回放预览计划：不调模型、不改水位、不碰组织成员。

        两种回放口径：

        - `selection is None`（旧行为）：逐实体校验 fingerprint，plan 生成后被改动过的
          实体整体跳过并计入 `stale`，全部字段与 facts 照旧回放；
        - 传了 `selection`（含空列表）：只回放选中的 entity+field。**不校验实体
          fingerprint**（第一次部分应用会改快照/更新时间，第二次部分应用不能因此被误判
          stale），改按「当前字段值 == 计划里的 old」逐字段校验：只处理 action ∈
          {add, change, same} 的行；不相等的字段跳过并进 `stale`（元素带 `fields`）；
          只更新选中字段的快照，facts 也只合并 `field` 在选中集合内的条目。

        与手动同步/预览互斥：项目已在跑时直接返回 `busy`，零写入。
        """
        if project_id in self._in_progress:
            logger.info("档案重算应用被跳过：项目已有同步/预览在运行: project=%s", project_id)
            return {
                "applied": 0,
                "fields_written": 0,
                "facts_merged": 0,
                "stale": [],
                "busy": True,
            }

        self._in_progress.add(project_id)
        try:
            # 写锁按用户串行；调用方没给 user_id 时回查项目归属。
            # db_write_lock 不可重入，_apply_plan_* 内部不得再次加锁。
            effective_user_id = user_id
            if not effective_user_id:
                effective_user_id = await db.scalar(
                    select(Project.user_id).where(Project.id == project_id)
                )

            async def _execute_and_commit() -> Dict[str, Any]:
                if selection is None:
                    res = await self._apply_plan_whole(
                        db=db, project_id=project_id, plan=plan
                    )
                else:
                    res = await self._apply_plan_selection(
                        db=db, project_id=project_id, plan=plan, selection=selection
                    )
                await db.commit()
                return res

            if effective_user_id:
                async with db_write_lock(effective_user_id):
                    return await _execute_and_commit()
            return await _execute_and_commit()
        finally:
            self._in_progress.discard(project_id)

    @staticmethod
    async def _plan_character(
        db: AsyncSession, project_id: str, entity_id: Any
    ) -> Optional[Character]:
        """取计划实体在当前项目内的档案行（不存在=已删除或跨项目）。"""
        if not isinstance(entity_id, str) or not entity_id:
            return None
        return (
            await db.execute(
                select(Character).where(
                    Character.id == entity_id,
                    Character.project_id == project_id,
                )
            )
        ).scalars().first()

    async def _apply_plan_whole(
        self, *, db: AsyncSession, project_id: str, plan: Dict[str, Any]
    ) -> Dict[str, Any]:
        """整单回放（旧行为）：实体级 fingerprint 校验，通过后回放全部字段与 facts。"""
        applied = 0
        fields_written = 0
        facts_merged = 0
        stale: List[Dict[str, Any]] = []

        for entity in (plan or {}).get("entities") or []:
            if not isinstance(entity, dict):
                continue
            character = await self._plan_character(db, project_id, entity.get("id"))
            if character is None or profile_fingerprint(character) != entity.get("fingerprint"):
                stale.append(
                    {
                        "id": entity.get("id"),
                        "name": entity.get("name") or getattr(character, "name", None),
                    }
                )
                continue

            rows = [row for row in (entity.get("fields") or []) if isinstance(row, dict)]
            snapshot = _loads_json(character.ai_profile_snapshot, {})
            if not isinstance(snapshot, dict):
                snapshot = {}

            snapshot_touched = False
            for row in rows:
                action = row.get("action")
                field = row.get("field")
                if field not in PROFILE_FIELDS or action == "rejected":
                    continue
                new_value = row.get("new")
                if action in ("add", "change"):
                    if isinstance(new_value, str) and new_value.strip():
                        setattr(character, field, new_value.strip())
                        fields_written += 1
                    snapshot[field] = new_value
                    snapshot_touched = True
                elif action == "same":
                    # 等值写入，效果为幂等
                    snapshot[field] = new_value
                    snapshot_touched = True
                # preserved：字段与快照都不动，否则下轮会误判为 AI 值

            if snapshot_touched:
                character.ai_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)

            # 与 _apply_entry / _finalize_pending_facts 保持同源：支持按 replaced_chapters 驱逐旧事实，
            # facts_delta 非空必刷新时间戳，0 新事实驱逐产生变化时允许写回 None（issue #375）。
            facts_delta = entity.get("facts_delta")
            replaced_chapters = entity.get("replaced_chapters")
            facts_list = facts_delta if isinstance(facts_delta, list) else []
            replaced_list = replaced_chapters if isinstance(replaced_chapters, list) else None
            if facts_list or replaced_list:
                merged = merge_profile_facts(
                    character.profile_facts,
                    facts_list,
                    replace_chapters=replaced_list or None,
                )
                if facts_list or merged != character.profile_facts:
                    character.profile_facts = merged
                    character.profile_facts_updated_at = datetime.utcnow()
                # 按传入条数计（merge_profile_facts 的去重/截断不再二次统计）
                facts_merged += len(facts_list)

            applied += 1

        return {
            "applied": applied,
            "fields_written": fields_written,
            "facts_merged": facts_merged,
            "stale": stale,
        }

    @staticmethod
    def _normalize_selection(
        selection: Iterable[Any],
    ) -> Dict[str, Tuple[set[str], Dict[str, str]]]:
        """把 selection 收成 `{entity_id: ({field}, {field: override_text})}`。

        未知字段（不在 `PROFILE_FIELDS`）与纯空白 override 直接丢弃；同一 `entity_id`
        重复出现时合并其 `fields` 与 `overrides`。兼容 dict 与 pydantic 模型对象。
        """
        selected: Dict[str, Tuple[set[str], Dict[str, str]]] = {}
        for item in selection or []:
            if isinstance(item, dict):
                entity_id = item.get("entity_id")
                fields = item.get("fields")
                overrides = item.get("overrides")
            else:
                entity_id = getattr(item, "entity_id", None)
                fields = getattr(item, "fields", None)
                overrides = getattr(item, "overrides", None)
            if not isinstance(entity_id, str) or not entity_id.strip():
                continue
            if not isinstance(fields, (list, tuple, set)):
                continue
            key = entity_id.strip()
            bucket, override_map = selected.setdefault(key, (set(), {}))
            for field in fields:
                if isinstance(field, str) and field in PROFILE_FIELDS:
                    bucket.add(field)
            if isinstance(overrides, dict):
                for field, value in overrides.items():
                    if (
                        isinstance(field, str)
                        and field in PROFILE_FIELDS
                        and isinstance(value, str)
                        and value.strip()
                    ):
                        override_map[field] = value.strip()
        return selected

    async def _apply_plan_selection(
        self,
        *,
        db: AsyncSession,
        project_id: str,
        plan: Dict[str, Any],
        selection: Iterable[Any],
    ) -> Dict[str, Any]:
        """字段级回放：只处理选中的 entity+field，逐字段校验旧值后写入。

        - 显式选中的 `preserved` 行允许覆写并刷新快照（整单回放仍跳过 `preserved`）；
        - 若某字段在 `overrides` 中携带非空融合文本，则写入融合文本且**不修改**
          `ai_profile_snapshot[field]`，确保下轮同步自动识别为用户手改并保护；
        - 无论是否带 `overrides`，先执行旧值/stale 校验，再处理等值短路与写入。
        """
        selected = self._normalize_selection(selection)
        applied = 0
        fields_written = 0
        facts_merged = 0
        stale: List[Dict[str, Any]] = []

        if not selected:
            return {
                "applied": applied,
                "fields_written": fields_written,
                "facts_merged": facts_merged,
                "stale": stale,
            }

        for entity in (plan or {}).get("entities") or []:
            if not isinstance(entity, dict):
                continue
            entity_id = entity.get("id")
            entry_sel = selected.get(entity_id) if isinstance(entity_id, str) else None
            if not entry_sel or not entry_sel[0]:
                # 未选中的实体整条跳过：字段、快照、facts 都不动
                continue
            wanted, field_overrides = entry_sel

            character = await self._plan_character(db, project_id, entity_id)
            if character is None:
                stale.append(
                    {
                        "id": entity_id,
                        "name": entity.get("name") or getattr(character, "name", None),
                    }
                )
                continue

            snapshot = _loads_json(character.ai_profile_snapshot, {})
            if not isinstance(snapshot, dict):
                snapshot = {}

            snapshot_touched = False
            processed = False
            stale_fields: List[str] = []
            applied_fields: set[str] = set()
            for row in entity.get("fields") or []:
                if not isinstance(row, dict):
                    continue
                field = row.get("field")
                if field not in wanted:
                    # 未知字段/未选中字段：忽略，既不改值也不进 stale
                    continue
                if character.is_organization and field in ORG_EXCLUDED_FIELDS:
                    # 组织不设 personality / preferences，即便带 override 也跳过
                    continue
                action = row.get("action")
                if action not in ("add", "change", "same", "preserved"):
                    # rejected：选中也不写
                    continue

                current = getattr(character, field, None)
                # 先做旧值/stale 校验，再处理 override_text（防止通过 overrides 绕过并发过期保护）
                if action in ("add", "change", "preserved"):
                    if (current or "") != (row.get("old") or ""):
                        stale_fields.append(field)
                        continue
                else:  # same
                    if (current or "") != (row.get("new") or ""):
                        stale_fields.append(field)
                        continue

                override_text = field_overrides.get(field)
                if override_text:
                    # 等值短路：融合文本与当前库值一致时不计入 fields_written 也不改快照
                    if override_text == (current or "").strip():
                        continue
                    setattr(character, field, override_text)
                    fields_written += 1
                    processed = True
                    applied_fields.add(field)
                    # 不修改 snapshot[field]，保持快照保护不变量
                    continue

                if action in ("add", "change", "preserved"):
                    new_value = row.get("new")
                    if isinstance(new_value, str) and new_value.strip():
                        cleaned = new_value.strip()
                        setattr(character, field, cleaned)
                        fields_written += 1
                        snapshot[field] = cleaned
                        snapshot_touched = True
                        processed = True
                        applied_fields.add(field)
                else:  # same：当前值等于 new 时只刷新快照（幂等）
                    snapshot[field] = row.get("new")
                    snapshot_touched = True
                    processed = True
                    applied_fields.add(field)

            if snapshot_touched:
                character.ai_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)

            # facts 仅对真正落库的 applied_fields 执行替换与合并，不触碰未选或 stale 字段（issue #375）。
            facts_delta = entity.get("facts_delta")
            replaced_chapters = entity.get("replaced_chapters")
            facts_list = facts_delta if isinstance(facts_delta, list) else []
            replaced_list = replaced_chapters if isinstance(replaced_chapters, list) else None
            if applied_fields and (facts_list or replaced_list):
                picked = [
                    fact
                    for fact in facts_list
                    if isinstance(fact, dict) and fact.get("field") in applied_fields
                ]
                if picked or replaced_list:
                    merged = merge_profile_facts(
                        character.profile_facts,
                        picked,
                        replace_chapters=replaced_list or None,
                        replace_fields=applied_fields,
                    )
                    if picked or merged != character.profile_facts:
                        character.profile_facts = merged
                        character.profile_facts_updated_at = datetime.utcnow()
                    facts_merged += len(picked)

            if stale_fields:
                stale.append(
                    {
                        "id": entity_id,
                        "name": entity.get("name") or getattr(character, "name", None),
                        "fields": list(dict.fromkeys(stale_fields)),
                    }
                )
            if processed:
                applied += 1

        return {
            "applied": applied,
            "fields_written": fields_written,
            "facts_merged": facts_merged,
            "stale": stale,
        }

    async def _sync_chunk(
        self,
        *,
        db: AsyncSession,
        chunk: List[tuple[Character, List[Chapter]]],
        ai_service: Any,
        stats: Dict[str, Any],
        force: bool = False,
        dry_run: bool = False,
        collector: Optional[ProfileDiffCollector] = None,
        pending_facts: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        covered_chapters_by_char: Optional[Dict[str, set[int]]] = None,
        legacy_handled_ids: Optional[set[str]] = None,
        pending_org_members: Optional[set[tuple[str, str]]] = None,
        on_batch: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        """处理一批角色：按正文预算分批调用模型，逐字段走写回策略。

        `on_batch` 在每个文本批处理完（含 skipped 的批）后回调，供上层按批上报进度。
        """
        character_ids = {character.id for character, _ in chunk}
        names = {character.name for character, _ in chunk}

        ordered = _ordered_mentions(chunk)
        profiles = _render_profiles([character for character, _ in chunk])
        # issue #190：引文校验用**整章全文**（模型看到的是切片，校验可以放宽到整章：
        # 命中说明这句话确实在该章正文里，只是模型看到的部分比切片多）。
        chapters_by_number = {
            chapter.chapter_number: (chapter.content or "") for chapter in ordered
        }
        prompt_template = (
            _PROMPT_TEMPLATE_FACTS if PROFILE_FACTS_PROMPT_ENABLED else _PROMPT_TEMPLATE
        )

        # 章节 id → 该章所有切片是否都成功（issue #193）
        covered: Dict[str, bool] = {}

        async def _apply(response: Any) -> bool:
            entries = response.get("characters") if isinstance(response, dict) else None
            if not isinstance(entries, list):
                logger.warning("档案同步返回结构异常，跳过该批次")
                return False
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                character = self._match_character(entry.get("name"), chunk, names)
                if character is None or character.id not in character_ids:
                    continue
                await self._apply_entry(
                    db=db,
                    character=character,
                    entry=entry,
                    stats=stats,
                    chapters_by_number=chapters_by_number,
                    force=force,
                    dry_run=dry_run,
                    collector=collector,
                    pending_facts=pending_facts,
                    legacy_handled_ids=legacy_handled_ids,
                    pending_org_members=pending_org_members,
                )
            return True

        def _on_skipped(pieces: List[_ChapterSlice], exc: ApiError) -> None:
            numbers = sorted({piece.chapter_number for piece in pieces})
            stats["skipped"].append(
                {"chapter_numbers": numbers, "code": exc.code, "characters": sorted(names)}
            )
            logger.warning("档案同步批次被跳过: code=%s chapters=%s", exc.code, numbers)

        for text_batch in _batch_by_budget(ordered):
            results = await self._call_with_bisect(
                pieces=text_batch,
                build_prompt=lambda pieces: prompt_template.format(
                    profiles=profiles, chapters=_render_chapters(pieces)
                ),
                system_prompt=_SYSTEM_PROMPT,
                ai_service=ai_service,
                apply_response=_apply,
                on_skipped=_on_skipped,
            )
            for chapter_id, ok in results.items():
                covered[chapter_id] = covered.get(chapter_id, True) and ok
            if on_batch is not None:
                await on_batch()

        for character, mentions in chunk:
            if covered_chapters_by_char is not None:
                covered_nums = {
                    chapter.chapter_number
                    for chapter in mentions
                    if covered.get(chapter.id, False)
                }
                if covered_nums:
                    covered_chapters_by_char.setdefault(character.id, set()).update(covered_nums)
            if dry_run:
                # 预览不推进水位（漏掉这条会让预览静默吃掉增量范围）
                continue
            # 水位只推进到「该角色提及章节序列里从起点连续成功的最长前缀」的最大章号，
            # 中间失败就停在它前面，下一轮 start = marker + 1 会重新覆盖失败章节。
            contiguous = 0
            for chapter in mentions:
                if not covered.get(chapter.id, False):
                    break
                contiguous = chapter.chapter_number
            if contiguous > int(character.profile_synced_through_chapter or 0):
                character.profile_synced_through_chapter = contiguous

    async def _call_with_bisect(
        self,
        *,
        pieces: List[_ChapterSlice],
        build_prompt: Callable[[List[_ChapterSlice]], str],
        system_prompt: str,
        ai_service: Any,
        apply_response: Callable[[Any], Awaitable[bool]],
        on_skipped: Callable[[List[_ChapterSlice], ApiError], None],
    ) -> Dict[str, bool]:
        """调用模型处理一段正文，返回 {章节 id: 该章是否全部切片都成功}。

        单次调用带看门狗：超时 → 重试 `_PROFILE_CALL_TIMEOUT_RETRIES` 次；仍超时记
        `ai.timeout` 到 `skipped` 并返回 False（不二分、不上抛，其余批继续）。
        `ai.content_filtered` 时二分降级（issue #193）：多章对半拆批，单章按段落边界
        把正文切成两片；降到最小粒度仍被拦才记 `skipped` 并返回 False。
        `ai.output_truncated` 语义不变：不重试、记 `skipped`。
        """
        prompt = build_prompt(pieces)
        try:
            response = await self._call_with_watchdog(
                prompt=prompt,
                system_prompt=system_prompt,
                ai_service=ai_service,
                pieces=pieces,
            )
        except ApiError as exc:
            if exc.code not in NON_RETRYABLE_CODES:
                raise
            halves = self._bisect(pieces) if exc.code == CONTENT_FILTERED_CODE else None
            if halves is None:
                on_skipped(pieces, exc)
                return {piece.id: False for piece in pieces}

            logger.info(
                "档案同步命中内容审核，二分降级: chapters=%s -> %s / %s",
                sorted({piece.chapter_number for piece in pieces}),
                sorted({piece.chapter_number for piece in halves[0]}),
                sorted({piece.chapter_number for piece in halves[1]}),
            )
            results: Dict[str, bool] = {}
            for half in halves:
                sub = await self._call_with_bisect(
                    pieces=half,
                    build_prompt=build_prompt,
                    system_prompt=system_prompt,
                    ai_service=ai_service,
                    apply_response=apply_response,
                    on_skipped=on_skipped,
                )
                for chapter_id, ok in sub.items():
                    results[chapter_id] = results.get(chapter_id, True) and ok
            return results

        ok = await apply_response(response)
        return {piece.id: ok for piece in pieces}

    @staticmethod
    async def _call_with_watchdog(
        *,
        prompt: str,
        system_prompt: str,
        ai_service: Any,
        pieces: List[_ChapterSlice],
    ) -> Any:
        """带超时看门狗的单次模型调用（prompt 只 build 一次，重试复用）。

        超时（`asyncio.wait_for` 触发的 `asyncio.TimeoutError` 或上游抛出的
        `httpx.TimeoutException`）重试 `_PROFILE_CALL_TIMEOUT_RETRIES` 次；仍超时抛
        `ApiError(code="ai.timeout")`，由 `_call_with_bisect` 统一降级为 skipped。
        非超时异常（含 ApiError）原样上抛，不吞、不重试。
        """
        attempts = _PROFILE_CALL_TIMEOUT_RETRIES + 1
        numbers = sorted({piece.chapter_number for piece in pieces})
        last_exc: Optional[BaseException] = None
        for attempt in range(1, attempts + 1):
            try:
                return await asyncio.wait_for(
                    ai_service.call_with_json_retry(
                        prompt=prompt,
                        system_prompt=system_prompt,
                        max_retries=2,
                        expected_type="object",
                        reasoning_effort="low",
                    ),
                    timeout=_PROFILE_CALL_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt < attempts:
                    logger.warning(
                        "档案同步模型调用超时（%.0fs），重试 %d/%d: chapters=%s",
                        _PROFILE_CALL_TIMEOUT_SECONDS,
                        attempt,
                        attempts - 1,
                        numbers,
                    )
        logger.warning(
            "档案同步模型调用连续超时，跳过该批: chapters=%s error=%s",
            numbers,
            type(last_exc).__name__ if last_exc is not None else "unknown",
        )
        # raw 只放诊断元信息（异常类型/超时秒数/尝试次数），绝不放 prompt 或原文内容
        raise ApiError(
            code=TIMEOUT_CODE,
            params={"chapter_numbers": numbers},
            raw=(
                f"{type(last_exc).__name__ if last_exc is not None else 'TimeoutError'}"
                f" timeout={_PROFILE_CALL_TIMEOUT_SECONDS}s attempts={attempts}"
            ),
        )

    @staticmethod
    def _bisect(
        pieces: List[_ChapterSlice],
    ) -> Optional[Tuple[List[_ChapterSlice], List[_ChapterSlice]]]:
        """把一段正文对半拆开；已到最小粒度（单章且正文不超下限）返回 None。"""
        if not pieces:
            return None

        groups: List[List[_ChapterSlice]] = []
        for piece in pieces:
            if groups and groups[-1][0].id == piece.id:
                groups[-1].append(piece)
            else:
                groups.append([piece])
        if len(groups) > 1:
            mid = len(groups) // 2
            return (
                [piece for group in groups[:mid] for piece in group],
                [piece for group in groups[mid:] for piece in group],
            )

        piece = pieces[0]
        if piece.part is not None:
            return None
        split = _split_content(piece.content)
        if split is None:
            return None
        left_text, right_text = split
        return (
            [
                _ChapterSlice(
                    id=piece.id,
                    chapter_number=piece.chapter_number,
                    title=piece.title,
                    content=left_text,
                    part=1,
                    parts=2,
                )
            ],
            [
                _ChapterSlice(
                    id=piece.id,
                    chapter_number=piece.chapter_number,
                    title=piece.title,
                    content=right_text,
                    part=2,
                    parts=2,
                )
            ],
        )

    @staticmethod
    def _match_character(
        name: Any,
        chunk: List[tuple[Character, List[Chapter]]],
        names: set[str],
    ) -> Optional[Character]:
        if not isinstance(name, str):
            return None
        for character, _ in chunk:
            if character.name == name:
                return character
        # 模型偶尔回别名：只在批次内唯一命中时接受
        for character, _ in chunk:
            if name in _character_names(character):
                return character
        logger.debug("档案同步返回了批次外名称，忽略: %s (批次 %s)", name, sorted(names))
        return None

    async def _apply_entry(
        self,
        *,
        db: AsyncSession,
        character: Character,
        entry: Dict[str, Any],
        stats: Dict[str, Any],
        chapters_by_number: Optional[Dict[int, str]] = None,
        force: bool = False,
        dry_run: bool = False,
        collector: Optional[ProfileDiffCollector] = None,
        pending_facts: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        legacy_handled_ids: Optional[set[str]] = None,
        pending_org_members: Optional[set[tuple[str, str]]] = None,
    ) -> None:
        snapshot = _loads_json(character.ai_profile_snapshot, {})
        if not isinstance(snapshot, dict):
            snapshot = {}

        fields = entry.get("fields")
        values: Dict[str, Any] = fields if isinstance(fields, dict) else {}

        # issue #190：返回里有 profile_facts 时，档案文本只能由通过引文校验的事实渲染。
        # 一条事实都没通过时 values 为空 dict——宁可这轮不更新，也不落无依据文本。
        # issue #210：组织不设 personality。legacy 与 facts 两条来源都可能带回该字段，
        # 统一在这里剔除；_apply_profile_values 不写空值，循环无需改动。
        values = filter_org_profile_values(values, bool(getattr(character, "is_organization", False)))

        # issue #221：差异预览的质量预警需要该实体合并后的事实集合；
        # legacy 路径没有事实，保持 None（assess 只在 personality 且给 facts 时判推断占比）。
        merged_facts: Optional[List[Dict[str, Any]]] = None
        if PROFILE_FACTS_PROMPT_ENABLED and chapters_by_number:
            kind = "organization" if character.is_organization else "character"
            rendered, facts_stats, facts = resolve_profile_fields(
                entry,
                chapters_by_number,
                kind=kind,
            )
            if facts_stats.get("payloads_facts"):
                bucket = stats.setdefault("profile_facts", {})
                for key, value in facts_stats.items():
                    bucket[key] = bucket.get(key, 0) + value
                if collector is not None:
                    collector.add_stats(character, facts_stats)
                if pending_facts is not None:
                    # 全量模式：只攒事实，本批不渲染也不写字段。逐批渲染会让最后一批的
                    # 片段覆盖整份档案（人设被写残），收尾时统一合并渲染一次。
                    if facts:
                        pending_facts.setdefault(character.id, []).extend(facts)
                    return
                if facts:
                    merged = merge_profile_facts(character.profile_facts, facts)
                    merged_facts = json.loads(merged) if merged else []
                    full_rendered = filter_org_profile_values(
                        render_profile(merged_facts, kind=kind),
                        bool(character.is_organization),
                    )
                    touched_fields = {f.get("field") for f in facts if isinstance(f, dict)}
                    values = {k: v for k, v in full_rendered.items() if k in touched_fields}
                    if dry_run:
                        # 预览不写 profile_facts，只把通过校验的事实带进计划
                        if collector is not None:
                            collector.set_facts_delta(character, facts)
                    else:
                        character.profile_facts = merged
                        character.profile_facts_updated_at = datetime.utcnow()
                else:
                    values = rendered

        if legacy_handled_ids is not None and any(
            isinstance(v, str) and v.strip() for v in values.values()
        ):
            legacy_handled_ids.add(character.id)

        changed = _apply_profile_values(
            character,
            values,
            snapshot,
            PROFILE_FIELDS,
            stats,
            label=character.name,
            force=force,
            dry_run=dry_run,
            collector=collector,
            facts_for_quality=merged_facts,
        )

        org_changed = False
        if not dry_run:
            org_changed = await self._apply_organizations(
                db=db,
                character=character,
                organizations=entry.get("organizations"),
                pending_members=pending_org_members,
            )
        if changed or org_changed:
            # 同一角色可能出现在多个章节批次里，按人去重后再计入统计（issue #191）。
            stats.setdefault("_updated_ids", set()).add(character.id)

        if snapshot and not dry_run:
            character.ai_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)

    async def _finalize_pending_facts(
        self,
        *,
        db: AsyncSession,
        pending_facts: Dict[str, List[Dict[str, Any]]],
        covered_chapters_by_char: Optional[Dict[str, set[int]]] = None,
        legacy_handled_ids: Optional[set[str]] = None,
        stats: Dict[str, Any],
        force: bool = False,
        dry_run: bool = False,
        collector: Optional[ProfileDiffCollector] = None,
    ) -> None:
        """全量模式收尾：把各批事实按已覆盖章节替换旧事实后**统一渲染一次**并走同一套判定。

        渲染源与 `profile_facts` 同源（同一份 merged），因此字段文本不会与溯源
        事实脱节；手改保护仍由 `_apply_profile_values` 的快照比对负责。
        """
        all_ids = sorted(
            set(pending_facts.keys()) | set((covered_chapters_by_char or {}).keys())
        )
        for character_id in all_ids:
            facts = pending_facts.get(character_id, [])
            if not facts and legacy_handled_ids and character_id in legacy_handled_ids:
                continue
            character = (
                await db.execute(select(Character).where(Character.id == character_id))
            ).scalars().first()
            if character is None:
                continue

            replaced = sorted((covered_chapters_by_char or {}).get(character_id, set()))
            merged = merge_profile_facts(
                character.profile_facts,
                facts,
                replace_chapters=replaced or None,
            )
            if not facts and merged == character.profile_facts:
                continue

            merged_facts = json.loads(merged) if merged else []
            kind = "organization" if character.is_organization else "character"
            rendered = filter_org_profile_values(
                render_profile(merged_facts, kind=kind), bool(character.is_organization)
            )

            snapshot = _loads_json(character.ai_profile_snapshot, {})
            if not isinstance(snapshot, dict):
                snapshot = {}

            changed = False
            if rendered:
                changed = _apply_profile_values(
                    character,
                    rendered,
                    snapshot,
                    PROFILE_FIELDS,
                    stats,
                    label=character.name,
                    force=force,
                    dry_run=dry_run,
                    collector=collector,
                    facts_for_quality=merged_facts,
                )

            if dry_run:
                # 预览不落库：事实与替换章节范围进计划，由 apply 回放时合并成同一份 merged
                if collector is not None:
                    if facts:
                        collector.set_facts_delta(character, facts)
                    if replaced:
                        collector.set_replaced_chapters(character, replaced)
                continue

            if facts or merged != character.profile_facts:
                character.profile_facts = merged
                character.profile_facts_updated_at = datetime.utcnow()
            if snapshot:
                character.ai_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)
            if changed:
                stats.setdefault("_updated_ids", set()).add(character.id)

    async def _apply_organizations(
        self,
        *,
        db: AsyncSession,
        character: Character,
        organizations: Any,
        pending_members: Optional[set[tuple[str, str]]] = None,
    ) -> bool:
        """新增/变更组织从属关系。source='manual' 的成员关系视为用户维护，不覆盖。

        `pending_members` 必须是**本次同步运行级**集合（由 `_sync` 创建并逐层传入）：
        autoflush 关闭后，本会话内新增的成员行对后续 SELECT 不可见，只有跨批次共享
        同一个集合才能避免同一角色在多个章节批次里被重复插入成员行。
        """
        if not isinstance(organizations, list) or not organizations:
            return False

        changed = False
        # 未传入运行级集合时退化为单次调用内去重（仅供直接调用方/测试使用）。
        pending_set = pending_members if pending_members is not None else set()
        for item in organizations:
            if not isinstance(item, dict):
                continue
            org_name = item.get("organization_name")
            if not isinstance(org_name, str) or not org_name.strip():
                continue

            org_character = (
                await db.execute(
                    select(Character).where(
                        Character.project_id == character.project_id,
                        Character.name == org_name.strip(),
                        Character.is_organization.is_(True),
                    )
                )
            ).scalars().first()
            if org_character is None:
                continue
            organization = (
                await db.execute(
                    select(Organization).where(Organization.character_id == org_character.id)
                )
            ).scalars().first()
            if organization is None:
                continue

            position = (item.get("position") or "").strip() or None
            status = (item.get("status") or "").strip() or None
            membership_key = (organization.id, character.id)
            if membership_key in pending_set:
                continue
            membership = (
                await db.execute(
                    select(OrganizationMember).where(
                        OrganizationMember.organization_id == organization.id,
                        OrganizationMember.character_id == character.id,
                    )
                )
            ).scalars().first()

            if membership is None:
                if not position:
                    continue
                db.add(
                    OrganizationMember(
                        organization_id=organization.id,
                        character_id=character.id,
                        position=position,
                        status=status or "active",
                        source="ai",
                    )
                )
                # 计数按成员行数维护（与其它写入方一致）；只在新建行时 +1，
                # 已有行改 position/status 时行数不变，不动计数（issue #195）。
                organization.member_count = (organization.member_count or 0) + 1
                pending_set.add(membership_key)
                changed = True
                continue

            if (membership.source or "ai") == "manual":
                continue
            if position and membership.position != position:
                membership.position = position
                changed = True
            if status and membership.status != status:
                membership.status = status
                changed = True

        return changed

    @staticmethod
    async def _resolve_ai_service(user_id: str, db: AsyncSession) -> Any:
        from app.api.settings import get_user_ai_service_from_db

        return await get_user_ai_service_from_db(user_id, db)

    async def sync_world(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project_id: str,
        through_chapter: Optional[int] = None,
        ai_service: Any = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """把新写出的章节回流到项目世界设定（issue #175）。"""
        stats: Dict[str, Any] = {
            "updated": False,
            "fields_updated": 0,
            "fields_preserved": 0,
            "fields_rejected": 0,
            "claims_added": 0,
            "claims_rejected": 0,
            "skipped": [],
            "through_chapter": 0,
        }

        if project_id in self._world_in_progress:
            logger.info("世界设定同步已在进行中，本次跳过: project=%s", project_id)
            stats["skipped"].append({"reason": "sync_in_progress", "project_id": project_id})
            return stats

        self._world_in_progress.add(project_id)
        try:
            # issue #327：同 `sync`，AI 调用期间禁止 autoflush，避免脏写刷进库占住写锁。
            with db.no_autoflush:
                return await self._sync_world(
                    db=db,
                    user_id=user_id,
                    project_id=project_id,
                    through_chapter=through_chapter,
                    ai_service=ai_service,
                    stats=stats,
                    force=force,
                )
        finally:
            self._world_in_progress.discard(project_id)

    async def sync_all(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project_id: str,
        through_chapter: Optional[int] = None,
        ai_service: Any = None,
        include_world: bool = True,
        force: bool = False,
    ) -> Dict[str, Any]:
        """手动入口：世界设定 + 角色档案。世界设定失败不影响角色档案结果。"""
        world: Optional[Dict[str, Any]] = None
        if include_world:
            try:
                world = await self.sync_world(
                    db=db,
                    user_id=user_id,
                    project_id=project_id,
                    through_chapter=through_chapter,
                    ai_service=ai_service,
                    force=force,
                )
            except Exception as exc:  # noqa: BLE001 - 世界设定失败不得影响角色档案
                logger.warning("世界设定同步失败（角色档案继续）: %s", exc, exc_info=True)
                world = {
                    "updated": False,
                    "fields_updated": 0,
                    "fields_preserved": 0,
                    "fields_rejected": 0,
                    "claims_added": 0,
                    "claims_rejected": 0,
                    "skipped": [{"reason": "world_sync_failed", "error": str(exc)[:200]}],
                    "through_chapter": int(through_chapter or 0),
                }

        stats = await self.sync(
            db=db,
            user_id=user_id,
            project_id=project_id,
            through_chapter=through_chapter,
            ai_service=ai_service,
            force=force,
        )
        stats["world"] = world
        return stats

    async def _sync_world(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project_id: str,
        through_chapter: Optional[int],
        ai_service: Any,
        stats: Dict[str, Any],
        force: bool = False,
    ) -> Dict[str, Any]:
        project = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalars().first()
        if project is None:
            return stats

        through = through_chapter
        if through is None:
            max_number = await db.scalar(
                select(func.max(Chapter.chapter_number)).where(
                    Chapter.project_id == project_id,
                    Chapter.content.isnot(None),
                    Chapter.content != "",
                )
            )
            through = int(max_number or 0)
        stats["through_chapter"] = int(through or 0)

        start = int(project.world_profile_synced_through_chapter or 0) + 1
        if not through or start > through:
            return stats

        chapters = list(
            (
                await db.execute(
                    select(Chapter)
                    .where(
                        Chapter.project_id == project_id,
                        Chapter.chapter_number >= start,
                        Chapter.chapter_number <= through,
                        Chapter.content.isnot(None),
                        Chapter.content != "",
                    )
                    .order_by(Chapter.chapter_number)
                )
            ).scalars()
        )
        if not chapters:
            return stats

        service = ai_service or await self._resolve_ai_service(user_id, db)
        snapshot = _loads_json(project.ai_world_profile_snapshot, {})
        if not isinstance(snapshot, dict):
            snapshot = {}

        # 章节 id → 该章所有切片是否都成功（issue #193）
        covered: Dict[str, bool] = {}
        # 章节号 → 正文：facts 的引文必须能在对应章节逐字回查（issue #242 P1）
        chapter_texts = {
            chapter.chapter_number: chapter.content
            for chapter in chapters
            if chapter.content
        }

        async def _apply(response: Any) -> bool:
            if isinstance(response, dict):
                valid_claims, rejected = validate_world_facts_claims(
                    response.get("facts"), chapter_texts
                )
                stats["claims_added"] += len(valid_claims)
                stats["claims_rejected"] += rejected
                if valid_claims:
                    project.world_facts = json.dumps(
                        merge_world_facts(
                            load_world_facts(project.world_facts), valid_claims
                        ),
                        ensure_ascii=False,
                    )
            payload = response.get("world") if isinstance(response, dict) else None
            if not isinstance(payload, dict):
                # facts 已在上方持久化；但世界字段没有写入，本批章节不能算"已同步"，
                # 返回 False 让水位停在这里、下一轮补写（否则字段更新会永久丢失）。
                logger.warning("世界设定返回结构异常，跳过该批次")
                return False
            effective_payload = dict(payload)
            raw_world_rules = effective_payload.get("world_rules")
            if isinstance(raw_world_rules, str) and raw_world_rules.strip():
                cleaned_rules = raw_world_rules.strip()
                if _looks_like_world_rules_plot_log(cleaned_rules):
                    effective_payload.pop("world_rules", None)
                    stats["fields_rejected"] = stats.get("fields_rejected", 0) + 1
                    logger.info("丢弃疑似剧情流水账的 world_rules 更新: project=%s", project_id)
                else:
                    effective_payload["world_rules"] = _preserve_ban_zone_in_world_rules(
                        project.world_rules,
                        cleaned_rules,
                    )
            _apply_profile_values(
                project,
                effective_payload,
                snapshot,
                WORLD_FIELDS,
                stats,
                label="世界设定",
                force=force,
                check_narration=False,
            )
            project.ai_world_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)
            return True

        def _on_skipped(pieces: List[_ChapterSlice], exc: ApiError) -> None:
            numbers = sorted({piece.chapter_number for piece in pieces})
            stats["skipped"].append({"chapter_numbers": numbers, "code": exc.code})
            logger.warning("世界设定同步批次被跳过: code=%s chapters=%s", exc.code, numbers)

        for text_batch in _batch_by_budget(chapters):
            results = await self._call_with_bisect(
                pieces=text_batch,
                build_prompt=lambda pieces: _WORLD_PROMPT_TEMPLATE.format(
                    profile=_render_world_profile(project),
                    chapters=_render_chapters(pieces),
                ),
                system_prompt=_WORLD_SYSTEM_PROMPT,
                ai_service=service,
                apply_response=_apply,
                on_skipped=_on_skipped,
            )
            for chapter_id, ok in results.items():
                covered[chapter_id] = covered.get(chapter_id, True) and ok

        # 世界设定按章节顺序全量喂：水位只推进到连续成功的最长前缀。
        contiguous = 0
        for chapter in chapters:
            if not covered.get(chapter.id, False):
                break
            contiguous = chapter.chapter_number
        if contiguous > int(project.world_profile_synced_through_chapter or 0):
            project.world_profile_synced_through_chapter = contiguous

        stats["updated"] = stats["fields_updated"] > 0
        # issue #327：落库走进程内写锁，避免与其它写入方（断点保存/成稿提交/心跳）抢
        # SQLite 写锁后 30s 超时；若同步期间项目已被删除（如删书重导），安全回滚退出。
        try:
            async with db_write_lock(user_id):
                await db.commit()
        except StaleDataError:
            await db.rollback()
            stats["updated"] = False
            stats["project_deleted"] = True
            logger.info("世界设定同步期间项目已被删除，安全忽略过时提交: project=%s", project_id)
            return stats
        logger.info(
            "世界设定同步完成: project=%s through=%s 更新%s 保留%s 跳过%s",
            project_id,
            stats["through_chapter"],
            stats["fields_updated"],
            stats["fields_preserved"],
            len(stats["skipped"]),
        )
        return stats

    @classmethod
    async def sync_after_chapter(
        cls, *, user_id: str, project_id: str, chapter_id: str
    ) -> Optional[Dict[str, Any]]:
        """章节写完后按该章节号刷新档案（独立会话，失败只记日志）。"""
        from app.database import get_engine
        from sqlalchemy.ext.asyncio import async_sessionmaker

        try:
            engine = await get_engine(user_id)
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            async with session_factory() as db:
                chapter_number = await db.scalar(
                    select(Chapter.chapter_number).where(Chapter.id == chapter_id)
                )
        except Exception as exc:  # noqa: BLE001 - 后台收尾，失败不得影响主任务
            logger.warning("读取章节号失败，跳过档案刷新: %s", exc)
            return None
        if not chapter_number:
            return None
        return await cls.sync_standalone(
            user_id=user_id,
            project_id=project_id,
            through_chapter=int(chapter_number),
        )

    @classmethod
    async def sync_standalone(
        cls,
        *,
        user_id: str,
        project_id: str,
        through_chapter: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """后台收尾用入口：独立会话 + 独立 AI 服务，任何异常只记日志。

        调用方（章节生成/导入收尾）不应因档案同步失败改变任务终态。
        """
        from app.database import get_engine
        from sqlalchemy.ext.asyncio import async_sessionmaker

        try:
            engine = await get_engine(user_id)
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            async with session_factory() as db:
                ai_service = await cls._resolve_ai_service(user_id, db)
                return await character_profile_sync_service.sync_all(
                    db=db,
                    user_id=user_id,
                    project_id=project_id,
                    through_chapter=through_chapter,
                    ai_service=ai_service,
                )
        except Exception as exc:  # noqa: BLE001 - 后台收尾，失败不得影响主任务
            logger.warning("刷新角色档案失败（已忽略）: %s", exc, exc_info=True)
            return None


character_profile_sync_service = CharacterProfileSyncService()
