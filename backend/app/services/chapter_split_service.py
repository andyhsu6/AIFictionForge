"""章节原子拆分服务。

在 per-user 写锁内用单个事务把源章节拆成多份，并级联平移后续章节/大纲/
故事记忆/伏笔章号、清理失效语感锚点、重算项目字数。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import verify_project_access
from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.foreshadow import Foreshadow
from app.models.memory import PlotAnalysis, StoryMemory
from app.models.outline import Outline
from app.models.project import Project
from app.models.project_style_anchor import ProjectStyleAnchor
from app.schemas.chapter_split import (
    ChapterSplitCreatedItem,
    ChapterSplitRequest,
    ChapterSplitResult,
)

logger = get_logger(__name__)


async def _select_fresh(db: AsyncSession, stmt: Any) -> Any:
    """锁内查询统一绕过 ORM 身份映射的陈旧快照。"""

    return await db.execute(stmt.execution_options(populate_existing=True))


async def split_chapter(
    db: AsyncSession,
    user_id: str,
    chapter_id: str,
    request: ChapterSplitRequest,
) -> ChapterSplitResult:
    """把单章原子拆分为多章；失败时回滚且不产生部分写入。"""

    async with db_write_lock(user_id):
        try:
            src = (
                await _select_fresh(db, select(Chapter).where(Chapter.id == chapter_id))
            ).scalar_one_or_none()
            if src is None:
                raise ApiError(code="not_found.chapter")

            await verify_project_access(src.project_id, user_id, db)
            project = (
                await _select_fresh(
                    db, select(Project).where(Project.id == src.project_id)
                )
            ).scalar_one()

            parts = request.parts
            delta = len(parts) - 1
            src_number = int(src.chapter_number)
            src_outline_id = src.outline_id
            src_sub_index = int(src.sub_index or 1)

            # 步骤 A：倒序平移后续章节号。
            later_chapters = (
                await _select_fresh(
                    db,
                    select(Chapter)
                    .where(
                        Chapter.project_id == src.project_id,
                        Chapter.chapter_number > src_number,
                    )
                    .order_by(Chapter.chapter_number.desc()),
                )
            ).scalars().all()
            for chapter in later_chapters:
                chapter.chapter_number = int(chapter.chapter_number) + delta
            shifted_chapters_count = len(later_chapters)

            # 步骤 B：区分 1-1 与 1-N 大纲处理。
            shifted_outlines_count = 0
            new_outline_ids: list[str | None] = []
            new_sub_indexes: list[int] = []
            src_outline: Outline | None = None

            if src_outline_id is None:
                new_outline_ids = [None] * (len(parts) - 1)
                new_sub_indexes = [1] * (len(parts) - 1)
            else:
                src_outline = (
                    await _select_fresh(
                        db,
                        select(Outline).where(
                            Outline.id == src_outline_id,
                            Outline.project_id == src.project_id,
                        ),
                    )
                ).scalar_one_or_none()
                if src_outline is None:
                    logger.warning(
                        "章节 %s 关联的大纲 %s 不属于当前项目或不存在，清除悬空关联并按无大纲章节处理新分章",
                        src.id,
                        src_outline_id,
                    )
                    src.outline_id = None
                    src.sub_index = 1
                    new_outline_ids = [None] * (len(parts) - 1)
                    new_sub_indexes = [1] * (len(parts) - 1)
                else:
                    sibling_count = (
                        await db.execute(
                            select(func.count())
                            .select_from(Chapter)
                            .where(
                                Chapter.project_id == src.project_id,
                                Chapter.outline_id == src_outline_id,
                                Chapter.id != src.id,
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one()

                    is_one_to_many = (
                        (project.outline_mode or "one-to-many") == "one-to-many"
                        or int(sibling_count) > 0
                    )

                    if is_one_to_many:
                        siblings = (
                            await _select_fresh(
                                db,
                                select(Chapter)
                                .where(
                                    Chapter.project_id == src.project_id,
                                    Chapter.outline_id == src_outline_id,
                                    Chapter.id != src.id,
                                    Chapter.sub_index > src_sub_index,
                                )
                                .order_by(Chapter.sub_index.desc()),
                            )
                        ).scalars().all()
                        for sibling in siblings:
                            sibling.sub_index = int(sibling.sub_index or 1) + delta
                        new_outline_ids = [src_outline_id] * (len(parts) - 1)
                        new_sub_indexes = [
                            src_sub_index + index
                            for index in range(1, len(parts))
                        ]
                    else:
                        base_order = (
                            int(src_outline.order_index)
                            if src_outline is not None
                            and src_outline.order_index is not None
                            else src_number
                        )
                        if src_outline is not None:
                            later_outlines = (
                                await _select_fresh(
                                    db,
                                    select(Outline)
                                    .where(
                                        Outline.project_id == src.project_id,
                                        Outline.order_index > base_order,
                                    )
                                    .order_by(Outline.order_index.desc()),
                                )
                            ).scalars().all()
                            for outline in later_outlines:
                                outline.order_index = int(outline.order_index) + delta
                            shifted_outlines_count = len(later_outlines)
                            src_outline.title = parts[0].title

                        for index in range(1, len(parts)):
                            part = parts[index]
                            outline = Outline(
                                project_id=src.project_id,
                                title=part.title,
                                content="",
                                order_index=base_order + index,
                                volume_id=(
                                    src_outline.volume_id
                                    if src_outline is not None
                                    else src.volume_id
                                ),
                            )
                            db.add(outline)
                            await db.flush()
                            new_outline_ids.append(outline.id)
                            new_sub_indexes.append(1)

            # 步骤 C：更新原章并插入新分章。
            src.title = parts[0].title
            src.content = parts[0].content
            src.word_count = len(parts[0].content)

            created: list[Chapter] = [src]
            for index, part in enumerate(parts[1:], start=1):
                chapter = Chapter(
                    project_id=src.project_id,
                    chapter_number=src_number + index,
                    title=part.title,
                    content=part.content,
                    word_count=len(part.content),
                    status=src.status or "completed",
                    volume_id=src.volume_id,
                    outline_id=new_outline_ids[index - 1],
                    sub_index=new_sub_indexes[index - 1],
                )
                db.add(chapter)
                created.append(chapter)
            await db.flush()

            # 步骤 D：级联平移故事记忆与伏笔章号。
            memories = (
                await _select_fresh(
                    db,
                    select(StoryMemory)
                    .where(
                        StoryMemory.project_id == src.project_id,
                        StoryMemory.story_timeline > src_number,
                    )
                    .order_by(StoryMemory.story_timeline.desc()),
                )
            ).scalars().all()
            for memory in memories:
                memory.story_timeline = int(memory.story_timeline) + delta
            shifted_memories_count = len(memories)

            foreshadows = (
                await _select_fresh(
                    db,
                    select(Foreshadow).where(
                        Foreshadow.project_id == src.project_id
                    ),
                )
            ).scalars().all()
            shifted_foreshadows_count = 0
            for foreshadow in foreshadows:
                changed = False
                for field_name in (
                    "plant_chapter_number",
                    "target_resolve_chapter_number",
                    "actual_resolve_chapter_number",
                ):
                    value = getattr(foreshadow, field_name)
                    if value is not None and int(value) > src_number:
                        setattr(foreshadow, field_name, int(value) + delta)
                        changed = True
                if changed:
                    shifted_foreshadows_count += 1

            # 步骤 E：清理指向源章的锚点，探测旧分析，重算项目字数。
            invalidated_anchors_count = (
                await db.execute(
                    select(func.count())
                    .select_from(ProjectStyleAnchor)
                    .where(
                        ProjectStyleAnchor.project_id == src.project_id,
                        ProjectStyleAnchor.chapter_id == src.id,
                    )
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            if invalidated_anchors_count:
                await db.execute(
                    delete(ProjectStyleAnchor).where(
                        ProjectStyleAnchor.project_id == src.project_id,
                        ProjectStyleAnchor.chapter_id == src.id,
                    )
                )

            source_had_plot_analysis = bool(
                (
                    await db.execute(
                        select(PlotAnalysis.id)
                        .where(PlotAnalysis.chapter_id == src.id)
                        .limit(1)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
            )

            await db.flush()
            total_words, chapter_count = (
                await db.execute(
                    select(
                        func.coalesce(func.sum(func.length(Chapter.content)), 0),
                        func.count(Chapter.id),
                    )
                    .where(Chapter.project_id == src.project_id)
                    .execution_options(populate_existing=True)
                )
            ).one()
            project.current_words = int(total_words or 0)
            if project.chapter_count is not None:
                project.chapter_count = int(chapter_count)

            created_items = [
                ChapterSplitCreatedItem(
                    chapter_id=chapter.id,
                    chapter_number=int(chapter.chapter_number),
                    title=chapter.title,
                    word_count=int(chapter.word_count or 0),
                    outline_id=chapter.outline_id,
                    sub_index=int(chapter.sub_index or 1),
                )
                for chapter in sorted(
                    created, key=lambda item: int(item.chapter_number)
                )
            ]
            project_words = int(project.current_words or 0)
            source_id = src.id

            await db.commit()
            return ChapterSplitResult(
                source_chapter_id=source_id,
                created_chapters=created_items,
                shifted_chapters_count=shifted_chapters_count,
                shifted_outlines_count=shifted_outlines_count,
                shifted_memories_count=shifted_memories_count,
                shifted_foreshadows_count=shifted_foreshadows_count,
                invalidated_anchors_count=int(invalidated_anchors_count),
                source_had_plot_analysis=source_had_plot_analysis,
                project_current_words=project_words,
            )
        except Exception:
            await db.rollback()
            raise
