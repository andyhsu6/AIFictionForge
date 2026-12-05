"""异步上游词库热更新服务。

基于 ``httpx.AsyncClient`` 拉取上游 ``manifest.json``，并使用 ``cfl`` 协议原语
（``diff_manifest`` / ``resolve_safe_path`` / ``validate_asset_bytes``）完成增量
检测与「校验通过才原子落盘」的运行时热更新。

核心约束：

1. 所有网络请求异步执行，绝不使用阻塞式 ``urllib``。
2. 清单校验 Fail-Closed：路径穿越、绝对路径、非白名单前缀、schema 不符或
   缺字段时直接抛 ``ApiError``，绝不写任何文件。
3. 单资产部分失败隔离：每个资产独立解析路径、下载、校验与落盘，坏资产记入
   ``failed`` 且不写盘，不影响其他资产。
4. 只写运行时覆盖目录 ``override_dir``，绝不触碰内置快照 ``DEFAULT_LEXICON_ROOT``，
   也绝不修改用户 DB 中的 ``Lexicon`` / ``LexiconBanRule`` 行。
"""
from __future__ import annotations

import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from cfl.manifest import AssetDiff, diff_manifest, resolve_safe_path
from cfl.validator import validate_asset_bytes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.errors import ApiError
from app.models.lexicon import Lexicon, LexiconBanRule
from app.services.constraint_checker import DEFAULT_LEXICON_ROOT
from app.services.lexicon_service import invalidate_lexicon_caches

__all__ = ["check_upstream_updates", "sync_upstream_updates"]

_ERROR_CODE = "validation.lexicon_upstream_invalid"
_SYNCABLE_STATUSES = ("update_available", "new")


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _client_ctx(
    client: httpx.AsyncClient | None,
) -> AsyncIterator[httpx.AsyncClient]:
    """复用调用方注入的客户端；未注入时自建并负责关闭。"""

    if client is not None:
        yield client
        return
    async with httpx.AsyncClient(
        timeout=settings.lexicon_upstream_timeout,
        follow_redirects=True,
    ) as owned:
        yield owned


def _resolve_dirs(
    base_dir: Path | None, override_dir: Path | None
) -> tuple[Path, Path]:
    base = Path(base_dir) if base_dir is not None else DEFAULT_LEXICON_ROOT
    override = (
        Path(override_dir)
        if override_dir is not None
        else Path(settings.lexicon_upstream_dir)
    )
    return base, override


def _resolved_source_url(base_url: str | None) -> str:
    return (base_url or settings.lexicon_upstream_base_url).rstrip("/")


def _invalid(detail: str, status: int) -> ApiError:
    return ApiError(code=_ERROR_CODE, detail=detail, status=status)


async def _fetch_manifest(
    client: httpx.AsyncClient, source_url: str
) -> dict[str, Any]:
    """拉取并做基础格式校验；网络/HTTP/JSON 问题统一包装为 502。"""

    url = f"{source_url}/manifest.json"
    try:
        response = await client.get(url)
    except httpx.HTTPError as exc:
        raise _invalid(f"上游词库清单请求失败: {exc}", 502) from exc

    if response.status_code != 200:
        raise _invalid(
            f"上游词库清单请求失败: HTTP {response.status_code}", 502
        )

    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise _invalid(f"上游词库清单 JSON 解析失败: {exc}", 502) from exc

    if not isinstance(payload, dict):
        raise _invalid("上游词库清单格式无效：期望 JSON 对象", 502)
    return payload


async def _load_diffs(
    client: httpx.AsyncClient,
    source_url: str,
    base_dir: Path,
    override_dir: Path,
) -> tuple[dict[str, Any], list[AssetDiff]]:
    """拉取清单并离线比对；清单语义非法统一包装为 400 且不落盘。"""

    manifest = await _fetch_manifest(client, source_url)
    try:
        diffs = diff_manifest(manifest, base_dir, override_dir)
    except ValueError as exc:
        raise _invalid(f"上游词库清单校验失败: {exc}", 400) from exc
    return manifest, diffs


async def _user_customized_keys(
    user_id: str, db: AsyncSession
) -> tuple[set[str], set[str]]:
    """返回该用户已自定义覆盖的词库键与规则键集合（只读）。"""

    lexicon_keys = set(
        (
            await db.execute(
                select(Lexicon.lexicon_key).where(Lexicon.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    rule_keys = set(
        (
            await db.execute(
                select(LexiconBanRule.rule_key).where(
                    LexiconBanRule.user_id == user_id
                )
            )
        )
        .scalars()
        .all()
    )
    return lexicon_keys, rule_keys


def _is_user_customized(
    diff: AssetDiff, lexicon_keys: set[str], rule_keys: set[str]
) -> bool:
    if diff.asset_type == "lexicon":
        return diff.key in lexicon_keys
    if diff.asset_type == "rule":
        return diff.key in rule_keys
    return False


# ---------------------------------------------------------------------------
# 检查上游更新
# ---------------------------------------------------------------------------


async def check_upstream_updates(
    user_id: str,
    db: AsyncSession,
    *,
    client: httpx.AsyncClient | None = None,
    base_url: str | None = None,
    base_dir: Path | None = None,
    override_dir: Path | None = None,
) -> dict[str, Any]:
    """检查上游清单相对本地快照/覆盖层的增量差异（不写任何文件）。"""

    source_url = _resolved_source_url(base_url)
    base, override = _resolve_dirs(base_dir, override_dir)

    async with _client_ctx(client) as http:
        manifest, diffs = await _load_diffs(
            http, source_url, base, override
        )

    lexicon_keys, rule_keys = await _user_customized_keys(user_id, db)

    items: list[dict[str, Any]] = []
    summary = {
        "total": 0,
        "up_to_date": 0,
        "update_available": 0,
        "new": 0,
    }
    for diff in diffs:
        item = {
            "asset_type": diff.asset_type,
            "key": diff.key,
            "path": diff.path,
            "local_version": diff.local_version,
            "remote_version": diff.remote_version,
            "local_sha256": diff.local_sha256,
            "remote_sha256": diff.remote_sha256,
            "status": diff.status,
            "user_customized": _is_user_customized(
                diff, lexicon_keys, rule_keys
            ),
        }
        items.append(item)
        summary["total"] += 1
        if diff.status in summary:
            summary[diff.status] += 1

    return {
        "source_url": source_url,
        "schema_version": str(manifest.get("schema_version", "")),
        "package_version": str(manifest.get("package_version", "")),
        "generated_at": str(manifest.get("generated_at", "")),
        "items": items,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# 增量同步
# ---------------------------------------------------------------------------


async def _download_asset(
    client: httpx.AsyncClient, source_url: str, rel_path: str
) -> bytes:
    url = f"{source_url}/{rel_path}"
    response = await client.get(url)
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    return response.content


def _atomic_write(target_path: Path, raw_bytes: bytes) -> None:
    """在目标目录内创建临时文件，fsync 后原子替换目标文件。"""

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target_path.parent, delete=False
        ) as handle:
            tmp_path = handle.name
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _failed_entry(diff: AssetDiff, errors: list[str]) -> dict[str, Any]:
    return {
        "asset_type": diff.asset_type,
        "key": diff.key,
        "path": diff.path,
        "errors": list(errors),
    }


async def _sync_one(
    client: httpx.AsyncClient,
    source_url: str,
    override_dir: Path,
    diff: AssetDiff,
) -> tuple[str, dict[str, Any]]:
    """同步单个资产；任一环节失败返回 ``("failed", entry)``，绝不写盘。"""

    try:
        target_path = resolve_safe_path(override_dir, diff.path)
    except ValueError as exc:
        return "failed", _failed_entry(
            diff, [f"非法目标路径: {exc}"]
        )

    try:
        raw_bytes = await _download_asset(client, source_url, diff.path)
    except (httpx.HTTPError, ValueError) as exc:
        return "failed", _failed_entry(diff, [f"下载失败: {exc}"])

    errors = validate_asset_bytes(
        diff.asset_type,
        diff.key,
        raw_bytes,
        expected_sha256=diff.remote_sha256,
    )
    if errors:
        return "failed", _failed_entry(diff, errors)

    try:
        _atomic_write(target_path, raw_bytes)
    except OSError as exc:
        return "failed", _failed_entry(diff, [f"写入失败: {exc}"])

    return "updated", {
        "asset_type": diff.asset_type,
        "key": diff.key,
        "path": diff.path,
        "version": diff.remote_version,
        "sha256": diff.remote_sha256,
    }


def _select_targets(
    diffs: list[AssetDiff], targets: str | list[str]
) -> tuple[
    list[AssetDiff],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """解析目标选择，返回 (待同步, skipped, 请求但不在清单的 failed)。"""

    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    if isinstance(targets, str):
        if targets == "all":
            return (
                [d for d in diffs if d.status in _SYNCABLE_STATUSES],
                skipped,
                failed,
            )
        requested = [targets]
    else:
        requested = list(targets)

    by_key = {diff.key: diff for diff in diffs}
    selected: list[AssetDiff] = []
    seen: set[str] = set()
    for key in requested:
        if key in seen:
            continue
        seen.add(key)
        diff = by_key.get(key)
        if diff is None:
            failed.append(
                {
                    "asset_type": "",
                    "key": key,
                    "path": "",
                    "errors": [f"请求的资产不在远程清单中: {key}"],
                }
            )
            continue
        if diff.status in _SYNCABLE_STATUSES:
            selected.append(diff)
        else:
            skipped.append(
                {
                    "asset_type": diff.asset_type,
                    "key": diff.key,
                    "reason": f"已是本地最新版本（{diff.status}）",
                }
            )
    return selected, skipped, failed


async def sync_upstream_updates(
    user_id: str,
    db: AsyncSession,
    *,
    targets: str | list[str] = "all",
    client: httpx.AsyncClient | None = None,
    base_url: str | None = None,
    base_dir: Path | None = None,
    override_dir: Path | None = None,
) -> dict[str, Any]:
    """增量同步上游资产到运行时覆盖目录（逐项隔离、校验通过才原子落盘）。"""

    source_url = _resolved_source_url(base_url)
    base, override = _resolve_dirs(base_dir, override_dir)

    async with _client_ctx(client) as http:
        _manifest, diffs = await _load_diffs(
            http, source_url, base, override
        )
        selected, skipped, failed = _select_targets(diffs, targets)

        updated: list[dict[str, Any]] = []
        for diff in selected:
            outcome, entry = await _sync_one(
                http, source_url, override, diff
            )
            if outcome == "updated":
                updated.append(entry)
            else:
                failed.append(entry)

    cache_invalidated = bool(updated)
    if cache_invalidated:
        invalidate_lexicon_caches()

    return {
        "source_url": source_url,
        "updated": updated,
        "skipped": skipped,
        "failed": failed,
        "cache_invalidated": cache_invalidated,
    }
