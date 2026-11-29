"""分卷（Volume）管理 API

路由挂载于 `/api`（`main.py`），因此本模块路径均以 `/projects/...` 开头。

设计要点：
- 分卷是可选层：`outlines.volume_id` / `chapters.volume_id` 为 `NULL` 时归入「未分卷」；
- SQLite 未启用 `PRAGMA foreign_keys=ON`，删除分卷时显式解绑子行（`unlink_volume_children`）；
- 1-1 / 1-N 两种 `project.outline_mode` 的主从联动由本模块的 `sync_outline_volume_to_chapters`
  与 `sync_chapter_volume_to_outline` 统一提供，`outlines.py` / `chapters.py` 复用同一实现。
"""
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import verify_project_access
from app.core.errors import ApiError
from app.database import get_db
from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.outline import Outline
from app.models.volume import Volume
from app.schemas.volume import (
    VolumeAssignRequest,
    VolumeAssignResponse,
    VolumeCreate,
    VolumeDeleteResponse,
    VolumeListResponse,
    VolumeResponse,
    VolumeReorderRequest,
    VolumeUpdate,
)
from app.services.cascade_cleanup import unlink_volume_children

logger = get_logger(__name__)

router = APIRouter(tags=["volumes"])


# --------------------------------------------------------------------------- #
# 共享主从联动助手（outlines.py / chapters.py 复用）
# --------------------------------------------------------------------------- #
async def sync_outline_volume_to_chapters(
    db: AsyncSession,
    project,
    outline: Outline,
    volume_id: Optional[str],
    *,
    cascade_chapters: bool = True,
) -> int:
    """移动大纲时同步其下属章节的 `volume_id`，返回更新的章节数。

    - `one-to-one`：大纲与章节一一对应，同步 `outline_id == outline.id` 的章节，
      以及历史特例（`outline_id IS NULL` 且 `chapter_number == outline.order_index`）；
    - `one-to-many`：`cascade_chapters=True` 时同步 `outline_id == outline.id` 的章节，
      单独移动章节不走这里（不会反向改大纲）。
    """
    conditions = [Chapter.outline_id == outline.id]
    if project.outline_mode == "one-to-one":
        if outline.order_index is not None:
            conditions.append(
                and_(
                    Chapter.outline_id.is_(None),
                    Chapter.chapter_number == outline.order_index,
                )
            )
    elif not cascade_chapters:
        return 0

    result = await db.execute(
        update(Chapter)
        .where(Chapter.project_id == project.id, or_(*conditions))
        .values(volume_id=volume_id)
    )
    return result.rowcount or 0


async def sync_chapter_volume_to_outline(
    db: AsyncSession, project, chapter: Chapter, volume_id: Optional[str]
) -> int:
    """1-1 模式下移动章节时反向同步其所属大纲，返回更新的大纲数。"""
    if project.outline_mode != "one-to-one":
        return 0

    outline: Optional[Outline] = None
    if chapter.outline_id:
        outline = (
            await db.execute(
                select(Outline).where(
                    Outline.id == chapter.outline_id,
                    Outline.project_id == project.id,
                )
            )
        ).scalar_one_or_none()
    else:
        outline = (
            await db.execute(
                select(Outline)
                .where(
                    Outline.project_id == project.id,
                    Outline.order_index == chapter.chapter_number,
                )
                .order_by(Outline.order_index)
            )
        ).scalars().first()

    if outline is None or outline.volume_id == volume_id:
        return 0
    outline.volume_id = volume_id
    return 1


async def ensure_volume_in_project(
    db: AsyncSession, project_id: str, volume_id: Optional[str]
) -> Optional[Volume]:
    """校验 `volume_id` 属于当前项目（None 直接放行）。"""
    if not volume_id:
        return None
    volume = (
        await db.execute(
            select(Volume).where(Volume.id == volume_id, Volume.project_id == project_id)
        )
    ).scalar_one_or_none()
    if volume is None:
        raise ApiError(code="validation.volume_project_mismatch")
    return volume


async def attach_volume_metadata(
    db: AsyncSession, project_id: str, rows: Iterable
) -> None:
    """给 ORM 行就地附加 `volume_title` / `volume_number` / `volume_order`。

    `OutlineResponse` / `ChapterResponse` 的这三个字段是展示用的联查结果，
    直接返回 ORM 对象时不会自动填充，统一用本助手补齐。
    """
    rows = list(rows)
    volume_ids = {
        getattr(row, "volume_id", None)
        for row in rows
        if getattr(row, "volume_id", None)
    }
    volumes_map: dict[str, Volume] = {}
    if volume_ids:
        volumes_map = {
            volume.id: volume
            for volume in (
                await db.execute(
                    select(Volume).where(
                        Volume.project_id == project_id,
                        Volume.id.in_(volume_ids),
                    )
                )
            ).scalars().all()
        }
    for row in rows:
        volume = volumes_map.get(getattr(row, "volume_id", None))
        row.volume_title = volume.title if volume else None
        row.volume_number = volume.volume_number if volume else None
        row.volume_order = volume.order_index if volume else None


# --------------------------------------------------------------------------- #
# 内部助手
# --------------------------------------------------------------------------- #
async def _get_volume_or_error(
    db: AsyncSession, project_id: str, volume_id: str
) -> Volume:
    volume = (
        await db.execute(
            select(Volume).where(Volume.id == volume_id, Volume.project_id == project_id)
        )
    ).scalar_one_or_none()
    if volume is None:
        raise ApiError(code="not_found.volume")
    return volume


async def _renumber_volumes(db: AsyncSession, project_id: str) -> None:
    """把剩余分卷的 order_index / volume_number 重排为 1..N。"""
    volumes = (
        await db.execute(
            select(Volume)
            .where(Volume.project_id == project_id)
            .order_by(Volume.order_index, Volume.volume_number, Volume.created_at)
        )
    ).scalars().all()
    for index, volume in enumerate(volumes, start=1):
        volume.order_index = index
        volume.volume_number = index


def _range_bounds(raw: Optional[Iterable[int]], code: str) -> Optional[tuple[int, int]]:
    if raw is None:
        return None
    values = list(raw)
    if len(values) != 2:
        raise ApiError(code=code)
    start, end = values
    if start is None or end is None or start > end:
        raise ApiError(code=code)
    return int(start), int(end)


async def _build_volume_list(db: AsyncSession, project_id: str) -> VolumeListResponse:
    volumes = (
        await db.execute(
            select(Volume)
            .where(Volume.project_id == project_id)
            .order_by(Volume.order_index, Volume.volume_number, Volume.created_at)
        )
    ).scalars().all()

    outline_rows = (
        await db.execute(
            select(Outline.volume_id, func.count())
            .where(Outline.project_id == project_id)
            .group_by(Outline.volume_id)
        )
    ).all()
    outline_counts = {row[0]: row[1] for row in outline_rows}

    chapter_rows = (
        await db.execute(
            select(
                Chapter.volume_id,
                func.count(),
                func.coalesce(func.sum(Chapter.word_count), 0),
                func.min(Chapter.chapter_number),
                func.max(Chapter.chapter_number),
            )
            .where(Chapter.project_id == project_id)
            .group_by(Chapter.volume_id)
        )
    ).all()
    chapter_stats = {
        row[0]: {
            "chapter_count": row[1],
            "word_count": int(row[2] or 0),
            "start": row[3],
            "end": row[4],
        }
        for row in chapter_rows
    }

    items = []
    for volume in volumes:
        stats = chapter_stats.get(volume.id, {})
        items.append(
            VolumeResponse(
                id=volume.id,
                project_id=volume.project_id,
                volume_number=volume.volume_number,
                title=volume.title,
                summary=volume.summary,
                time_span=volume.time_span,
                theme_or_arc=volume.theme_or_arc,
                boundary_constraints=volume.boundary_constraints,
                target_chapters=volume.target_chapters,
                status=volume.status or "planning",
                order_index=volume.order_index,
                outline_count=outline_counts.get(volume.id, 0),
                chapter_count=stats.get("chapter_count", 0),
                word_count=stats.get("word_count", 0),
                start_chapter_number=stats.get("start"),
                end_chapter_number=stats.get("end"),
                created_at=volume.created_at,
                updated_at=volume.updated_at,
            )
        )

    unassigned_outlines = outline_counts.get(None, 0)
    unassigned_chapters = chapter_stats.get(None, {})
    return VolumeListResponse(
        total=len(items),
        items=items,
        unassigned_outline_count=unassigned_outlines,
        unassigned_chapter_count=unassigned_chapters.get("chapter_count", 0),
        unassigned_word_count=unassigned_chapters.get("word_count", 0),
    )


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #
@router.get("/projects/{project_id}/volumes", response_model=VolumeListResponse)
async def list_volumes(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """获取项目分卷列表（含每卷统计与未分卷计数）。"""
    await verify_project_access(project_id, getattr(request.state, "user_id", None), db)
    return await _build_volume_list(db, project_id)


@router.post("/projects/{project_id}/volumes", response_model=VolumeResponse)
async def create_volume(
    project_id: str,
    payload: VolumeCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """新建分卷，自动递增 `order_index` 与 `volume_number`。"""
    await verify_project_access(project_id, getattr(request.state, "user_id", None), db)

    current = (
        await db.execute(
            select(
                func.coalesce(func.max(Volume.order_index), 0),
                func.coalesce(func.max(Volume.volume_number), 0),
            ).where(Volume.project_id == project_id)
        )
    ).one()
    next_index = int(current[0] or 0) + 1
    next_number = int(current[1] or 0) + 1

    volume = Volume(
        project_id=project_id,
        volume_number=next_number,
        order_index=next_index,
        title=payload.title,
        summary=payload.summary,
        time_span=payload.time_span,
        theme_or_arc=payload.theme_or_arc,
        boundary_constraints=payload.boundary_constraints,
        target_chapters=payload.target_chapters,
        status=payload.status,
    )
    db.add(volume)
    await db.commit()
    await db.refresh(volume)

    return VolumeResponse(
        id=volume.id,
        project_id=volume.project_id,
        volume_number=volume.volume_number,
        title=volume.title,
        summary=volume.summary,
        time_span=volume.time_span,
        theme_or_arc=volume.theme_or_arc,
        boundary_constraints=volume.boundary_constraints,
        target_chapters=volume.target_chapters,
        status=volume.status or "planning",
        order_index=volume.order_index,
        created_at=volume.created_at,
        updated_at=volume.updated_at,
    )


@router.put("/projects/{project_id}/volumes/{volume_id}", response_model=VolumeResponse)
async def update_volume(
    project_id: str,
    volume_id: str,
    payload: VolumeUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """更新分卷元数据（卷名、卷纲、时间跨度、主题、边界约束、目标章数、状态）。"""
    await verify_project_access(project_id, getattr(request.state, "user_id", None), db)
    volume = await _get_volume_or_error(db, project_id, volume_id)

    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(volume, field, value)
    await db.commit()

    result = await _build_volume_list(db, project_id)
    for item in result.items:
        if item.id == volume_id:
            return item
    raise ApiError(code="not_found.volume")


@router.delete(
    "/projects/{project_id}/volumes/{volume_id}", response_model=VolumeDeleteResponse
)
async def delete_volume(
    project_id: str,
    volume_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除分卷：关联大纲/章节退回「未分卷」，内容不删除，剩余分卷连续重排。"""
    await verify_project_access(project_id, getattr(request.state, "user_id", None), db)
    volume = await _get_volume_or_error(db, project_id, volume_id)

    unlinked = await unlink_volume_children(db, [volume_id])
    await db.delete(volume)
    await db.flush()
    await _renumber_volumes(db, project_id)
    await db.commit()

    return VolumeDeleteResponse(
        message="分卷已删除，关联大纲与章节已退回未分卷",
        unlinked_outlines=unlinked["unlinked_outlines"],
        unlinked_chapters=unlinked["unlinked_chapters"],
    )


@router.post("/projects/{project_id}/volumes/reorder", response_model=VolumeListResponse)
async def reorder_volumes(
    project_id: str,
    payload: VolumeReorderRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """按 `ordered_ids` 全量重排分卷（缺项/多余/跨项目一律拒绝）。"""
    await verify_project_access(project_id, getattr(request.state, "user_id", None), db)

    volumes = (
        await db.execute(select(Volume).where(Volume.project_id == project_id))
    ).scalars().all()
    by_id = {volume.id: volume for volume in volumes}

    ordered_ids = [volume_id for volume_id in payload.ordered_ids if volume_id]
    if len(ordered_ids) != len(set(ordered_ids)) or set(ordered_ids) != set(by_id):
        raise ApiError(code="validation.volume_reorder_mismatch")

    for index, volume_id in enumerate(ordered_ids, start=1):
        volume = by_id[volume_id]
        volume.order_index = index
        if payload.sync_volume_numbers:
            volume.volume_number = index
    await db.commit()

    return await _build_volume_list(db, project_id)


@router.post(
    "/projects/{project_id}/volumes/assign", response_model=VolumeAssignResponse
)
async def assign_to_volume(
    project_id: str,
    payload: VolumeAssignRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """把选中的大纲/章节（或序号区间）批量归入目标分卷；`volume_id=None` 移回未分卷。"""
    project = await verify_project_access(
        project_id, getattr(request.state, "user_id", None), db
    )

    target_volume = None
    if payload.volume_id:
        target_volume = await _get_volume_or_error(db, project_id, payload.volume_id)
    target_volume_id = target_volume.id if target_volume else None

    outline_ids = [oid for oid in (payload.outline_ids or []) if oid]
    chapter_ids = [cid for cid in (payload.chapter_ids or []) if cid]
    outline_range = _range_bounds(
        payload.outline_order_range, "validation.volume_assign_invalid_range"
    )
    chapter_range = _range_bounds(
        payload.chapter_number_range, "validation.volume_assign_invalid_range"
    )

    if not outline_ids and not chapter_ids and not outline_range and not chapter_range:
        raise ApiError(code="validation.volume_assign_empty")

    outlines: list[Outline] = []
    if outline_ids:
        outlines = (
            await db.execute(
                select(Outline).where(
                    Outline.project_id == project_id, Outline.id.in_(outline_ids)
                )
            )
        ).scalars().all()
        if len(outlines) != len(set(outline_ids)):
            raise ApiError(code="validation.volume_project_mismatch")
    if outline_range:
        ranged = (
            await db.execute(
                select(Outline).where(
                    Outline.project_id == project_id,
                    Outline.order_index >= outline_range[0],
                    Outline.order_index <= outline_range[1],
                )
            )
        ).scalars().all()
        known = {outline.id for outline in outlines}
        outlines.extend([outline for outline in ranged if outline.id not in known])

    chapters: list[Chapter] = []
    if chapter_ids:
        chapters = (
            await db.execute(
                select(Chapter).where(
                    Chapter.project_id == project_id, Chapter.id.in_(chapter_ids)
                )
            )
        ).scalars().all()
        if len(chapters) != len(set(chapter_ids)):
            raise ApiError(code="validation.volume_project_mismatch")
    if chapter_range:
        ranged_chapters = (
            await db.execute(
                select(Chapter).where(
                    Chapter.project_id == project_id,
                    Chapter.chapter_number >= chapter_range[0],
                    Chapter.chapter_number <= chapter_range[1],
                )
            )
        ).scalars().all()
        known_chapters = {chapter.id for chapter in chapters}
        chapters.extend(
            [chapter for chapter in ranged_chapters if chapter.id not in known_chapters]
        )

    updated_outlines = 0
    updated_chapters = 0

    for outline in outlines:
        if outline.volume_id != target_volume_id:
            outline.volume_id = target_volume_id
            updated_outlines += 1
        updated_chapters += await sync_outline_volume_to_chapters(
            db,
            project,
            outline,
            target_volume_id,
            cascade_chapters=payload.cascade_chapters,
        )

    for chapter in chapters:
        if chapter.volume_id != target_volume_id:
            chapter.volume_id = target_volume_id
            updated_chapters += 1
        updated_outlines += await sync_chapter_volume_to_outline(
            db, project, chapter, target_volume_id
        )

    await db.commit()

    return VolumeAssignResponse(
        volume_id=target_volume_id,
        updated_outlines=updated_outlines,
        updated_chapters=updated_chapters,
    )
