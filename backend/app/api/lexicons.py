"""词库管理 API（``/api/lexicons``）。

任务 7A：词库元信息 CRUD、词条增删改查、导入预览与提交、AI 补全备注、
上游热更新检查/同步、导出与重置。禁词规则与项目级配置路由由任务 7B 实现。

约定：
- 认证统一从 ``request.state.user_id`` 取，缺失抛 ``auth.unauthorized``；
- 所有静态路径（``/import/*``、``/upstream/*``）必须定义在 ``/{lexicon_key}``
  动态路径之前；
- 写操作统一在 :func:`db_write_lock` 临界区内完成并 ``commit``。
"""
import json
import re
from typing import Any, Literal, Optional

from cfl.ac_automaton import normalize_text_1to1
from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.settings import get_user_ai_service_from_db_by_usage
from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.database import get_db
from app.logger import get_logger
from app.models.lexicon import Lexicon, LexiconBanRule, LexiconTerm
from app.schemas.lexicon import (
    EnrichNotesRequest,
    ImportCommitRequest,
    LexiconCreateRequest,
    LexiconTermsBatchAddRequest,
    LexiconTermUpdateRequest,
    LexiconUpdateRequest,
    UpstreamSyncRequest,
)
from app.services.lexicon_import_service import (
    commit_import_preview,
    create_import_preview,
    enrich_missing_notes,
    query_import_preview,
)
from app.services.lexicon_service import (
    compute_lexicon_content_hash,
    ensure_user_lexicon_cow,
    get_base_asset_sources,
    invalidate_lexicon_caches,
    load_base_registry,
    reset_user_lexicon,
    search_lexicon_terms,
    validate_custom_lexicon_key,
)
from app.services.lexicon_upstream_service import (
    check_upstream_updates,
    sync_upstream_updates,
)

router = APIRouter(prefix="/lexicons", tags=["词库管理"])
logger = get_logger(__name__)

# 上传词库大小上限（与 lexicon_import_service._MAX_FILE_BYTES 保持一致），
# 用于在读取阶段即拦截超大文件，避免先全量读入内存再校验。
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _require_user(request: Request) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")
    return user_id


def _ref_key(item: Any) -> str:
    """从 ban_ref / allow_ref 的 dict 或字符串形态提取词库键。"""
    if isinstance(item, dict):
        value = item.get("lexicon_key")
        return value if isinstance(value, str) else ""
    return item if isinstance(item, str) else ""


async def _get_db_lexicon(
    user_id: str, lexicon_key: str, db: AsyncSession
) -> Optional[Lexicon]:
    return (
        await db.execute(
            select(Lexicon).where(
                Lexicon.user_id == user_id,
                Lexicon.lexicon_key == lexicon_key,
            )
        )
    ).scalar_one_or_none()


def _base_pack(lexicon_key: str):
    registry, _fingerprint = load_base_registry()
    return registry.lexicons.get(lexicon_key)


async def _merged_rule_refs(
    user_id: str, db: AsyncSession
) -> dict[str, tuple[set[str], set[str]]]:
    """返回「合并后活跃规则」的 rule_key -> (ban 引用键集合, allow 引用键集合)。"""
    base_registry, _fingerprint = load_base_registry()
    rules: dict[str, Any] = dict(base_registry.rules)

    rows = (
        await db.execute(
            select(LexiconBanRule).where(LexiconBanRule.user_id == user_id)
        )
    ).scalars().all()
    for row in rows:
        if row.is_active is False:
            rules.pop(row.rule_key, None)
        else:
            rules[row.rule_key] = row

    result: dict[str, tuple[set[str], set[str]]] = {}
    for rule_key, rule in rules.items():
        ban = {
            _ref_key(item)
            for item in (getattr(rule, "ban_refs", ()) or ())
            if _ref_key(item)
        }
        allow = {
            _ref_key(item)
            for item in (getattr(rule, "allow_refs", ()) or ())
            if _ref_key(item)
        }
        result[rule_key] = (ban, allow)
    return result


def _term_dict(row: LexiconTerm) -> dict[str, Any]:
    return {
        "id": row.id,
        "term": row.term,
        "term_norm": row.term_norm,
        "match_mode": row.match_mode or "literal",
        "category": row.category or "",
        "min_occurrences": int(row.min_occurrences or 1),
        "note": row.note or "",
        "exemptions": list(row.exemptions or []),
        "enabled": bool(row.enabled),
    }


def _entry_payload(row: LexiconTerm) -> dict[str, Any]:
    return {
        "term": row.term,
        "match_mode": row.match_mode or "literal",
        "category": row.category or "",
        "min_occurrences": int(row.min_occurrences or 1),
        "note": row.note or "",
        "exemptions": list(row.exemptions or []),
        "enabled": bool(row.enabled),
    }


def _validate_regex(term: str) -> None:
    try:
        re.compile(term)
    except re.error as exc:
        raise ApiError(
            code="validation.error",
            detail=f"非法正则表达式: {term} ({exc})",
            status=400,
            params={"term": term},
        )


async def _recompute_lexicon(lexicon: Lexicon, db: AsyncSession) -> int:
    """重算词条数与 content_hash，返回最新词条数。"""
    terms = (
        await db.execute(
            select(LexiconTerm).where(LexiconTerm.lexicon_id == lexicon.id)
        )
    ).scalars().all()
    lexicon.term_count = len(terms)
    lexicon.content_hash = compute_lexicon_content_hash(
        terms,
        exemptions=lexicon.exemptions or (),
        name=lexicon.name or "",
        lexicon_type=lexicon.lexicon_type or "domain",
        is_active=bool(lexicon.is_active),
    )
    return lexicon.term_count


async def _lexicon_items(
    user_id: str, db: AsyncSession, keys: Optional[set[str]] = None
) -> list[dict[str, Any]]:
    """合并「基础注册表 + 用户 DB」后的词库元信息列表（含停用项）。"""
    base_registry, _fingerprint = load_base_registry()
    sources = get_base_asset_sources()
    refs_map = await _merged_rule_refs(user_id, db)

    rows = (
        await db.execute(select(Lexicon).where(Lexicon.user_id == user_id))
    ).scalars().all()
    by_key = {row.lexicon_key: row for row in rows}

    all_keys = sorted(set(base_registry.lexicons) | set(by_key))
    if keys is not None:
        all_keys = [key for key in all_keys if key in keys]

    items: list[dict[str, Any]] = []
    for key in all_keys:
        row = by_key.get(key)
        pack = base_registry.lexicons.get(key)
        referenced_by = sorted(
            rule_key
            for rule_key, (ban, allow) in refs_map.items()
            if key in ban or key in allow
        )
        if row is not None:
            items.append(
                {
                    "lexicon_key": key,
                    "lexicon_type": row.lexicon_type or "domain",
                    "name": row.name or "",
                    "description": row.description or "",
                    "exemptions": list(row.exemptions or []),
                    "term_count": int(row.term_count or 0),
                    "is_active": bool(row.is_active),
                    "is_builtin": pack is not None,
                    "source": "customized" if pack is not None else "custom",
                    "referenced_by": referenced_by,
                    "content_hash": row.content_hash or "",
                }
            )
        elif pack is not None:
            items.append(
                {
                    "lexicon_key": key,
                    "lexicon_type": pack.lexicon_type or "domain",
                    "name": pack.name or "",
                    "description": pack.description or "",
                    "exemptions": list(pack.exemptions or ()),
                    "term_count": len(pack.entries),
                    "is_active": True,
                    "is_builtin": True,
                    "source": sources.get(key, "system"),
                    "referenced_by": referenced_by,
                    "content_hash": "",
                }
            )
    return items


async def _single_item(
    user_id: str, lexicon_key: str, db: AsyncSession
) -> dict[str, Any]:
    items = await _lexicon_items(user_id, db, keys={lexicon_key})
    if not items:
        raise ApiError(code="not_found.lexicon")
    return items[0]


async def _export_rows(
    user_id: str, lexicon_key: str, db: AsyncSession
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """返回 (词库元信息, 词条 payload 列表)；不存在抛 404。"""
    meta = await _single_item(user_id, lexicon_key, db)
    row = await _get_db_lexicon(user_id, lexicon_key, db)
    if row is not None:
        terms = (
            await db.execute(
                select(LexiconTerm)
                .where(LexiconTerm.lexicon_id == row.id)
                .order_by(LexiconTerm.term_norm, LexiconTerm.id)
            )
        ).scalars().all()
        return meta, [_entry_payload(term) for term in terms]
    pack = _base_pack(lexicon_key)
    if pack is None:
        raise ApiError(code="not_found.lexicon")
    return meta, [
        {
            "term": entry.term,
            "match_mode": entry.match_mode or "literal",
            "category": entry.category or "",
            "min_occurrences": int(entry.min_occurrences or 1),
            "note": entry.note or "",
            "exemptions": list(entry.exemptions or ()),
            "enabled": bool(entry.enabled),
        }
        for entry in pack.entries
    ]


_PSEUDO_PREFIX = "builtin:"


def _pseudo_index(term_id: str, lexicon_key: str) -> Optional[int]:
    prefix = f"{_PSEUDO_PREFIX}{lexicon_key}:"
    if not term_id.startswith(prefix):
        return None
    tail = term_id[len(prefix):]
    return int(tail) if tail.isdigit() else None


def _pseudo_term_norm(lexicon_key: str, index: int) -> Optional[str]:
    pack = _base_pack(lexicon_key)
    if pack is None or index < 0 or index >= len(pack.entries):
        return None
    return normalize_text_1to1(pack.entries[index].term)


async def _resolve_term_for_mutation(
    user_id: str,
    lexicon_key: str,
    term_id: str,
    db: AsyncSession,
) -> tuple[Lexicon, LexiconTerm]:
    """定位待改/删词条；内置未物化时自动 CoW，伪 ID 按 term_norm 定位。"""
    db_lexicon = await _get_db_lexicon(user_id, lexicon_key, db)
    pack = _base_pack(lexicon_key)
    if db_lexicon is None and pack is None:
        raise ApiError(code="not_found.lexicon")
    if db_lexicon is None:
        try:
            db_lexicon = await ensure_user_lexicon_cow(
                user_id, lexicon_key, db
            )
        except KeyError:
            raise ApiError(code="not_found.lexicon")

    index = _pseudo_index(term_id, lexicon_key)
    if index is not None:
        term_norm = _pseudo_term_norm(lexicon_key, index)
        if term_norm is None:
            raise ApiError(
                code="not_found.lexicon_term",
                detail=f"词条不存在: {term_id}",
                status=404,
            )
        term_row = (
            await db.execute(
                select(LexiconTerm).where(
                    LexiconTerm.lexicon_id == db_lexicon.id,
                    LexiconTerm.term_norm == term_norm,
                )
            )
        ).scalar_one_or_none()
    else:
        term_row = (
            await db.execute(
                select(LexiconTerm).where(
                    LexiconTerm.id == term_id,
                    LexiconTerm.lexicon_id == db_lexicon.id,
                )
            )
        ).scalar_one_or_none()

    if term_row is None:
        raise ApiError(
            code="not_found.lexicon_term",
            detail=f"词条不存在: {term_id}",
            status=404,
        )
    return db_lexicon, term_row


# ---------------------------------------------------------------------------
# 词库元信息
# ---------------------------------------------------------------------------


@router.get("", summary="列出全部词库元信息")
async def list_lexicons(request: Request, db: AsyncSession = Depends(get_db)):
    """返回合并后的全部词库元信息（含用户停用的内置/自建词库）。"""
    user_id = _require_user(request)
    items = await _lexicon_items(user_id, db)
    return {"items": items, "total": len(items)}


@router.post("", summary="新建自建词库")
async def create_lexicon(
    body: LexiconCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """新建 ``custom:`` 前缀的自建词库。"""
    user_id = _require_user(request)

    try:
        validate_custom_lexicon_key(body.lexicon_key)
    except ValueError as exc:
        raise ApiError(
            code="validation.lexicon_key_invalid",
            detail=str(exc),
            status=400,
            params={"lexicon_key": body.lexicon_key},
        )

    async with db_write_lock(user_id):
        if _base_pack(body.lexicon_key) is not None or await _get_db_lexicon(
            user_id, body.lexicon_key, db
        ) is not None:
            raise ApiError(
                code="conflict.lexicon_already_exists",
                params={"lexicon_key": body.lexicon_key},
            )

        lexicon = Lexicon(
            user_id=user_id,
            lexicon_key=body.lexicon_key,
            lexicon_type=body.lexicon_type,
            name=body.name,
            description=body.description or "",
            exemptions=list(body.exemptions or []),
            term_count=0,
            content_hash=compute_lexicon_content_hash(
                (),
                exemptions=body.exemptions or (),
                name=body.name,
                lexicon_type=body.lexicon_type,
                is_active=True,
            ),
            is_active=True,
        )
        db.add(lexicon)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise ApiError(
                code="conflict.lexicon_already_exists",
                params={"lexicon_key": body.lexicon_key},
            )
        invalidate_lexicon_caches()

    return await _single_item(user_id, body.lexicon_key, db)


@router.post("/import/preview", summary="上传词库并创建导入预览")
async def import_preview(
    request: Request,
    file: UploadFile = File(...),
    target_lexicon_key: Optional[str] = Form(None),
    max_len: int = Form(12),
    db: AsyncSession = Depends(get_db),
):
    """解析上传文件并登记 TTL 预览缓存。"""
    user_id = _require_user(request)

    if file.size is not None and file.size > _MAX_UPLOAD_BYTES:
        raise ApiError(
            code="validation.file_too_large",
            status=413,
            params={"max_mb": 20},
        )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_UPLOAD_BYTES:
            raise ApiError(
                code="validation.file_too_large",
                status=413,
                params={"max_mb": 20},
            )
        chunks.append(chunk)
    raw_bytes = b"".join(chunks)

    result = await create_import_preview(
        user_id,
        file.filename or "upload.txt",
        raw_bytes,
        target_lexicon_key=target_lexicon_key,
        db=db,
        max_len=max_len,
    )
    return result


@router.get("/import/preview/{import_token}", summary="分桶分页检索导入预览")
async def get_import_preview(
    import_token: str,
    request: Request,
    bucket: str = "kept",
    q: str = "",
    page: int = 1,
    page_size: int = 50,
):
    """按分桶检索一次导入预览。"""
    user_id = _require_user(request)
    return query_import_preview(
        user_id,
        import_token,
        bucket=bucket,
        q=q,
        page=page,
        page_size=page_size,
    )


@router.get("/upstream/check", summary="检查上游词库更新")
async def upstream_check(request: Request, db: AsyncSession = Depends(get_db)):
    """比对上游清单与本地快照/覆盖层（不写文件）。"""
    user_id = _require_user(request)
    return await check_upstream_updates(user_id, db)


@router.post("/upstream/sync", summary="同步上游词库更新")
async def upstream_sync(
    body: UpstreamSyncRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """增量同步上游资产到运行时覆盖目录。"""
    user_id = _require_user(request)
    if not getattr(request.state, "is_admin", False):
        raise ApiError(code="auth.admin_required")
    return await sync_upstream_updates(user_id, db, targets=body.targets)


@router.get("/{lexicon_key}", summary="获取词库详情")
async def get_lexicon(
    lexicon_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """获取单个词库的元信息与引用情况。"""
    user_id = _require_user(request)
    return await _single_item(user_id, lexicon_key, db)


@router.put("/{lexicon_key}", summary="更新词库元信息")
async def update_lexicon(
    lexicon_key: str,
    body: LexiconUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """更新 name / description / exemptions / is_active。"""
    user_id = _require_user(request)

    pack = _base_pack(lexicon_key)
    db_lexicon = await _get_db_lexicon(user_id, lexicon_key, db)
    if pack is None and db_lexicon is None:
        raise ApiError(code="not_found.lexicon")

    async with db_write_lock(user_id):
        lexicon = await _get_db_lexicon(user_id, lexicon_key, db)
        if lexicon is None:
            if pack is None:
                raise ApiError(code="not_found.lexicon")
            try:
                lexicon = await ensure_user_lexicon_cow(
                    user_id, lexicon_key, db
                )
            except KeyError:
                raise ApiError(code="not_found.lexicon")

        if body.name is not None:
            lexicon.name = body.name
        if body.description is not None:
            lexicon.description = body.description
        if body.exemptions is not None:
            lexicon.exemptions = list(body.exemptions)
        if body.is_active is not None:
            lexicon.is_active = body.is_active

        await _recompute_lexicon(lexicon, db)
        await db.commit()
        invalidate_lexicon_caches()

    return await _single_item(user_id, lexicon_key, db)


@router.delete("/{lexicon_key}", summary="删除自建词库")
async def delete_lexicon(
    lexicon_key: str,
    request: Request,
    force: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """删除自建词库；被规则引用时默认 409，``force=true`` 时剥离悬空引用。"""
    user_id = _require_user(request)

    if _base_pack(lexicon_key) is not None:
        raise ApiError(code="forbidden.builtin_lexicon_delete")

    if await _get_db_lexicon(user_id, lexicon_key, db) is None:
        raise ApiError(code="not_found.lexicon")

    async with db_write_lock(user_id):
        lexicon = await _get_db_lexicon(user_id, lexicon_key, db)
        if lexicon is None:
            raise ApiError(code="not_found.lexicon")

        # 引用检查必须在写锁临界区内完成，避免「检查时无引用 → 删除前被规则引用」的 TOCTOU。
        refs_map = await _merged_rule_refs(user_id, db)
        references = sorted(
            rule_key
            for rule_key, (ban, allow) in refs_map.items()
            if lexicon_key in ban or lexicon_key in allow
        )
        if references and not force:
            raise ApiError(
                code="conflict.lexicon_referenced",
                detail=f"词库仍被规则引用: {', '.join(references)}",
                status=409,
                params={"referenced_by": references},
            )

        stripped_rules: list[str] = []
        rule_rows = (
            await db.execute(
                select(LexiconBanRule).where(
                    LexiconBanRule.user_id == user_id
                )
            )
        ).scalars().all()
        for rule_row in rule_rows:
            ban_refs = list(rule_row.ban_refs or [])
            allow_refs = list(rule_row.allow_refs or [])
            new_ban = [item for item in ban_refs if _ref_key(item) != lexicon_key]
            new_allow = [
                item for item in allow_refs if _ref_key(item) != lexicon_key
            ]
            if len(new_ban) != len(ban_refs) or len(new_allow) != len(allow_refs):
                rule_row.ban_refs = new_ban
                rule_row.allow_refs = new_allow
                stripped_rules.append(rule_row.rule_key)

        # 显式先删词条再删词库，避免依赖隐式级联顺序。
        await db.execute(
            delete(LexiconTerm).where(LexiconTerm.lexicon_id == lexicon.id)
        )
        await db.execute(delete(Lexicon).where(Lexicon.id == lexicon.id))
        await db.commit()
        invalidate_lexicon_caches()

    return {
        "deleted": True,
        "lexicon_key": lexicon_key,
        "stripped_rules": sorted(stripped_rules),
    }


@router.post("/{lexicon_key}/reset", summary="重置内置词库")
async def reset_lexicon(
    lexicon_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除用户对内置词库的物化覆盖，回退到内置快照。"""
    user_id = _require_user(request)

    if _base_pack(lexicon_key) is None:
        raise ApiError(
            code="validation.lexicon_key_invalid",
            detail="仅内置词库支持重置",
            status=400,
            params={"lexicon_key": lexicon_key},
        )

    async with db_write_lock(user_id):
        reset = await reset_user_lexicon(
            user_id, lexicon_key, db, commit=False
        )
        await db.commit()

    return {"reset": bool(reset), "lexicon_key": lexicon_key}


# ---------------------------------------------------------------------------
# 词条
# ---------------------------------------------------------------------------


@router.get("/{lexicon_key}/terms", summary="分页检索词条")
async def list_terms(
    lexicon_key: str,
    request: Request,
    q: str = "",
    category: str = "",
    enabled: Optional[bool] = None,
    page: int = 1,
    page_size: int = 50,
    db: AsyncSession = Depends(get_db),
):
    """词条前缀优先 + 包含回退的分页检索。"""
    user_id = _require_user(request)

    if await _get_db_lexicon(user_id, lexicon_key, db) is None and _base_pack(
        lexicon_key
    ) is None:
        raise ApiError(code="not_found.lexicon")

    page_size = min(max(1, page_size), 200)
    return await search_lexicon_terms(
        user_id,
        lexicon_key,
        db,
        q=q,
        category=category,
        enabled=enabled,
        page=page,
        page_size=page_size,
    )


@router.post("/{lexicon_key}/terms", summary="批量/单条添加词条")
async def add_terms(
    lexicon_key: str,
    body: LexiconTermsBatchAddRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """按 term_norm 去重后批量写入词条。"""
    user_id = _require_user(request)

    items = body.terms
    db_lexicon = await _get_db_lexicon(user_id, lexicon_key, db)
    pack = _base_pack(lexicon_key)
    if db_lexicon is None and pack is None:
        raise ApiError(code="not_found.lexicon")

    added_count = 0
    skipped_count = 0

    async with db_write_lock(user_id):
        lexicon = await _get_db_lexicon(user_id, lexicon_key, db)
        if lexicon is None:
            try:
                lexicon = await ensure_user_lexicon_cow(
                    user_id, lexicon_key, db
                )
            except KeyError:
                raise ApiError(code="not_found.lexicon")

        existing_norms = set(
            (
                await db.execute(
                    select(LexiconTerm.term_norm).where(
                        LexiconTerm.lexicon_id == lexicon.id
                    )
                )
            ).scalars().all()
        )

        seen = set(existing_norms)
        new_rows: list[LexiconTerm] = []
        for item in items:
            term = (item.term or "").strip()
            if not term:
                skipped_count += 1
                continue
            if item.match_mode == "regex":
                _validate_regex(term)
            term_norm = normalize_text_1to1(term)
            if term_norm in seen:
                skipped_count += 1
                continue
            seen.add(term_norm)
            new_rows.append(
                LexiconTerm(
                    lexicon_id=lexicon.id,
                    term=term,
                    term_norm=term_norm,
                    match_mode=item.match_mode
                    or "literal",
                    category=item.category or "",
                    min_occurrences=int(item.min_occurrences or 1),
                    note=item.note or "",
                    exemptions=list(item.exemptions or []),
                    enabled=bool(item.enabled),
                )
            )

        if new_rows:
            db.add_all(new_rows)
            await db.flush()
        term_count = await _recompute_lexicon(lexicon, db)
        await db.commit()
        invalidate_lexicon_caches()
        added_count = len(new_rows)

    return {
        "added_count": added_count,
        "skipped_count": skipped_count,
        "term_count": term_count,
    }


@router.put("/{lexicon_key}/terms/{term_id}", summary="编辑单条词条")
async def update_term(
    lexicon_key: str,
    term_id: str,
    body: LexiconTermUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """编辑词条；未物化内置词库的伪 ID 会自动 CoW 后按 term_norm 定位。"""
    user_id = _require_user(request)
    updated: dict[str, Any] = {}

    async with db_write_lock(user_id):
        lexicon, term_row = await _resolve_term_for_mutation(
            user_id, lexicon_key, term_id, db
        )

        if body.match_mode is not None:
            term_row.match_mode = body.match_mode
        if body.category is not None:
            term_row.category = body.category
        if body.min_occurrences is not None:
            term_row.min_occurrences = body.min_occurrences
        if body.note is not None:
            term_row.note = body.note
        if body.exemptions is not None:
            term_row.exemptions = list(body.exemptions)
        if body.enabled is not None:
            term_row.enabled = body.enabled
        if body.term is not None:
            term = body.term.strip()
            if not term:
                raise ApiError(
                    code="validation.error",
                    detail="词条不能为空",
                    status=400,
                )
            if (body.match_mode or term_row.match_mode) == "regex":
                _validate_regex(term)
            term_norm = normalize_text_1to1(term)
            if term_norm != term_row.term_norm:
                duplicate = (
                    await db.execute(
                        select(LexiconTerm).where(
                            LexiconTerm.lexicon_id == lexicon.id,
                            LexiconTerm.term_norm == term_norm,
                            LexiconTerm.id != term_row.id,
                        )
                    )
                ).scalar_one_or_none()
                if duplicate is not None:
                    raise ApiError(
                        code="validation.error",
                        detail=f"词条已存在: {term}",
                        status=409,
                        params={"term": term},
                    )
            term_row.term = term
            term_row.term_norm = term_norm

        await db.flush()
        await _recompute_lexicon(lexicon, db)
        await db.commit()
        invalidate_lexicon_caches()
        updated = _term_dict(term_row)

    return updated


@router.delete("/{lexicon_key}/terms/{term_id}", summary="删除单条词条")
async def delete_term(
    lexicon_key: str,
    term_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除词条；未物化内置词库的伪 ID 会自动 CoW 后按 term_norm 定位。"""
    user_id = _require_user(request)

    async with db_write_lock(user_id):
        lexicon, term_row = await _resolve_term_for_mutation(
            user_id, lexicon_key, term_id, db
        )
        await db.execute(
            delete(LexiconTerm).where(LexiconTerm.id == term_row.id)
        )
        await db.flush()
        term_count = await _recompute_lexicon(lexicon, db)
        await db.commit()
        invalidate_lexicon_caches()

    return {
        "deleted": True,
        "term_id": term_id,
        "term_count": term_count,
    }


@router.post("/{lexicon_key}/import/commit", summary="提交导入预览")
async def commit_import(
    lexicon_key: str,
    body: ImportCommitRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """把预览勾选合流写入目标词库。"""
    user_id = _require_user(request)
    return await commit_import_preview(
        user_id,
        lexicon_key,
        body.import_token,
        include_terms=body.include_terms,
        exclude_terms=body.exclude_terms,
        db=db,
    )


@router.post("/{lexicon_key}/enrich-notes", summary="AI 补全缺失备注")
async def enrich_notes(
    lexicon_key: str,
    request: Request,
    body: Optional[EnrichNotesRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """按需一次性为启用且空备注的词条批量补全建议。"""
    user_id = _require_user(request)
    batch_size = body.batch_size if body is not None else 40
    max_terms = body.max_terms if body is not None else 200

    ai_service = await get_user_ai_service_from_db_by_usage(
        user_id, db, usage="default"
    )
    return await enrich_missing_notes(
        user_id,
        lexicon_key,
        db,
        ai_service,
        batch_size=batch_size,
        max_terms=max_terms,
    )


@router.get("/{lexicon_key}/export", summary="导出词库")
async def export_lexicon(
    lexicon_key: str,
    request: Request,
    format: Literal["json", "txt", "rime"] = "json",
    db: AsyncSession = Depends(get_db),
):
    """导出为 JSON / TXT / Rime ``dict.yaml`` 文本。"""
    user_id = _require_user(request)
    meta, entries = await _export_rows(user_id, lexicon_key, db)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", lexicon_key) or "lexicon"

    if format == "txt":
        content = "\n".join(
            f"{entry['term']}\t{entry['category']}" for entry in entries
        )
        media_type = "text/plain; charset=utf-8"
        filename = f"{slug}.txt"
    elif format == "rime":
        lines = [
            "# Rime dictionary",
            "# encoding: utf-8",
            "---",
            f"name: {slug}",
            'version: "1.0"',
            "sort: by_weight",
            "use_preset_vocabulary: false",
            "---",
        ]
        lines.extend(
            f"{entry['term']}\t{entry['category']}" for entry in entries
        )
        content = "\n".join(lines)
        media_type = "text/yaml; charset=utf-8"
        filename = f"{slug}.dict.yaml"
    else:
        payload = {
            "lexicon_key": meta["lexicon_key"],
            "name": meta["name"],
            "lexicon_type": meta["lexicon_type"],
            "version": "1.0.0",
            "schema_version": "1.0",
            "description": meta.get("description") or "",
            "exemptions": meta.get("exemptions") or [],
            "entries": entries,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        media_type = "application/json; charset=utf-8"
        filename = f"{slug}.json"

    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
