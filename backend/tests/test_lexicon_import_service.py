"""Task 5：宿主层输入法词库导入服务单测。

覆盖跨用户 ``import_token`` 隔离、TTL 过期、分桶分页、勾选合流、
单用户预览上限、多格式解析与一次性 AI 补全缺失 ``note``。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import json
import os
import struct
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.core.errors import ApiError
from app.database import Base
from app.models.lexicon import Lexicon, LexiconTerm
from app.services import lexicon_import_service
from app.services.lexicon_import_service import (
    clear_import_preview_cache,
    commit_import_preview,
    create_import_preview,
    enrich_missing_notes,
    query_import_preview,
)
from cfl.ac_automaton import normalize_text_1to1


@asynccontextmanager
async def _db(tmp_path: Path, name: str = "lexicon_import_service.db"):
    """独立临时 SQLite 库与会话，退出时释放引擎。"""

    db_path = tmp_path / name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


def _make_scel_bytes(words: list[str], title: str = "测试词库") -> bytes:
    """构造一个结构合法的最小 Sogou ``.scel`` 载荷。"""

    buf = bytearray(b"\x40\x15\x00\x00" + b"\x00" + b"CS\x01")
    buf.extend(b"\x00" * (0x130 - len(buf)))

    title_bytes = title.encode("utf-16-le")
    title_field = title_bytes.ljust(0x338 - 0x130, b"\x00")[: 0x338 - 0x130]
    buf.extend(title_field)
    assert len(buf) == 0x338

    buf.extend(b"\x00" * (0x1540 - len(buf)))

    pinyin = "jian".encode("utf-16-le")
    buf.extend(struct.pack("<I", 1))  # pinyin_count
    buf.extend(struct.pack("<HH", 0, len(pinyin)) + pinyin)

    group = struct.pack("<HH", len(words), 0)  # same_count, py_idx_bytes
    for word in words:
        word_bytes = word.encode("utf-16-le")
        group += struct.pack("<H", len(word_bytes)) + word_bytes
        group += struct.pack("<H", 0)  # extension length
    buf.extend(group)
    return bytes(buf)


# ---------------------------------------------------------------------------
# 1. 分页、勾选合流与跨用户隔离（Review Focus #3）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_import_preview_pagination_selection_and_user_isolation(tmp_path):
    clear_import_preview_cache()
    override = tmp_path / "no_override"

    async with _db(tmp_path) as db:
        content = "灵气\n时候\n剑意\n测试新词A\n测试新词B\n".encode("utf-8")

        preview = await create_import_preview(
            "u1",
            "sample.txt",
            content,
            target_lexicon_key="lexicon:xianxia",
            db=db,
            override_dir=override,
        )
        token = preview["import_token"]

        assert preview["counts"]["common_flagged"] >= 1
        assert preview["counts"]["duplicates"] >= 1

        # 跨用户访问与提交都必须按「不存在」处理，绝不泄漏词条。
        with pytest.raises(ApiError) as query_exc:
            query_import_preview("u2", token)
        assert query_exc.value.status == 404
        assert query_exc.value.code == "not_found.lexicon_import_token"

        with pytest.raises(ApiError) as commit_exc:
            await commit_import_preview(
                "u2",
                "lexicon:xianxia",
                token,
                db=db,
                override_dir=override,
            )
        assert commit_exc.value.status == 404
        assert commit_exc.value.code == "not_found.lexicon_import_token"

        # 前缀优先 + 分页。
        page = query_import_preview(
            "u1", token, bucket="kept", q="测试", page=1, page_size=1
        )
        assert page["total"] == 2
        assert len(page["items"]) == 1

        result = await commit_import_preview(
            "u1",
            "lexicon:xianxia",
            token,
            include_terms=["时候"],
            exclude_terms=["测试新词B"],
            db=db,
            override_dir=override,
        )
        assert result["added_count"] == 3

        lexicon = (
            await db.execute(
                select(Lexicon).where(
                    Lexicon.user_id == "u1",
                    Lexicon.lexicon_key == "lexicon:xianxia",
                )
            )
        ).scalar_one()
        terms = (
            await db.execute(
                select(LexiconTerm).where(
                    LexiconTerm.lexicon_id == lexicon.id
                )
            )
        ).scalars().all()
        term_set = {term.term for term in terms}
        assert {"剑意", "测试新词A", "时候"} <= term_set
        assert "测试新词B" not in term_set

        # token 提交成功后即被消费。
        with pytest.raises(ApiError) as consumed_exc:
            await commit_import_preview(
                "u1",
                "lexicon:xianxia",
                token,
                db=db,
                override_dir=override,
            )
        assert consumed_exc.value.status == 404


# ---------------------------------------------------------------------------
# 2. TTL 过期返回 410（Review Focus #3）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_import_preview_token_expiry_returns_410(tmp_path, monkeypatch):
    clear_import_preview_cache()
    override = tmp_path / "no_override"
    clock = {"now": 1000.0}
    monkeypatch.setattr(lexicon_import_service, "_now", lambda: clock["now"])

    async with _db(tmp_path) as db:
        content = "测试词甲\n测试词乙\n".encode("utf-8")

        preview = await create_import_preview(
            "u1", "sample.txt", content, db=db, override_dir=override
        )
        token = preview["import_token"]

        clock["now"] += 901
        with pytest.raises(ApiError) as query_exc:
            query_import_preview("u1", token)
        assert query_exc.value.status == 410
        assert query_exc.value.code == "not_found.lexicon_import_token"

        # 重新创建一份预览，验证 commit 路径同样返回 410。
        second = await create_import_preview(
            "u1", "sample.txt", content, db=db, override_dir=override
        )
        second_token = second["import_token"]

        clock["now"] += 901
        with pytest.raises(ApiError) as commit_exc:
            await commit_import_preview(
                "u1",
                "lexicon:xianxia",
                second_token,
                db=db,
                override_dir=override,
            )
        assert commit_exc.value.status == 410
        assert commit_exc.value.code == "not_found.lexicon_import_token"


# ---------------------------------------------------------------------------
# 3. 多格式解析 + 单用户预览上限
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_import_supports_rime_csv_json_and_scel_and_user_cap(tmp_path):
    clear_import_preview_cache()
    override = tmp_path / "no_override"
    tokens: list[str] = []

    async with _db(tmp_path) as db:
        rime_text = (
            "---\n"
            "name: demo\n"
            "version: '1'\n"
            "...\n"
            "测试词甲\ttest ci\n"
            "测试词乙\n"
        )
        rime = await create_import_preview(
            "u1",
            "demo.dict.yaml",
            rime_text.encode("utf-8"),
            db=db,
            override_dir=override,
        )
        assert rime["total_raw"] == 2
        tokens.append(rime["import_token"])

        csv_text = "term,category\n测试词丙,人物\n"
        csv_preview = await create_import_preview(
            "u1",
            "demo.csv",
            csv_text.encode("utf-8"),
            db=db,
            override_dir=override,
        )
        assert csv_preview["total_raw"] == 1
        tokens.append(csv_preview["import_token"])

        json_text = json.dumps(
            [{"term": "测试词丁", "category": "地点"}], ensure_ascii=False
        )
        json_preview = await create_import_preview(
            "u1",
            "demo.json",
            json_text.encode("utf-8"),
            db=db,
            override_dir=override,
        )
        assert json_preview["total_raw"] == 1
        tokens.append(json_preview["import_token"])

        scel_preview = await create_import_preview(
            "u1",
            "demo.scel",
            _make_scel_bytes(["测试词戊"]),
            db=db,
            override_dir=override,
        )
        assert scel_preview["total_raw"] == 1
        tokens.append(scel_preview["import_token"])

        # 再创建两份，第 6 份时最旧一份被驱逐。
        for index in range(2):
            extra = await create_import_preview(
                "u1",
                f"extra_{index}.txt",
                f"扩展词{index}号\n".encode("utf-8"),
                db=db,
                override_dir=override,
            )
            tokens.append(extra["import_token"])

        assert len(tokens) == 6
        with pytest.raises(ApiError) as evicted_exc:
            query_import_preview("u1", tokens[0])
        assert evicted_exc.value.status == 404

        # 其余仍可用。
        survivor = query_import_preview("u1", tokens[1])
        assert survivor["import_token"] == tokens[1]


# ---------------------------------------------------------------------------
# 4. 一次性 AI 补全缺失 note
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_enrich_missing_notes_batches_and_persists(tmp_path):
    clear_import_preview_cache()
    override = tmp_path / "no_override"

    class FakeAI:
        async def generate_text(self, **kwargs):
            payload = {
                "测试词一": "建议一",
                "测试词二": "建议二",
                "测试词三": "不应覆盖",
                "停用词": "不应写入",
            }
            body = json.dumps(payload, ensure_ascii=False)
            return {"content": f"```json\n{body}\n```"}

    async with _db(tmp_path) as db:
        lexicon = Lexicon(
            user_id="u1",
            lexicon_key="custom:demo",
            lexicon_type="domain",
            name="演示词库",
            description="",
            exemptions=[],
            term_count=0,
            content_hash="",
            is_active=True,
        )
        db.add(lexicon)
        await db.flush()

        raw_terms = [
            ("测试词一", "", True),
            ("测试词二", "", True),
            ("测试词三", "已有注释", True),
            ("停用词", "", False),
        ]
        db.add_all(
            [
                LexiconTerm(
                    lexicon_id=lexicon.id,
                    term=term,
                    term_norm=normalize_text_1to1(term),
                    match_mode="literal",
                    category="",
                    min_occurrences=1,
                    note=note,
                    exemptions=[],
                    enabled=enabled,
                )
                for term, note, enabled in raw_terms
            ]
        )
        await db.commit()

        result = await enrich_missing_notes(
            "u1",
            "custom:demo",
            db,
            FakeAI(),
            override_dir=override,
        )

        assert result["processed_count"] == 2
        assert result["updated_count"] == 2
        assert result["skipped_count"] == 0
        assert result["failed_batches"] == 0

        rows = (
            await db.execute(
                select(LexiconTerm).where(
                    LexiconTerm.lexicon_id == lexicon.id
                )
            )
        ).scalars().all()
        notes = {row.term: row.note for row in rows}
        assert notes["测试词一"] == "建议一"
        assert notes["测试词二"] == "建议二"
        assert notes["测试词三"] == "已有注释"
        assert notes["停用词"] == ""
