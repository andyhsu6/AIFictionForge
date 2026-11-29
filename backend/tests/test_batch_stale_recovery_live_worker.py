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
