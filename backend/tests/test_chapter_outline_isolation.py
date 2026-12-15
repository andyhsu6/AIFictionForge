"""Issue #431：章节/大纲 API 的 outline_id 跨项目隔离回归测试。

全部测试数据为中性占位（Project A / Outline B），不含任何真实书稿原文。
"""
import ast
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.api.chapters import (
    create_chapter,
    get_project_chapters,
    update_chapter,
)
from app.api.outlines import (
    delete_outline,
    get_outline_chapters,
    get_outlines,
)
from app.core.errors import ApiError
from app.database import Base
from app.models.chapter import Chapter
from app.models.outline import Outline
from app.models.project import Project
from app.models.volume import Volume
from app.schemas.chapter import ChapterCreate, ChapterUpdate

USER_ID = "user-1"
REPO_BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
async def db_session():
    """临时文件 SQLite（避免 in-memory 多连接问题），测试后清理。"""
    db_path = f"/tmp/test_chapter_outline_isolation_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()
    if os.path.exists(db_path):
        os.remove(db_path)


def make_request(user_id: str = USER_ID) -> Request:
    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    req.state.user_id = user_id
    return req


@pytest.fixture
async def seed(db_session):
    project_a = Project(id="proj-a", user_id=USER_ID, title="Project A")
    project_b = Project(id="proj-b", user_id=USER_ID, title="Project B")
    vol_a = Volume(id="vol-a", project_id="proj-a", volume_number=1, title="Volume A")
    out_a = Outline(
        id="out-a",
        project_id="proj-a",
        title="Outline A",
        content="Placeholder outline A",
        order_index=1,
        volume_id="vol-a",
    )
    out_b = Outline(
        id="out-b",
        project_id="proj-b",
        title="Outline B",
        content="Placeholder outline B",
        order_index=1,
        volume_id=None,
    )
    db_session.add_all([project_a, project_b, vol_a, out_a, out_b])
    await db_session.commit()
    return {"out_a": out_a, "out_b": out_b}


# ---------------------------------------------------------------------------
# 写口：create_chapter
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_chapter_rejects_cross_project_and_invalid_outline_id(
    db_session, seed
):
    invalid_requests = [
        ChapterCreate(
            project_id="proj-a", title="Ch1", chapter_number=1, outline_id="out-b"
        ),
        ChapterCreate(
            project_id="proj-a",
            title="Ch1",
            chapter_number=1,
            outline_id="out-b",
            volume_id="vol-a",
        ),
        ChapterCreate(
            project_id="proj-a",
            title="Ch1",
            chapter_number=1,
            outline_id="no-such-outline",
        ),
        ChapterCreate(
            project_id="proj-a", title="Ch1", chapter_number=1, outline_id=""
        ),
        ChapterCreate(
            project_id="proj-a", title="Ch1", chapter_number=1, outline_id="   "
        ),
    ]
    for payload in invalid_requests:
        with pytest.raises(ApiError) as exc:
            await create_chapter(payload, make_request(), db_session)
        assert exc.value.code == "validation.outline_not_in_project"
        assert exc.value.status == 400

    total = (
        await db_session.execute(
            select(func.count(Chapter.id)).where(Chapter.project_id == "proj-a")
        )
    ).scalar_one()
    assert total == 0


@pytest.mark.anyio
async def test_create_chapter_accepts_same_project_outline_and_none(db_session, seed):
    created_with_outline = await create_chapter(
        ChapterCreate(
            project_id="proj-a", title="Ch1", chapter_number=1, outline_id="out-a"
        ),
        make_request(),
        db_session,
    )
    assert created_with_outline.outline_id == "out-a"
    assert created_with_outline.volume_id == "vol-a"

    created_without_outline = await create_chapter(
        ChapterCreate(
            project_id="proj-a", title="Ch2", chapter_number=2, outline_id=None
        ),
        make_request(),
        db_session,
    )
    assert created_without_outline.outline_id is None


# ---------------------------------------------------------------------------
# 读/改口：脏章节不得暴露他项目大纲标题
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_list_and_update_chapter_hide_cross_project_outline_metadata(
    db_session, seed
):
    db_session.add(
        Chapter(
            id="ch-dirty",
            project_id="proj-a",
            chapter_number=9,
            title="Dirty",
            outline_id="out-b",
        )
    )
    await db_session.commit()

    listed = await get_project_chapters(
        "proj-a", make_request(), db_session, volume_id=None
    )
    dirty_item = next(item for item in listed.items if item.id == "ch-dirty")
    assert dirty_item.outline_title is None
    assert dirty_item.outline_order is None

    updated = await update_chapter(
        "ch-dirty", ChapterUpdate(title="Dirty Renamed"), make_request(), db_session
    )
    assert updated["outline_title"] is None
    assert updated["outline_order"] is None


# ---------------------------------------------------------------------------
# AST 守卫
# ---------------------------------------------------------------------------


def _is_outline_attr(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "Outline"
    )


def _is_select_outline(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not (isinstance(func, ast.Name) and func.id == "select"):
        return False
    if not node.args:
        return False
    first = node.args[0]
    return (
        isinstance(first, ast.Name) and first.id == "Outline"
    ) or (
        isinstance(first, ast.Attribute)
        and isinstance(first.value, ast.Name)
        and first.value.id == "Outline"
    )


def test_chapters_outline_queries_include_project_id_guard():
    source = (REPO_BACKEND / "app/api/chapters.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "execute"):
            continue
        if not node.args:
            continue
        arg_tree = node.args[0]
        nodes = list(ast.walk(arg_tree))
        has_outline_select = any(_is_select_outline(n) for n in nodes)
        has_outline_id = any(_is_outline_attr(n, "id") for n in nodes)
        if has_outline_select and has_outline_id:
            has_project_guard = any(_is_outline_attr(n, "project_id") for n in nodes)
            if not has_project_guard:
                violations.append(node.lineno)

    assert violations == [], (
        f"chapters.py 的 execute(select(Outline)...Outline.id...) 缺少 Outline.project_id 过滤: {violations}"
    )


# ---------------------------------------------------------------------------
# 反向：Outline -> Chapter 跨项目隔离
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_outline_chapters_and_get_outlines_ignore_cross_project_chapters(
    db_session, seed
):
    db_session.add(
        Chapter(
            id="ch-foreign",
            project_id="proj-b",
            chapter_number=1,
            title="他项目机密章",
            outline_id="out-a",
            word_count=500,
        )
    )
    await db_session.commit()

    outline_chapters = await get_outline_chapters("out-a", make_request(), db_session)
    assert outline_chapters["has_chapters"] is False
    assert outline_chapters["chapter_count"] == 0
    assert "他项目机密章" not in str(outline_chapters)

    outlined = await get_outlines(
        "proj-a", make_request(), db_session, volume_id=None
    )
    out_a_item = next(item for item in outlined.items if item.id == "out-a")
    assert out_a_item.has_chapters is False


@pytest.mark.anyio
async def test_delete_outline_one_to_many_does_not_delete_cross_project_chapter(
    db_session, seed
):
    project_a = (
        await db_session.execute(select(Project).where(Project.id == "proj-a"))
    ).scalar_one()
    project_a.current_words = 1000
    db_session.add_all(
        [
            Chapter(
                id="ch-local",
                project_id="proj-a",
                chapter_number=1,
                title="Local",
                outline_id="out-a",
                word_count=300,
            ),
            Chapter(
                id="ch-foreign",
                project_id="proj-b",
                chapter_number=2,
                title="Foreign",
                outline_id="out-a",
                word_count=500,
            ),
        ]
    )
    await db_session.commit()

    await delete_outline("out-a", make_request(), db_session)

    local_row = (
        await db_session.execute(select(Chapter).where(Chapter.id == "ch-local"))
    ).scalar_one_or_none()
    foreign_row = (
        await db_session.execute(select(Chapter).where(Chapter.id == "ch-foreign"))
    ).scalar_one_or_none()
    assert local_row is None
    assert foreign_row is not None

    await db_session.refresh(project_a)
    assert project_a.current_words == 700


def _is_chapter_attr(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "Chapter"
    )


def test_outlines_chapter_outline_id_queries_include_project_id_guard():
    source = (REPO_BACKEND / "app/api/outlines.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "execute"):
            continue
        if not node.args:
            continue
        nodes = list(ast.walk(node.args[0]))
        if any(_is_chapter_attr(n, "outline_id") for n in nodes):
            if not any(_is_chapter_attr(n, "project_id") for n in nodes):
                violations.append(node.lineno)

    assert violations == [], (
        f"outlines.py 的 execute 中 Chapter.outline_id 查询缺少 Chapter.project_id 过滤: {violations}"
    )
