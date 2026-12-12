"""实发 Prompt 透视台（Prompt Inspector）API。

Phase 4：`POST /api/prompt-inspector/inspect` 是严格 dry-run 的只读接口，
不调用模型、不写库。鉴权与越权语义复用 `verify_project_access`。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import verify_project_access
from app.core.errors import ApiError
from app.database import get_db
from app.models.chapter import Chapter
from app.schemas.prompt_inspector import PromptInspectRequest, PromptInspectResponse
from app.services.prompt_inspector_service import inspect_prompt

router = APIRouter(prefix="/prompt-inspector", tags=["实发 Prompt 透视"])


@router.post("/inspect", response_model=PromptInspectResponse)
async def inspect(
    payload: PromptInspectRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> PromptInspectResponse:
    """按真实组装链输出某个场景的 system/user prompt 与分块统计。"""
    user_id = getattr(request.state, "user_id", None)
    project = await verify_project_access(payload.project_id, user_id, db)

    if payload.scene != "outline_continue":
        if not payload.chapter_id:
            raise ApiError(code="validation.inspector_chapter_required")
        chapter = (
            await db.execute(select(Chapter).where(Chapter.id == payload.chapter_id))
        ).scalar_one_or_none()
        if chapter is None or chapter.project_id != project.id:
            raise ApiError(code="not_found.chapter")

    return await inspect_prompt(db, user_id=user_id, req=payload)
