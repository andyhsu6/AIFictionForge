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
                enable_analysis=True,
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

    # 第59章正文只生成1次，分析尝试 1 + max_retries(1) = 2 次；第60章因前置分析缺失不再生成
    assert gen_calls == ["af-58", "af-59"]
    assert analysis_attempts == ["af-58", "af-59", "af-59"]
    assert profile_sync_calls == ["af-58"]
    assert task.status == "completed_with_analysis_pending"
    assert task.completed_chapters == 2
    assert (task.failed_chapters or []) == []
    assert [f["chapter_number"] for f in (task.analysis_failed_chapters or [])] == [59]
    assert "RemoteProtocolError" in (task.analysis_failed_chapters or [])[0]["error"]


@pytest.mark.anyio
async def test_batch_single_chapter_analysis_timeout_preserves_saved_chapter(monkeypatch):
    """单章正文已保存但分析超时：任务落 completed_with_analysis_pending，正文绝不计失败。"""
    from app.models.analysis_task import AnalysisTask

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-to", user_id="u-to", title="stub-project"))
        session.add(
            Chapter(
                id="to-58",
                project_id="p-to",
                chapter_number=58,
                title="stub-58",
                status="draft",
            )
        )
        session.add(
            BatchGenerationTask(
                id="b-to",
                project_id="p-to",
                user_id="u-to",
                start_chapter_number=58,
                chapter_count=1,
                chapter_ids=["to-58"],
                total_chapters=1,
                target_word_count=3000,
                max_retries=0,
                enable_analysis=True,
                status="pending",
            )
        )
        await session.commit()

    analysis_attempts = []

    async def _fake_generate(**kwargs):
        ch = kwargs["chapter"]
        ch.content = "正文-58"
        ch.status = "completed"
        await kwargs["db_session"].commit()
        return {"summary": "ok", "style_check": {}}

    async def _fake_analyze(**kwargs):
        analysis_attempts.append(kwargs["chapter_id"])
        async with session_factory() as s:
            at = await s.get(AnalysisTask, kwargs["task_id"])
            at.status = "failed"
            at.error_message = "分析任务超时（超过10分钟）"
            await s.commit()
        return False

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
    monkeypatch.setattr(chapters_api, "_spawn_character_profile_sync", lambda *a, **k: None)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-to",
            user_id="u-to",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-to")
            chapter = await session.get(Chapter, "to-58")
    finally:
        await engine.dispose()

    assert analysis_attempts == ["to-58"]
    assert task.status == "completed_with_analysis_pending"
    assert task.completed_chapters == 1
    assert (task.failed_chapters or []) == []
    failed = task.analysis_failed_chapters or []
    assert [f["chapter_number"] for f in failed] == [58]
    assert failed[0]["stage"] == "analysis"
    assert "超时" in failed[0]["error"]
    # 正文已保存，不得因后置分析失败而回退章节状态
    assert chapter.status == "completed"
    assert chapter.content == "正文-58"


@pytest.mark.anyio
async def test_analysis_stage_failure_before_analysis_is_not_misclassified(monkeypatch):
    """`in_analysis_stage` 边界（issue #289 审核 MINOR-1）。

    `enable_analysis=True` 但异常发生在**真正进入分析之前**（此处为分析任务行创建失败），
    必须记为正文失败，绝不能写进 `analysis_failed_chapters`。
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-stage", user_id="u-stage", title="stub-project"))
        session.add(
            Chapter(
                id="st-58",
                project_id="p-stage",
                chapter_number=58,
                title="stub-58",
                status="draft",
            )
        )
        session.add(
            BatchGenerationTask(
                id="b-stage",
                project_id="p-stage",
                user_id="u-stage",
                start_chapter_number=58,
                chapter_count=1,
                chapter_ids=["st-58"],
                total_chapters=1,
                target_word_count=3000,
                max_retries=0,
                enable_analysis=True,
                status="pending",
            )
        )
        await session.commit()

    async def _fake_generate(**kwargs):
        ch = kwargs["chapter"]
        ch.content = "正文-58"
        ch.status = "completed"
        await kwargs["db_session"].commit()
        return {"summary": "ok", "style_check": {}}

    def _explode_analysis_task(*args, **kwargs):
        raise RuntimeError("分析任务行创建失败")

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
    monkeypatch.setattr(chapters_api, "AnalysisTask", _explode_analysis_task)
    monkeypatch.setattr(chapters_api, "_spawn_character_profile_sync", lambda *a, **k: None)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    try:
        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-stage",
            user_id="u-stage",
            ai_service=object(),
            enable_mcp=False,
        )
        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, "b-stage")
    finally:
        await engine.dispose()

    assert (task.analysis_failed_chapters or []) == [], (
        "分析阶段之前的失败被误归为分析失败"
    )
    assert [f["chapter_number"] for f in (task.failed_chapters or [])] == [58]
    assert task.status == "failed"


@pytest.mark.anyio
async def test_analyze_chapter_background_timeout_scales_with_content_and_marks_failed(
    monkeypatch,
):
    """字数缩放超时并钳制上限；真实触发 TimeoutError 时分析任务落 failed。"""
    from app.models.analysis_task import AnalysisTask

    monkeypatch.setattr(chapters_api, "ANALYSIS_TASK_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(chapters_api, "ANALYSIS_TASK_TIMEOUT_MAX_SECONDS", 180)

    assert chapters_api.compute_analysis_timeout_seconds(0) == 60
    assert chapters_api.compute_analysis_timeout_seconds(3000) == 60
    # 超出 3000 字的部分每满 3000 字加 60s（向上取整）
    assert chapters_api.compute_analysis_timeout_seconds(3001) == 120
    assert chapters_api.compute_analysis_timeout_seconds(6000) == 120
    assert chapters_api.compute_analysis_timeout_seconds(6001) == 180
    # 上限钳制
    assert chapters_api.compute_analysis_timeout_seconds(200000) == 180

    # 触发真实 TimeoutError 分支：超时 1 秒，实现体睡 5 秒
    monkeypatch.setattr(chapters_api, "ANALYSIS_TASK_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(chapters_api, "ANALYSIS_TASK_TIMEOUT_MAX_SECONDS", 1)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-timeout", user_id="u-timeout", title="stub-project"))
        session.add(
            Chapter(
                id="c-timeout",
                project_id="p-timeout",
                chapter_number=1,
                title="stub-timeout",
            )
        )
        session.add(
            AnalysisTask(
                id="at-timeout",
                chapter_id="c-timeout",
                user_id="u-timeout",
                project_id="p-timeout",
                status="pending",
                progress=0,
            )
        )
        await session.commit()

    async def _slow_impl(**kwargs):
        await asyncio.sleep(5)
        return True

    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(chapters_api, "_analyze_chapter_background_impl", _slow_impl)
    monkeypatch.setattr(chapters_api, "get_engine", _fake_get_engine)

    try:
        result = await chapters_api.analyze_chapter_background(
            chapter_id="c-timeout",
            user_id="u-timeout",
            project_id="p-timeout",
            task_id="at-timeout",
            content_chars=0,
            sync_profile=False,
        )
        async with session_factory() as session:
            analysis_task = await session.get(AnalysisTask, "at-timeout")
    finally:
        await engine.dispose()

    assert result is False
    assert analysis_task.status == "failed"
    assert "超时" in (analysis_task.error_message or "")
    assert "1分钟" in (analysis_task.error_message or "")


@pytest.mark.anyio
async def test_batch_honors_enable_analysis_false_and_skips_previous_analysis_check(
    monkeypatch,
):
    """enable_analysis=False 不再被硬编码为 True：跳过前置分析检查与后置分析，连续落 completed。"""
    from types import SimpleNamespace

    from app.schemas.chapter import BatchGenerateRequest

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with session_factory() as session:
        session.add(Project(id="p-noana", user_id="u-noana", title="stub-project"))
        for number in (1, 2):
            session.add(
                Chapter(
                    id=f"n-{number}",
                    project_id="p-noana",
                    chapter_number=number,
                    title=f"stub-{number}",
                    status="draft",
                )
            )
        await session.commit()

    spawned = []

    def _fake_spawn(coro, *, batch_id: str, user_id: str, **kwargs):
        spawned.append(batch_id)
        coro.close()
        return None

    async def _prerequisites_ok(db, chapter):
        return True, "", []

    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(chapters_api, "_spawn_batch_generation", _fake_spawn)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    chapters_api.batch_background_tasks_by_id.clear()

    try:
        async with session_factory() as session:
            response = await chapters_api.batch_generate_chapters_in_order(
                "p-noana",
                BatchGenerateRequest(
                    start_chapter_number=1,
                    count=2,
                    content_language="auto",
                    enable_analysis=False,
                ),
                SimpleNamespace(state=SimpleNamespace(user_id="u-noana")),
                session,
            )
        assert spawned == [response.batch_id]

        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, response.batch_id)
            assert task.enable_analysis is False, "enable_analysis 被硬编码覆盖"

        analysis_check_calls = []
        analysis_calls = []
        gen_calls = []

        async def _fake_generate(**kwargs):
            ch = kwargs["chapter"]
            gen_calls.append(ch.id)
            ch.content = f"正文-{ch.chapter_number}"
            ch.status = "completed"
            await kwargs["db_session"].commit()
            return {"summary": "ok", "style_check": {}}

        async def _analysis_ready(db, chapter):
            # 若 enable_analysis=False 仍调用该检查，这里会直接判失败
            analysis_check_calls.append(chapter.id)
            return False, "上一章的章节分析尚未完成"

        async def _fake_analyze(**kwargs):
            analysis_calls.append(kwargs["chapter_id"])
            return True

        async def _no_sleep(*args, **kwargs):
            return None

        monkeypatch.setattr(chapters_api, "generate_single_chapter_for_batch", _fake_generate)
        monkeypatch.setattr(chapters_api, "analyze_chapter_background", _fake_analyze)
        monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
        monkeypatch.setattr(chapters_api, "_spawn_character_profile_sync", lambda *a, **k: None)
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)

        await chapters_api.execute_batch_generation_in_order(
            batch_id=response.batch_id,
            user_id="u-noana",
            ai_service=object(),
            enable_mcp=False,
        )

        async with session_factory() as session:
            task = await session.get(BatchGenerationTask, response.batch_id)
            chapters = [
                await session.get(Chapter, "n-1"),
                await session.get(Chapter, "n-2"),
            ]
    finally:
        chapters_api.batch_background_tasks_by_id.clear()
        await engine.dispose()

    assert analysis_check_calls == [], "enable_analysis=False 仍执行了前置分析检查"
    assert analysis_calls == [], "enable_analysis=False 仍执行了后置分析"
    assert gen_calls == ["n-1", "n-2"]
    assert task.status == "completed"
    assert task.completed_chapters == 2
    assert (task.failed_chapters or []) == []
    assert [ch.status for ch in chapters] == ["completed", "completed"]
