"""分卷（Volume）功能测试。

Part 1：迁移、模型与显式级联清理；
后续 Part 会追加 API 契约、主从联动与导入导出用例。

`backend/app/database.py` 未启用 `PRAGMA foreign_keys=ON`，因此删除路径必须
显式解绑/清理，本文件用 `PRAGMA foreign_key_check` 兜底校验无悬空外键。
"""
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.database import Base
from app.models.chapter import Chapter
from app.models.outline import Outline
from app.models.project import Project
from app.models.volume import Volume
from app.services.cascade_cleanup import delete_project_children, unlink_volume_children

USER_ID = "user-1"
BACKEND_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND_DIR / "alembic-sqlite.ini"
SCRIPT_LOCATION = BACKEND_DIR / "alembic" / "sqlite"


@pytest.fixture
async def db_session():
    """临时文件 SQLite（避免 in-memory 多连接问题），测试后清理。"""
    db_path = f"/tmp/test_volumes_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()
    if os.path.exists(db_path):
        os.remove(db_path)


def _alembic_url(db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{db_path}"


def _alembic_command(db_path: Path, action: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    from app.config import settings

    url = _alembic_url(db_path)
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


def test_alembic_upgrade_and_downgrade_volumes(tmp_path):
    db_path = tmp_path / "volumes_migration.db"
    _alembic_command(db_path, "upgrade", "head")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA table_info(volumes)")).fetchall(), "volumes 表缺失"

            volume_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(volumes)"))
            }
            assert {
                "id",
                "project_id",
                "volume_number",
                "title",
                "summary",
                "time_span",
                "theme_or_arc",
                "boundary_constraints",
                "target_chapters",
                "status",
                "order_index",
                "created_at",
                "updated_at",
            } <= volume_columns

            for table in ("outlines", "chapters"):
                columns = {
                    row[1]: row for row in conn.execute(text(f"PRAGMA table_info({table})"))
                }
                assert "volume_id" in columns, f"{table}.volume_id 缺失"
                volume_id_col = columns["volume_id"]
                assert volume_id_col[3] == 0, f"{table}.volume_id 必须可空"
                indexes = {row[1] for row in conn.execute(text(f"PRAGMA index_list({table})"))}
                assert f"ix_{table}_volume_id" in indexes, f"{table}.volume_id 缺少索引"

            volume_indexes = {
                row[1] for row in conn.execute(text("PRAGMA index_list(volumes)"))
            }
            assert "ix_volumes_project_order" in volume_indexes

            # 存量数据（未指定 volume_id）自动归入「未分卷」
            conn.execute(
                text(
                    "INSERT INTO projects (id, user_id, title, outline_mode, cover_status, created_at, updated_at) "
                    "VALUES ('p-legacy', 'user-1', 'Legacy', 'one-to-many', 'none', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO outlines (id, project_id, title) "
                    "VALUES ('o-legacy', 'p-legacy', 'O')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO chapters (id, project_id, chapter_number, title) "
                    "VALUES ('c-legacy', 'p-legacy', 1, 'C')"
                )
            )
            conn.commit()
            assert conn.execute(
                text("SELECT volume_id FROM outlines WHERE id='o-legacy'")
            ).scalar_one() is None
            assert conn.execute(
                text("SELECT volume_id FROM chapters WHERE id='c-legacy'")
            ).scalar_one() is None
    finally:
        engine.dispose()

    # downgrade 一步再 upgrade 回来，保证可逆
    _alembic_command(db_path, "downgrade", "-1")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }
            assert "volumes" not in tables
            outline_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(outlines)"))
            }
            assert "volume_id" not in outline_columns
    finally:
        engine.dispose()

    _alembic_command(db_path, "upgrade", "head")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA table_info(volumes)")).fetchall()
    finally:
        engine.dispose()


async def _count(db_session, model, column, value) -> int:
    return (
        await db_session.execute(
            select(func.count()).select_from(model).where(column == value)
        )
    ).scalar_one()


@pytest.mark.anyio
async def test_unlink_volume_children_and_project_cleanup(db_session):
    project = Project(id="project-a", user_id=USER_ID, title="Project A", current_words=0)
    volume = Volume(
        id="volume-1",
        project_id=project.id,
        volume_number=1,
        title="卷之一",
        summary="卷纲",
        status="writing",
        order_index=1,
    )
    outline = Outline(
        id="outline-1", project_id=project.id, title="Outline 1", order_index=1,
        volume_id=volume.id,
    )
    chapter = Chapter(
        id="chapter-1", project_id=project.id, chapter_number=1, title="Chapter 1",
        content="正文不得丢失", word_count=6, outline_id=outline.id, volume_id=volume.id,
    )
    db_session.add_all([project, volume, outline, chapter])
    await db_session.commit()

    counts = await unlink_volume_children(db_session, [volume.id])
    await db_session.commit()

    assert counts == {"unlinked_outlines": 1, "unlinked_chapters": 1}
    outline_row = (
        await db_session.execute(
            select(Outline.volume_id, Outline.title).where(Outline.id == outline.id)
        )
    ).one()
    chapter_row = (
        await db_session.execute(
            select(Chapter.volume_id, Chapter.content).where(Chapter.id == chapter.id)
        )
    ).one()
    assert outline_row.volume_id is None
    assert chapter_row.volume_id is None
    assert chapter_row.content == "正文不得丢失"

    # 幂等：再次解绑没有命中行
    assert await unlink_volume_children(db_session, [volume.id]) == {
        "unlinked_outlines": 0,
        "unlinked_chapters": 0,
    }
    assert await unlink_volume_children(db_session, []) == {
        "unlinked_outlines": 0,
        "unlinked_chapters": 0,
    }

    # 覆盖导入（include_default_styles=False）也清理分卷，项目继续存活
    await unlink_volume_children(db_session, None)
    await db_session.execute(
        text("UPDATE outlines SET volume_id='volume-1' WHERE id='outline-1'")
    )
    await db_session.execute(
        text("UPDATE chapters SET volume_id='volume-1' WHERE id='chapter-1'")
    )
    await db_session.commit()
    cleanup = await delete_project_children(
        db_session, project.id, include_default_styles=False
    )
    await db_session.commit()
    assert cleanup["volumes"] == 1
    assert await _count(db_session, Volume, Volume.project_id, project.id) == 0
    assert await _count(db_session, Project, Project.id, project.id) == 1

    # 覆盖导入随后会删除本项目的旧章节/大纲；删除后不得残留悬空 volume_id
    await db_session.execute(text("DELETE FROM chapters WHERE project_id='project-a'"))
    await db_session.execute(text("DELETE FROM outlines WHERE project_id='project-a'"))
    await db_session.commit()
    violations = (await db_session.execute(text("PRAGMA foreign_key_check"))).all()
    assert violations == []
