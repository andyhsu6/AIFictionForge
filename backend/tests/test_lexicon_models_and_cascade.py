"""词库管理 4 张表、SQLite 迁移与 `delete_project_children` 联动测试。

覆盖：
1. 4 张表 CRUD 与 Python 侧默认值；`LexiconTerm` 不含 `level` 列；
2. `uq_lexicon_term_norm` / `idx_user_lexicon_key` / `idx_user_rule_key`
   唯一索引生效（同键重复插入抛 `IntegrityError`）；
3. `delete_project_children`：覆盖导入分支（`include_default_styles=False`）
   保留 `ProjectLexiconConfig` 且计数为 0；项目删除分支显式删除并计数为 1；
4. Alembic 迁移 `mu_add_lexicon_management_tables` 的 revision / down_revision
   以及临时 SQLite 上的 upgrade + downgrade 往返。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import importlib.util
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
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
from app.services.cascade_cleanup import delete_project_children

BACKEND_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND_DIR / "alembic-sqlite.ini"
SCRIPT_LOCATION = BACKEND_DIR / "alembic" / "sqlite"
MIGRATION_PATH = (
    SCRIPT_LOCATION
    / "versions"
    / "20261205_1200_mu_add_lexicon_management_tables.py"
)

USER_ID = "user-lexicon-1"
PROJECT_ID = "proj-lexicon-1"


@asynccontextmanager
async def _db(tmp_path):
    """独立临时 SQLite 库与会话，退出时释放引擎。"""
    db_path = tmp_path / "lexicon_models.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_models_crud_and_defaults(tmp_path):
    async with _db(tmp_path) as db:
        db.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目"))
        await db.flush()

        lexicon = Lexicon(
            user_id=USER_ID,
            lexicon_key="lexicon:placeholder",
            name="占位词库",
        )
        db.add(lexicon)
        await db.flush()

        assert lexicon.id
        assert lexicon.lexicon_type == "domain"
        assert lexicon.description == ""
        assert lexicon.exemptions == []
        assert lexicon.term_count == 0
        assert lexicon.content_hash == ""
        assert lexicon.is_active is True

        term = LexiconTerm(
            lexicon_id=lexicon.id,
            term="占位词",
            term_norm="占位词",
        )
        db.add(term)
        await db.flush()

        assert term.id
        assert term.match_mode == "literal"
        assert term.category == ""
        assert term.min_occurrences == 1
        assert term.note == ""
        assert term.exemptions == []
        assert term.enabled is True
        # 与 cfl.models.LexiconEntry 1:1 对齐，严禁出现 level 列
        assert "level" not in LexiconTerm.__table__.columns

        rule = LexiconBanRule(
            user_id=USER_ID,
            rule_key="rule:placeholder",
            name="占位规则",
        )
        db.add(rule)
        await db.flush()

        assert rule.id
        assert rule.description == ""
        assert rule.match_genres == []
        assert rule.ban_refs == []
        assert rule.allow_refs == []
        assert rule.extra_terms == []
        assert rule.scale_patterns == []
        assert rule.exemptions == []
        assert rule.is_active is True

        config = ProjectLexiconConfig(project_id=PROJECT_ID)
        db.add(config)
        await db.flush()

        assert config.id
        assert config.enabled_rule_keys is None
        assert config.disabled_ban_refs == []
        assert config.extra_ban_refs == []
        assert config.extra_forbidden_terms == []
        assert config.exempt_terms == []
        assert config.script_mode == "zh-Hans"
        assert config.enable_style_warnings is True

        # 更新后回读，确认 CRUD 往返
        lexicon.name = "占位词库（改名）"
        lexicon.is_active = False
        term.enabled = False
        config.script_mode = "zh-Hant"
        config.extra_forbidden_terms = ["占位禁忌词"]
        await db.commit()

        reloaded = (
            await db.execute(select(Lexicon).where(Lexicon.id == lexicon.id))
        ).scalar_one()
        assert reloaded.name == "占位词库（改名）"
        assert reloaded.is_active is False

        reloaded_term = (
            await db.execute(select(LexiconTerm).where(LexiconTerm.id == term.id))
        ).scalar_one()
        assert reloaded_term.enabled is False

        reloaded_config = (
            await db.execute(
                select(ProjectLexiconConfig).where(
                    ProjectLexiconConfig.id == config.id
                )
            )
        ).scalar_one()
        assert reloaded_config.script_mode == "zh-Hant"
        assert reloaded_config.extra_forbidden_terms == ["占位禁忌词"]


@pytest.mark.anyio
async def test_unique_indexes_reject_duplicates(tmp_path):
    async with _db(tmp_path) as db:
        db.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目"))
        db.add(
            Lexicon(
                user_id=USER_ID,
                lexicon_key="lexicon:placeholder",
                name="占位词库",
            )
        )
        await db.commit()

        # idx_user_lexicon_key：同用户同 lexicon_key 唯一
        db.add(
            Lexicon(
                user_id=USER_ID,
                lexicon_key="lexicon:placeholder",
                name="占位词库重复",
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

        lexicon = (
            await db.execute(
                select(Lexicon).where(Lexicon.lexicon_key == "lexicon:placeholder")
            )
        ).scalar_one()
        db.add(
            LexiconTerm(
                lexicon_id=lexicon.id,
                term="占位词",
                term_norm="占位词",
            )
        )
        await db.commit()

        # uq_lexicon_term_norm：同词库内 term_norm 唯一
        db.add(
            LexiconTerm(
                lexicon_id=lexicon.id,
                term="占位词异写",
                term_norm="占位词",
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

        db.add(
            LexiconBanRule(
                user_id=USER_ID,
                rule_key="rule:placeholder",
                name="占位规则",
            )
        )
        await db.commit()

        # idx_user_rule_key：同用户同 rule_key 唯一
        db.add(
            LexiconBanRule(
                user_id=USER_ID,
                rule_key="rule:placeholder",
                name="占位规则重复",
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

        # 项目级配置 project_id 唯一
        db.add(ProjectLexiconConfig(project_id=PROJECT_ID))
        await db.commit()
        db.add(ProjectLexiconConfig(project_id=PROJECT_ID))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

        remaining = (
            await db.execute(
                select(func.count())
                .select_from(ProjectLexiconConfig)
                .where(ProjectLexiconConfig.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert remaining == 1


@pytest.mark.anyio
async def test_delete_project_children_lexicon_config(tmp_path):
    async with _db(tmp_path) as db:
        db.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目"))
        db.add(ProjectLexiconConfig(project_id=PROJECT_ID))
        await db.commit()

        # 覆盖导入分支：项目存活，词库配置必须保留且计数为 0
        counts = await delete_project_children(
            db, PROJECT_ID, include_default_styles=False
        )
        await db.commit()
        assert counts["project_lexicon_configs"] == 0
        kept = (
            await db.execute(
                select(func.count())
                .select_from(ProjectLexiconConfig)
                .where(ProjectLexiconConfig.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert kept == 1

        # 项目删除分支：显式清理词库配置并计数
        counts = await delete_project_children(
            db, PROJECT_ID, include_default_styles=True
        )
        await db.commit()
        assert counts["project_lexicon_configs"] == 1
        left = (
            await db.execute(
                select(func.count())
                .select_from(ProjectLexiconConfig)
                .where(ProjectLexiconConfig.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert left == 0


def _alembic_command(db_path: Path, action: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    from app.config import settings

    url = f"sqlite+aiosqlite:///{db_path}"
    previous_env = os.environ.get("DATABASE_URL")
    previous_setting = settings.database_url
    os.environ["DATABASE_URL"] = url
    settings.database_url = url
    try:
        cfg = Config(str(ALEMBIC_INI))
        cfg.set_main_option("script_location", str(SCRIPT_LOCATION))
        cfg.set_main_option("sqlalchemy.url", url)
        if action == "upgrade":
            command.upgrade(cfg, revision)
        else:
            command.downgrade(cfg, revision)
    finally:
        settings.database_url = previous_setting
        if previous_env is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_env


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "_lexicon_management_migration", MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sqlite_objects(db_path: Path) -> tuple[set[str], set[str]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }
            indexes = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='index'")
                )
            }
            return tables, indexes
    finally:
        engine.dispose()


def test_alembic_revision_and_upgrade_downgrade(tmp_path):
    migration = _load_migration()
    assert migration.revision == "mu_add_lexicon_management_tables"
    assert migration.down_revision == "mu_add_status_override_chapter"

    db_path = tmp_path / "lexicon_migration.db"
    _alembic_command(db_path, "upgrade", "head")

    expected_tables = {
        "lexicons",
        "lexicon_terms",
        "lexicon_ban_rules",
        "project_lexicon_configs",
    }
    tables, indexes = _sqlite_objects(db_path)
    assert expected_tables <= tables
    assert {
        "ix_lexicons_user_id",
        "idx_user_lexicon_key",
        "uq_lexicon_term_norm",
        "idx_lexicon_enabled_cat",
        "ix_lexicon_ban_rules_user_id",
        "idx_user_rule_key",
    } <= indexes

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            term_columns = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(lexicon_terms)"))
            }
            assert "level" not in term_columns
    finally:
        engine.dispose()

    _alembic_command(db_path, "downgrade", "mu_add_status_override_chapter")
    tables, _ = _sqlite_objects(db_path)
    assert not (expected_tables & tables)
