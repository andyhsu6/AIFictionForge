"""分卷（Volume）级 AI 上下文服务。

职责：
- `build_volume_context_block`：生成注入 User Prompt 剧情区的 `<volume_context>` 内容
  （卷名、卷号、时间跨度、主题/弧光、卷纲、边界约束、卷内进度，以及跨卷首章衔接）；
- `get_volume_chapter_ids`：基于 SQLite 取本卷已绑定的 `chapter_id` 集合，供 RAG 分层融合；
- `prioritize_volume_memories`：本卷优先（7 条配额）+ 跨卷高重要度/伏笔（3 条保底）融合。

约束（全书文笔画像零破坏）：本模块只生产剧情上下文文本，绝不触碰 System Prompt 的
风格块、`_append_style_tail` 与 `ANCHOR_HEADER` 尾块。
"""
from typing import Any, Dict, List, Optional, Sequence, Set

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.outline import Outline
from app.models.volume import Volume

logger = get_logger(__name__)

# 本卷记忆配额与跨卷保底配额（RAG 分层融合）
VOLUME_MEMORY_QUOTA = 7
CROSS_VOLUME_MIN_QUOTA = 3
CROSS_VOLUME_IMPORTANCE_FLOOR = 0.7

# 卷首多少章内注入「上一卷收束」衔接块
CROSS_VOLUME_OPENING_WINDOW = 2


async def get_volume(db: AsyncSession, project_id: str, volume_id: str) -> Optional[Volume]:
    """按项目取分卷（跨项目返回 None）。"""
    if not volume_id:
        return None
    return (
        await db.execute(
            select(Volume).where(Volume.id == volume_id, Volume.project_id == project_id)
        )
    ).scalar_one_or_none()


async def build_volume_summaries_map(
    db: AsyncSession, project_id: str, *, summary_chars: int = 200
) -> Dict[str, str]:
    """构建 `volume_id -> 卷纲展示行` 映射，供超预算全书注入压缩已完成卷。

    每卷一行：`第N卷《卷名》：卷纲（已完成 X 章）`。`X` 只统计有正文的章节；
    没有卷纲时只保留卷名与章数。
    """
    volumes = (
        await db.execute(
            select(Volume)
            .where(Volume.project_id == project_id)
            .order_by(Volume.order_index, Volume.volume_number)
        )
    ).scalars().all()
    if not volumes:
        return {}

    counts = dict(
        (
            await db.execute(
                select(Chapter.volume_id, func.count())
                .where(
                    Chapter.project_id == project_id,
                    Chapter.content.isnot(None),
                    Chapter.content != "",
                )
                .group_by(Chapter.volume_id)
            )
        ).all()
    )

    summaries: Dict[str, str] = {}
    for volume in volumes:
        line = f"第{volume.volume_number}卷《{volume.title}》"
        if volume.summary:
            line += f"：{volume.summary[:summary_chars]}"
        line += f"（已完成 {int(counts.get(volume.id, 0))} 章）"
        summaries[volume.id] = line
    return summaries


async def get_volume_chapter_ids(
    db: AsyncSession, project_id: str, volume_id: Optional[str]
) -> Set[str]:
    """返回本卷已绑定章节的 `chapter_id` 集合（未分卷/空卷返回空集）。"""
    if not volume_id:
        return set()
    rows = (
        await db.execute(
            select(Chapter.id).where(
                Chapter.project_id == project_id,
                Chapter.volume_id == volume_id,
            )
        )
    ).scalars().all()
    return {str(chapter_id) for chapter_id in rows if chapter_id}


def _format_volume_summary_lines(volume: Volume) -> List[str]:
    lines = [f"【第{volume.volume_number}卷《{volume.title}》】"]
    if volume.time_span:
        lines.append(f"时间跨度：{volume.time_span}")
    if volume.theme_or_arc:
        lines.append(f"主题/角色弧光：{volume.theme_or_arc}")
    if volume.summary:
        lines.append(f"卷纲：{volume.summary}")
    if volume.boundary_constraints:
        lines.append(f"边界约束：{volume.boundary_constraints}")
    return lines


async def _build_cross_volume_opening(
    db: AsyncSession,
    project_id: str,
    volume: Volume,
    ordered_chapter_numbers: Sequence[int],
    current_chapter_number: Optional[int],
) -> Optional[str]:
    """卷首 1-2 章：附带上一卷卷纲收束与上一卷末尾章节摘要。"""
    if current_chapter_number is None or not ordered_chapter_numbers:
        return None

    numbers = list(ordered_chapter_numbers)
    if current_chapter_number not in numbers:
        return None
    position = numbers.index(current_chapter_number) + 1
    if position > CROSS_VOLUME_OPENING_WINDOW:
        return None

    previous_volume = (
        await db.execute(
            select(Volume)
            .where(
                Volume.project_id == project_id,
                Volume.order_index < volume.order_index,
            )
            .order_by(Volume.order_index.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if previous_volume is None:
        return None

    lines = [f"【跨卷衔接】上一卷《{previous_volume.title}》"]
    if previous_volume.summary:
        lines.append(f"上一卷卷纲收束：{previous_volume.summary}")

    last_chapter = (
        await db.execute(
            select(Chapter)
            .where(
                Chapter.project_id == project_id,
                Chapter.volume_id == previous_volume.id,
            )
            .order_by(Chapter.chapter_number.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last_chapter is not None:
        tail = (last_chapter.summary or last_chapter.content or "").strip()
        if tail:
            lines.append(
                f"上一卷末章（第{last_chapter.chapter_number}章《{last_chapter.title}》）收束：{tail[:300]}"
            )

    return "\n".join(lines) if len(lines) > 1 else None


async def build_volume_context_block(
    db: AsyncSession,
    project_id: str,
    volume_id: Optional[str],
    *,
    current_chapter_number: Optional[int] = None,
) -> Optional[str]:
    """构建 `<volume_context>` 的正文（无分卷返回 None）。

    Args:
        current_chapter_number: 当前生成/查看的章节号；None 表示非章节场景
            （如大纲生成），此时只输出卷设定与卷内规模。
    """
    if not volume_id:
        return None

    volume = await get_volume(db, project_id, volume_id)
    if volume is None:
        return None

    chapter_rows = (
        await db.execute(
            select(
                Chapter.chapter_number,
                Chapter.title,
                Chapter.summary,
                Chapter.content,
            )
            .where(
                Chapter.project_id == project_id,
                Chapter.volume_id == volume_id,
            )
            .order_by(Chapter.chapter_number)
        )
    ).all()

    ordered_numbers = [int(row[0]) for row in chapter_rows if row[0] is not None]
    written = [row for row in chapter_rows if (row[3] or "").strip()]

    lines = _format_volume_summary_lines(volume)

    outline_count = (
        await db.execute(
            select(Outline.id).where(
                Outline.project_id == project_id, Outline.volume_id == volume_id
            )
        )
    ).scalars().all()

    progress = f"卷内进度：待写章节 {len(chapter_rows)} 章，已完成 {len(written)} 章"
    if outline_count:
        progress += f"，本卷大纲 {len(outline_count)} 条"
    if current_chapter_number is not None and ordered_numbers:
        if current_chapter_number in ordered_numbers:
            position = ordered_numbers.index(current_chapter_number) + 1
            progress += f"；当前第{current_chapter_number}章为本卷第 {position}/{len(ordered_numbers)} 章"
        else:
            progress += f"；当前第{current_chapter_number}章不在本卷章节序号集合内"
    lines.append(progress)

    opening = await _build_cross_volume_opening(
        db, project_id, volume, ordered_numbers, current_chapter_number
    )
    if opening:
        lines.append(opening)

    logger.debug(
        "构建分卷上下文: volume=%s chapter=%s chars=%s",
        volume.id,
        current_chapter_number,
        sum(len(line) for line in lines),
    )
    return "\n".join(lines)


def _memory_chapter_id(memory: Dict[str, Any]) -> str:
    metadata = memory.get("metadata") or {}
    raw = metadata.get("chapter_id")
    return str(raw) if raw else ""


def _is_cross_volume_priority(memory: Dict[str, Any]) -> bool:
    """跨卷记忆是否值得保底保留：伏笔标记或高重要度。"""
    metadata = memory.get("metadata") or {}
    if str(metadata.get("is_foreshadow")) in {"1", "True", "true"}:
        return True
    try:
        importance = float(metadata.get("importance") or 0)
    except (TypeError, ValueError):
        return False
    return importance >= CROSS_VOLUME_IMPORTANCE_FLOOR


def prioritize_volume_memories(
    memories: List[Dict[str, Any]],
    volume_chapter_ids: Set[str],
    *,
    limit: int = 10,
    volume_quota: int = VOLUME_MEMORY_QUOTA,
) -> List[Dict[str, Any]]:
    """本卷优先的记忆分层融合。

    - 本卷记忆最多占 `volume_quota` 条（7）；
    - 跨卷记忆保底 `max(CROSS_VOLUME_MIN_QUOTA, limit - 本卷条数)` 条，
      优先 `is_foreshadow == 1` 或 `importance >= 0.7` 的记忆；
    - 本卷不足时由跨卷记忆补足到 `limit` 条。

    `chapter_id` 严格从 `memory["metadata"]["chapter_id"]` 读取，空串视为跨卷。
    """
    if not memories:
        return []

    volume_pool: List[Dict[str, Any]] = []
    cross_pool: List[Dict[str, Any]] = []
    for memory in memories:
        chapter_id = _memory_chapter_id(memory)
        if chapter_id and chapter_id in volume_chapter_ids:
            volume_pool.append(memory)
        else:
            cross_pool.append(memory)

    volume_selected = volume_pool[:volume_quota]
    cross_quota = max(CROSS_VOLUME_MIN_QUOTA, limit - len(volume_selected))

    important = [memory for memory in cross_pool if _is_cross_volume_priority(memory)]
    others = [memory for memory in cross_pool if not _is_cross_volume_priority(memory)]

    cross_selected = important[:cross_quota]
    if len(cross_selected) < cross_quota:
        cross_selected.extend(others[: cross_quota - len(cross_selected)])

    return (volume_selected + cross_selected)[:limit]


async def build_volume_context_for_chapter(
    db: AsyncSession,
    project_id: str,
    chapter: Chapter,
) -> Optional[str]:
    """按章节所属分卷构建上下文（章节未分卷返回 None）。"""
    return await build_volume_context_block(
        db,
        project_id,
        getattr(chapter, "volume_id", None),
        current_chapter_number=getattr(chapter, "chapter_number", None),
    )


async def get_volume_chapter_ids_for_chapter(
    db: AsyncSession, project_id: str, chapter: Chapter
) -> Set[str]:
    """章节所属分卷的 `chapter_id` 集合（未分卷返回空集）。"""
    return await get_volume_chapter_ids(
        db, project_id, getattr(chapter, "volume_id", None)
    )
