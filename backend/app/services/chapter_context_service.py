"""章节上下文构建服务 - 实现RTCO框架的智能上下文构建"""

from dataclasses import dataclass, field
from typing import Dict, Any, Optional, List
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import json

from app.models.chapter import Chapter
from app.models.project import Project
from app.models.outline import Outline
from app.models.character import Character
from app.models.career import Career, CharacterCareer
from app.models.memory import StoryMemory, PlotAnalysis
from app.models.foreshadow import Foreshadow
from app.models.relationship import CharacterRelationship, Organization, OrganizationMember
from app.services.relationship_service import relationship_display_name
from app.services.outline_plan_adapter import (
    from_expansion_plan,
    is_summary_from_draft_content as is_summary_from_content,
    render_plan_text,
    resolve_plan,
)
from app.services.volume_context_service import (
    build_volume_context_for_chapter,
    build_volume_summaries_map,
    get_volume_chapter_ids_for_chapter,
    prioritize_volume_memories,
)
from app.logger import get_logger

logger = get_logger(__name__)


STATUS_LABELS = {
    "active": "活跃",
    "deceased": "死亡",
    "missing": "失踪",
    "retired": "退场",
    "destroyed": "覆灭",
}


def _append_current_state_lines(
    info_lines: List[str],
    character: Character,
    *,
    target_chapter: Optional[int] = None,
) -> None:
    """向角色上下文注入分析系统维护的最新状态。

    `target_chapter` 是本次要写的章号：状态/状态变更如果是**在这之后**推进的
    （删章后残留、或同步超前），一律不注入——否则模型会把尚未发生的剧情当已知
    （issue #288）。不传则保持旧行为。
    """
    status = character.status or "active"
    status_label = STATUS_LABELS.get(status, status)
    status_chapter = character.status_changed_chapter
    if target_chapter is not None and status_chapter and int(status_chapter) > int(target_chapter):
        status_chapter = None
    status_line = f"  当前状态: {status_label}"
    if status_chapter:
        status_line += f"（第{status_chapter}章变更）"
    info_lines.append(status_line)

    state_chapter = character.state_updated_chapter
    future_state = (
        target_chapter is not None
        and state_chapter is not None
        and int(state_chapter) > int(target_chapter)
    )
    if character.current_state and not future_state:
        current_state = character.current_state[:150] if len(character.current_state) > 150 else character.current_state
        state_line = f"  当前心理/处境: {current_state}"
        if state_chapter:
            state_line += f"（第{state_chapter}章更新）"
        info_lines.append(state_line)


def _stringify_list_items(value: Any, limit: int = 5) -> List[str]:
    """将结构化字段中的列表项压缩为适合语义检索的短文本。"""
    if not value:
        return []
    items = value if isinstance(value, list) else [value]
    result = []
    for item in items[:limit]:
        if isinstance(item, dict):
            text = item.get("name") or item.get("content") or item.get("title") or ""
        else:
            text = str(item)
        text = text.strip()
        if text:
            result.append(text)
    return result


def _count_memory_entries(memory_text: Optional[str]) -> int:
    """统计注入提示词的记忆条数（`【相关记忆】` 块内每条形如 `- (...)`）。"""
    return sum(
        1 for line in (memory_text or "").splitlines() if line.strip().startswith("- ")
    )


def _format_memory_query_section(label: str, values: List[str]) -> Optional[str]:
    """格式化结构化记忆检索片段。"""
    values = [value.strip() for value in values if value and value.strip()]
    if not values:
        return None
    return f"{label}：{'；'.join(values)}"


def _select_memories_with_fallback(
    memories: List[Dict[str, Any]],
    threshold: float,
    fallback_count: int,
    log_prefix: str
) -> List[Dict[str, Any]]:
    """按相似度筛选记忆；无高分命中时保留少量top结果作为兜底。"""
    if not memories:
        return []

    for index, mem in enumerate(memories[:5], start=1):
        logger.info(
            f"  🔎 {log_prefix}候选记忆#{index}: "
            f"similarity={mem.get('similarity', 0):.4f}, "
            f"distance={mem.get('distance', 0):.4f}, "
            f"chapter={mem.get('metadata', {}).get('chapter_number', '未知')}, "
            f"content={str(mem.get('content', ''))[:60]}"
        )

    filtered = [mem for mem in memories if mem.get('similarity', 0) > threshold]
    if filtered:
        return filtered

    fallback = memories[:fallback_count]
    logger.info(
        f"  ℹ️ {log_prefix}无记忆超过相似度阈值{threshold:.2f}，"
        f"降级保留top {len(fallback)}条"
    )
    return fallback


@dataclass
class OneToManyContext:
    """
    1-N模式章节上下文数据结构
    
    采用RTCO框架的分层设计：
    - P0-核心：大纲（含最近10章规划）、衔接锚点（上一章完整正文+摘要）、字数要求
    - P1-重要：角色（完整版含关系/组织/职业）、职业详情、情感基调
    - P2-参考：记忆（始终启用，相关度>0.6）、伏笔提醒
    """
    
    # === P0-核心信息 ===
    chapter_outline: str = ""           # 本章大纲（从expansion_plan构建）
    recent_chapters_context: Optional[str] = None  # 最近10章expansion_plan摘要
    full_book_context: Optional[str] = None  # Tier3 全书注入（1M上下文利用）
    world_context: Optional[str] = None      # 世界观与力量体系硬边界
    volume_context: Optional[str] = None      # 分卷设定与边界约束（<volume_context>）
    continuation_point: Optional[str] = None  # 衔接锚点（上一章完整正文）
    previous_chapter_summary: Optional[str] = None  # 上一章剧情摘要
    previous_chapter_events: Optional[List[str]] = None  # 上一章关键事件
    target_word_count: int = 3000
    min_word_count: int = 2500
    max_word_count: int = 4000
    narrative_perspective: str = "第三人称"
    
    # === 本章基本信息 ===
    chapter_number: int = 1
    chapter_title: str = ""
    
    # === 项目基本信息 ===
    title: str = ""
    genre: str = ""
    theme: str = ""
    
    # === P1-重要信息 ===
    chapter_characters: str = ""        # 完整版角色信息（含年龄、外貌、背景、关系、组织）
    chapter_careers: Optional[str] = None  # 独立的职业详情（含完整阶段体系）
    emotional_tone: str = ""
    
    # === P2-参考信息 ===
    relevant_memories: Optional[str] = None  # 始终启用（相关度>0.6）
    foreshadow_reminders: Optional[str] = None
    
    # === 元信息 ===
    context_stats: Dict[str, Any] = field(default_factory=dict)
    
    def get_total_context_length(self) -> int:
        """计算总上下文长度"""
        total = 0
        for field_name in ['chapter_outline', 'recent_chapters_context', 'continuation_point',
                          'full_book_context', 'world_context', 'volume_context', 'chapter_characters', 'chapter_careers',
                          'relevant_memories', 'foreshadow_reminders',
                          'previous_chapter_summary']:
            value = getattr(self, field_name, None)
            if value:
                total += len(value)
        return total


@dataclass
class OneToOneContext:
    """
    1-1模式章节上下文数据结构
    
    采用RTCO框架的分层设计：
    - P0-核心：从outline.structure提取的大纲、字数要求
    - P1-重要：最近章节摘要、上一章完整正文、从structure.characters获取的角色、本章职业体系
    - P2-参考：伏笔提醒、相关记忆（相关度>0.6）
    """
    
    # === P0-核心信息 ===
    chapter_outline: str = ""           # 从outline.structure提取
    target_word_count: int = 3000
    min_word_count: int = 2500
    max_word_count: int = 4000
    narrative_perspective: str = "第三人称"
    
    # === 本章基本信息 ===
    chapter_number: int = 1
    chapter_title: str = ""
    
    # === 项目基本信息 ===
    title: str = ""
    genre: str = ""
    theme: str = ""
    
    # === P1-重要信息 ===
    recent_chapters_context: Optional[str] = None  # 最近N章剧情摘要
    full_book_context: Optional[str] = None  # Tier3 全书注入（1M上下文利用）
    world_context: Optional[str] = None      # 世界观与力量体系硬边界
    volume_context: Optional[str] = None      # 分卷设定与边界约束（<volume_context>）
    continuation_point: Optional[str] = None  # 上一章完整正文
    previous_chapter_summary: Optional[str] = None  # 上一章剧情摘要
    chapter_characters: str = ""        # 从structure.characters获取
    chapter_careers: Optional[str] = None  # 本章涉及的职业完整信息
    
    # === P2-参考信息 ===
    foreshadow_reminders: Optional[str] = None
    relevant_memories: Optional[str] = None  # 相关度>0.6
    
    # === 元信息 ===
    context_stats: Dict[str, Any] = field(default_factory=dict)
    
    def get_total_context_length(self) -> int:
        """计算总上下文长度"""
        total = 0
        for field_name in ['chapter_outline', 'recent_chapters_context', 'continuation_point', 'previous_chapter_summary',
                          'full_book_context', 'world_context', 'volume_context', 'chapter_characters', 'chapter_careers', 'foreshadow_reminders',
                          'relevant_memories']:
            value = getattr(self, field_name, None)
            if value:
                total += len(value)
        return total


# ==================== 全书上下文共享函数（1-N / 1-1 双模式共用） ====================

def _require_full_book_budget_chars(value: Any) -> int:
    """全书注入预算的入口守卫：必须是正整数，否则当场抛错（计划 §4b）。

    历史签名是 `full_book_budget_chars: int = 0`，并在 build() 里用
    `if self.full_book_budget_chars > 0:` 决定要不要注入全书 ⇒ 「预算没算出来」
    与「刻意不注入」在代码里长得一模一样，功能被静默关掉且没有任何信号。
    参数改为**无默认值必填**后，这里再挡住 0 / 负数 / 非整数，
    使「没有预算」不再是一个可表示的状态。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"full_book_budget_chars 必须是正整数，收到 {value!r}")
    if value <= 0:
        raise ValueError(
            f"full_book_budget_chars 必须是正整数（0 不再是「禁用全书注入」语义），收到 {value!r}"
        )
    return value


WORLD_HARD_LIMITS_HEADER = "【硬红线】"


def extract_world_hard_limits(
    world_rules: Optional[str],
    *,
    max_chars: int = 100,
) -> str:
    """从 project.world_rules 中确定性提取【硬红线】小节正文（供尾块近因注入）。

    规则：
    - 定位首个 `【硬红线】`，截取到下一个 `【` 或文本末尾；
    - 支持同行或换行起写，去除首尾空白；
    - 无该小节或正文为空时返回空串；
    - 超出 `max_chars` 时截断并记录 WARNING 日志。
    """
    text = world_rules or ""
    idx = text.find(WORLD_HARD_LIMITS_HEADER)
    if idx < 0:
        return ""
    body = text[idx + len(WORLD_HARD_LIMITS_HEADER):]
    next_section = body.find("【")
    if next_section >= 0:
        body = body[:next_section]
    extracted = body.strip()
    if not extracted:
        return ""
    if len(extracted) > max_chars:
        logger.warning(
            f"⚠️ world_rules{WORLD_HARD_LIMITS_HEADER}超长截断："
            f"{len(extracted)} 字 > {max_chars} 字上限，仅保留前 {max_chars} 字"
        )
        return extracted[:max_chars]
    return extracted


def _build_world_context(
    project: Project,
    *,
    max_rules_chars: int = 1200,
    max_extra_chars: int = 240,
) -> Optional[str]:
    """构建精简版世界观与力量边界上下文（供章节正文生成近因注入，防止题材越界）。"""
    parts: List[str] = []
    rules = (getattr(project, "world_rules", None) or "").strip()
    if rules:
        if len(rules) > max_rules_chars:
            logger.warning(
                f"⚠️ world_rules 超长截断：{len(rules)} 字 > {max_rules_chars} 字上限，"
                "尾部规则未注入世界观上下文"
            )
        parts.append(f"世界规则与力量体系：{rules[:max_rules_chars]}")
    atmosphere = (getattr(project, "world_atmosphere", None) or "").strip()
    if atmosphere:
        parts.append(f"氛围基调：{atmosphere[:max_extra_chars]}")
    location = (getattr(project, "world_location", None) or "").strip()
    if location:
        parts.append(f"主要地理：{location[:max_extra_chars]}")
    time_period = (getattr(project, "world_time_period", None) or "").strip()
    if time_period:
        parts.append(f"时代背景：{time_period[:max_extra_chars]}")
    if not parts:
        return None
    parts.append(
        "硬边界：以上世界观、规则体系与距离/比例/等级等参数均为幕后隐性护栏，"
        "所有能力表现、冲突与细节必须严格落在体系内，严禁引入跨题材设定与词汇；"
        "同时严禁把设定条文原句照抄进正文，须转化为自然的动作、体感、环境与因果描写，"
        "非剧情必需时不得反复报具体年龄、成数、比例或境界标签。"
    )
    return "\n".join(parts)


def _build_full_book_context(
    chapters: list[Any],
    *,
    budget_chars: int,
    tail_chapters: int = 30,
    current_volume_id: Optional[str] = None,
    volume_summaries: Optional[Dict[str, str]] = None,
) -> str:
    """构建全书注入上下文（Tier3 1M 上下文利用，拆分优先，无单章硬截断）。

    预算内 → 全量注入（单章超长也不截断）。
    超预算 → 三级：
    1. head 全文：首章全文（世界观/伏笔，不截断）
    2. 尾部加权全文：从最新往前选能放下的章节，单章放不下 continue 跳过
    3. 中间被丢弃章节 → 存量摘要链（Chapter.summary / expansion_plan，零 LLM 调用）
    单章本身超预算 → 该章改用摘要链条目呈现，不做硬截断。

    Args:
        chapters: 按章节号升序的章节列表
        budget_chars: 注入字符预算，**必填**（计划 §4b：原先的隐藏默认值 1M 会让
            「没算出预算」伪装成「按 1M 窗口算过」）。唯一来源是本次实发模型
            实测/显式声明的窗口（`AIService.resolve_full_book_budget_chars`），
            非正数直接抛错——「没有预算」不再是可表示的状态。
        tail_chapters: 超预算时保留的尾部章节数
        current_volume_id: 当前所在分卷；超预算时优先把全文预算留给本卷已写章节
        volume_summaries: 历史卷「卷纲」文本（volume_id -> 展示文本），
            用于超预算时把已完成卷压缩成卷纲 + 章节摘要链

    Returns:
        格式化后的全书上下文文本
    """
    if budget_chars <= 0:
        raise ValueError(f"全书注入预算必须为正数，收到 {budget_chars}")
    if not chapters:
        return ""

    def _render(c: Any) -> str:
        return f"【第{c.chapter_number}章 {c.title}】\n{(c.content or '')}"

    ordered = sorted(chapters, key=lambda c: c.chapter_number)
    full_text = "\n\n".join(_render(c) for c in ordered)
    if len(full_text) <= budget_chars:
        return full_text

    # 超预算且已知当前卷：优先本卷全文，其它卷退化为「卷纲 + 摘要链」
    if current_volume_id:
        return _build_volume_weighted_full_book_context(
            ordered,
            budget_chars=budget_chars,
            current_volume_id=current_volume_id,
            volume_summaries=volume_summaries,
        )

    # 超预算：head 全文 + 尾部加权全文，其余章节进摘要链
    head = ordered[0]
    full_selected = []
    full_total = 0
    if len(_render(head)) <= budget_chars:
        full_selected.append(head)
        full_total = len(_render(head))

    tail_candidates = ordered[-tail_chapters:] if len(ordered) > tail_chapters else ordered[1:]
    # 从最新往前尝试加入，单章放不下则跳过继续尝试更早章节（保留更多上下文）
    for c in reversed(tail_candidates):
        part = _render(c)
        if full_total + len(part) > budget_chars:
            continue
        full_selected.append(c)
        full_total += len(part)

    # 未入选全文的章节（含单章超预算的头章、被 continue 跳过的尾部、
    # 以及尾部窗口之外的中间章节）→ 存量摘要链
    selected_nums = {c.chapter_number for c in full_selected}
    chain_chapters = [c for c in ordered if c.chapter_number not in selected_nums]

    parts = []
    head_num = head.chapter_number
    if head_num in selected_nums:
        parts.append(_render(head))
    chain = _build_summary_chain(chain_chapters, max(budget_chars - full_total, 0))
    if chain:
        parts.append(chain)
    tail_full = sorted(
        (c for c in full_selected if c.chapter_number != head_num),
        key=lambda c: c.chapter_number,
    )
    parts.extend(_render(c) for c in tail_full)
    return "\n\n".join(parts)


def _build_volume_weighted_full_book_context(
    ordered: list[Any],
    *,
    budget_chars: int,
    current_volume_id: str,
    volume_summaries: Optional[Dict[str, str]] = None,
) -> str:
    """超预算时的分卷优先全书注入。

    - 当前卷已写章节：从最新往前填充全文预算（单章放不下则该章进摘要链）；
    - 其它卷（含已完成卷）：以「卷纲 + 章节摘要链」呈现，不再占用全文预算。
    """
    # 未分卷章节（volume_id=None）与当前卷同属「本卷正文」：存量项目不受分卷压缩影响
    current = [
        c for c in ordered
        if getattr(c, "volume_id", None) in (current_volume_id, None)
    ]
    others = [
        c for c in ordered
        if getattr(c, "volume_id", None) not in (current_volume_id, None)
    ]

    header_lines = []
    if volume_summaries:
        for _volume_id, summary_line in volume_summaries.items():
            text = (summary_line or "").strip()
            if text:
                header_lines.append(text)
    header_text = "\n".join(header_lines[:12])
    header_budget = min(len(header_text), max(budget_chars // 4, 0))

    used = header_budget
    full_selected = []
    for chapter in reversed(current):
        rendered = _build_one_chapter_render(chapter)
        if used + len(rendered) > budget_chars:
            continue
        full_selected.append(chapter)
        used += len(rendered)

    selected_ids = {id(c) for c in full_selected}
    current_chain = [c for c in current if id(c) not in selected_ids]
    # 其它卷（已完成卷）只保留卷纲 + 规划摘要，绝不再注入旧卷正文片段
    chain = _build_summary_chain(
        others + current_chain,
        max(budget_chars - used, 0),
        derive_content_ids={id(c) for c in current_chain},
    )

    parts = []
    if header_text:
        parts.append(header_text[:header_budget] if header_budget else header_text)
    if chain:
        parts.append(chain)
    parts.extend(_build_one_chapter_render(c) for c in sorted(
        full_selected, key=lambda c: c.chapter_number
    ))
    return "\n\n".join(parts)


def _build_one_chapter_render(chapter: Any) -> str:
    return f"【第{chapter.chapter_number}章 {chapter.title}】\n{(chapter.content or '')}"


# 摘要派生长度：与历史 300 字口径一致，便于替换旧行为
SUMMARY_DERIVE_CHARS = 300


def derive_chapter_text_summary(
    content: Optional[str], max_length: int = SUMMARY_DERIVE_CHARS
) -> str:
    """从正文派生可衔接的轻量摘要（零 LLM 调用）。

    已写章节的衔接信息必须来自真实正文，而不是写前规划或章首片段：
    取章首 1/3 建立人物/场景，再取章尾 2/3 保留收束时的状态，
    因为下一章要接的是「章尾发生了什么」，不是「这一章开头写了什么」。
    """
    text = " ".join((content or "").split())
    if not text:
        return ""
    if len(text) <= max_length:
        return text
    head_len = max(0, max_length // 3)
    tail_len = max(0, max_length - head_len - 1)
    return f"{text[:head_len]}…{text[-tail_len:]}"


async def build_previous_chapters_summary(
    db: AsyncSession,
    project_id: str,
    current_chapter_number: int,
    *,
    max_chapters: int = 5,
    max_chars: int = 1500,
) -> str:
    """构建当前章之前若干章的轻量摘要（零 LLM 调用，只读）。

    可供章节生成、情节分析、记忆维护等链路直接 import 复用；仅读取已存在
    章节及其 StoryMemory（chapter_summary），不改变既有
    `_build_recent_chapters_context` 的行为。

    摘要来源优先级：StoryMemory(chapter_summary) > 正文派生摘要 > Chapter.summary。
    总长超出 ``max_chars`` 时优先保留最近（靠后）章节，必要时截断最早保留的条目。
    """
    if current_chapter_number <= 1 or max_chapters <= 0 or max_chars <= 0:
        return ""

    result = await db.execute(
        select(
            Chapter.id,
            Chapter.chapter_number,
            Chapter.title,
            Chapter.summary,
            Chapter.content,
        )
        .where(
            Chapter.project_id == project_id,
            Chapter.chapter_number < current_chapter_number,
        )
        .order_by(Chapter.chapter_number.desc())
        .limit(max_chapters)
    )
    rows = result.all()
    if not rows:
        return ""

    rows = sorted(rows, key=lambda r: r.chapter_number)
    chapter_ids = [row.id for row in rows]

    memory_result = await db.execute(
        select(StoryMemory.chapter_id, StoryMemory.content).where(
            StoryMemory.chapter_id.in_(chapter_ids),
            StoryMemory.memory_type == "chapter_summary",
        )
    )
    summary_map: Dict[str, str] = {}
    for chapter_id, content in memory_result.all():
        text = (content or "").strip()
        if text and chapter_id not in summary_map:
            summary_map[chapter_id] = text

    lines: List[str] = []
    for row in rows:
        snippet = summary_map.get(row.id)
        if not snippet:
            content = (row.content or "").strip()
            if content:
                snippet = derive_chapter_text_summary(content, max_length=240)
            else:
                snippet = (row.summary or "").strip()
        snippet = (snippet or "").strip()[:260]
        if not snippet:
            continue
        lines.append(f"第{row.chapter_number}章《{row.title or '未命名'}》：{snippet}")

    if not lines:
        return ""

    # 尾部优先：从最近章节往前累加；放不下时截断最早保留的条目并停止。
    selected: List[str] = []
    total = 0
    for line in reversed(lines):
        separator = 1 if selected else 0
        if total + separator + len(line) <= max_chars:
            selected.append(line)
            total += separator + len(line)
            continue
        remaining = max_chars - total - separator
        if remaining > 0:
            truncated = line[: remaining - 1] + "…" if remaining > 1 else line[:remaining]
            selected.append(truncated)
        break

    selected.reverse()
    return "\n".join(selected)


def _render_summary_entry(c: Any, *, derive_from_content: bool = True) -> str:
    """单章一行摘要（优先已写正文，其次规划字段，零 LLM 调用）。

    ``derive_from_content=False`` 用于「已完成卷压缩」场景：旧卷只保留卷纲 + 规划摘要，
    不能把旧卷正文片段重新灌回当前章的上下文预算。
    """
    title = c.title or ""
    content = getattr(c, "content", None)
    summary = getattr(c, "summary", None)
    polluted = is_summary_from_content(summary, content)
    if polluted:
        # 旧稿污染：这段摘要描述的是正文开头，不是本章规划，必须丢弃
        summary = None

    plan = resolve_plan(c)
    key_events = plan.get("key_events") or []
    if summary:
        description = summary[:180]
    elif derive_from_content:
        description = derive_chapter_text_summary(content, max_length=180)
    else:
        # resolve_plan 已在入口过滤旧稿前缀，这里的规划摘要可以安全使用
        description = (plan.get("plot_summary") or "")[:180]

    line = f"第{c.chapter_number}章《{title}》"
    if description:
        line += f"：{description}"
    if key_events:
        line += f"（关键事件：{'；'.join(key_events[:3])}）"
    return line


def _build_summary_chain(
    chapters: list[Any],
    max_chars: int,
    *,
    derive_content_ids: Optional[set] = None,
) -> Optional[str]:
    """构建中间被丢弃章节的存量摘要链（每章一行，tail 优先）。

    预算内优先保 head + 尾部全文，剩余预算给摘要链；摘要链放不下时
    保留最近的中间章摘要（tail 优先原则延续）。
    """
    if not chapters:
        return None
    entries = []
    total = 0
    for c in reversed(sorted(chapters, key=lambda cc: cc.chapter_number)):
        derive = derive_content_ids is None or id(c) in derive_content_ids
        line = _render_summary_entry(c, derive_from_content=derive)
        if entries and total + len(line) > max_chars:
            break
        entries.append(line)
        total += len(line)
    if not entries:
        return None
    entries.reverse()
    return "\n".join(["【中间章节摘要链】"] + entries)


# ==================== 1-N模式上下文构建器 ====================

class OneToManyContextBuilder:
    """
    1-N模式上下文构建器
    
    上下文构建策略：
    - 章节大纲：本章expansion_plan + 最近10章expansion_plan摘要
    - 衔接锚点：上一章完整正文 + 摘要
    - 角色信息：完整版（含年龄、外貌、背景、关系、组织、职业）
    - 职业详情：独立的chapter_careers字段，含完整阶段体系
    - 相关记忆：始终启用（相关度>0.6）
    - 伏笔提醒：始终启用
    """
    
    # 配置常量
    ENDING_LENGTH = None         # None 表示使用上一章完整正文
    MEMORY_CANDIDATE_LIMIT = 50  # 向量检索候选池大小
    MEMORY_CONTEXT_LIMIT = 10    # 最终注入提示词的记忆条数
    MEMORY_FALLBACK_COUNT = 5    # 无高分命中时保留的候选数量
    MEMORY_COUNT = MEMORY_CONTEXT_LIMIT  # 兼容旧统计/引用
    MEMORY_SIMILARITY_THRESHOLD = 0.6  # 记忆相关度阈值
    RECENT_CHAPTERS_COUNT = 10   # 最近章节规划数量
    
    def __init__(
        self,
        memory_service=None,
        foreshadow_service=None,
        *,
        full_book_budget_chars: int,
    ):
        """
        初始化构建器

        Args:
            memory_service: 记忆服务实例（可选，用于检索相关记忆）
            foreshadow_service: 伏笔服务实例（可选，用于获取伏笔提醒）
            full_book_budget_chars: Tier3 全书注入字符预算，**必填无默认值**；
                唯一来源是本次实发模型实测/显式声明的上下文窗口
                （`AIService.resolve_full_book_budget_chars`，需求 #55 步骤 4）
        """
        self.memory_service = memory_service
        self.foreshadow_service = foreshadow_service
        self.full_book_budget_chars = _require_full_book_budget_chars(full_book_budget_chars)
    
    async def build(
        self,
        chapter: Chapter,
        project: Project,
        outline: Optional[Outline],
        user_id: str,
        db: AsyncSession,
        style_content: Optional[str] = None,
        target_word_count: int = 3000,
        temp_narrative_perspective: Optional[str] = None
    ) -> OneToManyContext:
        """
        构建章节生成所需的上下文（1-N模式）
        
        Args:
            chapter: 章节对象
            project: 项目对象
            outline: 大纲对象（可选）
            user_id: 用户ID
            db: 数据库会话
            style_content: 写作风格内容（可选，不再使用，保留参数兼容性）
            target_word_count: 目标字数
            temp_narrative_perspective: 临时叙事视角（可选，覆盖项目默认）
        
        Returns:
            OneToManyContext: 结构化的上下文对象
        """
        chapter_number = chapter.chapter_number
        logger.info(f"📝 [1-N模式] 开始构建章节上下文: 第{chapter_number}章")
        
        # 确定叙事视角
        narrative_perspective = (
            temp_narrative_perspective or
            project.narrative_perspective or
            "第三人称"
        )
        
        # 初始化上下文
        context = OneToManyContext(
            chapter_number=chapter_number,
            chapter_title=chapter.title or "",
            title=project.title or "",
            genre=project.genre or "",
            theme=project.theme or "",
            target_word_count=target_word_count,
            min_word_count=max(500, target_word_count - 500),
            max_word_count=target_word_count + 1000,
            narrative_perspective=narrative_perspective
        )
        
        # === P0-核心信息（始终构建）===
        context.chapter_outline = self._build_chapter_outline_1n(
            chapter, outline, target_word_count
        )
        
        # === 最近10章expansion_plan摘要 ===
        if chapter_number > 1:
            context.recent_chapters_context = await self._build_recent_chapters_context(
                chapter, project.id, db
            )
            logger.info(f"  ✅ 最近章节规划: {len(context.recent_chapters_context or '')}字符")

        # === 衔接锚点（上一章完整正文 + 摘要）===
        if chapter_number == 1:
            context.continuation_point = None
            context.previous_chapter_summary = None
            context.previous_chapter_events = None
            ending_info = {}
            logger.info("  ✅ 第1章无需衔接锚点")
        else:
            ending_info = await self._get_last_ending_enhanced(
                chapter, db, self.ENDING_LENGTH
            )
            context.continuation_point = ending_info.get('ending_text')
            context.previous_chapter_summary = ending_info.get('summary')
            context.previous_chapter_events = ending_info.get('key_events')
            logger.info(f"  ✅ 衔接锚点: {len(context.continuation_point or '')}字符")

        # === Tier3 全书注入（1M 上下文利用，双模式）===
        # 预算已在构造处守卫为正数 ⇒ 全书注入是无条件步骤，
        # 「取不到预算就悄悄不注入」这一状态已随需求 #55 步骤 4 消失。
        # 边界必须是 ``< 当前章``：当前章未写完的断点草稿绝不能混进全书上下文。
        full_book_result = await db.execute(
            select(Chapter)
            .where(Chapter.project_id == project.id)
            .where(Chapter.chapter_number < chapter_number)
            .order_by(Chapter.chapter_number)
        )
        prev_id = ending_info.get('chapter_id') if context.continuation_point else None
        full_book_chapters = [
            c for c in full_book_result.scalars().all()
            # 上一章全文已作为衔接锚点注入，不再在全书块里重复一遍
            if prev_id is None or c.id != prev_id
        ]
        volume_summaries = (
            await build_volume_summaries_map(db, project.id)
            if chapter.volume_id
            else None
        )
        context.full_book_context = _build_full_book_context(
            full_book_chapters,
            budget_chars=self.full_book_budget_chars,
            current_volume_id=chapter.volume_id,
            volume_summaries=volume_summaries,
        )
        logger.info(f"  ✅ 全书注入: {len(context.full_book_context or '')}字符")
        context.volume_context = await build_volume_context_for_chapter(
            db, project.id, chapter
        )
        if context.volume_context:
            logger.info(f"  ✅ 分卷上下文: {len(context.volume_context)}字符")
        context.world_context = _build_world_context(project)
        if context.world_context:
            logger.info(f"  ✅ 世界观规则: {len(context.world_context)}字符")
        
        # === P1-重要信息 ===
        # 角色信息（完整版：含年龄、外貌、背景、关系、组织、职业）+ 独立职业详情
        characters_info, careers_info = await self._build_chapter_characters_1n(
            chapter, project, outline, db
        )
        context.chapter_characters = characters_info
        context.chapter_careers = careers_info
        context.emotional_tone = self._extract_emotional_tone(chapter, outline)
        logger.info(f"  ✅ 角色信息: {len(context.chapter_characters)}字符")
        logger.info(f"  ✅ 职业信息: {len(context.chapter_careers or '')}字符")
        
        # === P2-参考信息（始终启用）===
        if self.memory_service:
            context.relevant_memories = await self._get_relevant_memories_enhanced(
                user_id, project.id, chapter,
                context.chapter_outline, db
            )
            logger.info(f"  ✅ 相关记忆: {len(context.relevant_memories or '')}字符")
        
        # === P2-伏笔提醒===
        if self.foreshadow_service:
            context.foreshadow_reminders = await self._get_foreshadow_reminders(
                project.id, chapter_number, db
            )
            if context.foreshadow_reminders:
                logger.info(f"  ✅ 伏笔提醒: {len(context.foreshadow_reminders)}字符")
        
        # === 统计信息 ===
        context.context_stats = {
            "mode": "one-to-many",
            "chapter_number": chapter_number,
            "has_continuation": context.continuation_point is not None,
            "continuation_length": len(context.continuation_point or ""),
            "characters_length": len(context.chapter_characters),
            "careers_length": len(context.chapter_careers or ""),
            "recent_context_length": len(context.recent_chapters_context or ""),
            "full_book_length": len(context.full_book_context or ""),
            "volume_context_length": len(context.volume_context or ""),
            "memories_length": len(context.relevant_memories or ""),
            "memory_count": _count_memory_entries(context.relevant_memories),
            "foreshadow_length": len(context.foreshadow_reminders or ""),
            "total_length": context.get_total_context_length()
        }
        
        logger.info(f"📊 [1-N模式] 上下文构建完成: 总长度 {context.context_stats['total_length']} 字符")
        
        return context
    
    def _build_chapter_outline_1n(
        self,
        chapter: Chapter,
        outline: Optional[Outline],
        target_word_count: int = 0,
    ) -> str:
        """构建1-N模式的章节大纲（统一经适配层读取 expansion_plan / outline.structure）"""
        plan = resolve_plan(chapter, outline, target_word_count)
        rendered = render_plan_text(plan)
        if rendered:
            return rendered
        return outline.content if outline and outline.content else '暂无大纲'
    
    async def _build_chapter_characters_1n(
        self,
        chapter: Chapter,
        project: Project,
        outline: Optional[Outline],
        db: AsyncSession
    ) -> tuple[str, Optional[str]]:
        """构建1-N模式的角色信息（完整版：含年龄、外貌、背景、关系、组织、职业）+ 独立职业详情"""
        from sqlalchemy import or_
        
        # 获取所有角色
        characters_result = await db.execute(
            select(Character).where(Character.project_id == project.id)
        )
        all_characters = characters_result.scalars().all()
        
        if not all_characters:
            return "暂无角色信息", None
        
        # 构建全局角色名称映射（用于关系查询）
        all_char_map = {c.id: c.name for c in all_characters}
        
        # 从规划中提取角色焦点（expansion_plan 优先，其次 outline.structure）
        filter_character_names = resolve_plan(chapter, outline).get('character_focus') or None
        
        # 筛选角色
        characters = all_characters
        if filter_character_names:
            characters = [c for c in all_characters if c.name in filter_character_names]
        
        if not characters:
            return "暂无相关角色", None
        
        # 限制最多10个角色
        characters = characters[:10]
        character_ids = [c.id for c in characters]
        
        # === 批量查询关系数据 ===
        rels_result = await db.execute(
            select(CharacterRelationship).where(
                CharacterRelationship.project_id == project.id,
                or_(
                    CharacterRelationship.character_from_id.in_(character_ids),
                    CharacterRelationship.character_to_id.in_(character_ids)
                )
            )
        )
        all_rels = rels_result.scalars().all()
        
        # 按角色ID分组关系
        char_rels_map: Dict[str, List] = {cid: [] for cid in character_ids}
        for r in all_rels:
            if r.character_from_id in char_rels_map:
                char_rels_map[r.character_from_id].append(r)
            if r.character_to_id in char_rels_map:
                char_rels_map[r.character_to_id].append(r)
        
        # === 批量查询组织成员数据 ===
        non_org_ids = [c.id for c in characters if not c.is_organization]
        org_memberships_map: Dict[str, List] = {cid: [] for cid in non_org_ids}
        
        if non_org_ids:
            member_result = await db.execute(
                select(OrganizationMember, Character.name).join(
                    Organization, OrganizationMember.organization_id == Organization.id
                ).join(
                    Character, Organization.character_id == Character.id
                ).where(OrganizationMember.character_id.in_(non_org_ids))
            )
            for m, org_name in member_result.all():
                if m.character_id in org_memberships_map:
                    org_memberships_map[m.character_id].append((m, org_name))
        
        # === 批量查询职业关联数据（CharacterCareer）===
        char_career_result = await db.execute(
            select(CharacterCareer).where(CharacterCareer.character_id.in_(character_ids))
        )
        all_char_careers = char_career_result.scalars().all()
        
        # 收集所有职业ID
        career_ids = set()
        for cc in all_char_careers:
            career_ids.add(cc.career_id)
        # 也加入 main_career_id
        for c in characters:
            if not c.is_organization and c.main_career_id:
                career_ids.add(c.main_career_id)
        
        careers_map: Dict[str, Career] = {}
        if career_ids:
            careers_result = await db.execute(
                select(Career).where(Career.id.in_(list(career_ids)))
            )
            careers_map = {c.id: c for c in careers_result.scalars().all()}
        
        # 构建角色ID到职业关联的映射
        char_career_relations: Dict[str, Dict[str, List]] = {}
        for cc in all_char_careers:
            if cc.character_id not in char_career_relations:
                char_career_relations[cc.character_id] = {'main': [], 'sub': []}
            if cc.career_type == 'main':
                char_career_relations[cc.character_id]['main'].append(cc)
            else:
                char_career_relations[cc.character_id]['sub'].append(cc)
        
        # === 查询组织角色的成员列表 ===
        org_chars = [c for c in characters if c.is_organization]
        org_members_map: Dict[str, List] = {}
        
        if org_chars:
            org_char_ids = [c.id for c in org_chars]
            orgs_result = await db.execute(
                select(Organization).where(Organization.character_id.in_(org_char_ids))
            )
            orgs = orgs_result.scalars().all()
            
            if orgs:
                org_id_to_char_id = {o.id: o.character_id for o in orgs}
                org_ids = [o.id for o in orgs]
                
                members_result = await db.execute(
                    select(OrganizationMember, Character.name).join(
                        Character, OrganizationMember.character_id == Character.id
                    ).where(OrganizationMember.organization_id.in_(org_ids))
                )
                for m, member_name in members_result.all():
                    char_id = org_id_to_char_id.get(m.organization_id)
                    if char_id:
                        if char_id not in org_members_map:
                            org_members_map[char_id] = []
                        org_members_map[char_id].append((m, member_name))
        
        # === 构建完整版角色信息 ===
        characters_info_parts = []
        for c in characters:
            entity_type = '组织' if c.is_organization else '角色'
            role_type_map = {
                'protagonist': '主角',
                'antagonist': '反派',
                'supporting': '配角'
            }
            role_type = role_type_map.get(c.role_type, c.role_type or '配角')
            
            info_lines = [f"【{c.name}】({entity_type}, {role_type})"]
            
            # 详细属性
            if c.age:
                info_lines.append(f"  年龄: {c.age}")
            if c.gender:
                info_lines.append(f"  性别: {c.gender}")
            if c.appearance:
                appearance_preview = c.appearance[:100] if len(c.appearance) > 100 else c.appearance
                info_lines.append(f"  外貌: {appearance_preview}")
            if not c.is_organization and c.preferences:
                prefs_preview = c.preferences[:120] if len(c.preferences) > 120 else c.preferences
                info_lines.append(f"  习惯与偏好: {prefs_preview}")
            if c.personality:
                personality_preview = c.personality[:100] if len(c.personality) > 100 else c.personality
                info_lines.append(f"  性格: {personality_preview}")
            if c.background:
                background_preview = c.background[:150] if len(c.background) > 150 else c.background
                info_lines.append(f"  背景: {background_preview}")
            _append_current_state_lines(
                info_lines, c, target_chapter=getattr(chapter, "chapter_number", None)
            )
            
            # 职业信息
            if c.id in char_career_relations:
                career_rel = char_career_relations[c.id]
                if career_rel['main']:
                    for cc in career_rel['main']:
                        career = careers_map.get(cc.career_id)
                        if career:
                            try:
                                stages = json.loads(career.stages) if isinstance(career.stages, str) else career.stages
                                stage_name = f'第{cc.current_stage}阶'
                                for stage in (stages or []):
                                    if stage.get('level') == cc.current_stage:
                                        stage_name = stage.get('name', stage_name)
                                        break
                            except (json.JSONDecodeError, AttributeError, TypeError):
                                stage_name = f'第{cc.current_stage}阶'
                            info_lines.append(f"  主职业: {career.name} ({cc.current_stage}/{career.max_stage}阶 - {stage_name})")
                if career_rel['sub']:
                    for cc in career_rel['sub']:
                        career = careers_map.get(cc.career_id)
                        if career:
                            try:
                                stages = json.loads(career.stages) if isinstance(career.stages, str) else career.stages
                                stage_name = f'第{cc.current_stage}阶'
                                for stage in (stages or []):
                                    if stage.get('level') == cc.current_stage:
                                        stage_name = stage.get('name', stage_name)
                                        break
                            except (json.JSONDecodeError, AttributeError, TypeError):
                                stage_name = f'第{cc.current_stage}阶'
                            info_lines.append(f"  副职业: {career.name} ({cc.current_stage}/{career.max_stage}阶 - {stage_name})")
            elif not c.is_organization and c.main_career_id:
                career = careers_map.get(c.main_career_id)
                if career:
                    stage = c.main_career_stage or 1
                    info_lines.append(f"  主职业: {career.name}（第{stage}阶段）")
            
            # 角色关系
            if not c.is_organization and c.id in char_rels_map:
                rels = char_rels_map[c.id]
                if rels:
                    rel_parts = []
                    for r in rels:
                        if r.character_from_id == c.id:
                            target_name = all_char_map.get(r.character_to_id, "未知")
                        else:
                            target_name = all_char_map.get(r.character_from_id, "未知")
                        rel_name = await relationship_display_name(db, r)
                        rel_parts.append(f"与{target_name}：{rel_name}")
                    info_lines.append(f"  关系网络: {'；'.join(rel_parts)}")
            
            # 组织归属
            if not c.is_organization and c.id in org_memberships_map:
                memberships = org_memberships_map[c.id]
                if memberships:
                    org_parts = [f"{org_name}（{m.position}）" for m, org_name in memberships[:2]]
                    info_lines.append(f"  组织归属: {'、'.join(org_parts)}")
            
            # 组织特有信息
            if c.is_organization:
                if c.organization_type:
                    info_lines.append(f"  组织类型: {c.organization_type}")
                if c.organization_purpose:
                    info_lines.append(f"  组织目的: {c.organization_purpose[:100]}")
                if c.id in org_members_map:
                    members = org_members_map[c.id]
                    if members:
                        member_parts = [f"{name}（{m.position}）" for m, name in members[:5]]
                        info_lines.append(f"  组织成员: {'、'.join(member_parts)}")
            
            characters_info_parts.append("\n".join(info_lines))
        
        characters_result_str = "\n\n".join(characters_info_parts)
        logger.info(f"  ✅ [1-N完整版] 构建了 {len(characters_info_parts)} 个角色信息，总长度: {len(characters_result_str)} 字符")
        
        # === 构建独立职业详情 ===
        careers_info_parts = []
        if careers_map:
            for career_id, career in careers_map.items():
                career_lines = [f"{career.name} ({career.type}职业)"]
                if career.description:
                    career_lines.append(f"  描述: {career.description}")
                if career.category:
                    career_lines.append(f"  分类: {career.category}")
                try:
                    stages = json.loads(career.stages) if isinstance(career.stages, str) else career.stages
                    if stages:
                        career_lines.append(f"  阶段体系: (共{career.max_stage}阶)")
                        for stage in stages:
                            level = stage.get('level', '?')
                            name = stage.get('name', '未命名')
                            desc = stage.get('description', '')
                            career_lines.append(f"    {level}阶-{name}: {desc}")
                except (json.JSONDecodeError, AttributeError, TypeError):
                    career_lines.append(f"  阶段体系: 共{career.max_stage}阶")
                if career.special_abilities:
                    career_lines.append(f"  特殊能力: {career.special_abilities}")
                careers_info_parts.append("\n".join(career_lines))
        
        careers_result_str = None
        if careers_info_parts:
            careers_result_str = "\n\n".join(careers_info_parts)
            logger.info(f"  ✅ [1-N完整版] 构建了 {len(careers_map)} 个职业详情，总长度: {len(careers_result_str)} 字符")
        
        return characters_result_str, careers_result_str
    
    async def _build_recent_chapters_context(
        self,
        chapter: Chapter,
        project_id: str,
        db: AsyncSession
    ) -> Optional[str]:
        """构建最近10章的已写正文/规划摘要（规划只用于尚未落笔的章节）"""
        try:
            result = await db.execute(
                select(
                    Chapter.id,
                    Chapter.chapter_number,
                    Chapter.title,
                    Chapter.expansion_plan,
                    Chapter.summary,
                    Chapter.content,
                )
                .where(Chapter.project_id == project_id)
                .where(Chapter.chapter_number < chapter.chapter_number)
                .order_by(Chapter.chapter_number.desc())
                .limit(self.RECENT_CHAPTERS_COUNT)
            )
            recent_chapters = result.all()
            
            if not recent_chapters:
                return None
            
            # 按章节号正序排列
            recent_chapters = sorted(recent_chapters, key=lambda x: x[1])

            chapter_ids = [row[0] for row in recent_chapters]
            summary_map: Dict[str, str] = {}
            analysis_map: Dict[str, Any] = {}
            if chapter_ids:
                summary_result = await db.execute(
                    select(StoryMemory.chapter_id, StoryMemory.content)
                    .where(StoryMemory.chapter_id.in_(chapter_ids))
                    .where(StoryMemory.memory_type == 'chapter_summary')
                )
                summary_map = {chapter_id: content for chapter_id, content in summary_result.all()}

                analysis_result = await db.execute(
                    select(PlotAnalysis.chapter_id, PlotAnalysis.plot_points, PlotAnalysis.character_states)
                    .where(PlotAnalysis.chapter_id.in_(chapter_ids))
                )
                analysis_map = {
                    chapter_id: {"plot_points": plot_points or [], "character_states": character_states or []}
                    for chapter_id, plot_points, character_states in analysis_result.all()
                }
            
            lines = ["【最近章节规划】"]
            for ch_id, ch_num, ch_title, expansion_plan, summary, content in recent_chapters:
                real_summary = summary_map.get(ch_id)
                analysis = analysis_map.get(ch_id)
                # 已写章节的摘要必须来自真实正文（分析记忆优先，其次正文派生），
                # 绝不能拿写前规划冒充「已经发生了什么」。
                derived_summary = "" if real_summary else derive_chapter_text_summary(content, 180)
                if real_summary or derived_summary:
                    line = f"第{ch_num}章《{ch_title}》：{(real_summary or derived_summary)[:180]}"
                    if analysis and analysis.get("plot_points"):
                        points = []
                        for point in analysis["plot_points"][:3]:
                            if isinstance(point, dict):
                                points.append(str(point.get("content") or ""))
                            else:
                                points.append(str(point))
                        points = [p for p in points if p]
                        if points:
                            line += f"（真实情节点：{'；'.join(points)}）"
                    lines.append(line)
                elif expansion_plan:
                    try:
                        plan = from_expansion_plan(json.loads(expansion_plan), summary=summary or "")
                        plot_summary = plan.get('plot_summary') or ''
                        key_events = plan.get('key_events') or []
                        events_str = '；'.join(key_events[:3]) if key_events else ''
                        line = f"第{ch_num}章《{ch_title}》：{plot_summary}"
                        if events_str:
                            line += f"（关键事件：{events_str}）"
                        lines.append(line)
                    except json.JSONDecodeError:
                        if summary:
                            lines.append(f"第{ch_num}章《{ch_title}》：{summary[:100]}")
                elif summary:
                    lines.append(f"第{ch_num}章《{ch_title}》：{summary[:100]}")
            
            if len(lines) <= 1:
                return None
            
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"❌ 构建最近章节上下文失败: {str(e)}")
            return None

    async def _get_relevant_memories_enhanced(
        self,
        user_id: str,
        project_id: str,
        chapter: Chapter,
        chapter_outline: str,
        db: AsyncSession
    ) -> Optional[str]:
        """获取相关记忆（优先使用1-N expansion_plan中的人物、事件、目标和冲突）。"""
        if not self.memory_service:
            return None
        
        try:
            chapter_number = chapter.chapter_number
            query_text = self._build_memory_query_from_expansion_plan(chapter, chapter_outline)
            logger.info(f"  🔍 [1-N] 结构化记忆查询: {query_text[:180]}...")
            
            relevant_memories = await self.memory_service.search_memories(
                user_id=user_id,
                project_id=project_id,
                query=query_text,
                limit=self.MEMORY_CANDIDATE_LIMIT,
                min_importance=0.0,
                chapter_range=(1, max(0, chapter_number - 1))
            )
            
            volume_chapter_ids = await get_volume_chapter_ids_for_chapter(
                db, project_id, chapter
            )
            fallback_count = self.MEMORY_FALLBACK_COUNT
            if volume_chapter_ids:
                # 本卷优先配额需要足够候选，避免低分兜底只剩 5 条
                fallback_count = max(self.MEMORY_FALLBACK_COUNT, self.MEMORY_CONTEXT_LIMIT)
            filtered_memories = _select_memories_with_fallback(
                memories=relevant_memories,
                threshold=self.MEMORY_SIMILARITY_THRESHOLD,
                fallback_count=fallback_count,
                log_prefix="[1-N] "
            )
            
            if not filtered_memories:
                return None
            
            if volume_chapter_ids:
                filtered_memories = prioritize_volume_memories(
                    filtered_memories,
                    volume_chapter_ids,
                    limit=self.MEMORY_CONTEXT_LIMIT,
                )
            
            memory_lines = ["【相关记忆】"]
            for mem in filtered_memories[:self.MEMORY_CONTEXT_LIMIT]:
                similarity = mem.get('similarity', 0)
                content = mem.get('content', '')[:100]
                memory_lines.append(f"- (相关度:{similarity:.2f}) {content}")
            
            return "\n".join(memory_lines) if len(memory_lines) > 1 else None
            
        except Exception as e:
            logger.error(f"❌ 获取相关记忆失败: {str(e)}")
            return None
    
    def _build_memory_query_from_expansion_plan(
        self,
        chapter: Chapter,
        chapter_outline: str
    ) -> str:
        """从1-N章节扩展计划构建高信号记忆检索query。"""
        sections = []
        if chapter.expansion_plan:
            plan = resolve_plan(chapter)
            sections.extend(filter(None, [
                _format_memory_query_section("人物", _stringify_list_items(plan.get("character_focus"), limit=8)),
                _format_memory_query_section("关键事件", _stringify_list_items(plan.get("key_events"), limit=6)),
                _format_memory_query_section("叙事目标", _stringify_list_items(plan.get("narrative_goal"), limit=1)),
                _format_memory_query_section("冲突", _stringify_list_items(plan.get("conflict_type"), limit=1)),
                _format_memory_query_section("情绪", _stringify_list_items(plan.get("emotional_tone"), limit=1)),
            ]))

        if sections:
            return "\n".join(sections)[:800]

        return chapter_outline[:500].replace('\n', ' ')
    
    async def _get_last_ending_enhanced(
        self,
        chapter: Chapter,
        db: AsyncSession,
        max_length: Optional[int]
    ) -> Dict[str, Any]:
        """获取增强版衔接锚点（含上一章完整正文、摘要和关键事件）"""
        result_info = {
            'ending_text': None,
            'summary': None,
            'key_events': [],
            'chapter_id': None,
        }
        
        if chapter.chapter_number <= 1:
            return result_info
        
        # 查询上一章：不假设序号连续，取 chapter_number < 当前章 中最大的
        result = await db.execute(
            select(Chapter)
            .where(Chapter.project_id == chapter.project_id)
            .where(Chapter.chapter_number < chapter.chapter_number)
            .order_by(Chapter.chapter_number.desc())
            .limit(1)
        )
        prev_chapter = result.scalar_one_or_none()
        
        if not prev_chapter:
            return result_info

        result_info['chapter_id'] = prev_chapter.id
        
        # 1. 提取上一章完整正文；max_length 仅作为兼容兜底
        if prev_chapter.content:
            content = prev_chapter.content.strip()
            if max_length is None or len(content) <= max_length:
                result_info['ending_text'] = content
            else:
                result_info['ending_text'] = content[-max_length:]
        
        # 2. 获取上一章摘要
        summary_result = await db.execute(
            select(StoryMemory.content)
            .where(StoryMemory.project_id == chapter.project_id)
            .where(StoryMemory.chapter_id == prev_chapter.id)
            .where(StoryMemory.memory_type == 'chapter_summary')
            .limit(1)
        )
        summary_mem = summary_result.scalar_one_or_none()
        
        plan = resolve_plan(prev_chapter)
        if summary_mem:
            result_info['summary'] = summary_mem[:300]
        else:
            # 无分析摘要时从正文派生（保留章尾状态），规划概要只作最后兜底
            derived = derive_chapter_text_summary(prev_chapter.content, 300)
            if derived:
                result_info['summary'] = derived
            elif prev_chapter.summary and not is_summary_from_content(
                prev_chapter.summary, prev_chapter.content
            ):
                result_info['summary'] = prev_chapter.summary[:300]
            elif plan.get('plot_summary'):
                result_info['summary'] = plan['plot_summary'][:300]
        
        # 3. 提取上一章关键事件
        key_events = plan.get('key_events') or []
        if key_events:
            result_info['key_events'] = key_events[:5]
        
        return result_info
    
    def _extract_emotional_tone(
        self,
        chapter: Chapter,
        outline: Optional[Outline]
    ) -> str:
        """提取本章情感基调（expansion_plan 优先，其次 outline.structure）"""
        return resolve_plan(chapter, outline).get("emotional_tone") or "未设定"
    
    def _summarize_style(self, style_content: str) -> str:
        """将风格描述压缩为关键要点"""
        if not style_content:
            return ""
        
        if len(style_content) <= self.STYLE_MAX_LENGTH:
            return style_content
        
        return style_content[:self.STYLE_MAX_LENGTH] + "..."
    
    async def _get_relevant_memories(
        self,
        user_id: str,
        project_id: str,
        chapter_number: int,
        chapter_outline: str,
        limit: int = 3
    ) -> Optional[str]:
        """
        获取与本章最相关的记忆
        
        注意：伏笔相关信息统一由 _get_foreshadow_reminders() 通过 foreshadow_service 提供，
        此方法只负责获取故事记忆，不再从旧的 memory_service 获取伏笔信息。
        """
        if not self.memory_service:
            return None
        
        try:
            relevant = await self.memory_service.search_memories(
                user_id=user_id,
                project_id=project_id,
                query=chapter_outline,
                limit=limit,
                min_importance=self.MEMORY_IMPORTANCE_THRESHOLD
            )
            
            return self._format_memories(relevant, max_length=500)
            
        except Exception as e:
            logger.error(f"❌ 获取相关记忆失败: {str(e)}")
            return None
    
    def _format_memories(
        self,
        relevant: List[Dict[str, Any]],
        max_length: int = 500
    ) -> str:
        """格式化记忆为简洁文本（纯记忆，不含伏笔）"""
        if not relevant:
            return None
        
        lines = ["【相关记忆】"]
        current_length = 0
        
        for mem in relevant:
            content = mem.get('content', '')[:80]
            text = f"- {content}"
            if current_length + len(text) > max_length:
                break
            lines.append(text)
            current_length += len(text)
        
        return "\n".join(lines) if len(lines) > 1 else None
    
    async def _get_foreshadow_reminders(
        self,
        project_id: str,
        chapter_number: int,
        db: AsyncSession
    ) -> Optional[str]:
        """
        获取伏笔提醒信息（增强版）
        
        策略：
        1. 本章必须回收的伏笔（target_resolve_chapter_number == chapter_number）
        2. 超期未回收的伏笔（target_resolve_chapter_number < chapter_number）
        3. 即将到期的伏笔（target_resolve_chapter_number 在未来3章内）
        """
        if not self.foreshadow_service:
            return None
        
        try:
            lines = []
            
            # 1. 本章必须回收的伏笔
            must_resolve = await self.foreshadow_service.get_must_resolve_foreshadows(
                db=db,
                project_id=project_id,
                chapter_number=chapter_number
            )
            
            if must_resolve:
                lines.append("【🎯 本章必须回收的伏笔】")
                for f in must_resolve:
                    lines.append(f"- {f.title}")
                    lines.append(f"  埋入章节：第{f.plant_chapter_number}章")
                    lines.append(f"  伏笔内容：{f.content[:100]}{'...' if len(f.content) > 100 else ''}")
                    if f.resolution_notes:
                        lines.append(f"  回收提示：{f.resolution_notes}")
                    lines.append("")
            
            # 2. 超期未回收的伏笔
            overdue = await self.foreshadow_service.get_overdue_foreshadows(
                db=db,
                project_id=project_id,
                current_chapter=chapter_number
            )
            
            if overdue:
                lines.append("【⚠️ 超期待回收伏笔】")
                for f in overdue[:3]:  # 最多显示3个
                    overdue_chapters = chapter_number - (f.target_resolve_chapter_number or 0)
                    lines.append(f"- {f.title} [已超期{overdue_chapters}章]")
                    lines.append(f"  埋入章节：第{f.plant_chapter_number}章，原计划第{f.target_resolve_chapter_number}章回收")
                    lines.append(f"  伏笔内容：{f.content[:80]}...")
                    lines.append("")
            
            # 3. 即将到期的伏笔（未来3章内）
            upcoming = await self.foreshadow_service.get_pending_resolve_foreshadows(
                db=db,
                project_id=project_id,
                current_chapter=chapter_number,
                lookahead=3
            )
            
            # 过滤：只保留未来章节的，排除本章和超期的
            upcoming_filtered = [f for f in upcoming
                               if (f.target_resolve_chapter_number or 0) > chapter_number]
            
            if upcoming_filtered:
                lines.append("【📋 即将到期的伏笔（仅供参考）】")
                for f in upcoming_filtered[:3]:  # 最多显示3个
                    remaining = (f.target_resolve_chapter_number or 0) - chapter_number
                    lines.append(f"- {f.title}（计划第{f.target_resolve_chapter_number}章回收，还有{remaining}章）")
                lines.append("")
            
            return "\n".join(lines) if lines else None
            
        except Exception as e:
            logger.error(f"❌ 获取伏笔提醒失败: {str(e)}")
            return None
    
    async def _build_story_skeleton(
        self,
        project_id: str,
        chapter_number: int,
        db: AsyncSession
    ) -> Optional[str]:
        """构建故事骨架（每N章采样）"""
        try:
            result = await db.execute(
                select(Chapter.id, Chapter.chapter_number, Chapter.title)
                .where(Chapter.project_id == project_id)
                .where(Chapter.chapter_number < chapter_number)
                .where(Chapter.content != None)
                .where(Chapter.content != "")
                .order_by(Chapter.chapter_number)
            )
            chapters = result.all()
            
            if not chapters:
                return None
            
            skeleton_lines = ["【故事骨架】"]
            for i, (ch_id, ch_num, ch_title) in enumerate(chapters):
                if i % self.SKELETON_SAMPLE_INTERVAL == 0:
                    summary_result = await db.execute(
                        select(StoryMemory.content)
                        .where(StoryMemory.project_id == project_id)
                        .where(StoryMemory.chapter_id == ch_id)
                        .where(StoryMemory.memory_type == 'chapter_summary')
                        .limit(1)
                    )
                    summary = summary_result.scalar_one_or_none()
                    
                    if summary:
                        skeleton_lines.append(f"第{ch_num}章《{ch_title}》：{summary[:100]}")
                    else:
                        skeleton_lines.append(f"第{ch_num}章《{ch_title}》")
            
            if len(skeleton_lines) <= 1:
                return None
            
            return "\n".join(skeleton_lines)
            
        except Exception as e:
            logger.error(f"❌ 构建故事骨架失败: {str(e)}")
            return None


# ==================== 1-1模式上下文构建器 ====================

class OneToOneContextBuilder:
    """
    1-1模式上下文构建器
    
    上下文构建策略：
    P0核心信息：
    1. 从outline.structure的JSON中提取：summary, scenes, key_points, emotion, goal
    2. target_word_count
    
    P1重要信息：
    1. 最近N章剧情摘要作为连续性参考
    2. 上一章完整正文作为参考
    3. 根据structure中的characters获取角色信息（含职业）
    
    P2参考信息：
    1. 伏笔提醒
    2. 根据角色名检索相关记忆（相关度>0.6）
    """
    
    RECENT_CHAPTERS_COUNT = 10   # 最近章节摘要数量
    MEMORY_CANDIDATE_LIMIT = 50  # 向量检索候选池大小
    MEMORY_CONTEXT_LIMIT = 10    # 最终注入提示词的记忆条数
    MEMORY_FALLBACK_COUNT = 5    # 无高分命中时保留的候选数量

    def __init__(
        self,
        memory_service=None,
        foreshadow_service=None,
        *,
        full_book_budget_chars: int,
    ):
        """
        初始化构建器

        Args:
            memory_service: 记忆服务实例（可选）
            foreshadow_service: 伏笔服务实例（可选）
            full_book_budget_chars: Tier3 全书注入字符预算，**必填无默认值**；
                唯一来源是本次实发模型实测/显式声明的上下文窗口
                （`AIService.resolve_full_book_budget_chars`，需求 #55 步骤 4）
        """
        self.memory_service = memory_service
        self.foreshadow_service = foreshadow_service
        self.full_book_budget_chars = _require_full_book_budget_chars(full_book_budget_chars)
    
    async def build(
        self,
        chapter: Chapter,
        project: Project,
        outline: Optional[Outline],
        user_id: str,
        db: AsyncSession,
        target_word_count: int = 3000
    ) -> OneToOneContext:
        """
        构建1-1模式上下文
        
        Args:
            chapter: 章节对象
            project: 项目对象
            outline: 大纲对象
            user_id: 用户ID
            db: 数据库会话
            target_word_count: 目标字数
            
        Returns:
            OneToOneContext: 上下文对象
        """
        chapter_number = chapter.chapter_number
        logger.info(f"📝 [1-1模式] 开始构建上下文: 第{chapter_number}章")
        
        # 初始化上下文
        context = OneToOneContext(
            chapter_number=chapter_number,
            chapter_title=chapter.title or "",
            title=project.title or "",
            genre=project.genre or "",
            theme=project.theme or "",
            target_word_count=target_word_count,
            min_word_count=max(500, target_word_count - 500),
            max_word_count=target_word_count + 1000,
            narrative_perspective=project.narrative_perspective or "第三人称"
        )
        
        # === P0-核心信息 ===
        context.chapter_outline = self._build_outline_from_structure(outline, chapter)
        logger.info(f"  ✅ P0-大纲信息: {len(context.chapter_outline)}字符")
        
        # === P1-重要信息 ===
        # 0. 最近N章剧情摘要窗口
        if chapter_number > 1:
            context.recent_chapters_context = await self._build_recent_chapters_context(
                chapter, project.id, db
            )
            logger.info(f"  ✅ P1-最近章节摘要: {len(context.recent_chapters_context or '')}字符")

        # 0.4 上一章（衔接锚点 + 摘要）：先取出来，供全书注入去重
        prev_chapter = None
        if chapter_number > 1:
            # 查找前一章：不假设序号连续，取 chapter_number < 当前章 中最大的
            prev_chapter_result = await db.execute(
                select(Chapter)
                .where(Chapter.project_id == chapter.project_id)
                .where(Chapter.chapter_number < chapter_number)
                .order_by(Chapter.chapter_number.desc())
                .limit(1)
            )
            prev_chapter = prev_chapter_result.scalar_one_or_none()

        # 0.5 Tier3 全书注入（1M 上下文利用，双模式）
        # 预算已在构造处守卫为正数 ⇒ 全书注入是无条件步骤，
        # 「取不到预算就悄悄不注入」这一状态已随需求 #55 步骤 4 消失。
        # 边界必须是 ``< 当前章``：当前章未写完的断点草稿绝不能混进全书上下文。
        full_book_result = await db.execute(
            select(Chapter)
            .where(Chapter.project_id == project.id)
            .where(Chapter.chapter_number < chapter_number)
            .order_by(Chapter.chapter_number)
        )
        full_book_chapters = [
            c for c in full_book_result.scalars().all()
            # 只有「真的会作为衔接锚点注入」的上一章才从全书块剔除：
            # 无正文的上一章仍以标题/规划摘要留在全书块里（与 1-N 一致）
            if prev_chapter is None
            or not prev_chapter.content
            or c.id != prev_chapter.id
        ]
        volume_summaries = (
            await build_volume_summaries_map(db, project.id)
            if chapter.volume_id
            else None
        )
        context.full_book_context = _build_full_book_context(
            full_book_chapters,
            budget_chars=self.full_book_budget_chars,
            current_volume_id=chapter.volume_id,
            volume_summaries=volume_summaries,
        )
        logger.info(f"  ✅ 全书注入: {len(context.full_book_context or '')}字符")
        context.volume_context = await build_volume_context_for_chapter(
            db, project.id, chapter
        )
        if context.volume_context:
            logger.info(f"  ✅ 分卷上下文: {len(context.volume_context)}字符")
        context.world_context = _build_world_context(project)
        if context.world_context:
            logger.info(f"  ✅ 世界观规则: {len(context.world_context)}字符")

        # 1. 上一章完整正文与摘要（衔接锚点）
        if prev_chapter and prev_chapter.content:
            content = prev_chapter.content.strip()
            context.continuation_point = content
            logger.info(f"  ✅ P1-上一章完整正文: {len(context.continuation_point)}字符")

            # 上一章摘要：分析记忆 > 正文派生（保留章尾状态）> 未被污染的规划概要
            summary_result = await db.execute(
                select(StoryMemory.content)
                .where(StoryMemory.project_id == chapter.project_id)
                .where(StoryMemory.chapter_id == prev_chapter.id)
                .where(StoryMemory.memory_type == 'chapter_summary')
                .limit(1)
            )
            summary_mem = summary_result.scalar_one_or_none()

            if summary_mem:
                context.previous_chapter_summary = summary_mem[:300]
                logger.info(f"  ✅ P1-上一章摘要(记忆): {len(context.previous_chapter_summary)}字符")
            else:
                derived = derive_chapter_text_summary(prev_chapter.content, 300)
                if derived:
                    context.previous_chapter_summary = derived
                    logger.info(f"  ✅ P1-上一章摘要(正文派生): {len(context.previous_chapter_summary)}字符")
                elif prev_chapter.summary and not is_summary_from_content(
                    prev_chapter.summary, prev_chapter.content
                ):
                    context.previous_chapter_summary = prev_chapter.summary[:300]
                    logger.info(f"  ✅ P1-上一章摘要(章节规划): {len(context.previous_chapter_summary)}字符")
                else:
                    context.previous_chapter_summary = None
                    logger.info(f"  ⚠️ P1-上一章摘要: 无")
        else:
            context.continuation_point = None
            context.previous_chapter_summary = None
            if chapter_number > 1:
                logger.info(f"  ⚠️ P1-上一章内容: 无")
            else:
                logger.info(f"  ✅ P1-第1章无需上一章内容")
        
        # 2. 根据规划中的角色焦点获取角色信息（含职业）
        character_names = resolve_plan(chapter, outline).get('character_focus') or []

        if character_names:
            logger.info(f"  📋 从规划提取角色: {character_names}")
            # 获取角色基本信息
            characters_result = await db.execute(
                select(Character)
                .where(Character.project_id == project.id)
                .where(Character.name.in_(character_names))
            )
            characters = characters_result.scalars().all()
            
            if characters:
                # 构建包含职业信息的角色上下文和职业详情
                characters_info, careers_info = await self._build_characters_and_careers(
                    db=db,
                    project_id=project.id,
                    characters=characters,
                    filter_character_names=character_names,
                    target_chapter=chapter_number,
                )
                context.chapter_characters = characters_info
                context.chapter_careers = careers_info
                logger.info(f"  ✅ P1-角色信息: {len(context.chapter_characters)}字符")
                logger.info(f"  ✅ P1-职业信息: {len(context.chapter_careers or '')}字符")
            else:
                context.chapter_characters = "暂无角色信息"
                context.chapter_careers = None
                logger.info(f"  ⚠️ P1-角色信息: 筛选后无匹配角色")
        else:
            context.chapter_characters = "暂无角色信息"
            context.chapter_careers = None
            logger.info(f"  ⚠️ P1-角色信息: 无")
        
        # === P2-参考信息 ===
        # 1. 伏笔提醒
        if self.foreshadow_service:
            context.foreshadow_reminders = await self._get_foreshadow_reminders(
                project.id, chapter_number, db
            )
            if context.foreshadow_reminders:
                logger.info(f"  ✅ P2-伏笔提醒: {len(context.foreshadow_reminders)}字符")
            else:
                logger.info(f"  ⚠️ P2-伏笔提醒: 无")
        
        # 2. 根据大纲内容检索相关记忆（相关度>0.4）
        if self.memory_service and context.chapter_outline:
            try:
                query_text = self._build_memory_query_from_outline_structure(
                    outline, context.chapter_outline, chapter
                )
                logger.info(f"  🔍 [1-1] 结构化记忆查询: {query_text[:180]}...")
                
                relevant_memories = await self.memory_service.search_memories(
                    user_id=user_id,
                    project_id=project.id,
                    query=query_text,
                    limit=self.MEMORY_CANDIDATE_LIMIT,
                    min_importance=0.0,
                    chapter_range=(1, max(0, chapter_number - 1))
                )
                
                volume_chapter_ids = await get_volume_chapter_ids_for_chapter(
                    db, project.id, chapter
                )
                fallback_count = self.MEMORY_FALLBACK_COUNT
                if volume_chapter_ids:
                    # 本卷优先配额需要足够候选，避免低分兜底只剩 5 条
                    fallback_count = max(self.MEMORY_FALLBACK_COUNT, self.MEMORY_CONTEXT_LIMIT)
                filtered_memories = _select_memories_with_fallback(
                    memories=relevant_memories,
                    threshold=0.6,
                    fallback_count=fallback_count,
                    log_prefix="[1-1] "
                )
                
                if volume_chapter_ids and filtered_memories:
                    filtered_memories = prioritize_volume_memories(
                        filtered_memories,
                        volume_chapter_ids,
                        limit=self.MEMORY_CONTEXT_LIMIT,
                    )
                
                if filtered_memories:
                    memory_lines = ["【相关记忆】"]
                    for mem in filtered_memories[:self.MEMORY_CONTEXT_LIMIT]:
                        similarity = mem.get('similarity', 0)
                        content = mem.get('content', '')[:100]
                        memory_lines.append(f"- (相关度:{similarity:.2f}) {content}")
                    
                    context.relevant_memories = "\n".join(memory_lines)
                    logger.info(f"  ✅ P2-相关记忆: {len(filtered_memories)}条 (相关度>0.6, 共搜索{len(relevant_memories)}条)")
                else:
                    context.relevant_memories = None
                    logger.info(f"  ⚠️ P2-相关记忆: 无符合条件的记忆 (共搜索到{len(relevant_memories)}条)")
                    
            except Exception as e:
                logger.error(f"  ❌ 检索相关记忆失败: {str(e)}")
                context.relevant_memories = None
        else:
            context.relevant_memories = None
            logger.info(f"  ⚠️ P2-相关记忆: 无大纲内容或记忆服务不可用")
        
        # === 统计信息 ===
        context.context_stats = {
            "mode": "one-to-one",
            "chapter_number": chapter_number,
            "volume_context_length": len(context.volume_context or ""),
            "has_previous_content": context.continuation_point is not None,
            "recent_context_length": len(context.recent_chapters_context or ""),
            "previous_content_length": len(context.continuation_point or ""),
            "previous_summary_length": len(context.previous_chapter_summary or ""),
            "outline_length": len(context.chapter_outline),
            "characters_length": len(context.chapter_characters),
            "careers_length": len(context.chapter_careers or ""),
            "foreshadow_length": len(context.foreshadow_reminders or ""),
            "memories_length": len(context.relevant_memories or ""),
            "memory_count": _count_memory_entries(context.relevant_memories),
            "total_length": context.get_total_context_length()
        }
        
        logger.info(f"📊 [1-1模式] 上下文构建完成: 总长度 {context.context_stats['total_length']} 字符")
        
        return context
    
    async def _build_recent_chapters_context(
        self,
        chapter: Chapter,
        project_id: str,
        db: AsyncSession
    ) -> Optional[str]:
        """构建最近N章剧情摘要窗口（1-1模式）。"""
        try:
            result = await db.execute(
                select(
                    Chapter.id,
                    Chapter.chapter_number,
                    Chapter.title,
                    Chapter.summary,
                    Chapter.content,
                )
                .where(Chapter.project_id == project_id)
                .where(Chapter.chapter_number < chapter.chapter_number)
                .order_by(Chapter.chapter_number.desc())
                .limit(self.RECENT_CHAPTERS_COUNT)
            )
            recent_chapters = result.all()

            if not recent_chapters:
                return None

            recent_chapters = sorted(recent_chapters, key=lambda x: x[1])
            chapter_ids = [row[0] for row in recent_chapters]
            summary_map: Dict[str, str] = {}
            analysis_map: Dict[str, Any] = {}

            if chapter_ids:
                summary_result = await db.execute(
                    select(StoryMemory.chapter_id, StoryMemory.content)
                    .where(StoryMemory.chapter_id.in_(chapter_ids))
                    .where(StoryMemory.memory_type == 'chapter_summary')
                )
                summary_map = {chapter_id: content for chapter_id, content in summary_result.all()}

                analysis_result = await db.execute(
                    select(PlotAnalysis.chapter_id, PlotAnalysis.plot_points)
                    .where(PlotAnalysis.chapter_id.in_(chapter_ids))
                )
                analysis_map = {
                    chapter_id: plot_points or []
                    for chapter_id, plot_points in analysis_result.all()
                }

            lines = [f"【最近{len(recent_chapters)}章剧情摘要】"]
            for ch_id, ch_num, ch_title, summary, content in recent_chapters:
                # 已写章节：分析记忆 > 正文派生；写前规划只在尚未落笔时使用
                real_summary = summary_map.get(ch_id) or derive_chapter_text_summary(content, 180)
                if not real_summary and summary and not is_summary_from_content(summary, content):
                    real_summary = summary
                if real_summary:
                    line = f"第{ch_num}章《{ch_title}》：{real_summary[:180]}"
                else:
                    line = f"第{ch_num}章《{ch_title}》"

                plot_points = analysis_map.get(ch_id) or []
                points = []
                for point in plot_points[:3]:
                    if isinstance(point, dict):
                        points.append(str(point.get("content") or ""))
                    else:
                        points.append(str(point))
                points = [p for p in points if p]
                if points:
                    line += f"（关键情节点：{'；'.join(points)}）"
                lines.append(line)

            return "\n".join(lines) if len(lines) > 1 else None
        except Exception as e:
            logger.error(f"❌ 构建1-1最近章节上下文失败: {str(e)}")
            return None
    
    def _build_memory_query_from_outline_structure(
        self,
        outline: Optional[Outline],
        chapter_outline: str,
        chapter: Optional[Chapter] = None,
    ) -> str:
        """从1-1大纲规划构建高信号记忆检索query（expansion_plan 存在时同样生效）。"""
        sections = []
        plan = resolve_plan(chapter, outline)
        sections.extend(filter(None, [
            _format_memory_query_section("人物", _stringify_list_items(plan.get("character_focus"), limit=8)),
            _format_memory_query_section("组织", _stringify_list_items(plan.get("organization_focus"), limit=5)),
            _format_memory_query_section("关键事件", _stringify_list_items(plan.get("key_events"), limit=6)),
            _format_memory_query_section("叙事目标", _stringify_list_items(plan.get("narrative_goal"), limit=1)),
            _format_memory_query_section("场景", _stringify_list_items(plan.get("scenes"), limit=2)),
            _format_memory_query_section("情绪", _stringify_list_items(plan.get("emotional_tone"), limit=1)),
        ]))

        if sections:
            return "\n".join(sections)[:900]

        return chapter_outline[:500].replace('\n', ' ')
    
    def _build_outline_from_structure(
        self,
        outline: Optional[Outline],
        chapter: Chapter
    ) -> str:
        """从规划构建大纲文本（1-1模式专用，同样消费 expansion_plan）"""
        rendered = render_plan_text(resolve_plan(chapter, outline))
        if rendered:
            return rendered
        return outline.content if outline and outline.content else "暂无大纲"
    
    async def _build_characters_and_careers(
        self,
        db: AsyncSession,
        project_id: str,
        characters: list,
        filter_character_names: Optional[list] = None,
        target_chapter: Optional[int] = None,
    ) -> tuple[str, Optional[str]]:
        """
        构建角色信息和职业信息（1-1模式专用）
        获取角色的完整数据，并关联查询每个职业的完整数据
        分别返回角色信息和职业信息
        
        Args:
            db: 数据库会话
            project_id: 项目ID
            characters: 角色列表
            filter_character_names: 筛选的角色名称列表
            
        Returns:
            tuple: (角色信息字符串, 职业信息字符串)
        """
        if not characters:
            return '暂无角色信息', None
        
        # 如果提供了筛选名单，只保留匹配的角色
        if filter_character_names:
            filtered_characters = [c for c in characters if c.name in filter_character_names]
            if not filtered_characters:
                logger.warning(f"筛选后无匹配角色，使用全部角色。筛选名单: {filter_character_names}")
                filtered_characters = characters
            else:
                logger.info(f"根据筛选名单保留 {len(filtered_characters)}/{len(characters)} 个角色: {[c.name for c in filtered_characters]}")
            characters = filtered_characters
        
        # 获取角色ID列表
        character_ids = [c.id for c in characters]
        if not character_ids:
            return '暂无角色信息', None
        
        # 重新查询角色的完整数据（确保获取所有字段）
        full_characters_result = await db.execute(
            select(Character).where(Character.id.in_(character_ids))
        )
        full_characters = {c.id: c for c in full_characters_result.scalars().all()}
        
        # 获取所有角色的职业关联数据
        character_careers_result = await db.execute(
            select(CharacterCareer).where(CharacterCareer.character_id.in_(character_ids))
        )
        character_careers = character_careers_result.scalars().all()
        
        # 收集所有需要查询的职业ID
        career_ids = set()
        for cc in character_careers:
            career_ids.add(cc.career_id)
        
        # 查询所有相关职业的完整数据
        careers_map = {}
        if career_ids:
            careers_result = await db.execute(
                select(Career).where(Career.id.in_(list(career_ids)))
            )
            careers_map = {c.id: c for c in careers_result.scalars().all()}
            logger.info(f"  📋 查询到 {len(careers_map)} 个职业的完整数据")
        
        # 构建角色ID到职业关联数据的映射
        char_career_relations = {}
        for cc in character_careers:
            if cc.character_id not in char_career_relations:
                char_career_relations[cc.character_id] = {'main': [], 'sub': []}
            
            # 保存完整的CharacterCareer对象
            if cc.career_type == 'main':
                char_career_relations[cc.character_id]['main'].append(cc)
            else:
                char_career_relations[cc.character_id]['sub'].append(cc)
        
        # 构建角色信息字符串
        characters_info_parts = []
        for char_id in character_ids[:10]:  # 限制最多10个角色
            c = full_characters.get(char_id)
            if not c:
                continue
            
            # === 角色基本信息 ===
            entity_type = '组织' if c.is_organization else '角色'
            role_type_map = {
                'protagonist': '主角',
                'antagonist': '反派',
                'supporting': '配角'
            }
            role_type = role_type_map.get(c.role_type, c.role_type or '配角')
            
            # 构建基本信息行
            info_lines = [f"【{c.name}】({entity_type}, {role_type})"]
            
            # === 角色详细属性 ===
            if c.age:
                info_lines.append(f"  年龄: {c.age}")
            if c.gender:
                info_lines.append(f"  性别: {c.gender}")
            if c.appearance:
                appearance_preview = c.appearance[:100] if len(c.appearance) > 100 else c.appearance
                info_lines.append(f"  外貌: {appearance_preview}")
            if not c.is_organization and c.preferences:
                prefs_preview = c.preferences[:120] if len(c.preferences) > 120 else c.preferences
                info_lines.append(f"  习惯与偏好: {prefs_preview}")
            if c.personality:
                personality_preview = c.personality[:100] if len(c.personality) > 100 else c.personality
                info_lines.append(f"  性格: {personality_preview}")
            if c.background:
                background_preview = c.background[:150] if len(c.background) > 150 else c.background
                info_lines.append(f"  背景: {background_preview}")
            _append_current_state_lines(
                info_lines, c, target_chapter=target_chapter
            )
            
            # === 职业信息（完整数据）===
            if char_id in char_career_relations:
                career_relations = char_career_relations[char_id]
                
                # 主职业
                if career_relations['main']:
                    for cc in career_relations['main']:
                        career = careers_map.get(cc.career_id)
                        if career:
                            # 解析职业的完整阶段信息
                            try:
                                stages = json.loads(career.stages) if isinstance(career.stages, str) else career.stages
                                current_stage_info = None
                                for stage in stages:
                                    if stage.get('level') == cc.current_stage:
                                        current_stage_info = stage
                                        break
                                
                                stage_name = current_stage_info.get('name', f'第{cc.current_stage}阶') if current_stage_info else f'第{cc.current_stage}阶'
                            except (json.JSONDecodeError, AttributeError, TypeError) as e:
                                logger.warning(f"解析职业阶段信息失败: {e}")
                                stage_name = f'第{cc.current_stage}阶'
                                stage_desc = ''
                            
                            # 构建主职业信息（只显示引用，详细信息在下面的"本章职业"部分）
                            info_lines.append(f"  主职业: {career.name} ({cc.current_stage}/{career.max_stage}阶 - {stage_name})")
                
                # 副职业
                if career_relations['sub']:
                    info_lines.append(f"  副职业:")
                    for cc in career_relations['sub']:
                        career = careers_map.get(cc.career_id)
                        if career:
                            # 解析副职业阶段信息
                            try:
                                stages = json.loads(career.stages) if isinstance(career.stages, str) else career.stages
                                current_stage_info = None
                                for stage in stages:
                                    if stage.get('level') == cc.current_stage:
                                        current_stage_info = stage
                                        break
                                stage_name = current_stage_info.get('name', f'第{cc.current_stage}阶') if current_stage_info else f'第{cc.current_stage}阶'
                            except (json.JSONDecodeError, AttributeError, TypeError):
                                stage_name = f'第{cc.current_stage}阶'
                            
                            # 副职业也只显示引用
                            info_lines.append(f"    - {career.name} ({cc.current_stage}/{career.max_stage}阶 - {stage_name})")
            
            # === 角色关系信息 ===
            if not c.is_organization:
                from sqlalchemy import or_
                rels_result = await db.execute(
                    select(CharacterRelationship).where(
                        CharacterRelationship.project_id == project_id,
                        or_(
                            CharacterRelationship.character_from_id == c.id,
                            CharacterRelationship.character_to_id == c.id
                        )
                    )
                )
                rels = rels_result.scalars().all()
                if rels:
                    related_ids = set()
                    for r in rels:
                        related_ids.add(r.character_from_id)
                        related_ids.add(r.character_to_id)
                    related_ids.discard(c.id)
                    if related_ids:
                        names_result = await db.execute(
                            select(Character.id, Character.name).where(Character.id.in_(related_ids))
                        )
                        name_map = {row.id: row.name for row in names_result}
                        rel_parts = []
                        for r in rels:
                            if r.character_from_id == c.id:
                                target_name = name_map.get(r.character_to_id, "未知")
                            else:
                                target_name = name_map.get(r.character_from_id, "未知")
                            rel_name = await relationship_display_name(db, r)
                            rel_parts.append(f"与{target_name}：{rel_name}")
                        info_lines.append(f"  关系网络: {'；'.join(rel_parts)}")
            
            # === 组织特有信息 ===
            if c.is_organization:
                if c.organization_type:
                    info_lines.append(f"  组织类型: {c.organization_type}")
                if c.organization_purpose:
                    info_lines.append(f"  组织目的: {c.organization_purpose[:100]}")
                # 从 OrganizationMember 表动态查询组织成员
                org_result = await db.execute(
                    select(Organization).where(Organization.character_id == c.id)
                )
                org = org_result.scalar_one_or_none()
                if org:
                    members_result = await db.execute(
                        select(OrganizationMember, Character.name).join(
                            Character, OrganizationMember.character_id == Character.id
                        ).where(OrganizationMember.organization_id == org.id)
                    )
                    members = members_result.all()
                    if members:
                        member_parts = [f"{name}（{m.position}）" for m, name in members]
                        info_lines.append(f"  组织成员: {'、'.join(member_parts)[:100]}")
            
            # 组合完整信息
            full_info = "\n".join(info_lines)
            characters_info_parts.append(full_info)
        
        characters_result = "\n\n".join(characters_info_parts)
        logger.info(f"  ✅ 构建了 {len(characters_info_parts)} 个角色的完整信息，总长度: {len(characters_result)} 字符")
        
        # === 构建职业信息部分 ===
        careers_info_parts = []
        if careers_map:
            for career_id, career in careers_map.items():
                career_lines = [f"{career.name} ({career.type}职业)"]
                
                # 职业描述
                if career.description:
                    career_lines.append(f"  描述: {career.description}")
                
                # 职业分类
                if career.category:
                    career_lines.append(f"  分类: {career.category}")
                
                # 阶段体系
                try:
                    stages = json.loads(career.stages) if isinstance(career.stages, str) else career.stages
                    if stages:
                        career_lines.append(f"  阶段体系: (共{career.max_stage}阶)")
                        for stage in stages:  # 显示所有阶段
                            level = stage.get('level', '?')
                            name = stage.get('name', '未命名')
                            desc = stage.get('description', '')
                            career_lines.append(f"    {level}阶-{name}: {desc}")
                except (json.JSONDecodeError, AttributeError, TypeError) as e:
                    logger.warning(f"解析职业阶段失败: {e}")
                    career_lines.append(f"  阶段体系: 共{career.max_stage}阶")
                
                # 职业要求
                if career.requirements:
                    career_lines.append(f"  职业要求: {career.requirements}")
                
                # 特殊能力
                if career.special_abilities:
                    career_lines.append(f"  特殊能力: {career.special_abilities}")
                
                # 世界观规则
                if career.worldview_rules:
                    career_lines.append(f"  世界观规则: {career.worldview_rules}")
                
                # 属性加成
                if career.attribute_bonuses:
                    try:
                        bonuses = json.loads(career.attribute_bonuses) if isinstance(career.attribute_bonuses, str) else career.attribute_bonuses
                        if bonuses:
                            bonus_str = ", ".join([f"{k}:{v}" for k, v in bonuses.items()])
                            career_lines.append(f"  属性加成: {bonus_str}")
                    except (json.JSONDecodeError, AttributeError, TypeError):
                        pass
                
                careers_info_parts.append("\n".join(career_lines))
        
        careers_result = None
        if careers_info_parts:  # 有职业数据就返回
            careers_result = "\n\n".join(careers_info_parts)
            logger.info(f"  ✅ 构建了 {len(careers_map)} 个职业的完整信息，总长度: {len(careers_result)} 字符")
        else:
            logger.info(f"  ⚠️ 本章无涉及职业")
        
        return characters_result, careers_result
    
    async def _get_foreshadow_reminders(
        self,
        project_id: str,
        chapter_number: int,
        db: AsyncSession
    ) -> Optional[str]:
        """
        获取伏笔提醒信息（增强版）
        
        策略：
        1. 本章必须回收的伏笔（target_resolve_chapter_number == chapter_number）
        2. 超期未回收的伏笔（target_resolve_chapter_number < chapter_number）
        3. 即将到期的伏笔（target_resolve_chapter_number 在未来3章内）
        """
        if not self.foreshadow_service:
            return None
        
        try:
            lines = []
            
            # 1. 本章必须回收的伏笔
            must_resolve = await self.foreshadow_service.get_must_resolve_foreshadows(
                db=db,
                project_id=project_id,
                chapter_number=chapter_number
            )
            
            if must_resolve:
                lines.append("【🎯 本章必须回收的伏笔】")
                for f in must_resolve:
                    lines.append(f"- {f.title}")
                    lines.append(f"  埋入章节：第{f.plant_chapter_number}章")
                    lines.append(f"  伏笔内容：{f.content[:100]}{'...' if len(f.content) > 100 else ''}")
                    if f.resolution_notes:
                        lines.append(f"  回收提示：{f.resolution_notes}")
                    lines.append("")
            
            # 2. 超期未回收的伏笔
            overdue = await self.foreshadow_service.get_overdue_foreshadows(
                db=db,
                project_id=project_id,
                current_chapter=chapter_number
            )
            
            if overdue:
                lines.append("【⚠️ 超期待回收伏笔】")
                for f in overdue[:3]:  # 最多显示3个
                    overdue_chapters = chapter_number - (f.target_resolve_chapter_number or 0)
                    lines.append(f"- {f.title} [已超期{overdue_chapters}章]")
                    lines.append(f"  埋入章节：第{f.plant_chapter_number}章，原计划第{f.target_resolve_chapter_number}章回收")
                    lines.append(f"  伏笔内容：{f.content[:80]}...")
                    lines.append("")
            
            # 3. 即将到期的伏笔（未来3章内）
            upcoming = await self.foreshadow_service.get_pending_resolve_foreshadows(
                db=db,
                project_id=project_id,
                current_chapter=chapter_number,
                lookahead=3
            )
            
            # 过滤：只保留未来章节的，排除本章和超期的
            upcoming_filtered = [f for f in upcoming
                               if (f.target_resolve_chapter_number or 0) > chapter_number]
            
            if upcoming_filtered:
                lines.append("【📋 即将到期的伏笔（仅供参考）】")
                for f in upcoming_filtered[:3]:  # 最多显示3个
                    remaining = (f.target_resolve_chapter_number or 0) - chapter_number
                    lines.append(f"- {f.title}（计划第{f.target_resolve_chapter_number}章回收，还有{remaining}章）")
                lines.append("")
            
            return "\n".join(lines) if lines else None
            
        except Exception as e:
            logger.error(f"❌ 获取伏笔提醒失败: {str(e)}")
            return None
