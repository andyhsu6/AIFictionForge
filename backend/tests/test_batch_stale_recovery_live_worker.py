"""issue #327：陈旧回收不得误杀仍在本进程运行的批量 worker。

事故形态：SQLite 写锁被长事务占用时，心跳 ticker 的 UPDATE 也 30s 超时，10 分钟后
`_recover_stale_batch_tasks` 把仍活着的任务标成「worker 心跳超时（可能是服务重启）」，
真实原因被覆盖，成稿丢失。修复后：判死前先查进程内注册表，存活则只补刷心跳。

夹具全部为中性占位，不含任何导入原文（AGENTS.md 脱敏硬约束）。
"""
import asyncio
from contextlib import suppress
from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import chapters as chapters_api
from app.database import Base
from app.models.batch_generation_task import BatchGenerationTask

NOW = datetime.now()


def _make_task(task_id: str, **kwargs) -> BatchGenerationTask:
    return BatchGenerationTask(
        id=task_id,
        project_id="p-live",
        user_id="u-live",
        start_chapter_number=1,
        chapter_count=1,
        chapter_ids=["c-live"],
        total_chapters=1,
        status="running",
        **kwargs,
    )


async def _make_session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    return engine, factory


async def _seed(factory, task: BatchGenerationTask) -> None:
    async with factory() as session:
        session.add(task)
        await session.commit()


@pytest.mark.anyio
async def test_stale_task_with_live_worker_is_not_recovered():
    """worker 仍存活 → 不标 failed，只把心跳补到当前时间。"""
    engine, factory = await _make_session_factory()
    chapters_api.batch_background_tasks_by_id.clear()
    stale = NOW - timedelta(minutes=11)
    await _seed(factory, _make_task("b-live", heartbeat_at=stale))

    async def _pending():
        await asyncio.sleep(5)

    live = asyncio.create_task(_pending())
    chapters_api.batch_background_tasks_by_id["b-live"] = live
    try:
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-live")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == set()

        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-live")
            assert row.status == "running"
            assert row.heartbeat_at > stale, "存活 worker 的陈旧心跳未被补刷"
            assert row.error_message is None
    finally:
        live.cancel()
        with suppress(asyncio.CancelledError):
            await live
        chapters_api.batch_background_tasks_by_id.clear()
        await engine.dispose()


@pytest.mark.anyio
async def test_stale_task_without_live_worker_is_recovered():
    """注册表无该任务（进程重启后的真实僵尸）→ 仍按原逻辑标 failed。"""
    engine, factory = await _make_session_factory()
    chapters_api.batch_background_tasks_by_id.clear()
    await _seed(
        factory, _make_task("b-dead", heartbeat_at=NOW - timedelta(minutes=11))
    )
    try:
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-dead")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == {
                "b-dead"
            }

        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-dead")
            assert row.status == "failed"
            assert "心跳超时" in row.error_message
    finally:
        chapters_api.batch_background_tasks_by_id.clear()
        await engine.dispose()


@pytest.mark.anyio
async def test_finished_worker_in_registry_does_not_block_recovery():
    """注册表里残留的是已结束的协程 → 视为 worker 已消失，正常回收。"""
    engine, factory = await _make_session_factory()
    chapters_api.batch_background_tasks_by_id.clear()
    await _seed(factory, _make_task("b-done", heartbeat_at=NOW - timedelta(minutes=11)))
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished
    chapters_api.batch_background_tasks_by_id["b-done"] = finished
    try:
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-done")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == {
                "b-done"
            }
    finally:
        chapters_api.batch_background_tasks_by_id.clear()
        await engine.dispose()


@pytest.mark.anyio
async def test_registry_entry_is_removed_when_spawned_task_finishes(monkeypatch):
    """正常结束的批量协程必须从注册表摘除，否则后续同 id 任务永远不被回收。"""
    import app.database

    engine, factory = await _make_session_factory()
    chapters_api.batch_background_tasks.clear()
    chapters_api.batch_background_tasks_by_id.clear()
    await _seed(factory, _make_task("b-spawn", heartbeat_at=NOW))

    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)

    async def _quick():
        await asyncio.sleep(0.01)

    task = chapters_api._spawn_batch_generation(
        _quick(), batch_id="b-spawn", user_id="u-live", heartbeat_interval=0.01
    )
    assert chapters_api.batch_background_tasks_by_id.get("b-spawn") is task
    try:
        await task
        assert "b-spawn" not in chapters_api.batch_background_tasks_by_id
    finally:
        chapters_api.batch_background_tasks.clear()
        chapters_api.batch_background_tasks_by_id.clear()
        await engine.dispose()


class _RecorderLogger:
    """logger 替身：项目自研 get_logger 关了 propagate，caplog 不可靠。"""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def warning(self, msg, *args, **kwargs):
        self.warnings.append(msg % args if args else str(msg))

    def error(self, msg, *args, **kwargs):
        self.errors.append(msg % args if args else str(msg))

    def info(self, msg, *args, **kwargs):
        pass

    def debug(self, msg, *args, **kwargs):
        pass


@pytest.fixture(autouse=True)
def _reset_batch_live_stale_state():
    """每个测试前后清理进程内全局注册表，避免失联计时/告警状态跨用例串味。"""

    def _clear() -> None:
        chapters_api.batch_background_tasks.clear()
        chapters_api.batch_background_tasks_by_id.clear()
        chapters_api._batch_live_stale_since.clear()
        chapters_api._batch_live_stale_tasks.clear()
        chapters_api._batch_live_stale_error_logged.clear()

    _clear()
    try:
        yield
    finally:
        _clear()


@pytest.mark.anyio
async def test_repeated_polling_does_not_reset_stale_timer_and_logs_2x_error(
    monkeypatch,
):
    """连续轮询只补刷心跳，不重置累计失联计时；达到 2x 阈值稳定刷 ERROR。"""
    engine, factory = await _make_session_factory()
    base_time = datetime(2026, 1, 2, 3, 0, 0)
    clock = [base_time]
    monkeypatch.setattr(chapters_api, "_batch_now", lambda: clock[0])
    recorder = _RecorderLogger()
    monkeypatch.setattr(chapters_api, "logger", recorder)
    await _seed(factory, _make_task("b-poll", heartbeat_at=base_time))

    async def _pending():
        await asyncio.sleep(30)

    live = asyncio.create_task(_pending())
    chapters_api.batch_background_tasks_by_id["b-poll"] = live
    try:
        clock[0] = base_time + timedelta(minutes=11)
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-poll")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == set()
            assert task.status == "running"
            assert task.error_message is None
        assert chapters_api._batch_live_stale_since["b-poll"] == base_time
        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-poll")
            assert row.heartbeat_at == clock[0], "存活 worker 的陈旧心跳未被补刷"
            assert row.status == "running"
        assert recorder.warnings, "首次失联应记录 warning"
        assert not recorder.errors

        clock[0] = base_time + timedelta(minutes=21)
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-poll")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == set()
            assert task.status == "running"
            assert task.error_message is None
        assert (
            chapters_api._batch_live_stale_since["b-poll"] == base_time
        ), "补刷心跳不得重置累计失联计时"
        assert any("21" in err for err in recorder.errors), "跨越 2x 阈值应记录 ERROR"
    finally:
        live.cancel()
        with suppress(asyncio.CancelledError):
            await live
        await engine.dispose()


@pytest.mark.anyio
async def test_live_stale_reaches_alert_threshold_writes_hint_without_killing(
    monkeypatch,
):
    """累计失联超过告警阈值只写可取消提示，绝不把存活任务标 failed。"""
    engine, factory = await _make_session_factory()
    base_time = datetime(2026, 1, 2, 4, 0, 0)
    clock = [base_time]
    monkeypatch.setattr(chapters_api, "_batch_now", lambda: clock[0])
    recorder = _RecorderLogger()
    monkeypatch.setattr(chapters_api, "logger", recorder)
    await _seed(factory, _make_task("b-hint", heartbeat_at=base_time))

    async def _pending():
        await asyncio.sleep(30)

    live = asyncio.create_task(_pending())
    chapters_api.batch_background_tasks_by_id["b-hint"] = live
    try:
        for minutes in (11, 21, 35, 61):
            clock[0] = base_time + timedelta(minutes=minutes)
            async with factory() as session:
                task = await session.get(BatchGenerationTask, "b-hint")
                assert (
                    await chapters_api._recover_stale_batch_tasks(session, [task])
                    == set()
                )
                assert task.status == "running"
                if minutes == 61:
                    assert task.error_message is not None
                    assert task.error_message.startswith(
                        chapters_api._BATCH_LIVE_STALE_HINT_PREFIX
                    )
                    assert "取消" in task.error_message

        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-hint")
            assert row.status == "running", "存活 worker 绝不误杀"
            assert row.error_message.startswith(
                chapters_api._BATCH_LIVE_STALE_HINT_PREFIX
            )
            assert "取消" in row.error_message
            hint_at_threshold = row.error_message

        clock[0] = base_time + timedelta(minutes=62)
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-hint")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == set()
            assert task.status == "running"

        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-hint")
            assert row.status == "running"
            assert row.error_message == hint_at_threshold
    finally:
        live.cancel()
        with suppress(asyncio.CancelledError):
            await live
        await engine.dispose()


@pytest.mark.anyio
async def test_live_stale_hint_does_not_overwrite_non_hint_error_message(monkeypatch):
    """非本模块写入的真实 error_message 不得被失联提示覆盖。"""
    engine, factory = await _make_session_factory()
    base_time = datetime(2026, 1, 2, 5, 0, 0)
    clock = [base_time]
    monkeypatch.setattr(chapters_api, "_batch_now", lambda: clock[0])
    monkeypatch.setattr(chapters_api, "logger", _RecorderLogger())
    await _seed(
        factory,
        _make_task(
            "b-keep-err",
            heartbeat_at=base_time,
            error_message="自定义诊断信息",
        ),
    )

    async def _pending():
        await asyncio.sleep(30)

    live = asyncio.create_task(_pending())
    chapters_api.batch_background_tasks_by_id["b-keep-err"] = live
    try:
        clock[0] = base_time + timedelta(minutes=65)
        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-keep-err")
            assert await chapters_api._recover_stale_batch_tasks(session, [task]) == set()
            assert task.error_message == "自定义诊断信息"
            assert task.status == "running"

        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-keep-err")
            assert row.error_message == "自定义诊断信息", "真实错误被失联提示覆盖"
            assert row.status == "running"
    finally:
        live.cancel()
        with suppress(asyncio.CancelledError):
            await live
        await engine.dispose()


@pytest.mark.anyio
async def test_real_heartbeat_ticker_clears_stale_tracking_and_hint(monkeypatch):
    """真实心跳 ticker 写库成功后清除失联计时与可取消提示，且不改状态。"""
    import app.database

    engine, factory = await _make_session_factory()
    base_time = datetime(2026, 1, 2, 6, 0, 0)
    old_hint = chapters_api._format_live_stale_hint(65)
    await _seed(
        factory,
        _make_task("b-hb-recover", heartbeat_at=base_time, error_message=old_hint),
    )
    chapters_api._batch_live_stale_since["b-hb-recover"] = base_time

    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)

    ticker = asyncio.create_task(
        chapters_api._batch_heartbeat_loop("b-hb-recover", "u-live", interval=0.01)
    )
    try:
        row = None
        for _ in range(200):
            async with factory() as session:
                row = await session.get(BatchGenerationTask, "b-hb-recover")
                if row.heartbeat_at and row.heartbeat_at != base_time:
                    break
            await asyncio.sleep(0.01)
        assert row is not None and row.heartbeat_at != base_time, "ticker 未写入心跳"
        assert "b-hb-recover" not in chapters_api._batch_live_stale_since
        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-hb-recover")
            assert row.heartbeat_at != base_time
            assert row.error_message is None
            assert row.status == "running"
    finally:
        ticker.cancel()
        with suppress(asyncio.CancelledError):
            await ticker
        await engine.dispose()


@pytest.mark.anyio
async def test_touch_batch_heartbeat_and_done_callback_clear_stale_state(monkeypatch):
    """主协程推进进度与协程结束两条路径都必须清理失联计时。"""
    import app.database

    engine, factory = await _make_session_factory()
    base_time = datetime(2026, 1, 2, 7, 0, 0)

    # 子验证 A：_touch_batch_heartbeat 恢复
    await _seed(
        factory,
        _make_task(
            "b-progress",
            heartbeat_at=base_time,
            error_message=chapters_api._format_live_stale_hint(70),
        ),
    )
    chapters_api._batch_live_stale_since["b-progress"] = base_time
    async with factory() as session:
        await chapters_api._touch_batch_heartbeat(session, "b-progress")
    assert "b-progress" not in chapters_api._batch_live_stale_since
    async with factory() as session:
        row = await session.get(BatchGenerationTask, "b-progress")
        assert row.error_message is None
        assert row.status == "running"

    # 子验证 B：done_callback 清理
    async def _fake_get_engine(user_id: str):
        return engine

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)

    started = asyncio.Event()
    release = asyncio.Event()

    async def _short():
        started.set()
        await release.wait()

    task = chapters_api._spawn_batch_generation(
        _short(),
        batch_id="b-done-clean",
        user_id="u-live",
    )
    await started.wait()
    assert chapters_api.batch_background_tasks_by_id.get("b-done-clean") is task
    chapters_api._batch_live_stale_since["b-done-clean"] = base_time
    release.set()
    await task
    for _ in range(50):
        if "b-done-clean" not in chapters_api.batch_background_tasks_by_id:
            break
        await asyncio.sleep(0)
    assert "b-done-clean" not in chapters_api._batch_live_stale_since
    assert "b-done-clean" not in chapters_api.batch_background_tasks_by_id
    await engine.dispose()


@pytest.mark.anyio
async def test_lightweight_patrol_idle_zero_db_and_alerts_without_polling(monkeypatch):
    """轻量巡检：空闲零 DB 访问；无前端轮询也能写可取消提示且不误杀。"""
    import app.database

    engine, factory = await _make_session_factory()
    base_time = datetime(2026, 1, 2, 8, 0, 0)
    clock = [base_time]
    monkeypatch.setattr(chapters_api, "_batch_now", lambda: clock[0])
    monkeypatch.setattr(chapters_api, "logger", _RecorderLogger())

    async def _no_db(user_id: str):
        raise AssertionError("空闲巡检不得访问数据库")

    monkeypatch.setattr(app.database, "get_engine", _no_db)

    assert chapters_api.batch_background_tasks_by_id == {}
    assert await chapters_api._patrol_live_batch_tasks_once() == set()

    await _seed(factory, _make_task("b-patrol", heartbeat_at=base_time))

    async def _pending():
        await asyncio.sleep(30)

    live = asyncio.create_task(_pending())
    chapters_api.batch_background_tasks_by_id["b-patrol"] = live
    try:
        clock[0] = base_time + timedelta(minutes=65)
        assert await chapters_api._patrol_live_batch_tasks_once(engine=engine) == set()
        async with factory() as session:
            row = await session.get(BatchGenerationTask, "b-patrol")
            assert row.status == "running"
            assert row.error_message.startswith(
                chapters_api._BATCH_LIVE_STALE_HINT_PREFIX
            )
            assert "取消" in row.error_message
    finally:
        live.cancel()
        with suppress(asyncio.CancelledError):
            await live
        await engine.dispose()
