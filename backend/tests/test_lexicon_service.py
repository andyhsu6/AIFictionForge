"""Task 3：词库核心薄适配服务单测。

覆盖四层合并、损坏覆盖回退、CoW/零孤儿重置、单向 DAG 校验、
``custom:*`` 到 ``cfl`` 的透明桥接、前缀优先分页检索与 20k 词性能基准。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.database import Base
from app.models.lexicon import (
    Lexicon,
    LexiconBanRule,
    LexiconTerm,
    ProjectLexiconConfig,
)
from app.models.project import Project
from app.services.lexicon_service import (
    build_user_registry,
    compute_lexicon_content_hash,
    ensure_user_lexicon_cow,
    ensure_user_rule_cow,
    from_cfl_lexicon_key,
    get_base_asset_sources,
    invalidate_lexicon_caches,
    load_base_registry,
    load_effective_script_maps,
    load_effective_segmenter,
    reset_user_lexicon,
    reset_user_rule,
    resolve_project_scanner,
    scan_project_chapters,
    search_lexicon_terms,
    to_cfl_lexicon_key,
    validate_ban_rule_dag,
    validate_custom_lexicon_key,
    validate_custom_rule_key,
)
from app.services.constraint_checker import DEFAULT_BOUNDARY_DICT_PATH
from cfl.ac_automaton import normalize_text_1to1
from cfl.models import LexiconEntry
from cfl.resolver import load_lexicon_file

BACKEND_DIR = Path(__file__).resolve().parents[1]
BASE_LEXICON_DIR = BACKEND_DIR / "app" / "data" / "lexicons"


def _xianxia_snapshot_term_count() -> int:
    """读取内置快照中 ``lexicon:xianxia`` 的实际词条数（避免上游扩词脆断）。"""

    pack = load_lexicon_file(BASE_LEXICON_DIR / "lexicons" / "xianxia.json")
    count = len(pack.entries)
    assert count >= 122
    return count

USER_ID = "user-lexicon-service"
PROJECT_ID = "proj-lexicon-service"


@asynccontextmanager
async def _db(tmp_path: Path, name: str = "lexicon_service.db"):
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


async def _count(db, model, *conditions) -> int:
    return (
        await db.execute(
            select(func.count()).select_from(model).where(*conditions)
        )
    ).scalar_one()


# ---------------------------------------------------------------------------
# 1. CoW + 零孤儿重置 + 缓存失效
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cow_edit_reset_zero_orphans_and_cache_invalidation(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"

    async with _db(tmp_path) as db:
        project = Project(
            id=PROJECT_ID, user_id=USER_ID, title="占位项目", genre="都市"
        )
        db.add(project)
        await db.commit()

        lexicon = await ensure_user_lexicon_cow(
            USER_ID,
            "lexicon:xianxia",
            db,
            override_dir=empty_override,
        )
        await db.commit()
        assert lexicon.term_count == _xianxia_snapshot_term_count()
        assert lexicon.content_hash

        # 追加新词后重新解析，必须命中新词（带内容哈希的缓存键需失效）。
        custom_term = "占位独有剑诀"
        db.add(
            LexiconTerm(
                lexicon_id=lexicon.id,
                term=custom_term,
                term_norm=normalize_text_1to1(custom_term),
            )
        )
        await db.commit()

        scanner, _script_mode, _meta = await resolve_project_scanner(
            USER_ID, project, db, override_dir=empty_override
        )
        assert any(
            hit.term == custom_term for hit in scanner.scan_text(custom_term).hits
        )

        # 重置后必须零孤儿、零词库残留。
        assert (
            await reset_user_lexicon(USER_ID, "lexicon:xianxia", db) is True
        )
        assert (
            await _count(
                db, LexiconTerm, LexiconTerm.lexicon_id == lexicon.id
            )
            == 0
        )
        assert await _count(db, Lexicon, Lexicon.id == lexicon.id) == 0

        # 缓存已失效：回退到内置快照词条集，不再命中新词。
        scanner2, _script_mode2, _meta2 = await resolve_project_scanner(
            USER_ID, project, db, override_dir=empty_override
        )
        assert not any(
            hit.term == custom_term
            for hit in scanner2.scan_text(custom_term).hits
        )


# ---------------------------------------------------------------------------
# 2. 损坏覆盖文件安全回退 base_dir
# ---------------------------------------------------------------------------


def test_corrupt_override_file_falls_back_to_base(tmp_path):
    invalidate_lexicon_caches()
    override = tmp_path / "upstream"
    (override / "lexicons").mkdir(parents=True)
    (override / "lexicons" / "xianxia.json").write_text(
        "{ 这不是合法 JSON", encoding="utf-8"
    )

    registry, fingerprint = load_base_registry(override_dir=override)

    assert len(fingerprint) == 64
    assert "lexicon:xianxia" in registry.lexicons
    assert len(registry.lexicons["lexicon:xianxia"].entries) == (
        _xianxia_snapshot_term_count()
    )

    # 来源徽标仍标记为内置 system（未被损坏文件污染）。
    sources = get_base_asset_sources(override_dir=override)
    assert sources["lexicon:xianxia"] == "system"


# ---------------------------------------------------------------------------
# 3. 20k 词性能基准 + 混合题材差分
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_20k_terms_scan_under_20ms_and_mixed_genre_diff(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    user_id = "perf-user"
    project_id = "perf-project"

    total_terms = 20000
    async with _db(tmp_path, "perf.db") as db:
        project = Project(
            id=project_id,
            user_id=user_id,
            title="占位项目",
            genre="都市修仙",
        )
        db.add(project)

        big = Lexicon(
            user_id=user_id,
            lexicon_key="custom:big",
            lexicon_type="domain",
            name="性能占位词库",
            term_count=total_terms,
        )
        db.add(big)
        await db.flush()

        db.add_all(
            [
                LexiconTerm(
                    lexicon_id=big.id,
                    term=f"性能词{index:05d}",
                    term_norm=f"性能词{index:05d}",
                )
                for index in range(total_terms)
            ]
        )
        db.add(
            LexiconBanRule(
                user_id=user_id,
                rule_key="custom:rule_big",
                name="性能占位规则",
                match_genres=["都市修仙"],
                ban_refs=[
                    {"lexicon_key": "custom:big", "mode": "hard_ban"}
                ],
            )
        )
        await db.commit()

        scanner, _script_mode, meta = await resolve_project_scanner(
            user_id, project, db, override_dir=empty_override
        )
        assert "custom:rule_big" in meta["applied_rules"]

        # 自建 20k 词库确实参与扫描。
        assert any(
            hit.term == "性能词00042"
            for hit in scanner.scan_text("性能词00042").hits
        )

        chapter = ("春风拂过山岗，枝叶轻摇。" * 500)[:5000]
        scanner.scan_text(chapter)  # 预热
        samples = []
        for _ in range(5):
            start = time.perf_counter()
            scanner.scan_text(chapter)
            samples.append(time.perf_counter() - start)
        assert min(samples) < 0.020, f"扫描耗时超基准：{min(samples):.4f}s"

        # 混合题材「都市修仙」：放行现代 + 修仙，拦截科幻 + 玄幻。
        assert not scanner.scan_text("手机").hits
        assert not scanner.scan_text("灵气").hits
        assert scanner.scan_text("曲率驱动").hits
        assert scanner.scan_text("斗气").hits


# ---------------------------------------------------------------------------
# 4. custom:* 词库被 custom 规则引用（hard_ban / warning_only）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_custom_lexicon_referenced_by_custom_rule_and_warning_only(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    user_id = "custom-user"
    project_id = "custom-project"

    async with _db(tmp_path, "custom.db") as db:
        project = Project(
            id=project_id, user_id=user_id, title="占位项目", genre="宫斗"
        )
        db.add(project)

        court = Lexicon(
            user_id=user_id,
            lexicon_key="custom:court",
            lexicon_type="domain",
            name="宫斗占位词库",
            term_count=1,
        )
        db.add(court)
        await db.flush()
        db.add(
            LexiconTerm(
                lexicon_id=court.id,
                term="朝堂密语",
                term_norm=normalize_text_1to1("朝堂密语"),
            )
        )
        rule = LexiconBanRule(
            user_id=user_id,
            rule_key="custom:rule_court",
            name="宫斗占位规则",
            match_genres=["宫斗"],
            ban_refs=[{"lexicon_key": "custom:court", "mode": "hard_ban"}],
        )
        db.add(rule)
        await db.commit()

        scanner, _script_mode, meta = await resolve_project_scanner(
            user_id, project, db, override_dir=empty_override
        )
        # cfl 桥接后元信息必须还原为 custom:court。
        assert meta["effective_ban_refs"].get("custom:court") == "hard_ban"

        report = scanner.scan_text("朝堂密语")
        assert any(hit.term == "朝堂密语" for hit in report.hits)
        assert not any(hit.term == "朝堂密语" for hit in report.warnings)

        # 切换为 warning_only：只进 warnings，不进 hits。
        rule.ban_refs = [
            {"lexicon_key": "custom:court", "mode": "warning_only"}
        ]
        await db.commit()

        scanner2, _script_mode2, meta2 = await resolve_project_scanner(
            user_id, project, db, override_dir=empty_override
        )
        assert (
            meta2["effective_ban_refs"].get("custom:court") == "warning_only"
        )
        report2 = scanner2.scan_text("朝堂密语")
        assert any(hit.term == "朝堂密语" for hit in report2.warnings)
        assert not any(hit.term == "朝堂密语" for hit in report2.hits)


# ---------------------------------------------------------------------------
# 5. 单向 DAG 校验
# ---------------------------------------------------------------------------


def test_validate_ban_rule_dag_rejects_cycles_and_unknown_refs():
    known = {"lexicon:a", "lexicon:style_warnings", "custom:court"}
    domain = {"lexicon:a", "custom:court"}

    # 合法基线
    validate_ban_rule_dag(
        "custom:rule_x",
        [{"lexicon_key": "lexicon:a", "mode": "hard_ban"}],
        ["custom:court"],
        known,
        domain_lexicon_keys=domain,
    )

    # 引用规则键
    with pytest.raises(ValueError):
        validate_ban_rule_dag(
            "custom:rule_x", ["rule:other"], [], known, domain_lexicon_keys=domain
        )
    # 未知词库
    with pytest.raises(ValueError):
        validate_ban_rule_dag(
            "custom:rule_x",
            ["lexicon:unknown"],
            [],
            known,
            domain_lexicon_keys=domain,
        )
    # 非法 mode
    with pytest.raises(ValueError):
        validate_ban_rule_dag(
            "custom:rule_x",
            [{"lexicon_key": "lexicon:a", "mode": "soft_ban"}],
            [],
            known,
        )
    # 引用 warning 词库
    with pytest.raises(ValueError):
        validate_ban_rule_dag(
            "custom:rule_x",
            ["lexicon:style_warnings"],
            [],
            known,
            domain_lexicon_keys=domain,
        )
    # 自引用
    with pytest.raises(ValueError):
        validate_ban_rule_dag("custom:court", ["custom:court"], [], known)
    # 空键
    with pytest.raises(ValueError):
        validate_ban_rule_dag("custom:rule_x", [""], [], known)
    # allow_refs 引用规则键 / warning 词库
    with pytest.raises(ValueError):
        validate_ban_rule_dag("custom:rule_x", [], ["rule:other"], known)
    with pytest.raises(ValueError):
        validate_ban_rule_dag(
            "custom:rule_x",
            [],
            ["lexicon:style_warnings"],
            known,
            domain_lexicon_keys=domain,
        )


# ---------------------------------------------------------------------------
# 6. 前缀优先 + 包含回退 + 分页
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_search_lexicon_terms_prefix_first_and_pagination(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    user_id = "search-user"

    async with _db(tmp_path, "search.db") as db:
        lexicon = Lexicon(
            user_id=user_id,
            lexicon_key="custom:kpi",
            lexicon_type="domain",
            name="指标占位词库",
            term_count=7,
        )
        db.add(lexicon)
        await db.flush()
        rows = [
            ("KPI数据", "指标", True),
            ("ｋｐｉ值", "指标", True),
            ("KPI扩展一", "指标", True),
            ("KPI扩展二", "指标", True),
            ("关键KPI", "说明", True),
            ("旧KPI", "说明", False),
            ("其他", "说明", True),
        ]
        for term, category, enabled in rows:
            db.add(
                LexiconTerm(
                    lexicon_id=lexicon.id,
                    term=term,
                    term_norm=normalize_text_1to1(term),
                    category=category,
                    enabled=enabled,
                )
            )
        await db.commit()

        first = await search_lexicon_terms(
            user_id, "custom:kpi", db, q="KPI", page=1, page_size=3
        )
        assert first["total"] == 6
        assert first["page"] == 1
        assert first["page_size"] == 3
        assert set(first["categories"]) == {"指标", "说明"}
        assert all(
            item["term_norm"].startswith("kpi") for item in first["items"]
        )

        second = await search_lexicon_terms(
            user_id, "custom:kpi", db, q="KPI", page=2, page_size=3
        )
        assert second["total"] == 6
        combined_terms = [item["term"] for item in first["items"]] + [
            item["term"] for item in second["items"]
        ]
        assert len(combined_terms) == 6
        assert len(set(combined_terms)) == 6
        # 前缀结果必须全部排在包含回退结果之前。
        assert "关键KPI" in combined_terms
        contains_index = combined_terms.index("关键KPI")
        assert all(
        term.startswith(("KPI", "ｋｐｉ"))
        for term in combined_terms[:contains_index]
        )

        # 全角 q 与半角 q 规范化后等价。
        fullwidth = await search_lexicon_terms(
            user_id, "custom:kpi", db, q="ｋｐｉ", page=1, page_size=50
        )
        assert fullwidth["total"] == 6

        # 分类 + 启用状态过滤。
        filtered = await search_lexicon_terms(
            user_id,
            "custom:kpi",
            db,
            q="KPI",
            category="说明",
            enabled=True,
            page=1,
            page_size=50,
        )
        assert filtered["total"] == 1
        assert filtered["items"][0]["term"] == "关键KPI"

        category_only = await search_lexicon_terms(
            user_id, "custom:kpi", db, category="指标", page=1, page_size=50
        )
        assert category_only["total"] == 4

    # 未物化内置词库：内存前缀优先 + 分页。
    async with _db(tmp_path, "builtin.db") as db:
        builtin = await search_lexicon_terms(
            "nobody",
            "lexicon:xianxia",
            db,
            q="灵",
            page=1,
            page_size=5,
            override_dir=empty_override,
        )
        assert builtin["total"] > 5
        assert builtin["page"] == 1
        assert all(
            item["id"].startswith("builtin:lexicon:xianxia:")
            for item in builtin["items"]
        )
        assert builtin["items"][0]["term_norm"].startswith("灵")

        builtin_page2 = await search_lexicon_terms(
            "nobody",
            "lexicon:xianxia",
            db,
            q="灵",
            page=2,
            page_size=5,
            override_dir=empty_override,
        )
        ids_page1 = {item["id"] for item in builtin["items"]}
        ids_page2 = {item["id"] for item in builtin_page2["items"]}
        assert not (ids_page1 & ids_page2)
        assert builtin_page2["total"] == builtin["total"]

        categorized = await search_lexicon_terms(
            "nobody",
            "lexicon:xianxia",
            db,
            category="灵气境界",
            page=1,
            page_size=50,
            override_dir=empty_override,
        )
        assert categorized["total"] > 0
        assert all(
            item["category"] == "灵气境界" for item in categorized["items"]
        )


# ---------------------------------------------------------------------------
# 辅助契约：键映射 / 内容哈希 / 自定义键校验 / 基础资产来源
# ---------------------------------------------------------------------------


def test_key_mapping_hash_and_custom_key_validation(tmp_path):
    empty_override = tmp_path / "no_override"
    assert to_cfl_lexicon_key("custom:court") == "lexicon:__custom__:court"
    assert from_cfl_lexicon_key("lexicon:__custom__:court") == "custom:court"
    assert to_cfl_lexicon_key("lexicon:xianxia") == "lexicon:xianxia"
    assert from_cfl_lexicon_key("lexicon:xianxia") == "lexicon:xianxia"

    entries = [LexiconEntry(term="乙"), LexiconEntry(term="甲")]
    first = compute_lexicon_content_hash(entries, name="占位", is_active=True)
    second = compute_lexicon_content_hash(
        list(reversed(entries)), name="占位", is_active=True
    )
    assert len(first) == 64
    assert first == second

    validate_custom_lexicon_key("custom:court")
    validate_custom_rule_key("custom:rule_court")
    for bad in ("rule:court", "custom:", "custom:Has Space", "custom:a/b"):
        with pytest.raises(ValueError):
            validate_custom_lexicon_key(bad)

    sources = get_base_asset_sources(
        override_dir=empty_override, base_dir=BASE_LEXICON_DIR
    )
    assert sources["lexicon:xianxia"] == "system"
    assert sources["rule:xianxia"] == "system"

    maps, fingerprint = load_effective_script_maps(
        base_dir=BASE_LEXICON_DIR, override_dir=empty_override
    )
    assert maps.strict_pairs
    assert len(fingerprint) in (7, 64)  # "default" 或 sha256


# ---------------------------------------------------------------------------
# 7. DB 脏规则 / 项目配置输入消毒（Review MAJOR #1）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_dirty_db_rule_and_project_config_are_sanitized(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    user_id = "dirty-user"
    project_id = "dirty-project"

    async with _db(tmp_path, "dirty.db") as db:
        project = Project(
            id=project_id,
            user_id=user_id,
            title="占位项目",
            genre="测试题材",
        )
        db.add(project)
        # 脏规则：引用 warning 词库、非法 mode、未知词库与规则键。
        db.add(
            LexiconBanRule(
                user_id=user_id,
                rule_key="custom:dirty_rule",
                name="脏占位规则",
                match_genres=["测试题材"],
                ban_refs=[
                    {"lexicon_key": "lexicon:style_warnings", "mode": "hard_ban"},
                    {"lexicon_key": "lexicon:xianxia", "mode": "soft_ban"},
                    {"lexicon_key": "lexicon:does_not_exist", "mode": "hard_ban"},
                ],
                allow_refs=[
                    "lexicon:style_warnings",
                    "rule:other",
                    "lexicon:does_not_exist",
                ],
                extra_terms=[
                    {"term": ""},
                    123,
                    None,
                    {"term": "规则额外禁词"},
                ],
            )
        )
        db.add(
            ProjectLexiconConfig(
                project_id=project_id,
                extra_ban_refs=[
                    {
                        "lexicon_key": "lexicon:style_warnings",
                        "mode": "warning_only",
                    },
                    {"lexicon_key": "lexicon:xianxia", "mode": "soft_ban"},
                    {"lexicon_key": "lexicon:does_not_exist", "mode": "hard_ban"},
                ],
                extra_forbidden_terms=[
                    "",
                    123,
                    None,
                    {"term": ""},
                    {"term": "   "},
                    {"term": "保留禁词", "match_mode": "bogus"},
                    {"term": "合法禁词", "min_occurrences": 0},
                    "有效禁词",
                    {"term": "正常禁词"},
                ],
                exempt_terms=["", 123, "   ", "豁免词"],
            )
        )
        await db.commit()

        # 脏输入绝不炸 ValueError。
        scanner, _script_mode, meta = await resolve_project_scanner(
            user_id, project, db, override_dir=empty_override
        )

        # 规则本身保留但所有非法引用被剔除。
        assert "custom:dirty_rule" in meta["applied_rules"]
        assert meta["effective_ban_refs"] == {}

        hits = {
            hit.term
            for hit in scanner.scan_text(
                "有效禁词 正常禁词 保留禁词 合法禁词 规则额外禁词"
            ).hits
        }
        assert "有效禁词" in hits
        assert "正常禁词" in hits
        assert "规则额外禁词" in hits
        assert "保留禁词" not in hits
        assert "合法禁词" not in hits


# ---------------------------------------------------------------------------
# 8. reset 事务边界：不静默提交无关改动（Review MAJOR #2）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reset_does_not_commit_unrelated_changes(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    user_id = "tx-user"

    async with _db(tmp_path, "tx.db") as db:
        lexicon = await ensure_user_lexicon_cow(
            user_id, "lexicon:xianxia", db, override_dir=empty_override
        )
        await db.commit()
        lexicon_id = lexicon.id

        # 同一会话内制造一个未提交的无关改动。
        db.add(
            Lexicon(
                user_id=user_id,
                lexicon_key="custom:pending",
                name="未提交占位词库",
            )
        )
        await db.flush()

        assert (
            await reset_user_lexicon(
                user_id, "lexicon:xianxia", db, commit=False
            )
            is True
        )
        # 同会话内可见未提交的删除。
        assert await _count(db, Lexicon, Lexicon.id == lexicon_id) == 0

        # 回滚：删除被撤销，未提交的无关行也一并丢弃 → 证明 reset 未提交。
        await db.rollback()
        assert await _count(db, Lexicon, Lexicon.id == lexicon_id) == 1
        assert (
            await _count(
                db, Lexicon, Lexicon.lexicon_key == "custom:pending"
            )
            == 0
        )

        # 显式 commit=True 才真正落库。
        assert (
            await reset_user_lexicon(
                user_id, "lexicon:xianxia", db, commit=True
            )
            is True
        )
        assert await _count(db, Lexicon, Lexicon.id == lexicon_id) == 0


# ---------------------------------------------------------------------------
# 9. CoW 冲突优先级与告警（Review MAJOR #3）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cow_conflict_priority_and_warning(tmp_path, caplog):
    invalidate_lexicon_caches()
    base = tmp_path / "base"
    (base / "lexicons").mkdir(parents=True)
    pack = {
        "schema_version": "1.0",
        "version": "1.0.0",
        "lexicon_key": "lexicon:dup",
        "lexicon_type": "domain",
        "name": "冲突占位词库",
        "entries": [
            # regex 优先于 literal
            {
                "term": "冲突词",
                "match_mode": "literal",
                "min_occurrences": 5,
                "enabled": True,
            },
            {
                "term": "冲突词",
                "match_mode": "regex",
                "min_occurrences": 9,
                "enabled": False,
            },
            # 同 mode 下 min_occurrences 更小优先
            {
                "term": "计数词",
                "match_mode": "literal",
                "min_occurrences": 5,
                "enabled": True,
            },
            {
                "term": "计数词",
                "match_mode": "literal",
                "min_occurrences": 2,
                "enabled": True,
            },
            # 同 mode 下启用优先
            {
                "term": "启用词",
                "match_mode": "literal",
                "min_occurrences": 1,
                "enabled": False,
            },
            {
                "term": "启用词",
                "match_mode": "literal",
                "min_occurrences": 9,
                "enabled": True,
            },
        ],
    }
    (base / "lexicons" / "dup.json").write_text(
        json.dumps(pack, ensure_ascii=False), encoding="utf-8"
    )

    async with _db(tmp_path, "dup.db") as db:
        with caplog.at_level(logging.WARNING):
            lexicon = await ensure_user_lexicon_cow(
                "dup-user",
                "lexicon:dup",
                db,
                base_dir=base,
                override_dir=tmp_path / "no_override",
            )
        await db.commit()

        rows = (
            await db.execute(
                select(LexiconTerm).where(
                    LexiconTerm.lexicon_id == lexicon.id
                )
            )
        ).scalars().all()
        assert len(rows) == 3
        by_norm = {row.term_norm: row for row in rows}
        assert by_norm["冲突词"].match_mode == "regex"
        assert by_norm["计数词"].min_occurrences == 2
        assert by_norm["启用词"].enabled is True
        assert lexicon.term_count == 3

    assert any(
        "term_norm 冲突" in record.getMessage() for record in caplog.records
    )


# ---------------------------------------------------------------------------
# 10. ensure_user_rule_cow + reset_user_rule（含 custom:* 引用往返）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_rule_cow_and_reset_with_custom_roundtrip(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    user_id = "rule-user"

    async with _db(tmp_path, "rule.db") as db:
        db_rule = await ensure_user_rule_cow(
            user_id, "rule:xianxia", db, override_dir=empty_override
        )
        await db.commit()
        assert db_rule.rule_key == "rule:xianxia"
        assert "lexicon:xianxia" in db_rule.allow_refs

        registry, _fingerprint = await build_user_registry(
            user_id, db, override_dir=empty_override
        )
        assert "rule:xianxia" in registry.rules
        assert "lexicon:xianxia" in registry.rules["rule:xianxia"].allow_refs

        assert await reset_user_rule(user_id, "rule:xianxia", db, commit=True)
        assert (
            await _count(
                db, LexiconBanRule, LexiconBanRule.user_id == user_id
            )
            == 0
        )
        # 内置规则在用户覆盖移除后自动回退可见。
        registry2, _ = await build_user_registry(
            user_id, db, override_dir=empty_override
        )
        assert "rule:xianxia" in registry2.rules

        # custom:* 词库被 custom 规则引用，合并层保持原键。
        court = Lexicon(
            user_id=user_id,
            lexicon_key="custom:court",
            lexicon_type="domain",
            name="宫斗占位词库",
            term_count=0,
        )
        db.add(court)
        db.add(
            LexiconBanRule(
                user_id=user_id,
                rule_key="custom:rule_court",
                name="宫斗占位规则",
                match_genres=["宫斗"],
                ban_refs=[
                    {"lexicon_key": "custom:court", "mode": "hard_ban"}
                ],
            )
        )
        await db.commit()

        registry3, _ = await build_user_registry(
            user_id, db, override_dir=empty_override
        )
        custom_rule = registry3.rules["custom:rule_court"]
        assert custom_rule.ban_refs[0].lexicon_key == "custom:court"

        assert await reset_user_rule(
            user_id, "custom:rule_court", db, commit=True
        )
        registry4, _ = await build_user_registry(
            user_id, db, override_dir=empty_override
        )
        assert "custom:rule_court" not in registry4.rules
        assert (
            await reset_user_rule(
                user_id, "custom:rule_court", db, commit=True
            )
            is False
        )


# ---------------------------------------------------------------------------
# 8. 词边界词典：内置加载、热更新层覆盖与坏文件回退
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_boundary_dict_hot_override_and_corrupt_fallback(
    tmp_path, caplog
):
    invalidate_lexicon_caches()
    override = tmp_path / "upstream"
    (override / "common").mkdir(parents=True)

    builtin_fp = hashlib.sha256(
        DEFAULT_BOUNDARY_DICT_PATH.read_bytes()
    ).hexdigest()

    # 1) 热更新层无词典时回退内置 zh_boundary_dict.txt。
    segmenter, fingerprint = load_effective_segmenter(override_dir=override)
    assert segmenter is not None
    assert fingerprint == builtin_fp

    async with _db(tmp_path) as db:
        project = Project(
            id=PROJECT_ID, user_id=USER_ID, title="占位项目", genre="都市"
        )
        lexicon = Lexicon(
            user_id=USER_ID,
            lexicon_key="custom:boundary",
            lexicon_type="domain",
            name="占位边界词库",
            term_count=1,
        )
        db.add_all([project, lexicon])
        await db.flush()
        db.add(
            LexiconTerm(
                lexicon_id=lexicon.id,
                term="测试词",
                term_norm=normalize_text_1to1("测试词"),
            )
        )
        db.add(
            LexiconBanRule(
                user_id=USER_ID,
                rule_key="custom:boundary_rule",
                name="占位边界规则",
                match_genres=["都市"],
                ban_refs=[
                    {"lexicon_key": "custom:boundary", "mode": "hard_ban"}
                ],
            )
        )
        await db.commit()

        scanner_before, _mode_before, _meta_before = (
            await resolve_project_scanner(
                USER_ID, project, db, override_dir=override
            )
        )
        _registry_before, fp_before = await build_user_registry(
            USER_ID, db, override_dir=override
        )

        # 2) 热更新层覆盖合法词典：指纹改变，扫描器缓存随之失效。
        (override / "common" / "zh_boundary_dict.txt").write_text(
            "# 占位词边界词典\n测试词甲\n", encoding="utf-8"
        )
        segmenter_override, fingerprint_override = load_effective_segmenter(
            override_dir=override
        )
        assert segmenter_override is not None
        assert fingerprint_override != fingerprint

        scanner_after, _mode_after, _meta_after = (
            await resolve_project_scanner(
                USER_ID, project, db, override_dir=override
            )
        )
        _registry_after, fp_after = await build_user_registry(
            USER_ID, db, override_dir=override
        )

    assert fp_after != fp_before
    assert scanner_after is not scanner_before

    # 3) 坏字节（非 UTF-8）词典：记录 warning 并安全回退内置快照，不抛异常。
    caplog.set_level(logging.WARNING)
    (override / "common" / "zh_boundary_dict.txt").write_bytes(
        b"\xff\xfe\x00\x00"
    )
    segmenter_bad, fingerprint_bad = load_effective_segmenter(
        override_dir=override
    )
    assert segmenter_bad is not None
    assert fingerprint_bad == builtin_fp
    assert any(
        "词边界词典" in record.getMessage() for record in caplog.records
    )


def _warning_hit(
    term: str,
    *,
    start: int = 0,
    category: str = "题材预警",
    note: str = "占位提示",
) -> SimpleNamespace:
    """构造一条 warning 通道命中占位。"""

    return SimpleNamespace(
        term=term,
        matched_text=term,
        start=start,
        end=start + len(term),
        channel="warning",
        category=category,
        note=note,
        sources=["lexicon:demo"],
        match_mode="literal",
        occurrences=1,
    )


@pytest.mark.anyio
async def test_scan_project_chapters_aggregates_all_warning_terms(monkeypatch):
    """黄灯清单必须全量聚合并与 top_terms 字段同构。"""

    chapter_one_warnings = [
        _warning_hit("预警甲"),
        _warning_hit("预警甲", start=4),
        _warning_hit("预警乙"),
        _warning_hit("预警丙"),
        _warning_hit("预警丁"),
    ]
    chapter_two_warnings = [
        _warning_hit("预警丙"),
        _warning_hit("预警戊"),
        _warning_hit("预警己"),
        _warning_hit("预警庚"),
    ]

    class _FakeScanner:
        genre = "都市"

        def scan_text(self, text, label=""):
            warnings = (
                chapter_one_warnings
                if label.startswith("第1章")
                else chapter_two_warnings
            )
            return SimpleNamespace(
                genre=self.genre,
                script_mode="off",
                applied_rules=[],
                hits=[],
                script_hits=[],
                warnings=warnings,
                has_hard_issues=False,
            )

    async def _fake_resolve(*args, **kwargs):
        return (
            _FakeScanner(),
            "off",
            {
                "applied_rules": ["rule:urban"],
                "effective_ban_refs": {"lexicon:demo": "warning_only"},
            },
        )

    monkeypatch.setattr(
        "app.services.lexicon_service.resolve_project_scanner",
        _fake_resolve,
    )

    chapters = [
        SimpleNamespace(
            id="ch-1", chapter_number=1, title="占位一", content="占位正文一"
        ),
        SimpleNamespace(
            id="ch-2", chapter_number=2, title="占位二", content="占位正文二"
        ),
    ]
    result = await scan_project_chapters(
        "user-warning-aggregate",
        SimpleNamespace(id="proj-warning", genre="都市"),
        chapters,
        None,
        top_n=2,
        include_chapter_samples=False,
    )

    warning_terms = result["warning_terms"]
    assert result["total_warning_terms"] == len(warning_terms) == 7
    # top_n 只截断硬禁词排行；黄灯清单不受 top_n 与章样例开关影响。
    assert len(warning_terms) > 2
    assert warning_terms[0]["term"] == "预警丙"
    assert warning_terms[0]["count"] == 2
    assert warning_terms[0]["chapter_count"] == 2

    # 与 top_terms 严格同构。
    expected_keys = {
        "term",
        "count",
        "category",
        "note",
        "sources",
        "chapters",
        "chapter_refs",
        "chapter_count",
    }
    assert all(set(item) == expected_keys for item in warning_terms)
    assert all(item["sources"] == ["lexicon:demo"] for item in warning_terms)

    # 按 (-count, term) 降序。
    ordering = [(-item["count"], item["term"]) for item in warning_terms]
    assert ordering == sorted(ordering)

    repeated = next(item for item in warning_terms if item["term"] == "预警丙")
    assert repeated["count"] == 2
    assert repeated["chapters"] == [1, 2]
    assert repeated["chapter_count"] == 2
    assert repeated["chapter_refs"] == [
        {"chapter_id": "ch-1", "chapter_number": 1},
        {"chapter_id": "ch-2", "chapter_number": 2},
    ]

    # 章样例开关只影响每章摘要，不改变黄灯清单一侧。
    with_samples = await scan_project_chapters(
        "user-warning-aggregate",
        SimpleNamespace(id="proj-warning", genre="都市"),
        chapters,
        None,
        top_n=2,
        include_chapter_samples=True,
    )
    assert with_samples["warning_terms"] == warning_terms
