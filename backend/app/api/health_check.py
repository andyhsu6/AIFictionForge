"""「写作体检 + 白话调教」API（``/api/projects/{project_id}/health-check/*``）。

零 LLM 端点：``quick`` / ``tune/apply`` / ``triggers``（不注入 ``get_user_ai_service``）。
单次 LLM 端点：``deep`` / ``tune/plan``。所有端点先经 :func:`verify_project_access`。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import verify_project_access
from app.api.settings import get_user_ai_service
from app.core.errors import ApiError
from app.database import get_db
from app.schemas.health_check import (
    DeepHealthCheckRequest,
    DeepHealthCheckResponse,
    HealthCleanupRequest,
    HealthCleanupResponse,
    HealthTriggersResponse,
    QuickHealthCheckResponse,
    TuneApplyRequest,
    TuneApplyResponse,
    TunePlanRequest,
    TunePlanResponse,
)
from app.services.health_check_service import (
    apply_tuning,
    build_deep_report,
    build_quick_report,
    build_triggers,
    build_tune_plan,
    run_health_cleanup,
)

router = APIRouter(tags=["写作体检与白话调教"])


def _require_user(request: Request) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")
    return user_id


@router.post(
    "/projects/{project_id}/health-check/quick",
    response_model=QuickHealthCheckResponse,
    summary="快速体检（零 LLM，零额度）",
)
async def health_check_quick(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """聚合零 Token 体检引擎。**不注入 AI 服务**，未配置模型亦可使用。"""
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)
    return await build_quick_report(db, user_id, project)


@router.post(
    "/projects/{project_id}/health-check/deep",
    response_model=DeepHealthCheckResponse,
    summary="深度冲突体检（1 次 AI）",
)
async def health_check_deep(
    project_id: str,
    body: DeepHealthCheckRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ai_service=Depends(get_user_ai_service),
):
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)
    return await build_deep_report(
        db, user_id, project, ai_service, ui_language=body.ui_language
    )


@router.post(
    "/projects/{project_id}/health-check/tune/plan",
    response_model=TunePlanResponse,
    summary="白话调教拆解（1 次 AI，无状态）",
)
async def health_check_tune_plan(
    project_id: str,
    body: TunePlanRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ai_service=Depends(get_user_ai_service),
):
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)
    return await build_tune_plan(
        db,
        project,
        ai_service,
        feedback=body.feedback,
        context_hint=body.context_hint,
        ui_language=body.ui_language,
    )


@router.post(
    "/projects/{project_id}/health-check/tune/apply",
    response_model=TuneApplyResponse,
    summary="采纳所选修改（零 LLM，原子落库）",
)
async def health_check_tune_apply(
    project_id: str,
    body: TuneApplyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _require_user(request)
    await verify_project_access(project_id, user_id, db)
    return await apply_tuning(db, user_id, project_id, body)


@router.get(
    "/projects/{project_id}/health-check/triggers",
    response_model=HealthTriggersResponse,
    summary="关键节点触发探测（零 LLM）",
)
async def health_check_triggers(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)
    return await build_triggers(db, project)


@router.post(
    "/projects/{project_id}/health-check/cleanup",
    response_model=HealthCleanupResponse,
    summary="存量结构数据自愈（零 LLM，默认干跑预览）",
)
async def health_check_cleanup(
    project_id: str,
    body: HealthCleanupRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _require_user(request)
    await verify_project_access(project_id, user_id, db)
    return await run_health_cleanup(db, user_id, project_id, body)
