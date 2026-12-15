"""Task 8：超长章节原子拆分服务与 API 测试。

覆盖 1-1 全量级联平移、1-N（多章/单章大纲）sub_index 处理、
非法输入零变更与跨用户拒绝。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import chapters as chapters_api
from app.core.errors import register_exception_handlers
from app.database import Base, get_db
from app.models.chapter import Chapter
from app.models.foreshadow import Foreshadow
from app.models.memory import PlotAnalysis, StoryMemory
from app.models.outline import Outline
from app.models.project import Project
from app.models.project_style_anchor import ProjectStyleAnchor
from app.schemas.chapter_split import ChapterSplitPart, ChapterSplitRequest
from app.services.chapter_split_service import split_chapter

OWNER = "user-chapter-split"
OTHER = "user-chapter-split-other"


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "chapter_split.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def _create_all():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create_all())

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(chapters_api.router)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user_id = request.headers.get("x-test-user", OWNER)
        return await call_next(request)

    return SimpleNamespace(session_factory=session_factory, app=app)


async def _seed_project(session_factory, project_id: str, outline_mode: str):
    async with session_factory() as db:
        project = Project(
            id=project_id,
            user_id=OWNER,
            title="占位项目",
            genre="都市",
            outline_mode=outline_mode,
            current_words=60,
            chapter_count=3,
        )
        db.add(project)
        await db.commit()


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.anyio
async def test_split_middle_chapter_one_to_one_shifts_all_related_records(env):
    project_id = "proj-split-11"
    await _seed_project(env.session_factory, project_id, "one-to-one")

    async with env.session_factory() as db:
        outlines = [
            Outline(
                id=f"outline-{number}",
                project_id=project_id,
                title=f"占位大纲{number}",
                content="",
                order_index=number,
            )
            for number in (1, 2, 3)
        ]
        db.add_all(outlines)
        for number, content in ((1, "甲" * 10), (2, "乙" * 20), (3, "丙" * 30)):
            db.add(
                Chapter(
                    id=f"chapter-{number}",
                    project_id=project_id,
                    chapter_number=number,
                    title=f"占位章节{number}",
                    content=content,
                    # 第 3 章故意写入陈旧 word_count，验证重算按 len(content) 口径。
                    word_count=999 if number == 3 else len(content),
                    status="completed",
                    outline_id=f"outline-{number}",
                    sub_index=1,
                )
            )
        db.add(
            StoryMemory(
                id="memory-3",
                project_id=project_id,
                chapter_id="chapter-3",
                memory_type="plot_point",
                content="占位记忆",
                story_timeline=3,
            )
        )
        db.add(
            Foreshadow(
                id="foreshadow-1",
                project_id=project_id,
                title="占位伏笔",
                content="占位伏笔内容",
                plant_chapter_id="chapter-2",
                plant_chapter_number=2,
                target_resolve_chapter_id="chapter-3",
                target_resolve_chapter_number=3,
            )
        )
        db.add(
            ProjectStyleAnchor(
                project_id=project_id,
                chapter_id="chapter-2",
                start_offset=0,
                end_offset=4,
                text_hash="0" * 64,
            )
        )
        db.add(
            PlotAnalysis(
                id="analysis-2",
                project_id=project_id,
                chapter_id="chapter-2",
                plot_stage="发展",
            )
        )
        await db.commit()

    parts = [
        ChapterSplitPart(title="拆分一", content="子" * 5),
        ChapterSplitPart(title="拆分二", content="丑" * 7),
        ChapterSplitPart(title="拆分三", content="寅" * 9),
    ]

    async with env.session_factory() as db:
        result = await split_chapter(
            db,
            OWNER,
            "chapter-2",
            ChapterSplitRequest(parts=parts),
        )

    assert result.source_chapter_id == "chapter-2"
    assert [item.chapter_number for item in result.created_chapters] == [2, 3, 4]
    assert result.shifted_chapters_count == 1
    assert result.shifted_outlines_count == 1
    assert result.shifted_memories_count == 1
    assert result.shifted_foreshadows_count == 1
    assert result.invalidated_anchors_count == 1
    assert result.source_had_plot_analysis is True
    assert result.project_current_words == 10 + 5 + 7 + 9 + 30

    async with env.session_factory() as db:
        chapters = (
            await db.execute(
                select(Chapter)
                .where(Chapter.project_id == project_id)
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
        assert [chapter.chapter_number for chapter in chapters] == [1, 2, 3, 4, 5]
        by_number = {chapter.chapter_number: chapter for chapter in chapters}
        assert by_number[1].content == "甲" * 10
        assert by_number[2].title == "拆分一"
        assert by_number[2].content == "子" * 5
        assert by_number[3].title == "拆分二"
        assert by_number[4].title == "拆分三"
        assert by_number[5].content == "丙" * 30
        # 1-1 模式为新分章各建一个大纲，并继承原卷。
        assert by_number[3].outline_id != by_number[2].outline_id
        assert by_number[3].sub_index == 1

        outlines = (
            await db.execute(
                select(Outline)
                .where(Outline.project_id == project_id)
                .order_by(Outline.order_index)
            )
        ).scalars().all()
        assert [outline.order_index for outline in outlines] == [1, 2, 3, 4, 5]
        assert outlines[1].title == "拆分一"
        assert [outline.title for outline in outlines[2:4]] == ["拆分二", "拆分三"]

        memory = await db.get(StoryMemory, "memory-3")
        assert memory.story_timeline == 5
        foreshadow = await db.get(Foreshadow, "foreshadow-1")
        assert foreshadow.plant_chapter_number == 2
        assert foreshadow.target_resolve_chapter_number == 5
        anchors = (
            await db.execute(
                select(func.count())
                .select_from(ProjectStyleAnchor)
                .where(ProjectStyleAnchor.chapter_id == "chapter-2")
            )
        ).scalar_one()
        assert anchors == 0
        analysis = (
            await db.execute(
                select(func.count())
                .select_from(PlotAnalysis)
                .where(PlotAnalysis.chapter_id == "chapter-2")
            )
        ).scalar_one()
        assert analysis == 1
        project = await db.get(Project, project_id)
        assert project.current_words == 10 + 5 + 7 + 9 + 30
        assert project.chapter_count == 5


@pytest.mark.anyio
async def test_split_chapter_in_one_to_many_outline_preserves_sub_index(env):
    # 场景 A：多章共享同一大纲，拆 sub_index=1 后重排为 1,2,3。
    project_a = "proj-split-1n-multi"
    await _seed_project(env.session_factory, project_a, "one-to-many")

    async with env.session_factory() as db:
        db.add(
            Outline(
                id="outline-shared",
                project_id=project_a,
                title="共享大纲",
                content="",
                order_index=1,
            )
        )
        db.add(
            Chapter(
                id="chapter-a1",
                project_id=project_a,
                chapter_number=1,
                title="占位一",
                content="甲" * 10,
                word_count=10,
                status="completed",
                outline_id="outline-shared",
                sub_index=1,
            )
        )
        db.add(
            Chapter(
                id="chapter-a2",
                project_id=project_a,
                chapter_number=2,
                title="占位二",
                content="乙" * 10,
                word_count=10,
                status="completed",
                outline_id="outline-shared",
                sub_index=2,
            )
        )
        await db.commit()

    async with env.session_factory() as db:
        result_a = await split_chapter(
            db,
            OWNER,
            "chapter-a1",
            ChapterSplitRequest(
                parts=[
                    ChapterSplitPart(title="甲一", content="甲" * 4),
                    ChapterSplitPart(title="甲二", content="甲" * 6),
                ]
            ),
        )

    assert result_a.shifted_outlines_count == 0
    async with env.session_factory() as db:
        chapters = (
            await db.execute(
                select(Chapter)
                .where(Chapter.project_id == project_a)
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
        assert [chapter.chapter_number for chapter in chapters] == [1, 2, 3]
        assert [chapter.sub_index for chapter in chapters] == [1, 2, 3]
        assert all(chapter.outline_id == "outline-shared" for chapter in chapters)
        outline_count = (
            await db.execute(
                select(func.count())
                .select_from(Outline)
                .where(Outline.project_id == project_a)
            )
        ).scalar_one()
        assert outline_count == 1

    # 场景 B：one-to-many 单章大纲也走 1-N，不新建多余 Outline。
    project_b = "proj-split-1n-single"
    await _seed_project(env.session_factory, project_b, "one-to-many")

    async with env.session_factory() as db:
        db.add(
            Outline(
                id="outline-single",
                project_id=project_b,
                title="单章大纲",
                content="",
                order_index=1,
            )
        )
        db.add(
            Chapter(
                id="chapter-b1",
                project_id=project_b,
                chapter_number=1,
                title="占位单章",
                content="丙" * 10,
                word_count=10,
                status="draft",
                outline_id="outline-single",
                sub_index=1,
            )
        )
        await db.commit()

    async with env.session_factory() as db:
        result_b = await split_chapter(
            db,
            OWNER,
            "chapter-b1",
            ChapterSplitRequest(
                parts=[
                    ChapterSplitPart(title="丙一", content="丙" * 3),
                    ChapterSplitPart(title="丙二", content="丙" * 7),
                ]
            ),
        )

    assert result_b.shifted_outlines_count == 0
    async with env.session_factory() as db:
        outline_count = (
            await db.execute(
                select(func.count())
                .select_from(Outline)
                .where(Outline.project_id == project_b)
            )
        ).scalar_one()
        assert outline_count == 1
        chapters = (
            await db.execute(
                select(Chapter)
                .where(Chapter.project_id == project_b)
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
        assert [chapter.outline_id for chapter in chapters] == [
            "outline-single",
            "outline-single",
        ]
        assert [chapter.sub_index for chapter in chapters] == [1, 2]


@pytest.mark.anyio
async def test_split_chapter_rejects_invalid_parts_without_mutation(env):
    project_id = "proj-split-invalid"
    await _seed_project(env.session_factory, project_id, "one-to-one")
    async with env.session_factory() as db:
        db.add(
            Chapter(
                id="chapter-invalid",
                project_id=project_id,
                chapter_number=1,
                title="原章",
                content="原正文",
                word_count=4,
                status="completed",
            )
        )
        await db.commit()

    payloads = [
        {"parts": [{"title": "唯一", "content": "正文"}]},
        {
            "parts": [
                {"title": f"第{index}份", "content": "正文"}
                for index in range(21)
            ]
        },
        {"parts": [{"title": "", "content": "正文"}, {"title": "二", "content": "正文"}]},
        {
            "parts": [
                {"title": "   ", "content": "正文"},
                {"title": "二", "content": "正文"},
            ]
        },
        {
            "parts": [
                {"title": "一", "content": " \n "},
                {"title": "二", "content": "正文"},
            ]
        },
    ]

    async with await _client(env.app) as client:
        for payload in payloads:
            response = await client.post(
                "/chapters/chapter-invalid/split", json=payload
            )
            assert response.status_code == 422, response.text

    async with env.session_factory() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(Chapter)
                .where(Chapter.project_id == project_id)
            )
        ).scalar_one()
        assert count == 1
        chapter = await db.get(Chapter, "chapter-invalid")
        assert chapter.content == "原正文"
        assert chapter.chapter_number == 1


@pytest.mark.anyio
async def test_split_chapter_rejects_cross_user_access(env):
    project_id = "proj-split-cross-user"
    await _seed_project(env.session_factory, project_id, "one-to-one")
    async with env.session_factory() as db:
        db.add(
            Chapter(
                id="chapter-owner",
                project_id=project_id,
                chapter_number=1,
                title="原章",
                content="原正文",
                word_count=4,
                status="completed",
            )
        )
        await db.commit()

    payload = {
        "parts": [
            {"title": "拆分一", "content": "正文一"},
            {"title": "拆分二", "content": "正文二"},
        ]
    }
    async with await _client(env.app) as client:
        response = await client.post(
            "/chapters/chapter-owner/split",
            json=payload,
            headers={"x-test-user": OTHER},
        )
        assert response.status_code == 404, response.text

    async with env.session_factory() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(Chapter)
                .where(Chapter.project_id == project_id)
            )
        ).scalar_one()
        assert count == 1
        chapter = await db.get(Chapter, "chapter-owner")
        assert chapter.content == "原正文"


@pytest.mark.anyio
async def test_split_chapter_without_outline_keeps_new_parts_unbound(env):
    project_id = "proj-split-no-outline"
    await _seed_project(env.session_factory, project_id, "one-to-one")
    async with env.session_factory() as db:
        db.add(
            Chapter(
                id="chapter-no-outline",
                project_id=project_id,
                chapter_number=1,
                title="无大纲章",
                content="甲" * 10,
                word_count=10,
                status="completed",
                outline_id=None,
            )
        )
        await db.commit()

    async with env.session_factory() as db:
        result = await split_chapter(
            db,
            OWNER,
            "chapter-no-outline",
            ChapterSplitRequest(
                parts=[
                    ChapterSplitPart(title="一", content="甲" * 3),
                    ChapterSplitPart(title="二", content="甲" * 7),
                ]
            ),
        )

    assert result.shifted_outlines_count == 0
    async with env.session_factory() as db:
        chapters = (
            await db.execute(
                select(Chapter)
                .where(Chapter.project_id == project_id)
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
        assert [chapter.outline_id for chapter in chapters] == [None, None]
        assert [chapter.sub_index for chapter in chapters] == [1, 1]
        outline_count = (
            await db.execute(
                select(func.count())
                .select_from(Outline)
                .where(Outline.project_id == project_id)
            )
        ).scalar_one()
        assert outline_count == 0


@pytest.mark.anyio
async def test_split_chapter_rolls_back_on_commit_failure(env, monkeypatch):
    project_id = "proj-split-rollback"
    await _seed_project(env.session_factory, project_id, "one-to-one")
    async with env.session_factory() as db:
        db.add(
            Chapter(
                id="chapter-rollback",
                project_id=project_id,
                chapter_number=1,
                title="原章",
                content="原正文",
                word_count=4,
                status="completed",
            )
        )
        await db.commit()

    async with env.session_factory() as db:
        async def fail_commit():
            raise RuntimeError("commit boom")

        monkeypatch.setattr(db, "commit", fail_commit)
        with pytest.raises(RuntimeError):
            await split_chapter(
                db,
                OWNER,
                "chapter-rollback",
                ChapterSplitRequest(
                    parts=[
                        ChapterSplitPart(title="一", content="正文一"),
                        ChapterSplitPart(title="二", content="正文二"),
                    ]
                ),
            )

    async with env.session_factory() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(Chapter)
                .where(Chapter.project_id == project_id)
            )
        ).scalar_one()
        assert count == 1
        chapter = await db.get(Chapter, "chapter-rollback")
        assert chapter.content == "原正文"
        assert chapter.title == "原章"


@pytest.mark.anyio
async def test_split_chapter_ignores_and_heals_cross_project_outline_in_one_to_one(env):
    await _seed_project(env.session_factory, "proj-victim", "one-to-many")
    await _seed_project(env.session_factory, "proj-attacker", "one-to-one")

    async with env.session_factory() as db:
        db.add(
            Outline(
                id="victim-outline",
                project_id="proj-victim",
                title="受害者原大纲",
                content="",
                order_index=1,
            )
        )
        db.add(
            Chapter(
                id="ch-dirty",
                project_id="proj-attacker",
                chapter_number=1,
                title="脏章",
                content="原正文",
                word_count=3,
                status="completed",
                outline_id="victim-outline",
                sub_index=2,
            )
        )
        await db.commit()

    async with env.session_factory() as db:
        result = await split_chapter(
            db,
            OWNER,
            "ch-dirty",
            ChapterSplitRequest(
                parts=[
                    ChapterSplitPart(title="拆一", content="正文一"),
                    ChapterSplitPart(title="拆二", content="正文二"),
                ]
            ),
        )

    assert result.shifted_outlines_count == 0
    assert [ch.outline_id for ch in result.created_chapters] == [None, None]

    async with env.session_factory() as db:
        victim = await db.get(Outline, "victim-outline")
        assert victim is not None
        assert victim.title == "受害者原大纲"
        assert victim.order_index == 1
        attacker_outlines = (
            await db.execute(
                select(func.count())
                .select_from(Outline)
                .where(Outline.project_id == "proj-attacker")
            )
        ).scalar_one()
        assert attacker_outlines == 0
        chapters = (
            await db.execute(
                select(Chapter)
                .where(Chapter.project_id == "proj-attacker")
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
        assert len(chapters) == 2
        assert [ch.outline_id for ch in chapters] == [None, None]
        assert [ch.sub_index for ch in chapters] == [1, 1]


@pytest.mark.anyio
async def test_split_chapter_does_not_propagate_cross_project_outline_in_one_to_many(env):
    await _seed_project(env.session_factory, "proj-victim", "one-to-many")
    await _seed_project(env.session_factory, "proj-attacker", "one-to-many")

    async with env.session_factory() as db:
        db.add(
            Outline(
                id="victim-outline",
                project_id="proj-victim",
                title="受害者原大纲",
                content="",
                order_index=1,
            )
        )
        db.add(
            Chapter(
                id="ch-dirty",
                project_id="proj-attacker",
                chapter_number=1,
                title="脏章",
                content="原正文",
                word_count=3,
                status="completed",
                outline_id="victim-outline",
                sub_index=2,
            )
        )
        await db.commit()

    async with env.session_factory() as db:
        result = await split_chapter(
            db,
            OWNER,
            "ch-dirty",
            ChapterSplitRequest(
                parts=[
                    ChapterSplitPart(title="拆一", content="正文一"),
                    ChapterSplitPart(title="拆二", content="正文二"),
                ]
            ),
        )

    assert [ch.outline_id for ch in result.created_chapters] == [None, None]

    async with env.session_factory() as db:
        victim = await db.get(Outline, "victim-outline")
        assert victim is not None
        assert victim.title == "受害者原大纲"
        assert victim.order_index == 1
        chapters = (
            await db.execute(
                select(Chapter)
                .where(Chapter.project_id == "proj-attacker")
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
        assert len(chapters) == 2
        assert [ch.outline_id for ch in chapters] == [None, None]
        assert [ch.sub_index for ch in chapters] == [1, 1]
