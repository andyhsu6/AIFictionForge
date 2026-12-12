"""项目级增量规则块（Prompt Overlay）REST API。"""
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import verify_project_access
from app.core.errors import ApiError
from app.database import get_db
from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.schemas.project_prompt_overlay import (
    OverlayReorderRequest,
    OverlayScope,
    ProjectPromptOverlayCreate,
    ProjectPromptOverlayResponse,
    ProjectPromptOverlayUpdate,
)
from app.services.prompt_overlay_service import get_overlay, next_sort_order

router = APIRouter(
    prefix="/projects/{project_id}/prompt-overlays", tags=["项目提示词增量规则"]
)


async def _user_id_or_raise(request: Request) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")
    return user_id


async def _overlay_or_404(
    db: AsyncSession, project_id: str, overlay_id: str
) -> ProjectPromptOverlay:
    overlay = await get_overlay(db, project_id, overlay_id)
    if not overlay:
        raise ApiError(code="not_found.prompt_overlay")
    return overlay


@router.get("", response_model=List[ProjectPromptOverlayResponse])
async def list_overlays(
    project_id: str,
    request: Request,
    scope: Optional[OverlayScope] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """列出项目级增量规则（可按作用域过滤，含停用项）。"""
    user_id = await _user_id_or_raise(request)
    await verify_project_access(project_id, user_id, db)

    query = select(ProjectPromptOverlay).where(
        ProjectPromptOverlay.project_id == project_id
    )
    if scope:
        query = query.where(ProjectPromptOverlay.scope == scope)
    query = query.order_by(
        ProjectPromptOverlay.scope,
        ProjectPromptOverlay.sort_order,
        ProjectPromptOverlay.created_at,
    )
    result = await db.execute(query)
    return list(result.scalars().all())


@router.post("", response_model=ProjectPromptOverlayResponse)
async def create_overlay(
    project_id: str,
    data: ProjectPromptOverlayCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """新增项目级增量规则。"""
    user_id = await _user_id_or_raise(request)
    await verify_project_access(project_id, user_id, db)

    sort_order = (
        data.sort_order
        if data.sort_order is not None
        else await next_sort_order(db, project_id, data.scope)
    )
    overlay = ProjectPromptOverlay(
        project_id=project_id,
        user_id=user_id,
        scope=data.scope,
        title=data.title.strip(),
        content=data.content,
        is_active=data.is_active,
        sort_order=sort_order,
    )
    db.add(overlay)
    await db.commit()
    await db.refresh(overlay)
    return overlay


@router.put("/reorder", response_model=List[ProjectPromptOverlayResponse])
async def reorder_overlays(
    project_id: str,
    data: OverlayReorderRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """按给定顺序重排同作用域规则（归一化为 0..n-1）。"""
    user_id = await _user_id_or_raise(request)
    await verify_project_access(project_id, user_id, db)

    ordered_ids = list(dict.fromkeys(data.overlay_ids))
    result = await db.execute(
        select(ProjectPromptOverlay).where(
            ProjectPromptOverlay.project_id == project_id,
            ProjectPromptOverlay.scope == data.scope,
            ProjectPromptOverlay.id.in_(ordered_ids),
        )
    )
    rows = {row.id: row for row in result.scalars().all()}
    if len(rows) != len(ordered_ids):
        raise ApiError(code="not_found.prompt_overlay")

    updated = []
    for index, overlay_id in enumerate(ordered_ids):
        row = rows[overlay_id]
        row.sort_order = index
        updated.append(row)
    await db.commit()
    for row in updated:
        await db.refresh(row)
    return updated


@router.put("/{overlay_id}", response_model=ProjectPromptOverlayResponse)
async def update_overlay(
    project_id: str,
    overlay_id: str,
    data: ProjectPromptOverlayUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """更新规则内容 / 启停 / 排序位。"""
    user_id = await _user_id_or_raise(request)
    await verify_project_access(project_id, user_id, db)
    overlay = await _overlay_or_404(db, project_id, overlay_id)

    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(overlay, key, value.strip() if isinstance(value, str) else value)

    await db.commit()
    await db.refresh(overlay)
    return overlay


@router.delete("/{overlay_id}")
async def delete_overlay(
    project_id: str,
    overlay_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除项目级增量规则。"""
    user_id = await _user_id_or_raise(request)
    await verify_project_access(project_id, user_id, db)
    overlay = await _overlay_or_404(db, project_id, overlay_id)

    await db.delete(overlay)
    await db.commit()
    return {"success": True}
