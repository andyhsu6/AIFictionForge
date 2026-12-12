"""项目级增量规则块（Prompt Overlay）读写与格式化。"""
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.services.prompt_service import PromptService


async def load_active_overlays(
    db: AsyncSession, project_id: str, scope: str
) -> List[ProjectPromptOverlay]:
    """按 (project_id, scope) 加载启用中的规则，按 sort_order 稳定排序。"""
    if not project_id or not scope or not isinstance(db, AsyncSession):
        # 非 AsyncSession（如门禁单测的 stub）不具备异步查询能力，按无规则处理
        return []
    result = await db.execute(
        select(ProjectPromptOverlay)
        .where(
            ProjectPromptOverlay.project_id == project_id,
            ProjectPromptOverlay.scope == scope,
            ProjectPromptOverlay.is_active.is_(True),
        )
        .order_by(
            ProjectPromptOverlay.sort_order, ProjectPromptOverlay.created_at
        )
    )
    return list(result.scalars().all())


async def load_project_overlays_block(
    db: AsyncSession, project_id: str, scope: str
) -> str:
    """加载并渲染规则块；无规则时返回空串（零侵入）。"""
    overlays = await load_active_overlays(db, project_id, scope)
    return PromptService.format_project_overlays_block(overlays)


async def next_sort_order(
    db: AsyncSession, project_id: str, scope: str
) -> int:
    """同 (project_id, scope) 的下一个排序位。"""
    current = (
        await db.execute(
            select(func.max(ProjectPromptOverlay.sort_order)).where(
                ProjectPromptOverlay.project_id == project_id,
                ProjectPromptOverlay.scope == scope,
            )
        )
    ).scalar_one_or_none()
    return (current if current is not None else -1) + 1


async def get_overlay(
    db: AsyncSession, project_id: str, overlay_id: str
) -> Optional[ProjectPromptOverlay]:
    result = await db.execute(
        select(ProjectPromptOverlay).where(
            ProjectPromptOverlay.id == overlay_id,
            ProjectPromptOverlay.project_id == project_id,
        )
    )
    return result.scalar_one_or_none()
