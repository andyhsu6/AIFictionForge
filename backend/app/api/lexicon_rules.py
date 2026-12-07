"""禁词规则管理 API（``/api/lexicon-rules``）。

任务 7B：合并「内置/热更新规则 + 用户 DB 覆盖」后的规则 CRUD、内置规则重置
与本地 AC 自动机零 token 试测。项目级配置与体检路由见
``app.api.project_lexicons``。

约定：
- 认证统一从 ``request.state.user_id`` 取，缺失抛 ``auth.unauthorized``；
- ``POST /test`` 必须定义在 ``/{rule_key}`` 之前，避免被动态路径吞掉；
- 写操作统一在 :func:`db_write_lock` 临界区内完成并 ``commit``。
"""
from __future__ import annotations

import re
import time
from dataclasses import replace
from typing import Any, Optional

from cfl.ac_automaton import normalize_text_1to1
from cfl.models import BanRef, BanRule, LexiconEntry, ScalePattern
from cfl.resolver import LexiconRegistry, resolve_rules
from cfl.scanner import CompiledScanner
from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.database import get_db
from app.logger import get_logger
from app.models.lexicon import LexiconBanRule
from app.schemas.lexicon import (
    BanRuleCreateRequest,
    BanRuleTestRequest,
    BanRuleUpdateRequest,
)
from app.services.lexicon_service import (
    build_user_registry,
    ensure_user_rule_cow,
    from_cfl_lexicon_key,
    get_base_asset_sources,
    invalidate_lexicon_caches,
    load_base_registry,
    load_effective_script_maps,
    load_effective_segmenter,
    reset_user_rule,
    serialize_scan_report,
    to_cfl_lexicon_key,
    validate_ban_rule_dag,
    validate_custom_rule_key,
)

router = APIRouter(prefix="/lexicon-rules", tags=["禁词规则管理"])
logger = get_logger(__name__)

_VALID_BAN_MODES = ("hard_ban", "warning_only")
_VALID_SCRIPT_MODES = ("zh-Hans", "zh-Hant", "off")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _require_user(request: Request) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")
    return user_id


def _ref_key(item: Any) -> str:
    if isinstance(item, BanRef):
        return item.lexicon_key
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        value = item.get("lexicon_key")
        return value if isinstance(value, str) else ""
    return ""


def _ref_mode(item: Any) -> str:
    if isinstance(item, BanRef):
        return item.mode
    if isinstance(item, str):
        return "hard_ban"
    if isinstance(item, dict):
        value = item.get("mode", "hard_ban")
        return value if isinstance(value, str) else "hard_ban"
    return "hard_ban"


def _normalize_ban_refs(items: Any) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    for item in items or ():
        key = _ref_key(item)
        if not key:
            continue
        mode = _ref_mode(item)
        refs.append(
            {"lexicon_key": key, "mode": mode if mode in _VALID_BAN_MODES else "hard_ban"}
        )
    return refs


def _normalize_allow_refs(items: Any) -> list[str]:
    refs: list[str] = []
    for item in items or ():
        key = _ref_key(item)
        if key:
            refs.append(key)
    return refs


def _entry_field(entry: Any, name: str, default: Any) -> Any:
    if isinstance(entry, dict):
        return entry.get(name, default)
    return getattr(entry, name, default)


def _entry_dict(entry: Any) -> dict[str, Any]:
    return {
        "term": str(_entry_field(entry, "term", "")),
        "match_mode": str(_entry_field(entry, "match_mode", "literal")),
        "category": str(_entry_field(entry, "category", "")),
        "min_occurrences": int(_entry_field(entry, "min_occurrences", 1) or 1),
        "note": str(_entry_field(entry, "note", "")),
        "exemptions": list(_entry_field(entry, "exemptions", ()) or ()),
        "enabled": bool(_entry_field(entry, "enabled", True)),
    }


def _scale_dict(pattern: Any) -> dict[str, str]:
    return {
        "term": str(_entry_field(pattern, "term", "")),
        "category": str(_entry_field(pattern, "category", "")),
        "note": str(_entry_field(pattern, "note", "")),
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


def _validate_rule_regexes(extra_terms: Any) -> None:
    """校验规则内联 extra_terms 中 ``match_mode == "regex"`` 的正则合法性。

    ``ScalePattern`` 无 match_mode，恒按字面量处理，无需校验。
    """

    for item in extra_terms or ():
        if _entry_field(item, "match_mode", "literal") == "regex":
            _validate_regex(str(_entry_field(item, "term", "")))


def _effective_refs(
    ban_refs: Any,
    allow_refs: Any,
    lexicons: dict[str, Any],
) -> dict[str, str]:
    """按单条规则消解 ``ban_refs - allow_refs``，返回生效词库键 -> mode。"""

    allow_keys = {
        key for key in _normalize_allow_refs(allow_refs) if key in lexicons
    }
    merged: dict[str, str] = {}
    for item in ban_refs or ():
        key = _ref_key(item)
        mode = _ref_mode(item)
        pack = lexicons.get(key)
        if pack is None or (pack.lexicon_type or "domain") != "domain":
            continue
        if mode not in _VALID_BAN_MODES:
            continue
        if key in allow_keys:
            continue
        if key not in merged or (
            merged[key] == "warning_only" and mode == "hard_ban"
        ):
            merged[key] = mode
    return dict(sorted(merged.items()))


def _resolved_term_count(
    ban_refs: Any,
    allow_refs: Any,
    lexicons: dict[str, Any],
) -> int:
    """统计单条规则 ``ban_refs - allow_refs`` 后启用词条总数。"""

    effective = _effective_refs(ban_refs, allow_refs, lexicons)
    allow_keys = {
        key for key in _normalize_allow_refs(allow_refs) if key in lexicons
    }
    allowed_literal_norms: set[str] = set()
    allowed_regex_terms: set[str] = set()
    for key in allow_keys:
        pack = lexicons[key]
        for entry in pack.entries:
            if not entry.enabled:
                continue
            if entry.match_mode == "literal":
                allowed_literal_norms.add(normalize_text_1to1(entry.term))
            elif entry.match_mode == "regex":
                allowed_regex_terms.add(entry.term)

    count = 0
    for key in effective:
        for entry in lexicons[key].entries:
            if not entry.enabled:
                continue
            if entry.match_mode == "literal":
                if normalize_text_1to1(entry.term) in allowed_literal_norms:
                    continue
            elif entry.match_mode == "regex":
                if entry.term in allowed_regex_terms:
                    continue
            count += 1
    return count


def _rule_payload(
    rule_key: str,
    source: Any,
    *,
    is_builtin: bool,
    source_kind: str,
    lexicons: dict[str, Any],
    include_effective: bool = False,
) -> dict[str, Any]:
    ban_refs = _normalize_ban_refs(_entry_field(source, "ban_refs", ()))
    allow_refs = _normalize_allow_refs(_entry_field(source, "allow_refs", ()))
    extra_terms = [
        _entry_dict(item) for item in (_entry_field(source, "extra_terms", ()) or ())
    ]
    scale_patterns = [
        _scale_dict(item)
        for item in (_entry_field(source, "scale_patterns", ()) or ())
    ]
    payload: dict[str, Any] = {
        "rule_key": rule_key,
        "name": str(_entry_field(source, "name", "") or ""),
        "description": str(_entry_field(source, "description", "") or ""),
        "match_genres": list(_entry_field(source, "match_genres", ()) or ()),
        "ban_refs": ban_refs,
        "allow_refs": allow_refs,
        "extra_terms": extra_terms,
        "scale_patterns": scale_patterns,
        "exemptions": list(_entry_field(source, "exemptions", ()) or ()),
        "is_active": bool(_entry_field(source, "is_active", True)),
        "is_builtin": is_builtin,
        "source": source_kind,
        "resolved_term_count": _resolved_term_count(ban_refs, allow_refs, lexicons),
    }
    if include_effective:
        payload["effective_ban_refs"] = _effective_refs(
            ban_refs, allow_refs, lexicons
        )
    return payload


async def _db_rule(
    user_id: str, rule_key: str, db: AsyncSession
) -> Optional[LexiconBanRule]:
    return (
        await db.execute(
            select(LexiconBanRule).where(
                LexiconBanRule.user_id == user_id,
                LexiconBanRule.rule_key == rule_key,
            )
        )
    ).scalar_one_or_none()


async def _merged_rule_entries(
    user_id: str, db: AsyncSession
) -> tuple[
    dict[str, tuple[Any, bool]],
    dict[str, Any],
    dict[str, str],
]:
    """返回 (rule_key -> (对象, 是否 DB 行), 合并词库, 基础来源)。

    与 ``build_user_registry`` 不同：这里**保留用户停用（is_active=False）的
    DB 规则行**，列表/详情需要展示以便重新启用。
    """

    base_registry, _fingerprint = load_base_registry()
    sources = get_base_asset_sources()
    registry, _user_fingerprint = await build_user_registry(user_id, db)

    entries: dict[str, tuple[Any, bool]] = {
        key: (rule, False) for key, rule in base_registry.rules.items()
    }
    rows = (
        await db.execute(
            select(LexiconBanRule).where(LexiconBanRule.user_id == user_id)
        )
    ).scalars().all()
    for row in rows:
        entries[row.rule_key] = (row, True)
    return entries, registry.lexicons, sources


async def _rule_detail(
    user_id: str, rule_key: str, db: AsyncSession
) -> dict[str, Any]:
    entries, lexicons, sources = await _merged_rule_entries(user_id, db)
    found = entries.get(rule_key)
    if found is None:
        raise ApiError(code="not_found.lexicon_rule")
    source_obj, is_db = found
    is_builtin = rule_key in sources
    source_kind = (
        "customized" if (is_db and is_builtin) else ("custom" if is_db else sources.get(rule_key, "system"))
    )
    return _rule_payload(
        rule_key,
        source_obj,
        is_builtin=is_builtin,
        source_kind=source_kind,
        lexicons=lexicons,
        include_effective=True,
    )


# ---------------------------------------------------------------------------
# 规则列表 / 详情
# ---------------------------------------------------------------------------


@router.get("", summary="列出全部禁词规则")
async def list_ban_rules(request: Request, db: AsyncSession = Depends(get_db)):
    """返回合并后的全部禁词规则（含用户停用项，便于重新启用）。"""
    user_id = _require_user(request)
    entries, lexicons, sources = await _merged_rule_entries(user_id, db)

    items: list[dict[str, Any]] = []
    for rule_key in sorted(entries):
        source_obj, is_db = entries[rule_key]
        is_builtin = rule_key in sources
        source_kind = (
            "customized"
            if (is_db and is_builtin)
            else ("custom" if is_db else sources.get(rule_key, "system"))
        )
        items.append(
            _rule_payload(
                rule_key,
                source_obj,
                is_builtin=is_builtin,
                source_kind=source_kind,
                lexicons=lexicons,
            )
        )
    return {"items": items, "total": len(items)}


# 注意：``/test`` 必须先于 ``/{rule_key}`` 注册。
@router.post("/test", summary="本地零 token 试测")
async def test_ban_rule(
    body: BanRuleTestRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """基于草稿参数或已合并规则执行本地 AC 自动机试测。"""
    user_id = _require_user(request)
    t0 = time.perf_counter()

    registry, _fingerprint = await build_user_registry(user_id, db)

    has_draft = any(
        value is not None
        for value in (
            body.ban_refs,
            body.allow_refs,
            body.extra_terms,
            body.scale_patterns,
            body.exemptions,
        )
    )

    genre = (body.genre or "").strip()
    rule_keys: Optional[list[str]] = None
    target_key = body.rule_key

    if has_draft or target_key:
        target_key = target_key or "__draft__"
        existing = registry.rules.get(target_key)
        if existing is None and target_key != "__draft__" and not has_draft:
            raise ApiError(code="not_found.lexicon_rule")
        base_rule = existing if existing is not None else BanRule(rule_key=target_key, name="试测草稿")

        def _draft_ban(value: Any) -> BanRef:
            return BanRef(
                lexicon_key=_ref_key(value),
                mode=_ref_mode(value) if _ref_mode(value) in _VALID_BAN_MODES else "hard_ban",
            )

        def _draft_entry(value: Any) -> LexiconEntry:
            if isinstance(value, str):
                return LexiconEntry(term=value)
            if isinstance(value, LexiconEntry):
                entry = value
            elif isinstance(value, dict):
                entry = LexiconEntry(
                    term=str(value.get("term", "")),
                    match_mode=str(value.get("match_mode", "literal")),
                    category=str(value.get("category", "")),
                    min_occurrences=int(value.get("min_occurrences", 1) or 1),
                    note=str(value.get("note", "")),
                    exemptions=tuple(value.get("exemptions", ()) or ()),
                    enabled=bool(value.get("enabled", True)),
                )
            else:
                raise ApiError(
                    code="validation.error",
                    detail=f"非法 draft extra_term: {value!r}",
                    status=400,
                )
            if entry.match_mode == "regex":
                _validate_regex(entry.term)
            return entry

        def _draft_scale(value: Any) -> ScalePattern:
            if isinstance(value, str):
                return ScalePattern(term=value)
            if isinstance(value, ScalePattern):
                return value
            if isinstance(value, dict):
                return ScalePattern(
                    term=str(value.get("term", "")),
                    category=str(value.get("category", "")),
                    note=str(value.get("note", "")),
                )
            raise ApiError(
                code="validation.error",
                detail=f"非法 draft scale_pattern: {value!r}",
                status=400,
            )

        draft_rule = replace(
            base_rule,
            ban_refs=(
                tuple(_draft_ban(item) for item in body.ban_refs)
                if body.ban_refs is not None
                else tuple(base_rule.ban_refs)
            ),
            allow_refs=(
                tuple(_ref_key(item) for item in body.allow_refs)
                if body.allow_refs is not None
                else tuple(base_rule.allow_refs)
            ),
            extra_terms=(
                tuple(_draft_entry(item) for item in body.extra_terms)
                if body.extra_terms is not None
                else tuple(base_rule.extra_terms)
            ),
            scale_patterns=(
                tuple(_draft_scale(item) for item in body.scale_patterns)
                if body.scale_patterns is not None
                else tuple(base_rule.scale_patterns)
            ),
            exemptions=(
                tuple(str(item) for item in body.exemptions)
                if body.exemptions is not None
                else tuple(base_rule.exemptions)
            ),
        )
        registry.rules[target_key] = draft_rule
        rule_keys = [target_key]

    cfl_registry = _bridge_registry(registry)
    try:
        plan = resolve_rules(cfl_registry, genre=genre, rule_keys=rule_keys)
    except ValueError as exc:
        raise ApiError(
            code="validation.lexicon_dag_invalid",
            detail=str(exc),
            status=400,
        )

    script_mode = body.script_mode
    if script_mode not in _VALID_SCRIPT_MODES:
        script_mode = "zh-Hans"
    script_maps = None
    if script_mode != "off":
        script_maps, _map_fingerprint = load_effective_script_maps()

    segmenter, _boundary_fp = load_effective_segmenter()
    boundary_kwargs: dict[str, Any] = (
        {"segmenter": segmenter}
        if segmenter is not None
        else {"zh_boundary_mode": "off"}
    )

    scanner = CompiledScanner.from_plan(
        plan,
        include_style_warnings=body.enable_style_warnings,
        script_mode=script_mode,
        script_maps=script_maps,
        **boundary_kwargs,
    )
    report = scanner.scan_text(body.text, label="lexicon-rule-test")

    result = serialize_scan_report(body.text, report)
    result["effective_ban_refs"] = {
        from_cfl_lexicon_key(key): mode
        for key, mode in plan.effective_ban_refs.items()
    }
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return result


@router.get("/{rule_key}", summary="获取禁词规则详情")
async def get_ban_rule(
    rule_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """返回单条规则详情（含生效词条数与生效禁词引用）。"""
    user_id = _require_user(request)
    return await _rule_detail(user_id, rule_key, db)


# ---------------------------------------------------------------------------
# 规则写操作
# ---------------------------------------------------------------------------


@router.post("", summary="新建自建禁词规则")
async def create_ban_rule(
    body: BanRuleCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """新建 ``custom:`` 前缀的禁词规则。"""
    user_id = _require_user(request)

    try:
        validate_custom_rule_key(body.rule_key)
    except ValueError as exc:
        raise ApiError(
            code="validation.lexicon_key_invalid",
            detail=str(exc),
            status=400,
            params={"rule_key": body.rule_key},
        )

    base_registry, _fingerprint = load_base_registry()
    if body.rule_key in base_registry.rules or await _db_rule(
        user_id, body.rule_key, db
    ) is not None:
        raise ApiError(
            code="conflict.lexicon_rule_already_exists",
            params={"rule_key": body.rule_key},
        )

    registry, _user_fingerprint = await build_user_registry(user_id, db)
    known = set(registry.lexicons)
    domain = {
        key
        for key, pack in registry.lexicons.items()
        if (pack.lexicon_type or "domain") == "domain"
    }
    try:
        validate_ban_rule_dag(
            body.rule_key,
            [item.model_dump() for item in body.ban_refs],
            [item for item in body.allow_refs],
            known,
            domain_lexicon_keys=domain,
        )
    except ValueError as exc:
        raise ApiError(
            code="validation.lexicon_dag_invalid",
            detail=str(exc),
            status=400,
            params={"rule_key": body.rule_key},
        )

    if body.extra_terms:
        _validate_rule_regexes(body.extra_terms)

    row = LexiconBanRule(
        user_id=user_id,
        rule_key=body.rule_key,
        name=body.name,
        description=body.description or "",
        match_genres=list(body.match_genres or []),
        ban_refs=[item.model_dump() for item in body.ban_refs],
        allow_refs=list(body.allow_refs or []),
        extra_terms=[item.model_dump() for item in body.extra_terms],
        scale_patterns=[item.model_dump() for item in body.scale_patterns],
        exemptions=list(body.exemptions or []),
        is_active=bool(body.is_active),
    )

    async with db_write_lock(user_id):
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise ApiError(
                code="conflict.lexicon_rule_already_exists",
                params={"rule_key": body.rule_key},
            )
        invalidate_lexicon_caches()

    return await _rule_detail(user_id, body.rule_key, db)


@router.put("/{rule_key}", summary="更新禁词规则")
async def update_ban_rule(
    rule_key: str,
    body: BanRuleUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """更新规则字段；内置未物化规则会先写时复制。"""
    user_id = _require_user(request)

    base_registry, _fingerprint = load_base_registry()
    is_builtin = rule_key in base_registry.rules
    if not is_builtin and await _db_rule(user_id, rule_key, db) is None:
        raise ApiError(code="not_found.lexicon_rule")

    if body.ban_refs is not None or body.allow_refs is not None:
        registry, _user_fingerprint = await build_user_registry(user_id, db)
        known = set(registry.lexicons)
        domain = {
            key
            for key, pack in registry.lexicons.items()
            if (pack.lexicon_type or "domain") == "domain"
        }
        try:
            validate_ban_rule_dag(
                rule_key,
                [item.model_dump() for item in (body.ban_refs or [])],
                list(body.allow_refs or []),
                known,
                domain_lexicon_keys=domain,
            )
        except ValueError as exc:
            raise ApiError(
                code="validation.lexicon_dag_invalid",
                detail=str(exc),
                status=400,
                params={"rule_key": rule_key},
            )

    if body.extra_terms:
        _validate_rule_regexes(body.extra_terms)

    async with db_write_lock(user_id):
        row = await _db_rule(user_id, rule_key, db)
        if row is None:
            if not is_builtin:
                raise ApiError(code="not_found.lexicon_rule")
            try:
                row = await ensure_user_rule_cow(user_id, rule_key, db)
            except KeyError:
                raise ApiError(code="not_found.lexicon_rule")

        if body.name is not None:
            row.name = body.name
        if body.description is not None:
            row.description = body.description
        if body.match_genres is not None:
            row.match_genres = list(body.match_genres)
        if body.ban_refs is not None:
            row.ban_refs = [item.model_dump() for item in body.ban_refs]
        if body.allow_refs is not None:
            row.allow_refs = list(body.allow_refs)
        if body.extra_terms is not None:
            row.extra_terms = [item.model_dump() for item in body.extra_terms]
        if body.scale_patterns is not None:
            row.scale_patterns = [item.model_dump() for item in body.scale_patterns]
        if body.exemptions is not None:
            row.exemptions = list(body.exemptions)
        if body.is_active is not None:
            row.is_active = bool(body.is_active)

        await db.commit()
        invalidate_lexicon_caches()

    return await _rule_detail(user_id, rule_key, db)


@router.delete("/{rule_key}", summary="删除自建禁词规则")
async def delete_ban_rule(
    rule_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除自建规则；内置规则不可删除。"""
    user_id = _require_user(request)

    base_registry, _fingerprint = load_base_registry()
    if rule_key in base_registry.rules:
        raise ApiError(code="forbidden.builtin_lexicon_rule_delete")

    async with db_write_lock(user_id):
        row = await _db_rule(user_id, rule_key, db)
        if row is None:
            raise ApiError(code="not_found.lexicon_rule")
        await db.delete(row)
        await db.commit()
        invalidate_lexicon_caches()

    return {"deleted": True, "rule_key": rule_key}


@router.post("/{rule_key}/reset", summary="重置内置禁词规则")
async def reset_ban_rule(
    rule_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除用户对内置规则的物化覆盖，回退到内置快照。"""
    user_id = _require_user(request)

    base_registry, _fingerprint = load_base_registry()
    if rule_key not in base_registry.rules:
        raise ApiError(
            code="validation.lexicon_key_invalid",
            detail="仅内置规则支持重置",
            status=400,
            params={"rule_key": rule_key},
        )

    async with db_write_lock(user_id):
        reset = await reset_user_rule(user_id, rule_key, db, commit=False)
        await db.commit()

    return {"reset": bool(reset), "rule_key": rule_key}


# ---------------------------------------------------------------------------
# cfl 键桥接
# ---------------------------------------------------------------------------


def _bridge_registry(registry: LexiconRegistry) -> LexiconRegistry:
    """把 ``custom:*`` 词库键/引用透明桥接为 ``cfl`` 兼容键。"""

    lexicons = {}
    for key, pack in registry.lexicons.items():
        cfl_key = to_cfl_lexicon_key(key)
        lexicons[cfl_key] = replace(pack, lexicon_key=cfl_key)

    rules = {}
    for rule_key, rule in registry.rules.items():
        rules[rule_key] = replace(
            rule,
            ban_refs=tuple(
                BanRef(
                    lexicon_key=to_cfl_lexicon_key(ref.lexicon_key),
                    mode=ref.mode,
                )
                for ref in rule.ban_refs
            ),
            allow_refs=tuple(
                to_cfl_lexicon_key(key) for key in rule.allow_refs
            ),
        )
    return LexiconRegistry(lexicons=lexicons, rules=rules)
