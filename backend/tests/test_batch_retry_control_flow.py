"""批量生成外层重试控制流测试（BLOCKER 回归）。

背景：`execute_batch_generation_in_order` 的单章 `while` 循环里，allowance 用尽的
`else` 分支只记账 + 打日志、**没有 break**。控制流回到
`while retry_count <= task.max_retries and not chapter_success` 时两个条件仍成立，
于是同一章被反复重试、`failed_chapters` 重复记账，
`NonRetryableChapterGenerationError`（allowance=0）承诺的「0 次外层重试」形同虚设。

这里驱动**真实的** `execute_batch_generation_in_order`：DB 用内存 SQLite、引擎与单章
生成函数都是假体，但循环/记账/汇总全部走生产代码，因此断言的是「实际调用次数」。
"""
import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.database
from app.api import chapters as chapters_api
from app.database import Base
from app.models.batch_generation_task import BatchGenerationTask
from app.models.chapter import Chapter
from app.models.project import Project

CHAPTER_NUMBER = 58


class _CountingGenerator:
    """恒定抛指定异常的假单章生成函数，记录被调用次数。"""

    def __init__(self, exc: BaseException):
        self.exc = exc
        self.calls = 0

    async def __call__(self, **kwargs):
        self.calls += 1
        raise self.exc


async def _run_batch(monkeypatch, exc: BaseException):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-flow", user_id="u-flow", title="stub-project"))
        session.add(
            Chapter(
                id="c-flow",
                project_id="p-flow",
                chapter_number=CHAPTER_NUMBER,
                title="stub-chapter",
            )
        )
        session.add(
            BatchGenerationTask(
                id="b-flow",
                project_id="p-flow",
                user_id="u-flow",
                start_chapter_number=CHAPTER_NUMBER,
                chapter_count=1,
                chapter_ids=["c-flow"],
                total_chapters=1,
                target_word_count=6000,
                max_retries=3,
                enable_analysis=False,
                status="pending",
            )
        )
        await session.commit()

    generator = _CountingGenerator(exc)

    async def _fake_get_engine(user_id: str):
        return engine

    async def _prerequisites_ok(db, chapter):
        return True, "", []

    async def _analysis_ready(db, chapter):
        return True, ""

    async def _no_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(
        chapters_api, "generate_single_chapter_for_batch", generator
    )
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(
        chapters_api, "check_previous_analysis_ready", _analysis_ready
    )
    # 退避等待对断言无意义，直接跳过（否则截断类用例要真睡 2 秒）
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-flow",
            user_id="u-flow",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-flow")
            return generator, task
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_non_retryable_error_is_not_replayed(monkeypatch):
    """NonRetryable（allowance=0）：外层只调用 1 次，失败明细只有 1 条。"""
    generator, task = await _run_batch(
        monkeypatch, chapters_api.NonRetryableChapterGenerationError("空正文")
    )

    assert generator.calls == 1, f"不可重试错误仍被外层重放：{generator.calls} 次"
    assert [f["chapter_number"] for f in (task.failed_chapters or [])] == [CHAPTER_NUMBER]
    assert task.status == "failed"
    assert task.current_retry_count == 0


@pytest.mark.anyio
async def test_truncation_error_retries_at_most_once(monkeypatch):
    """截断类（allowance=1）：首发生成 + 1 次外层重试，共 2 次；明细仍只有 1 条。"""
    generator, task = await _run_batch(
        monkeypatch, chapters_api.ChapterGenerationTruncatedError("半截正文")
    )

    assert generator.calls == 2, f"截断类外层重试次数不符：{generator.calls} 次"
    assert [f["chapter_number"] for f in (task.failed_chapters or [])] == [CHAPTER_NUMBER]
    assert task.status == "failed"


@pytest.mark.anyio
async def test_batch_cascade_stops_after_root_failure(monkeypatch):
    """根因章失败后，后续章不再逐章重试/退避（级联快停）。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-cascade", user_id="u-cascade", title="stub-project"))
        for number in (58, 59, 60):
            session.add(
                Chapter(
                    id=f"c-{number}",
                    project_id="p-cascade",
                    chapter_number=number,
                    title=f"stub-{number}",
                )
            )
        session.add(
            BatchGenerationTask(
                id="b-cascade",
                project_id="p-cascade",
                user_id="u-cascade",
                start_chapter_number=58,
                chapter_count=3,
                chapter_ids=["c-58", "c-59", "c-60"],
                total_chapters=3,
                target_word_count=6000,
                max_retries=3,
                enable_analysis=False,
                status="pending",
            )
        )
        await session.commit()

    generator = _CountingGenerator(
        chapters_api.NonRetryableChapterGenerationError("空正文")
    )
    sleep_calls = {"count": 0}

    async def _prerequisites(db, chapter):
        if chapter.chapter_number == 58:
            return True, "", []
        return False, "需要先完成前置章节：第 58 章", []

    async def _analysis_ready(db, chapter):
        return True, ""

    async def _counting_sleep(*args, **kwargs):
        sleep_calls["count"] += 1

    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(chapters_api, "generate_single_chapter_for_batch", generator)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _counting_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-cascade",
            user_id="u-cascade",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-cascade")
    finally:
        await engine.dispose()

    # 只有第 58 章真正调用生成；59/60 因前置阻塞直接结束，不重试不退避
    assert generator.calls == 1
    assert sleep_calls["count"] == 0
    assert [f["chapter_number"] for f in (task.failed_chapters or [])] == [58, 59]
    assert "后续章节批量跳过" in (task.failed_chapters or [])[-1]["error"]
    assert task.status == "failed"


@pytest.mark.anyio
async def test_batch_cascade_stops_on_analysis_block(monkeypatch):
    """前置分析未完成且根因章在本批失败时，同样级联快停（不退避）。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-analysis", user_id="u-analysis", title="stub-project"))
        for number in (58, 59, 60):
            session.add(
                Chapter(
                    id=f"a-{number}",
                    project_id="p-analysis",
                    chapter_number=number,
                    title=f"stub-{number}",
                )
            )
        session.add(
            BatchGenerationTask(
                id="b-analysis",
                project_id="p-analysis",
                user_id="u-analysis",
                start_chapter_number=58,
                chapter_count=3,
                chapter_ids=["a-58", "a-59", "a-60"],
                total_chapters=3,
                target_word_count=6000,
                max_retries=3,
                enable_analysis=False,
                status="pending",
            )
        )
        await session.commit()

    generator = _CountingGenerator(
        chapters_api.NonRetryableChapterGenerationError("空正文")
    )
    sleep_calls = {"count": 0}

    async def _prerequisites(db, chapter):
        return True, "", []

    async def _analysis_ready(db, chapter):
        if chapter.chapter_number == 58:
            return True, ""
        return False, "上一章（第 58 章）的章节分析尚未完成"

    async def _counting_sleep(*args, **kwargs):
        sleep_calls["count"] += 1

    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(chapters_api, "generate_single_chapter_for_batch", generator)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _counting_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-analysis",
            user_id="u-analysis",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-analysis")
    finally:
        await engine.dispose()

    assert generator.calls == 1
    assert sleep_calls["count"] == 0
    assert [f["chapter_number"] for f in (task.failed_chapters or [])] == [58, 59]
    assert task.status == "failed"


@pytest.mark.anyio
async def test_batch_retries_only_analysis_without_regenerating_chapter(monkeypatch):
    """正文已生成成功但同步分析瞬时失败时，只重试分析而不重生成正文，且批量收尾再同步档案。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-sync-retry", user_id="u-sync", title="stub-project"))
        for number in (58, 59):
            session.add(
                Chapter(
                    id=f"s-{number}",
                    project_id="p-sync-retry",
                    chapter_number=number,
                    title=f"stub-{number}",
                    status="draft",
                )
            )
        session.add(
            BatchGenerationTask(
                id="b-sync-retry",
                project_id="p-sync-retry",
                user_id="u-sync",
                start_chapter_number=58,
                chapter_count=2,
                chapter_ids=["s-58", "s-59"],
                total_chapters=2,
                target_word_count=3000,
                max_retries=2,
                enable_analysis=True,
                status="pending",
            )
        )
        await session.commit()

    gen_calls = []
    analysis_calls = []
    profile_sync_calls = []

    async def _fake_generate(**kwargs):
        ch = kwargs["chapter"]
        gen_calls.append(ch.id)
        ch.content = f"正文-{ch.chapter_number}"
        ch.status = "completed"
        await kwargs["db_session"].commit()
        return {"summary": "ok", "style_check": {}}

    async def _fake_analyze(**kwargs):
        analysis_calls.append((kwargs["chapter_id"], kwargs.get("sync_profile")))
        if kwargs["chapter_id"] == "s-59" and len([c for c in analysis_calls if c[0] == "s-59"]) == 1:
            return False
        return True

    def _fake_spawn_sync(user_id, project_id, chapter_id):
        profile_sync_calls.append(chapter_id)

    async def _prerequisites_ok(db, chapter):
        return True, "", []

    async def _analysis_ready(db, chapter):
        return True, ""

    async def _fake_get_engine(user_id: str):
        return engine

    async def _no_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(chapters_api, "generate_single_chapter_for_batch", _fake_generate)
    monkeypatch.setattr(chapters_api, "analyze_chapter_background", _fake_analyze)
    monkeypatch.setattr(chapters_api, "_spawn_character_profile_sync", _fake_spawn_sync)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-sync-retry",
            user_id="u-sync",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-sync-retry")
    finally:
        await engine.dispose()

    assert gen_calls == ["s-58", "s-59"], f"第59章正文被重复生成或漏生成: {gen_calls}"
    assert analysis_calls == [("s-58", False), ("s-59", False), ("s-59", False)]
    assert profile_sync_calls == ["s-59"]
    assert task.status == "completed"
    assert task.completed_chapters == 2
    assert (task.failed_chapters or []) == []


@pytest.mark.anyio
async def test_batch_analysis_exhausted_records_real_error_and_does_not_regenerate_text(monkeypatch):
    """同步分析耗尽重试后才记失败（保留真实分析错误信息），期间不得重生成正文，且后续章级联快停。"""
    from app.models.analysis_task import AnalysisTask

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-ana-fail", user_id="u-ana-fail", title="stub-project"))
        for number in (58, 59, 60):
            session.add(
                Chapter(
                    id=f"af-{number}",
                    project_id="p-ana-fail",
                    chapter_number=number,
                    title=f"stub-{number}",
                    status="draft",
                )
            )
        session.add(
            BatchGenerationTask(
                id="b-ana-fail",
                project_id="p-ana-fail",
                user_id="u-ana-fail",
                start_chapter_number=58,
                chapter_count=3,
                chapter_ids=["af-58", "af-59", "af-60"],
                total_chapters=3,
                target_word_count=3000,
                max_retries=1,
                enable_analysis=True,
                status="pending",
            )
        )
        await session.commit()

    gen_calls = []
    analysis_attempts = []
    profile_sync_calls = []

    async def _fake_generate(**kwargs):
        ch = kwargs["chapter"]
        gen_calls.append(ch.id)
        ch.content = f"正文-{ch.chapter_number}"
        ch.status = "completed"
        await kwargs["db_session"].commit()
        return {"summary": "ok", "style_check": {}}

    async def _fake_analyze(**kwargs):
        analysis_attempts.append(kwargs["chapter_id"])
        if kwargs["chapter_id"] == "af-58":
            return True
        async with session_factory() as s:
            at = await s.get(AnalysisTask, kwargs["task_id"])
            at.status = "failed"
            at.error_message = "AI分析失败：RemoteProtocolError"
            await s.commit()
        return False

    def _fake_spawn_sync(user_id, project_id, chapter_id):
        profile_sync_calls.append(chapter_id)

    async def _prerequisites_ok(db, chapter):
        return True, "", []

    async def _analysis_ready(db, chapter):
        if chapter.chapter_number == 60:
            return False, "上一章（第 59 章）内容分析尚未完成"
        return True, ""

    async def _fake_get_engine(user_id: str):
        return engine

    async def _no_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(chapters_api, "generate_single_chapter_for_batch", _fake_generate)
    monkeypatch.setattr(chapters_api, "analyze_chapter_background", _fake_analyze)
    monkeypatch.setattr(chapters_api, "_spawn_character_profile_sync", _fake_spawn_sync)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-ana-fail",
            user_id="u-ana-fail",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-ana-fail")
    finally:
        await engine.dispose()

    # 第59章正文只生成1次，分析尝试 1 + max_retries(1) = 2 次；第60章级联跳过
    assert gen_calls == ["af-58", "af-59"]
    assert analysis_attempts == ["af-58", "af-59", "af-59"]
    assert profile_sync_calls == ["af-58"]
    assert task.status == "failed"
    assert task.completed_chapters == 1
    assert [f["chapter_number"] for f in (task.failed_chapters or [])] == [59, 60]
    assert "RemoteProtocolError" in (task.failed_chapters or [])[0]["error"]
