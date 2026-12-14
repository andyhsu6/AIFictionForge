"""项目级词库配置与零 token 体检 API（``/api/projects/{project_id}/lexicon-*``）。

任务 7B：项目四层词库配置读写、「本书豁免」幂等追加、单章与全书扫描。
所有端点先经 :func:`verify_project_access` 校验项目归属。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import verify_project_access
from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.database import get_db
from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.lexicon import ProjectLexiconConfig
from app.schemas.lexicon import (
    ProjectLexiconBatchExemptRequest,
    ProjectLexiconBatchExemptResponse,
    ProjectLexiconConfigUpdateRequest,
    ProjectLexiconExemptRequest,
)
from app.services.lexicon_service import (
    build_user_registry,
    invalidate_lexicon_caches,
    resolve_project_scanner,
    scan_project_chapters,
    scan_single_chapter,
)

router = APIRouter(prefix="/projects", tags=["项目词库配置与体检"])
logger = get_logger(__name__)

_VALID_BAN_MODES = ("hard_ban", "warning_only")
_VALID_SCRIPT_MODES = ("zh-Hans", "zh-Hant", "off")


def _require_user(request: Request) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")
    return user_id


def _ref_key(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        value = item.get("lexicon_key")
        return value if isinstance(value, str) else ""
    return ""


def _ref_mode(item: Any) -> str:
    if isinstance(item, dict):
        value = item.get("mode", "hard_ban")
        return value if isinstance(value, str) else "hard_ban"
    return "hard_ban"


async def _get_config(
    project_id: str, db: AsyncSession
) -> ProjectLexiconConfig | None:
    return (
        await db.execute(
            select(ProjectLexiconConfig).where(
                ProjectLexiconConfig.project_id == project_id
            )
        )
    ).scalar_one_or_none()


def _config_payload(
    project: Any,
    config: ProjectLexiconConfig | None,
    resolved_meta: dict[str, Any],
) -> dict[str, Any]:
    if config is None:
        return {
            "project_id": project.id,
            "genre": getattr(project, "genre", "") or "",
            "enabled_rule_keys": None,
            "disabled_ban_refs": [],
            "extra_ban_refs": [],
            "extra_forbidden_terms": [],
            "exempt_terms": [],
            "script_mode": "zh-Hans",
            "enable_style_warnings": True,
            "resolved": resolved_meta,
        }
    return {
        "project_id": project.id,
        "genre": getattr(project, "genre", "") or "",
        "enabled_rule_keys": config.enabled_rule_keys,
        "disabled_ban_refs": list(config.disabled_ban_refs or []),
        "extra_ban_refs": list(config.extra_ban_refs or []),
        "extra_forbidden_terms": list(config.extra_forbidden_terms or []),
        "exempt_terms": list(config.exempt_terms or []),
        "script_mode": config.script_mode or "zh-Hans",
        "enable_style_warnings": bool(config.enable_style_warnings),
        "resolved": resolved_meta,
    }


# ---------------------------------------------------------------------------
# 项目配置
# ---------------------------------------------------------------------------


@router.get("/{project_id}/lexicon-config", summary="读取项目词库配置")
async def get_lexicon_config(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """返回项目配置（未建行时返回默认值，不写入脏行）与解析结果。"""
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)
    config = await _get_config(project_id, db)
    _scanner, _script_mode, resolved_meta = await resolve_project_scanner(
        user_id, project, db
    )
    return _config_payload(project, config, resolved_meta)


@router.put("/{project_id}/lexicon-config", summary="更新项目词库配置")
async def update_lexicon_config(
    project_id: str,
    body: ProjectLexiconConfigUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """校验并 upsert 项目配置，随后重新解析返回。"""
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)

    if body.script_mode not in _VALID_SCRIPT_MODES:
        raise ApiError(
            code="validation.error",
            detail=f"非法 script_mode: {body.script_mode}",
            status=400,
        )

    registry, _fingerprint = await build_user_registry(user_id, db)
    for item in body.extra_ban_refs or []:
        key = _ref_key(item)
        mode = _ref_mode(item)
        pack = registry.lexicons.get(key)
        if (
            not key
            or pack is None
            or (pack.lexicon_type or "domain") != "domain"
            or mode not in _VALID_BAN_MODES
        ):
            raise ApiError(
                code="validation.lexicon_dag_invalid",
                detail=f"extra_ban_refs 非法引用: {item!r}",
                status=400,
                params={"project_id": project_id},
            )

    async with db_write_lock(user_id):
        config = await _get_config(project_id, db)
        if config is None:
            config = ProjectLexiconConfig(
                project_id=project_id,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=[],
                exempt_terms=[],
                script_mode="zh-Hans",
                enable_style_warnings=True,
            )
            db.add(config)

        if "enabled_rule_keys" in body.model_fields_set:
            config.enabled_rule_keys = (
                list(body.enabled_rule_keys)
                if body.enabled_rule_keys is not None
                else None
            )
        # 逐字段按「是否显式传入」覆写：未传字段保持原配置，避免部分 PUT 静默清空。
        if "disabled_ban_refs" in body.model_fields_set:
            config.disabled_ban_refs = list(body.disabled_ban_refs or [])
        if "extra_ban_refs" in body.model_fields_set:
            config.extra_ban_refs = [
                {"lexicon_key": _ref_key(item), "mode": _ref_mode(item)}
                for item in (body.extra_ban_refs or [])
            ]
        if "extra_forbidden_terms" in body.model_fields_set:
            config.extra_forbidden_terms = list(
                body.extra_forbidden_terms or []
            )
        if "exempt_terms" in body.model_fields_set:
            config.exempt_terms = list(body.exempt_terms or [])
        if "script_mode" in body.model_fields_set:
            config.script_mode = body.script_mode
        if "enable_style_warnings" in body.model_fields_set:
            config.enable_style_warnings = bool(body.enable_style_warnings)

        await db.commit()
        invalidate_lexicon_caches()

    config = await _get_config(project_id, db)
    _scanner, _script_mode, resolved_meta = await resolve_project_scanner(
        user_id, project, db
    )
    return _config_payload(project, config, resolved_meta)


@router.post("/{project_id}/lexicon-exempt", summary="追加本书豁免词")
async def add_lexicon_exempt(
    project_id: str,
    body: ProjectLexiconExemptRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """幂等把词汇追加到项目 ``exempt_terms``。"""
    user_id = _require_user(request)
    await verify_project_access(project_id, user_id, db)

    term = (body.term or "").strip()
    if not term:
        raise ApiError(
            code="validation.error",
            detail="豁免词不能为空",
            status=400,
        )

    added = False
    async with db_write_lock(user_id):
        config = await _get_config(project_id, db)
        if config is None:
            config = ProjectLexiconConfig(
                project_id=project_id,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=[],
                exempt_terms=[],
                script_mode="zh-Hans",
                enable_style_warnings=True,
            )
            db.add(config)

        current = list(config.exempt_terms or [])
        if term not in current:
            # JSON 列必须赋新 list，原地 append 不会触发 SQLAlchemy 变更检测。
            config.exempt_terms = current + [term]
            added = True

        await db.commit()
        invalidate_lexicon_caches()

    config = await _get_config(project_id, db)
    return {
        "project_id": project_id,
        "term": term,
        "added": added,
        "exempt_terms": list(config.exempt_terms or []) if config else [term],
    }


@router.post(
    "/{project_id}/lexicon-exempt-batch",
    response_model=ProjectLexiconBatchExemptResponse,
    summary="批量追加本书豁免词",
)
async def add_lexicon_exempt_batch(
    project_id: str,
    body: ProjectLexiconBatchExemptRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ProjectLexiconBatchExemptResponse:
    """去重、去空白后批量追加项目 ``exempt_terms``，幂等。"""
    user_id = _require_user(request)
    await verify_project_access(project_id, user_id, db)

    added_count = 0
    skipped_count = 0
    async with db_write_lock(user_id):
        config = (
            await db.execute(
                select(ProjectLexiconConfig)
                .where(ProjectLexiconConfig.project_id == project_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        existing = list(config.exempt_terms or []) if config else []
        seen = set(existing)
        new_terms: list[str] = []
        for raw in body.terms:
            term = (raw or "").strip()
            if not term or term in seen:
                skipped_count += 1
                continue
            new_terms.append(term)
            seen.add(term)

        if new_terms:
            if config is None:
                config = ProjectLexiconConfig(
                    project_id=project_id,
                    enabled_rule_keys=None,
                    disabled_ban_refs=[],
                    extra_ban_refs=[],
                    extra_forbidden_terms=[],
                    exempt_terms=[],
                    script_mode="zh-Hans",
                    enable_style_warnings=True,
                )
                db.add(config)
            # JSON 列必须赋新 list，原地 append 不会触发 SQLAlchemy 变更检测。
            config.exempt_terms = existing + new_terms
            added_count = len(new_terms)
            await db.commit()
            invalidate_lexicon_caches()
        elif config is None:
            # 全空白/全重复且无配置行：不写脏行。
            return ProjectLexiconBatchExemptResponse(
                project_id=project_id,
                added_count=0,
                skipped_count=len(body.terms),
                exempt_terms=[],
            )

    config = await _get_config(project_id, db)
    return ProjectLexiconBatchExemptResponse(
        project_id=project_id,
        added_count=added_count,
        skipped_count=skipped_count,
        exempt_terms=list(config.exempt_terms or []) if config else [],
    )


# ---------------------------------------------------------------------------
# 零 token 体检
# ---------------------------------------------------------------------------


@router.post(
    "/{project_id}/chapters/{chapter_id}/lexicon-scan",
    summary="单章零 token 扫描",
)
async def scan_chapter(
    project_id: str,
    chapter_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """对单章正文执行项目级扫描（不调用 LLM）。"""
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)

    chapter = (
        await db.execute(
            select(Chapter).where(
                Chapter.id == chapter_id,
                Chapter.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if chapter is None:
        raise ApiError(code="not_found.chapter")

    return await scan_single_chapter(user_id, project, chapter, db)


@router.post("/{project_id}/lexicon-scan", summary="全书零 token 扫描")
async def scan_whole_book(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """对项目全部章节执行项目级扫描并聚合（不调用 LLM）。"""
    user_id = _require_user(request)
    project = await verify_project_access(project_id, user_id, db)

    chapters = (
        await db.execute(
            select(Chapter)
            .where(Chapter.project_id == project_id)
            .order_by(Chapter.chapter_number)
        )
    ).scalars().all()
    return await scan_project_chapters(user_id, project, chapters, db)
