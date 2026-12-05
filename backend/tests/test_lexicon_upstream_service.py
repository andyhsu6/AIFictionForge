"""Task 4：异步上游词库热更新服务单测。

全部使用 ``httpx.MockTransport``，不发真实网络请求；测试数据均为中性占位
（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.core.errors import ApiError
from app.database import Base
from app.models.lexicon import Lexicon
from app.models.project import Project  # noqa: F401  # 保证完整模型链可建表
from app.services.constraint_checker import DEFAULT_LEXICON_ROOT
from app.services.lexicon_upstream_service import (
    check_upstream_updates,
    sync_upstream_updates,
)
from cfl.manifest import sha256_file

BASE_URL = "https://upstream.test"
USER_ID = "user-upstream-task4"
ERROR_CODE = "validation.lexicon_upstream_invalid"


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _db(tmp_path: Path):
    """独立临时 SQLite 库与会话，退出时释放引擎。"""

    db_path = tmp_path / "lexicon_upstream.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lexicon_bytes(
    key: str,
    version: str,
    terms: list[str],
    *,
    lexicon_type: str = "domain",
    name: str = "占位词库",
) -> bytes:
    document = {
        "schema_version": "1.0",
        "version": version,
        "lexicon_key": key,
        "lexicon_type": lexicon_type,
        "name": name,
        "description": "",
        "exemptions": [],
        "entries": [
            {
                "term": term,
                "match_mode": "literal",
                "category": "",
                "min_occurrences": 1,
                "note": "",
                "exemptions": [],
                "enabled": True,
            }
            for term in terms
        ],
    }
    return json.dumps(document, ensure_ascii=False, sort_keys=True).encode(
        "utf-8"
    )


def _entry(
    path: str,
    version: str,
    sha256: str,
    *,
    lexicon_type: str = "domain",
) -> dict:
    return {
        "path": path,
        "version": version,
        "lexicon_type": lexicon_type,
        "name": "占位",
        "term_count": 1,
        "sha256": sha256,
    }


def _manifest(lexicons: dict[str, dict]) -> dict:
    return {
        "schema_version": "1.0",
        "package_version": "1.2.0",
        "generated_at": "2026-12-05T00:00:00Z",
        "lexicons": lexicons,
        "rules": {},
        "common": {},
    }


def _handler(manifest_payload: dict, assets: dict[str, bytes]):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/manifest.json":
            return httpx.Response(200, json=manifest_payload)
        body = assets.get(request.url.path)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=body)

    return handle


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )


def _all_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return [path for path in directory.rglob("*") if path.is_file()]


# ---------------------------------------------------------------------------
# 用例 1：路径穿越清单 Fail-Closed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_upstream_rejects_traversal_manifest_fail_closed(tmp_path):
    override_dir = tmp_path / "override"
    base_dir = tmp_path / "base"
    base_dir.mkdir()

    manifest = _manifest(
        {
            "lexicon:evil": _entry(
                "../evil.json", "1.0.0", _sha256(b"evil")
            )
        }
    )
    handler = _handler(manifest, {})

    async with _db(tmp_path) as db, _client(handler) as client:
        with pytest.raises(ApiError) as check_exc:
            await check_upstream_updates(
                USER_ID,
                db,
                client=client,
                base_url=BASE_URL,
                base_dir=base_dir,
                override_dir=override_dir,
            )
        assert check_exc.value.code == ERROR_CODE
        assert check_exc.value.status == 400

        with pytest.raises(ApiError) as sync_exc:
            await sync_upstream_updates(
                USER_ID,
                db,
                targets="all",
                client=client,
                base_url=BASE_URL,
                base_dir=base_dir,
                override_dir=override_dir,
            )
        assert sync_exc.value.code == ERROR_CODE
        assert sync_exc.value.status == 400

    assert _all_files(override_dir) == []
    assert not (tmp_path / "evil.json").exists()


# ---------------------------------------------------------------------------
# 用例 2：合法资产原子落盘 + 坏资产隔离
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_upstream_sync_atomic_valid_and_isolates_bad_asset(tmp_path):
    override_dir = tmp_path / "override"

    xianxia_bytes = _lexicon_bytes(
        "lexicon:xianxia", "1.2.0", ["灵气复苏", "新词条甲"]
    )
    wuxia_broken = b"{ this is not valid json"
    manifest = _manifest(
        {
            "lexicon:xianxia": _entry(
                "lexicons/xianxia.json", "1.2.0", _sha256(xianxia_bytes)
            ),
            "lexicon:wuxia": _entry(
                "lexicons/wuxia.json", "1.2.0", _sha256(wuxia_broken)
            ),
        }
    )
    handler = _handler(
        manifest,
        {
            "/lexicons/xianxia.json": xianxia_bytes,
            "/lexicons/wuxia.json": wuxia_broken,
        },
    )

    base_xianxia = DEFAULT_LEXICON_ROOT / "lexicons" / "xianxia.json"
    base_xianxia_before = sha256_file(base_xianxia)

    async with _db(tmp_path) as db, _client(handler) as client:
        db.add(
            Lexicon(
                user_id=USER_ID,
                lexicon_key="lexicon:xianxia",
                lexicon_type="domain",
                name="用户自定义",
                description="用户自定义副本",
                exemptions=[],
                term_count=1,
                content_hash="user-hash",
                is_active=True,
            )
        )
        await db.flush()

        result = await sync_upstream_updates(
            USER_ID,
            db,
            targets="all",
            client=client,
            base_url=BASE_URL,
            base_dir=DEFAULT_LEXICON_ROOT,
            override_dir=override_dir,
        )

        updated_keys = {item["key"] for item in result["updated"]}
        failed_keys = {item["key"] for item in result["failed"]}
        assert updated_keys == {"lexicon:xianxia"}
        assert failed_keys == {"lexicon:wuxia"}

        target = override_dir / "lexicons" / "xianxia.json"
        assert target.is_file()
        assert target.read_bytes() == xianxia_bytes
        assert (
            json.loads(target.read_text(encoding="utf-8"))["version"]
            == "1.2.0"
        )
        assert not (override_dir / "lexicons" / "wuxia.json").exists()
        assert list(override_dir.rglob("*.tmp")) == []
        assert result["cache_invalidated"] is True

        row = (
            await db.execute(
                select(Lexicon).where(
                    Lexicon.user_id == USER_ID,
                    Lexicon.lexicon_key == "lexicon:xianxia",
                )
            )
        ).scalar_one()
        assert row.description == "用户自定义副本"
        assert row.content_hash == "user-hash"
        assert row.name == "用户自定义"

    # 只读内置快照未被改动。
    assert sha256_file(base_xianxia) == base_xianxia_before


# ---------------------------------------------------------------------------
# 用例 3：用户覆盖标注 + 选择性目标同步
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_upstream_check_marks_user_customized_and_selective_target_sync(
    tmp_path,
):
    override_dir = tmp_path / "override"

    xianxia_bytes = _lexicon_bytes(
        "lexicon:xianxia", "1.2.0", ["灵气复苏"]
    )
    wuxia_bytes = _lexicon_bytes(
        "lexicon:wuxia", "1.2.0", ["刀光剑影"]
    )
    gamelit_path = DEFAULT_LEXICON_ROOT / "lexicons" / "gamelit.json"
    manifest = _manifest(
        {
            "lexicon:xianxia": _entry(
                "lexicons/xianxia.json", "1.2.0", _sha256(xianxia_bytes)
            ),
            "lexicon:wuxia": _entry(
                "lexicons/wuxia.json", "1.2.0", _sha256(wuxia_bytes)
            ),
            # gamelit 的远程 sha 与本地一致 ⇒ up_to_date。
            "lexicon:gamelit": _entry(
                "lexicons/gamelit.json",
                "1.0.0",
                sha256_file(gamelit_path),
            ),
        }
    )
    handler = _handler(
        manifest,
        {
            "/lexicons/xianxia.json": xianxia_bytes,
            "/lexicons/wuxia.json": wuxia_bytes,
        },
    )

    async with _db(tmp_path) as db, _client(handler) as client:
        db.add(
            Lexicon(
                user_id=USER_ID,
                lexicon_key="lexicon:xianxia",
                lexicon_type="domain",
                name="用户自定义",
                description="自定义副本",
                exemptions=[],
                term_count=1,
                content_hash="user-hash",
                is_active=True,
            )
        )
        await db.flush()

        snapshot = await check_upstream_updates(
            USER_ID,
            db,
            client=client,
            base_url=BASE_URL,
            base_dir=DEFAULT_LEXICON_ROOT,
            override_dir=override_dir,
        )
        by_key = {item["key"]: item for item in snapshot["items"]}
        assert by_key["lexicon:xianxia"]["status"] == "update_available"
        assert by_key["lexicon:xianxia"]["user_customized"] is True
        assert by_key["lexicon:wuxia"]["status"] == "update_available"
        assert by_key["lexicon:wuxia"]["user_customized"] is False
        assert by_key["lexicon:gamelit"]["status"] == "up_to_date"
        assert snapshot["summary"] == {
            "total": 3,
            "up_to_date": 1,
            "update_available": 2,
            "new": 0,
        }

        result = await sync_upstream_updates(
            USER_ID,
            db,
            targets=["lexicon:xianxia"],
            client=client,
            base_url=BASE_URL,
            base_dir=DEFAULT_LEXICON_ROOT,
            override_dir=override_dir,
        )
        assert [item["key"] for item in result["updated"]] == [
            "lexicon:xianxia"
        ]
        assert result["failed"] == []
        assert result["skipped"] == []
        assert (override_dir / "lexicons" / "xianxia.json").is_file()
        # 未选中的可更新项不应被写入。
        assert not (override_dir / "lexicons" / "wuxia.json").exists()

        skipped_result = await sync_upstream_updates(
            USER_ID,
            db,
            targets=["lexicon:gamelit"],
            client=client,
            base_url=BASE_URL,
            base_dir=DEFAULT_LEXICON_ROOT,
            override_dir=override_dir,
        )
        assert skipped_result["updated"] == []
        assert [item["key"] for item in skipped_result["skipped"]] == [
            "lexicon:gamelit"
        ]
        assert skipped_result["cache_invalidated"] is False
        assert not (override_dir / "lexicons" / "gamelit.json").exists()


# ---------------------------------------------------------------------------
# 用例 4：上游网络错误 → ApiError 502
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_upstream_network_error_raises_api_error(tmp_path):
    override_dir = tmp_path / "override"

    async with _db(tmp_path) as db:

        def http_500(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="boom")

        async with _client(http_500) as client:
            with pytest.raises(ApiError) as exc:
                await check_upstream_updates(
                    USER_ID,
                    db,
                    client=client,
                    base_url=BASE_URL,
                    base_dir=DEFAULT_LEXICON_ROOT,
                    override_dir=override_dir,
                )
            assert exc.value.code == ERROR_CODE
            assert exc.value.status == 502

        def connection_error(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        async with _client(connection_error) as client:
            with pytest.raises(ApiError) as exc:
                await check_upstream_updates(
                    USER_ID,
                    db,
                    client=client,
                    base_url=BASE_URL,
                    base_dir=DEFAULT_LEXICON_ROOT,
                    override_dir=override_dir,
                )
            assert exc.value.code == ERROR_CODE
            assert exc.value.status == 502

        def malformed_json(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not-json")

        async with _client(malformed_json) as client:
            with pytest.raises(ApiError) as exc:
                await check_upstream_updates(
                    USER_ID,
                    db,
                    client=client,
                    base_url=BASE_URL,
                    base_dir=DEFAULT_LEXICON_ROOT,
                    override_dir=override_dir,
                )
            assert exc.value.code == ERROR_CODE
            assert exc.value.status == 502

    assert _all_files(override_dir) == []
