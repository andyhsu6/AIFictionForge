"""宿主层输入法词库导入服务。

本模块把只读的 ``cfl.importer`` 解析/清洗原语与宿主层业务能力组合起来：

* 原生输入法词库（``.scel`` / ``.dict.yaml`` / ``.txt`` / ``.csv`` / ``.json``）
  解析委托 ``cfl.importer``，异常统一包装为 :class:`ApiError`；
* 进程内、按 ``user_id`` 严格隔离的 ``import_token`` TTL 预览缓存
  （默认 15 分钟、单用户最多 5 份），绝不向其他用户泄漏词条或 token 存在性；
* 分桶（``kept`` / ``common_flagged`` / ``duplicates`` / ``filtered``）分页检索，
  前缀优先 + 包含回退；
* 勾选差量合流：``include_terms`` 从 ``common_flagged`` 勾回、``exclude_terms``
  从 ``kept`` 取消，在 :func:`db_write_lock` 保护下单事务批量写入；
* 按需一次性 AI 补全缺失 ``note``（仅 ``enabled=True`` 且 ``note == ""``）。

设计约束参见 ``.agent-work/specs/task5-lexicon-import.md``。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from cfl.ac_automaton import normalize_text_1to1
from cfl.importer import (
    load_common_words,
    parse_csv_text,
    parse_json_terms,
    parse_plain_txt,
    parse_rime_dict_yaml,
    parse_scel_bytes,
    preview_import,
)
from cfl.models import ImportPreviewItem, ImportPreviewResult
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.logger import get_logger
from app.models.lexicon import Lexicon, LexiconTerm
from app.services.constraint_checker import DEFAULT_LEXICON_ROOT
from app.services.lexicon_service import (
    compute_lexicon_content_hash,
    ensure_user_lexicon_cow,
    invalidate_lexicon_caches,
    load_base_registry,
)

logger = get_logger(__name__)

__all__ = [
    "clear_import_preview_cache",
    "create_import_preview",
    "query_import_preview",
    "commit_import_preview",
    "enrich_missing_notes",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

_PREVIEW_TTL_SECONDS = 900
_MAX_PREVIEWS_PER_USER = 5
_MAX_FILE_BYTES = 20 * 1024 * 1024

_BUCKETS = ("kept", "common_flagged", "duplicates", "filtered")
_SUPPORTED_SUFFIXES = {".scel", ".yaml", ".yml", ".txt", ".csv", ".json"}

_NOT_FOUND_DETAIL = "导入预览不存在或已失效，请重新上传"
_EXPIRED_DETAIL = "导入预览已过期，请重新上传"

_NOTE_MAX_LEN = 255


# 单测可 monkeypatch 的时钟入口（避免直接 patch 全局 time 模块影响事件循环）。
def _now() -> float:
    return time.monotonic()


# ---------------------------------------------------------------------------
# 进程内预览缓存
# ---------------------------------------------------------------------------


@dataclass
class _PreviewEntry:
    user_id: str
    created_at: float
    expires_at: float
    source_name: str
    target_lexicon_key: Optional[str]
    result: ImportPreviewResult
    buckets: dict[str, list[tuple[str, ImportPreviewItem]]]


_PREVIEW_CACHE: dict[str, _PreviewEntry] = {}


def clear_import_preview_cache() -> None:
    """清空整个进程内预览缓存（供测试清理）。"""

    _PREVIEW_CACHE.clear()


def _evict_expired(now: float) -> None:
    for token, entry in list(_PREVIEW_CACHE.items()):
        if now >= entry.expires_at:
            _PREVIEW_CACHE.pop(token, None)


def _enforce_user_cap(user_id: str, now: float) -> None:
    """同一用户未过期预览达到上限时，驱逐其最旧的一份。"""

    owned = [
        (token, entry)
        for token, entry in _PREVIEW_CACHE.items()
        if entry.user_id == user_id and now < entry.expires_at
    ]
    if len(owned) < _MAX_PREVIEWS_PER_USER:
        return
    owned.sort(key=lambda item: item[1].created_at)
    for token, _entry in owned[: len(owned) - _MAX_PREVIEWS_PER_USER + 1]:
        _PREVIEW_CACHE.pop(token, None)


def _resolve_entry(
    user_id: str, import_token: str, now: float
) -> _PreviewEntry:
    """校验 token 归属与有效期；跨用户一律按不存在处理，不泄漏存在性。"""

    entry = _PREVIEW_CACHE.get(import_token)
    if entry is None or entry.user_id != user_id:
        raise ApiError(
            code="not_found.lexicon_import_token",
            detail=_NOT_FOUND_DETAIL,
            status=404,
        )
    if now >= entry.expires_at:
        _PREVIEW_CACHE.pop(import_token, None)
        raise ApiError(
            code="not_found.lexicon_import_token",
            detail=_EXPIRED_DETAIL,
            status=410,
        )
    return entry


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def _parse_source(
    filename: str, raw_bytes: bytes
) -> list[tuple[str, str]]:
    """按扩展名把原始字节解析为 ``(term, category)`` 列表。"""

    if len(raw_bytes) > _MAX_FILE_BYTES:
        raise ApiError(
            code="validation.error",
            detail=f"词库文件过大（上限 {_MAX_FILE_BYTES // (1024 * 1024)}MB）",
            status=400,
        )

    suffix = Path(filename).suffix.lower()
    if suffix not in _SUPPORTED_SUFFIXES:
        raise ApiError(
            code="validation.error",
            detail=f"不支持的文件格式: {suffix}",
            status=400,
        )

    try:
        if suffix == ".scel":
            _title, words = parse_scel_bytes(raw_bytes)
            return [(word, "") for word in words]

        text = raw_bytes.decode("utf-8-sig")
        if suffix in (".yaml", ".yml"):
            return [(term, "") for term in parse_rime_dict_yaml(text)]
        if suffix == ".txt":
            return parse_plain_txt(text)
        if suffix == ".csv":
            return parse_csv_text(text)
        # .json
        return parse_json_terms(text)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError(
            code="validation.error",
            detail=f"词库文件解析失败: {exc}",
            status=400,
        ) from exc


def _load_common_word_set(override_dir: Optional[Path]) -> set[str]:
    """优先读取热更新层通用词表，缺失/损坏时回退内置快照。"""

    runtime_dir = Path(settings.lexicon_upstream_dir)
    base = Path(DEFAULT_LEXICON_ROOT)
    override = Path(override_dir) if override_dir is not None else runtime_dir

    candidates = [
        override / "common" / "common_words_zh.txt",
        base / "common" / "common_words_zh.txt",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            return load_common_words(path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("读取通用词表失败，尝试回退：%s（%s）", path, exc)
    logger.warning("通用词表均不可用，按空集处理")
    return set()


async def _load_existing_terms(
    user_id: str,
    lexicon_key: str,
    db: AsyncSession,
    base_dir: Optional[Path],
    override_dir: Optional[Path],
) -> list[str]:
    """读取目标词库已有词条：已物化读 DB，未物化内置读基础 registry。"""

    lexicon = (
        await db.execute(
            select(Lexicon).where(
                Lexicon.user_id == user_id,
                Lexicon.lexicon_key == lexicon_key,
            )
        )
    ).scalar_one_or_none()
    if lexicon is not None:
        rows = (
            await db.execute(
                select(LexiconTerm.term).where(
                    LexiconTerm.lexicon_id == lexicon.id
                )
            )
        ).scalars().all()
        return list(rows)

    registry, _fingerprint = load_base_registry(base_dir, override_dir)
    pack = registry.lexicons.get(lexicon_key)
    if pack is None:
        return []
    return [entry.term for entry in pack.entries]


# ---------------------------------------------------------------------------
# 预览分桶
# ---------------------------------------------------------------------------


def _item_to_dict(item: ImportPreviewItem) -> dict[str, Any]:
    return {
        "term": item.term,
        "category": item.category,
        "status": item.status,
        "reason": item.reason,
    }


def _build_buckets(
    result: ImportPreviewResult,
) -> dict[str, list[tuple[str, ImportPreviewItem]]]:
    buckets: dict[str, list[tuple[str, ImportPreviewItem]]] = {}
    for bucket in _BUCKETS:
        items = getattr(result, bucket)
        buckets[bucket] = [
            (normalize_text_1to1(item.term.strip()), item) for item in items
        ]
    return buckets


# ---------------------------------------------------------------------------
# 公开 API：创建预览
# ---------------------------------------------------------------------------


async def create_import_preview(
    user_id: str,
    filename: str,
    raw_bytes: bytes,
    *,
    target_lexicon_key: Optional[str] = None,
    db: AsyncSession,
    max_len: int = 12,
    page_size: int = 50,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """解析上传词库、清洗分桶并登记 TTL 预览缓存。"""

    page_size = max(1, int(page_size or 50))

    rows = _parse_source(filename, raw_bytes)

    existing_terms: list[str] = []
    if target_lexicon_key:
        existing_terms = await _load_existing_terms(
            user_id, target_lexicon_key, db, base_dir, override_dir
        )

    common_words = _load_common_word_set(override_dir)

    result = preview_import(
        rows,
        existing_terms=existing_terms,
        common_words=common_words,
        max_len=max_len,
        source_name=Path(filename).name,
    )

    now = _now()
    _evict_expired(now)
    _enforce_user_cap(user_id, now)

    token = uuid.uuid4().hex
    _PREVIEW_CACHE[token] = _PreviewEntry(
        user_id=user_id,
        created_at=now,
        expires_at=now + _PREVIEW_TTL_SECONDS,
        source_name=Path(filename).name,
        target_lexicon_key=target_lexicon_key,
        result=result,
        buckets=_build_buckets(result),
    )

    return {
        "import_token": token,
        "source_name": Path(filename).name,
        "target_lexicon_key": target_lexicon_key,
        "total_raw": result.total_raw,
        "counts": {
            "kept": len(result.kept),
            "common_flagged": len(result.common_flagged),
            "duplicates": len(result.duplicates),
            "filtered": len(result.filtered),
        },
        "kept_preview": [
            _item_to_dict(item) for item in result.kept[:page_size]
        ],
        "common_flagged_preview": [
            _item_to_dict(item) for item in result.common_flagged[:page_size]
        ],
        "expires_in_seconds": _PREVIEW_TTL_SECONDS,
    }


# ---------------------------------------------------------------------------
# 公开 API：分桶分页检索
# ---------------------------------------------------------------------------


def query_import_preview(
    user_id: str,
    import_token: str,
    *,
    bucket: str = "kept",
    q: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """按分桶检索一次导入预览，前缀优先 + 包含回退并分页。"""

    if bucket not in _BUCKETS:
        raise ApiError(
            code="validation.error",
            detail=f"非法分桶: {bucket}",
            status=400,
        )

    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 50))

    entry = _resolve_entry(user_id, import_token, _now())
    entries = entry.buckets.get(bucket, [])

    q_norm = normalize_text_1to1((q or "").strip())
    if q_norm:
        prefix = [
            pair for pair in entries if pair[0].startswith(q_norm)
        ]
        contains = [
            pair
            for pair in entries
            if q_norm in pair[0] and not pair[0].startswith(q_norm)
        ]
        matched = prefix + contains
    else:
        matched = list(entries)

    total = len(matched)
    start = (page - 1) * page_size
    window = matched[start : start + page_size]

    return {
        "import_token": import_token,
        "bucket": bucket,
        "items": [_item_to_dict(item) for _norm, item in window],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ---------------------------------------------------------------------------
# 目标词库解析
# ---------------------------------------------------------------------------


async def _resolve_target_lexicon(
    user_id: str,
    lexicon_key: str,
    db: AsyncSession,
    base_dir: Optional[Path],
    override_dir: Optional[Path],
) -> Lexicon:
    """返回可写目标词库；内置未物化则 CoW，自建不存在则 404。"""

    existing = (
        await db.execute(
            select(Lexicon).where(
                Lexicon.user_id == user_id,
                Lexicon.lexicon_key == lexicon_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    registry, _fingerprint = load_base_registry(base_dir, override_dir)
    if lexicon_key in registry.lexicons:
        return await ensure_user_lexicon_cow(
            user_id,
            lexicon_key,
            db,
            base_dir=base_dir,
            override_dir=override_dir,
        )

    raise ApiError(
        code="not_found.lexicon",
        detail=f"词库不存在: {lexicon_key}",
        status=404,
    )


# ---------------------------------------------------------------------------
# 公开 API：勾选合流提交
# ---------------------------------------------------------------------------


def _norm_set(terms: Sequence[str]) -> set[str]:
    return {
        normalize_text_1to1(term.strip())
        for term in terms
        if isinstance(term, str) and term.strip()
    }


async def commit_import_preview(
    user_id: str,
    lexicon_key: str,
    import_token: str,
    *,
    include_terms: Sequence[str] = (),
    exclude_terms: Sequence[str] = (),
    db: AsyncSession,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """把预览勾选合流写入目标词库（单事务），成功后消费 token。"""

    entry = _resolve_entry(user_id, import_token, _now())

    exclude_norms = _norm_set(exclude_terms)
    include_norms = _norm_set(include_terms)

    added_count = 0
    skipped_count = 0

    async with db_write_lock(user_id):
        lexicon = await _resolve_target_lexicon(
            user_id, lexicon_key, db, base_dir, override_dir
        )

        candidates: list[ImportPreviewItem] = []
        for item in entry.result.kept:
            norm = normalize_text_1to1(item.term.strip())
            if norm in exclude_norms:
                continue
            candidates.append(item)
        for item in entry.result.common_flagged:
            norm = normalize_text_1to1(item.term.strip())
            if norm in include_norms:
                candidates.append(item)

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
        new_terms: list[LexiconTerm] = []
        for item in candidates:
            term = item.term.strip()
            if not term:
                skipped_count += 1
                continue
            norm = normalize_text_1to1(term)
            if norm in seen:
                skipped_count += 1
                continue
            seen.add(norm)
            new_terms.append(
                LexiconTerm(
                    lexicon_id=lexicon.id,
                    term=term,
                    term_norm=norm,
                    match_mode="literal",
                    category=item.category or "",
                    min_occurrences=1,
                    note="",
                    exemptions=[],
                    enabled=True,
                )
            )

        if new_terms:
            db.add_all(new_terms)
            await db.flush()

        all_terms = (
            await db.execute(
                select(LexiconTerm).where(LexiconTerm.lexicon_id == lexicon.id)
            )
        ).scalars().all()
        lexicon.term_count = len(all_terms)
        lexicon.content_hash = compute_lexicon_content_hash(
            all_terms,
            exemptions=lexicon.exemptions or (),
            name=lexicon.name or "",
            lexicon_type=lexicon.lexicon_type or "domain",
            is_active=bool(lexicon.is_active),
        )
        await db.commit()

        added_count = len(new_terms)
        term_count = lexicon.term_count

        _PREVIEW_CACHE.pop(import_token, None)
        invalidate_lexicon_caches()

    return {
        "lexicon_key": lexicon_key,
        "added_count": added_count,
        "skipped_count": skipped_count,
        "term_count": term_count,
    }


# ---------------------------------------------------------------------------
# 公开 API：一次性 AI 补全缺失 note
# ---------------------------------------------------------------------------


def _build_note_prompt(terms: Sequence[str]) -> str:
    listed = "\n".join(f"- {term}" for term in terms)
    return (
        "请为下列中文小说词库词条各生成一句简洁、可操作的替换建议。"
        "严格输出 JSON 对象，键为词条原文，值为建议文本，不要输出其他内容。\n"
        f"{listed}"
    )


_NOTE_SYSTEM_PROMPT = (
    "你是中文小说词库编辑助手，只输出 JSON 对象，不要解释，不要 markdown 之外的文字。"
)


def _strip_markdown_fence(text: str) -> str:
    cleaned = text.strip()
    if not cleaned.startswith("```"):
        return cleaned
    lines = cleaned.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _parse_note_mapping(text: str) -> Optional[dict[str, str]]:
    """解析 AI 返回的 JSON 映射；兼容 markdown 包裹与列表形式。"""

    if not text or not text.strip():
        return None
    cleaned = _strip_markdown_fence(text)
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None

    mapping: dict[str, str] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            term = key.strip()
            note = value.strip()
            if term and note:
                mapping[normalize_text_1to1(term)] = note
    elif isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            term = item.get("term")
            note = item.get("note")
            if isinstance(term, str) and isinstance(note, str):
                term = term.strip()
                note = note.strip()
                if term and note:
                    mapping[normalize_text_1to1(term)] = note

    return mapping or None


async def enrich_missing_notes(
    user_id: str,
    lexicon_key: str,
    db: AsyncSession,
    ai_service: Any,
    *,
    batch_size: int = 40,
    max_terms: int = 200,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """按需一次性为启用且空 note 的词条批量补全建议并落库。"""

    batch_size = max(1, int(batch_size or 40))
    max_terms = max(1, int(max_terms or 200))

    async with db_write_lock(user_id):
        # 解析目标词库（必要时 CoW 物化）与待补全清单都放在写锁内完成，
        # 随后立即 commit 落盘并释放锁，避免后续 AI 批次持锁等网络。
        lexicon = await _resolve_target_lexicon(
            user_id, lexicon_key, db, base_dir, override_dir
        )

        term_rows = (
            await db.execute(
                select(LexiconTerm)
                .where(
                    LexiconTerm.lexicon_id == lexicon.id,
                    LexiconTerm.enabled.is_(True),
                    LexiconTerm.note == "",
                )
                .order_by(LexiconTerm.term_norm, LexiconTerm.id)
                .limit(max_terms)
            )
        ).scalars().all()

        # 物化为普通元组，避免跨锁/网络期间继续持有 ORM 实例。
        pending_terms: list[tuple[str, str]] = [
            (row.term, row.term_norm) for row in term_rows
        ]
        await db.commit()

    processed_count = len(pending_terms)
    updates: dict[str, str] = {}
    failed_batches = 0

    for offset in range(0, len(pending_terms), batch_size):
        batch = pending_terms[offset : offset + batch_size]
        raw_terms = [term for term, _norm in batch]
        if not raw_terms:
            continue
        try:
            response = await ai_service.generate_text(
                prompt=_build_note_prompt(raw_terms),
                system_prompt=_NOTE_SYSTEM_PROMPT,
                temperature=0.2,
                auto_mcp=False,
                handle_tool_calls=False,
            )
        except Exception as exc:  # noqa: BLE001 - 单批失败不中断其余批次
            logger.warning("AI 补全 note 批次失败：%s", exc)
            failed_batches += 1
            continue

        if isinstance(response, dict):
            content = response.get("content", "")
        else:
            content = response or ""

        mapping = _parse_note_mapping(content if isinstance(content, str) else "")
        if mapping is None:
            logger.warning("AI 补全 note 返回无法解析的 JSON，跳过该批次")
            failed_batches += 1
            continue

        for _term, norm in batch:
            note = mapping.get(norm)
            if note:
                updates[norm] = note[:_NOTE_MAX_LEN]

    updated_count = 0
    async with db_write_lock(user_id):
        if updates:
            rows = (
                await db.execute(
                    select(LexiconTerm).where(
                        LexiconTerm.lexicon_id == lexicon.id
                    )
                )
            ).scalars().all()
            for row in rows:
                note = updates.get(row.term_norm)
                if note and not row.note:
                    row.note = note[:_NOTE_MAX_LEN]
                    updated_count += 1

            all_terms = rows
            lexicon.term_count = len(all_terms)
            lexicon.content_hash = compute_lexicon_content_hash(
                all_terms,
                exemptions=lexicon.exemptions or (),
                name=lexicon.name or "",
                lexicon_type=lexicon.lexicon_type or "domain",
                is_active=bool(lexicon.is_active),
            )

        # 写回阶段重新进入写锁落库（CoW 物化已在首段提交）。
        await db.commit()
        invalidate_lexicon_caches()

    skipped_count = max(0, processed_count - updated_count)

    return {
        "lexicon_key": lexicon_key,
        "processed_count": processed_count,
        "updated_count": updated_count,
        "skipped_count": skipped_count,
        "failed_batches": failed_batches,
    }
