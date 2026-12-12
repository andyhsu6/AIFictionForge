"""分卷（Volume）功能测试。

Part 1：迁移、模型与显式级联清理；
后续 Part 会追加 API 契约、主从联动与导入导出用例。

`backend/app/database.py` 未启用 `PRAGMA foreign_keys=ON`，因此删除路径必须
显式解绑/清理，本文件用 `PRAGMA foreign_key_check` 兜底校验无悬空外键。
"""
import asyncio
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
    _alembic_command(db_path, "upgrade", "mu_add_volumes")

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


# --------------------------------------------------------------------------- #
# Part 2：分卷 API 契约与主从联动
# --------------------------------------------------------------------------- #
from starlette.requests import Request  # noqa: E402

from app.api import volumes as volumes_api  # noqa: E402
from app.core.errors import ApiError  # noqa: E402
from app.schemas.volume import (  # noqa: E402
    VolumeAssignRequest,
    VolumeCreate,
    VolumeReorderRequest,
    VolumeUpdate,
)


def make_request(user_id: str = USER_ID) -> Request:
    req = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    req.state.user_id = user_id
    return req


async def _seed_project(db_session, *, project_id: str = "project-a", outline_mode: str = "one-to-many"):
    project = Project(
        id=project_id,
        user_id=USER_ID,
        title=f"Project {project_id}",
        outline_mode=outline_mode,
        current_words=0,
    )
    db_session.add(project)
    await db_session.commit()
    return project


async def _create_volume(db_session, title="卷之一", project_id="project-a"):
    return await volumes_api.create_volume(
        project_id=project_id,
        payload=VolumeCreate(title=title),
        request=make_request(),
        db=db_session,
    )


async def _list(db_session):
    return await volumes_api.list_volumes(
        project_id="project-a", request=make_request(), db=db_session
    )


async def _volume_of(db_session, model, row_id: str):
    return (
        await db_session.execute(select(model.volume_id).where(model.id == row_id))
    ).scalar_one()


@pytest.mark.anyio
async def test_volume_crud_and_stats_aggregation(db_session):
    await _seed_project(db_session)
    first = await _create_volume(db_session, "卷一")
    second = await _create_volume(db_session, "卷二")

    assert (first.order_index, first.volume_number) == (1, 1)
    assert (second.order_index, second.volume_number) == (2, 2)

    db_session.add_all(
        [
            Outline(id="o1", project_id="project-a", title="O1", order_index=1, volume_id=first.id),
            Outline(id="o2", project_id="project-a", title="O2", order_index=2, volume_id=first.id),
            Outline(id="o3", project_id="project-a", title="O3", order_index=3),
            Chapter(id="c1", project_id="project-a", chapter_number=1, title="C1",
                    word_count=100, volume_id=first.id, outline_id="o1"),
            Chapter(id="c2", project_id="project-a", chapter_number=2, title="C2",
                    word_count=200, volume_id=first.id, outline_id="o2"),
            Chapter(id="c3", project_id="project-a", chapter_number=3, title="C3",
                    word_count=50, volume_id=second.id, outline_id=None),
            Chapter(id="c4", project_id="project-a", chapter_number=4, title="C4",
                    word_count=7, outline_id=None),
        ]
    )
    await db_session.commit()

    listing = await _list(db_session)
    assert listing.total == 2
    assert [item.title for item in listing.items] == ["卷一", "卷二"]

    first_stats = listing.items[0]
    assert first_stats.outline_count == 2
    assert first_stats.chapter_count == 2
    assert first_stats.word_count == 300
    assert (first_stats.start_chapter_number, first_stats.end_chapter_number) == (1, 2)

    second_stats = listing.items[1]
    assert second_stats.outline_count == 0
    assert second_stats.chapter_count == 1
    assert second_stats.word_count == 50
    assert (second_stats.start_chapter_number, second_stats.end_chapter_number) == (3, 3)

    assert listing.unassigned_outline_count == 1
    assert listing.unassigned_chapter_count == 1
    assert listing.unassigned_word_count == 7

    updated = await volumes_api.update_volume(
        project_id="project-a",
        volume_id=first.id,
        payload=VolumeUpdate(
            title="卷一（改）",
            summary="卷纲内容",
            time_span="第一年",
            theme_or_arc="成长",
            boundary_constraints="不得提及终局",
            target_chapters=12,
            status="writing",
        ),
        request=make_request(),
        db=db_session,
    )
    assert updated.title == "卷一（改）"
    assert updated.summary == "卷纲内容"
    assert updated.status == "writing"
    assert updated.target_chapters == 12
    # 更新不影响归属统计
    assert updated.chapter_count == 2


@pytest.mark.anyio
async def test_volume_reorder_valid_and_mismatch(db_session):
    await _seed_project(db_session)
    v1 = await _create_volume(db_session, "卷一")
    v2 = await _create_volume(db_session, "卷二")
    v3 = await _create_volume(db_session, "卷三")

    reordered = await volumes_api.reorder_volumes(
        project_id="project-a",
        payload=VolumeReorderRequest(ordered_ids=[v3.id, v1.id, v2.id]),
        request=make_request(),
        db=db_session,
    )
    assert [item.title for item in reordered.items] == ["卷三", "卷一", "卷二"]
    assert [item.order_index for item in reordered.items] == [1, 2, 3]
    assert [item.volume_number for item in reordered.items] == [1, 2, 3]

    # 保持卷号不变
    await volumes_api.reorder_volumes(
        project_id="project-a",
        payload=VolumeReorderRequest(
            ordered_ids=[v1.id, v2.id, v3.id], sync_volume_numbers=False
        ),
        request=make_request(),
        db=db_session,
    )
    listing = await _list(db_session)
    assert [item.volume_number for item in listing.items] == [2, 3, 1]

    with pytest.raises(ApiError) as missing:
        await volumes_api.reorder_volumes(
            project_id="project-a",
            payload=VolumeReorderRequest(ordered_ids=[v1.id, v2.id]),
            request=make_request(),
            db=db_session,
        )
    assert missing.value.code == "validation.volume_reorder_mismatch"

    await _seed_project(db_session, project_id="project-b")
    foreign = await _create_volume(db_session, "外部卷", project_id="project-b")
    with pytest.raises(ApiError) as cross:
        await volumes_api.reorder_volumes(
            project_id="project-a",
            payload=VolumeReorderRequest(ordered_ids=[foreign.id, v1.id, v2.id]),
            request=make_request(),
            db=db_session,
        )
    assert cross.value.code == "validation.volume_reorder_mismatch"


@pytest.mark.anyio
async def test_volume_assign_one_to_many_cascade_and_range(db_session):
    await _seed_project(db_session, outline_mode="one-to-many")
    volume = await _create_volume(db_session)
    other = await _create_volume(db_session, "卷二")

    db_session.add_all(
        [
            Outline(id="o1", project_id="project-a", title="O1", order_index=1),
            Outline(id="o2", project_id="project-a", title="O2", order_index=2),
            Chapter(id="c1", project_id="project-a", chapter_number=1, title="C1", outline_id="o1"),
            Chapter(id="c2", project_id="project-a", chapter_number=2, title="C2", outline_id="o1"),
            Chapter(id="c3", project_id="project-a", chapter_number=3, title="C3", outline_id="o2"),
            Chapter(id="c4", project_id="project-a", chapter_number=4, title="C4", outline_id="o2"),
        ]
    )
    await db_session.commit()

    result = await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(volume_id=volume.id, outline_ids=["o1"]),
        request=make_request(),
        db=db_session,
    )
    assert result.updated_outlines == 1
    assert result.updated_chapters == 2
    assert await _volume_of(db_session, Outline, "o1") == volume.id
    assert await _volume_of(db_session, Chapter, "c1") == volume.id
    assert await _volume_of(db_session, Chapter, "c2") == volume.id
    assert await _volume_of(db_session, Chapter, "c3") is None

    # 按章节号区间归卷
    result = await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(
            volume_id=other.id, chapter_number_range=[3, 4]
        ),
        request=make_request(),
        db=db_session,
    )
    assert result.updated_chapters == 2
    assert await _volume_of(db_session, Chapter, "c3") == other.id
    assert await _volume_of(db_session, Chapter, "c4") == other.id
    # 单独移动章节不反向改大纲
    assert await _volume_of(db_session, Outline, "o2") is None

    # 按大纲序号区间归卷（cascade 关闭时不同步章节）
    result = await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(
            volume_id=other.id, outline_order_range=[1, 2], cascade_chapters=False
        ),
        request=make_request(),
        db=db_session,
    )
    assert result.updated_outlines == 2
    assert result.updated_chapters == 0
    assert await _volume_of(db_session, Outline, "o1") == other.id
    assert await _volume_of(db_session, Chapter, "c1") == volume.id

    # 移回未分卷
    result = await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(volume_id=None, outline_ids=["o1"], chapter_ids=["c1"]),
        request=make_request(),
        db=db_session,
    )
    assert result.volume_id is None
    assert await _volume_of(db_session, Outline, "o1") is None
    assert await _volume_of(db_session, Chapter, "c1") is None

    # 越权/非法入参
    with pytest.raises(ApiError) as empty:
        await volumes_api.assign_to_volume(
            project_id="project-a",
            payload=VolumeAssignRequest(volume_id=volume.id),
            request=make_request(),
            db=db_session,
        )
    assert empty.value.code == "validation.volume_assign_empty"

    with pytest.raises(ApiError) as bad_range:
        await volumes_api.assign_to_volume(
            project_id="project-a",
            payload=VolumeAssignRequest(
                volume_id=volume.id, chapter_number_range=[5, 2]
            ),
            request=make_request(),
            db=db_session,
        )
    assert bad_range.value.code == "validation.volume_assign_invalid_range"

    await _seed_project(db_session, project_id="project-b")
    foreign = await _create_volume(db_session, "外部卷", project_id="project-b")
    with pytest.raises(ApiError) as mismatch:
        await volumes_api.assign_to_volume(
            project_id="project-a",
            payload=VolumeAssignRequest(volume_id=foreign.id, chapter_ids=["c1"]),
            request=make_request(),
            db=db_session,
        )
    assert mismatch.value.code == "not_found.volume"

    with pytest.raises(ApiError) as cross_item:
        await volumes_api.assign_to_volume(
            project_id="project-a",
            payload=VolumeAssignRequest(volume_id=volume.id, chapter_ids=["missing"]),
            request=make_request(),
            db=db_session,
        )
    assert cross_item.value.code == "validation.volume_project_mismatch"


@pytest.mark.anyio
async def test_volume_assign_one_to_one_bidirectional_including_null_outline_id(db_session):
    await _seed_project(db_session, outline_mode="one-to-one")
    volume = await _create_volume(db_session)
    other = await _create_volume(db_session, "卷二")

    db_session.add_all(
        [
            Outline(id="o1", project_id="project-a", title="O1", order_index=1),
            Outline(id="o2", project_id="project-a", title="O2", order_index=2),
            Chapter(id="c1", project_id="project-a", chapter_number=1, title="C1", outline_id="o1"),
            # 历史数据：outline_id 为空，仅靠 chapter_number == order_index 绑定
            Chapter(id="c2", project_id="project-a", chapter_number=2, title="C2", outline_id=None),
        ]
    )
    await db_session.commit()

    await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(volume_id=volume.id, outline_ids=["o1", "o2"]),
        request=make_request(),
        db=db_session,
    )
    assert await _volume_of(db_session, Chapter, "c1") == volume.id
    assert await _volume_of(db_session, Chapter, "c2") == volume.id

    # 移动章节反向同步大纲（含 outline_id 为空的历史特例）
    await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(volume_id=other.id, chapter_ids=["c2"]),
        request=make_request(),
        db=db_session,
    )
    assert await _volume_of(db_session, Outline, "o2") == other.id

    await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(volume_id=other.id, chapter_ids=["c1"]),
        request=make_request(),
        db=db_session,
    )
    assert await _volume_of(db_session, Outline, "o1") == other.id

    # 移回未分卷时双向同步
    await volumes_api.assign_to_volume(
        project_id="project-a",
        payload=VolumeAssignRequest(volume_id=None, chapter_ids=["c1"]),
        request=make_request(),
        db=db_session,
    )
    assert await _volume_of(db_session, Outline, "o1") is None


@pytest.mark.anyio
async def test_volume_delete_unlinks_and_renumbers(db_session):
    await _seed_project(db_session)
    v1 = await _create_volume(db_session, "卷一")
    v2 = await _create_volume(db_session, "卷二")
    v3 = await _create_volume(db_session, "卷三")

    db_session.add_all(
        [
            Outline(id="o1", project_id="project-a", title="O1", order_index=1, volume_id=v2.id),
            Chapter(id="c1", project_id="project-a", chapter_number=1, title="C1",
                    content="保留", word_count=2, outline_id="o1", volume_id=v2.id),
        ]
    )
    await db_session.commit()

    result = await volumes_api.delete_volume(
        project_id="project-a", volume_id=v2.id, request=make_request(), db=db_session
    )
    assert result.unlinked_outlines == 1
    assert result.unlinked_chapters == 1

    chapter_row = (
        await db_session.execute(
            select(Chapter.volume_id, Chapter.content).where(Chapter.id == "c1")
        )
    ).one()
    assert chapter_row.volume_id is None
    assert chapter_row.content == "保留"
    assert await _volume_of(db_session, Outline, "o1") is None

    listing = await _list(db_session)
    assert listing.total == 2
    assert [item.title for item in listing.items] == ["卷一", "卷三"]
    assert [item.order_index for item in listing.items] == [1, 2]
    assert [item.volume_number for item in listing.items] == [1, 2]

    await _seed_project(db_session, project_id="project-b")
    foreign = await _create_volume(db_session, "外部卷", project_id="project-b")
    with pytest.raises(ApiError) as not_found:
        await volumes_api.delete_volume(
            project_id="project-a", volume_id=foreign.id, request=make_request(), db=db_session
        )
    assert not_found.value.code == "not_found.volume"


# --------------------------------------------------------------------------- #
# Part 3：大纲/章节 API 扩展、继承与导入导出
# --------------------------------------------------------------------------- #
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.api.chapters import (  # noqa: E402
    create_chapter,
    get_project_chapters,
    materialize_chapters_from_outlines,
    update_chapter,
)
from app.api.outlines import create_outline, get_outlines, update_outline  # noqa: E402
from app.models.character import Character  # noqa: F401,E402  (保证模型注册)
from app.schemas.chapter import ChapterCreate, ChapterUpdate  # noqa: E402
from app.schemas.outline import OutlineCreate, OutlineUpdate  # noqa: E402
from app.services.import_export_service import ImportExportService  # noqa: E402
from app.services.plot_expansion_service import PlotExpansionService  # noqa: E402


@pytest.mark.anyio
async def test_list_outlines_and_chapters_filter_by_volume_and_unassigned(db_session):
    await _seed_project(db_session)
    volume = await _create_volume(db_session, "卷一")

    db_session.add_all(
        [
            Outline(id="o1", project_id="project-a", title="O1", order_index=1,
                    volume_id=volume.id),
            Outline(id="o2", project_id="project-a", title="O2", order_index=2),
            Chapter(id="c1", project_id="project-a", chapter_number=1, title="C1",
                    outline_id="o1", volume_id=volume.id),
            Chapter(id="c2", project_id="project-a", chapter_number=2, title="C2",
                    outline_id="o2"),
        ]
    )
    await db_session.commit()

    assigned = await get_outlines(
        project_id="project-a", request=make_request(), db=db_session,
        volume_id=volume.id,
    )
    assert [item.id for item in assigned.items] == ["o1"]
    assert assigned.total == 1
    assert assigned.items[0].volume_title == "卷一"
    assert assigned.items[0].volume_number == 1
    assert assigned.items[0].volume_order == 1

    unassigned = await get_outlines(
        project_id="project-a", request=make_request(), db=db_session,
        volume_id="unassigned",
    )
    assert [item.id for item in unassigned.items] == ["o2"]
    assert unassigned.items[0].volume_title is None

    everything = await get_outlines(
        project_id="project-a", request=make_request(), db=db_session, volume_id=None
    )
    assert everything.total == 2

    assigned_chapters = await get_project_chapters(
        project_id="project-a", request=make_request(), db=db_session,
        volume_id=volume.id,
    )
    assert [item.id for item in assigned_chapters.items] == ["c1"]
    assert assigned_chapters.items[0].volume_title == "卷一"

    unassigned_chapters = await get_project_chapters(
        project_id="project-a", request=make_request(), db=db_session,
        volume_id="unassigned",
    )
    assert [item.id for item in unassigned_chapters.items] == ["c2"]


@pytest.mark.anyio
async def test_create_expand_materialize_inherit_volume_id(db_session):
    await _seed_project(db_session, outline_mode="one-to-one")
    volume = await _create_volume(db_session, "卷一")

    created = await create_outline(
        outline=OutlineCreate(
            project_id="project-a",
            title="大纲一",
            content="内容一",
            order_index=1,
            volume_id=volume.id,
        ),
        request=make_request(),
        db=db_session,
    )
    assert created.volume_id == volume.id
    assert created.volume_title == "卷一"

    auto_chapter_volume = (
        await db_session.execute(
            select(Chapter.volume_id).where(Chapter.outline_id == created.id)
        )
    ).scalars().all()
    assert auto_chapter_volume == [volume.id]

    # create_chapter 未指定分卷时继承大纲
    chapter = await create_chapter(
        chapter=ChapterCreate(
            project_id="project-a",
            title="第 5 章",
            chapter_number=5,
            outline_id=created.id,
        ),
        request=make_request(),
        db=db_session,
    )
    assert chapter.volume_id == volume.id

    # 更新大纲分卷：one-to-one 联动章节
    await update_outline(
        outline_id=created.id,
        outline_update=OutlineUpdate(volume_id=None),
        request=make_request(),
        db=db_session,
    )
    outline_volume = (
        await db_session.execute(select(Outline.volume_id).where(Outline.id == created.id))
    ).scalar_one()
    assert outline_volume is None
    chapter_volume = (
        await db_session.execute(
            select(Chapter.volume_id).where(Chapter.outline_id == created.id)
        )
    ).scalars().all()
    assert chapter_volume and all(value is None for value in chapter_volume)

    # 更新章节分卷：one-to-one 反向同步大纲
    await update_chapter(
        chapter_id=chapter.id,
        chapter_update=ChapterUpdate(volume_id=volume.id),
        request=make_request(),
        db=db_session,
    )
    outline_volume = (
        await db_session.execute(select(Outline.volume_id).where(Outline.id == created.id))
    ).scalar_one()
    assert outline_volume == volume.id

    # materialize-outlines 继承大纲分卷
    db_session.add(
        Outline(id="o9", project_id="project-a", title="大纲九", order_index=9,
                volume_id=volume.id)
    )
    await db_session.commit()
    await materialize_chapters_from_outlines(
        project_id="project-a", request=make_request(), db=db_session
    )
    materialized_volume = (
        await db_session.execute(
            select(Chapter.volume_id).where(Chapter.chapter_number == 9)
        )
    ).scalar_one()
    assert materialized_volume == volume.id

    # PlotExpansionService.create_chapters_from_plans 继承大纲分卷，且指定 start 时不报 UnboundLocalError
    service = PlotExpansionService(ai_service=None)
    plans = [
        {
            "sub_index": 1,
            "title": "展开章一",
            "plot_summary": "摘要",
            "key_events": ["事件"],
            "character_focus": ["角色"],
            "emotional_tone": "紧张",
            "narrative_goal": "推进",
            "conflict_type": "冲突",
            "estimated_words": 2000,
        }
    ]
    expanded = await service.create_chapters_from_plans(
        outline_id="o9",
        chapter_plans=plans,
        project_id="project-a",
        db=db_session,
        start_chapter_number=20,
    )
    assert [chapter.volume_id for chapter in expanded] == [volume.id]


def _db_file() -> str:
    return f"/tmp/test_volumes_export_{uuid.uuid4().hex}.db"


async def _seed_export_project(db_path: str, include_style_profile: bool) -> dict:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as db:
            db.add_all(
                [
                    Project(id="proj-export", user_id=USER_ID, title="占位项目",
                            outline_mode="one-to-many", current_words=0),
                    Volume(id="vol-1", project_id="proj-export", volume_number=1,
                           title="卷之一", summary="卷纲一", time_span="第一年",
                           theme_or_arc="成长", boundary_constraints="约束",
                           target_chapters=10, status="writing", order_index=1),
                    Outline(id="ol-1", project_id="proj-export", title="大纲一",
                            order_index=1, volume_id="vol-1"),
                    Outline(id="ol-2", project_id="proj-export", title="大纲二",
                            order_index=2),
                    Chapter(id="ch-1", project_id="proj-export", chapter_number=1,
                            title="章一", content="占位正文", word_count=4,
                            outline_id="ol-1", volume_id="vol-1"),
                    Chapter(id="ch-2", project_id="proj-export", chapter_number=2,
                            title="章二", content="占位正文", word_count=4,
                            outline_id="ol-2"),
                ]
            )
            await db.commit()
            exported = await ImportExportService.export_project(
                "proj-export", db, include_style_profile=include_style_profile
            )
            return exported.model_dump()
    finally:
        await engine.dispose()


async def _import_into(db_path: str, data: dict):
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as db:
            result = await ImportExportService.import_project(data, db, "user-2")
            if not result.success:
                return result, {}
            rows = (
                await db.execute(
                    select(Volume.title, Volume.order_index, Volume.status)
                    .where(Volume.project_id == result.project_id)
                )
            ).all()
            outline_volume = (
                await db.execute(
                    select(Outline.title, Outline.volume_id)
                    .where(Outline.project_id == result.project_id)
                )
            ).all()
            chapter_volume = (
                await db.execute(
                    select(Chapter.title, Chapter.volume_id)
                    .where(Chapter.project_id == result.project_id)
                )
            ).all()
            return result, {
                "volumes": rows,
                "outlines": dict(outline_volume),
                "chapters": dict(chapter_volume),
            }
    finally:
        await engine.dispose()


def test_project_json_export_import_preserves_volumes_and_keeps_140_contract():
    assert ImportExportService.CURRENT_VERSION == "1.4.0"

    for include_style_profile in (False, True):
        src_path = _db_file()
        dst_path = _db_file()
        try:
            exported = asyncio.run(_seed_export_project(src_path, include_style_profile))
            assert exported["version"] == ("1.4.0" if include_style_profile else "1.3.0")
            assert len(exported["volumes"]) == 1
            assert exported["volumes"][0]["title"] == "卷之一"

            result, restored = asyncio.run(_import_into(dst_path, exported))
            assert result.success, result.message

            assert len(restored["volumes"]) == 1
            title, order_index, status = restored["volumes"][0]
            assert (title, order_index, status) == ("卷之一", 1, "writing")

            volumes_by_title = {title: order_index for title, order_index, _ in restored["volumes"]}
            assert volumes_by_title == {"卷之一": 1}

            # 大纲归属：有分卷的保留，未分卷仍为 None
            outline_titles = {title for title, _ in restored["outlines"].items()}
            assert outline_titles == {"大纲一", "大纲二"}
            volume_ids = set(restored["outlines"].values())
            assert len([vid for vid in volume_ids if vid]) == 1

            # 章节归属：显式分卷保留，未分卷章节不得被误继承
            chapter_volumes = restored["chapters"]
            assert len([vid for vid in chapter_volumes.values() if vid]) == 1
        finally:
            for path in (src_path, dst_path):
                if os.path.exists(path):
                    os.remove(path)


def test_legacy_backup_without_volumes_key_imports_fine():
    """旧备份包没有 volumes 键：导入正常，所有大纲/章节归入未分卷。"""
    data = {
        "version": "1.3.0",
        "export_time": "2026-01-01T00:00:00",
        "project": {"title": "旧备份项目", "outline_mode": "one-to-many"},
        "outlines": [{"title": "旧大纲", "order_index": 1}],
        "chapters": [
            {
                "title": "旧章",
                "chapter_number": 1,
                "content": "占位",
                "word_count": 2,
                "outline_title": "旧大纲",
            }
        ],
    }
    dst_path = _db_file()
    try:
        result, restored = asyncio.run(_import_into(dst_path, data))
        assert result.success, result.message
        assert restored["volumes"] == []
        assert set(restored["outlines"].values()) == {None}
        assert set(restored["chapters"].values()) == {None}
    finally:
        if os.path.exists(dst_path):
            os.remove(dst_path)
