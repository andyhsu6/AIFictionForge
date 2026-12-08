"""批量生成任务生命周期并发护栏回归测试（issue #275）。

覆盖两类并发缺陷：

1. 启动互斥：同项目已有 `pending` / `running` 任务时，新的批量生成请求必须
   返回 409 `conflict.batch_generation_running`，且不得新增任务、不得启动协程；
   陈旧 `running`（心跳超时且无存活 worker）应先回收为 `failed` 再放行；
   互斥按 `project_id` 隔离，不误挡其他项目。
2. 取消 TOCTOU：`cancel_batch_generation` 的校验与实际写入之间存在窗口，
   后台协程或看门狗可能在窗口内抢先落 `completed` / `failed`。条件更新
   （`WHERE status IN ('pending', 'running')`）返回 rowcount=0 时不得覆写终态，
   而是刷新真实状态并返回 400 `task.cancel_invalid_status`。

夹具全部为中性占位，不含任何导入原文（AGENTS.md 脱敏硬约束）。
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import chapters as chapters_api
from app.api import tasks as tasks_api
from app.core.errors import ApiError
from app.database import Base
from app.models.batch_generation_task import BatchGenerationTask
from app.models.chapter import Chapter
from app.models.project import Project
from app.schemas.chapter import BatchGenerateRequest
from app.services import agent_plan_runner

USER_ID = "u-lifecycle"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _RecorderSpawn:
    """`_spawn_batch_generation` 替身：只记录调用，不真正启动协程。"""

    def __init__(self) -> None:
        self.batch_ids: list[str] = []

    def __call__(self, coro, *, batch_id: str, user_id: str, **kwargs):
        self.batch_ids.append(batch_id)
        # 端点传入的是已构造但未 await 的协程；关闭避免 "never awaited" 告警
        coro.close()
        return None


def _make_request(user_id: str = USER_ID):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id))


def _make_batch_request(start: int = 1, count: int = 1) -> BatchGenerateRequest:
    return BatchGenerateRequest(
        start_chapter_number=start,
        count=count,
        content_language="auto",
    )


def _make_task(
    task_id: str,
    project_id: str,
    *,
    status: str,
    heartbeat_at: datetime | None = None,
    user_id: str = USER_ID,
) -> BatchGenerationTask:
    return BatchGenerationTask(
        id=task_id,
        project_id=project_id,
        user_id=user_id,
        start_chapter_number=1,
        chapter_count=1,
        chapter_ids=[f"{project_id}-c1"],
        total_chapters=1,
        status=status,
        heartbeat_at=heartbeat_at,
    )


async def _make_env(tmp_path):
    db_path = tmp_path / "batch-lifecycle.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    return engine, factory


async def _seed_project(factory, project_id: str, start: int = 1, count: int = 1):
    async with factory() as session:
        session.add(Project(id=project_id, user_id=USER_ID, title="stub"))
        for number in range(start, start + count):
            session.add(
                Chapter(
                    id=f"{project_id}-c{number}",
                    project_id=project_id,
                    chapter_number=number,
                    title="stub",
                )
            )
        await session.commit()


async def _add_task(factory, task: BatchGenerationTask) -> None:
    async with factory() as session:
        session.add(task)
        await session.commit()


async def _task_count(factory, project_id: str) -> int:
    async with factory() as session:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(BatchGenerationTask)
                    .where(BatchGenerationTask.project_id == project_id)
                )
            ).scalar_one()
        )


@pytest.fixture
def patch_dependencies(monkeypatch):
    """屏蔽真实前置检查与后台协程启动，只保留被测的生命周期逻辑。"""

    async def _prerequisites_ok(db, chapter):
        return True, "", []

    recorder = _RecorderSpawn()
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(chapters_api, "_spawn_batch_generation", recorder)
    # 进程内注册表在测试间共享，清空避免误判「worker 仍存活」
    chapters_api.batch_background_tasks_by_id.clear()
    yield recorder
    chapters_api.batch_background_tasks_by_id.clear()


async def _start_batch(factory, project_id: str):
    async with factory() as session:
        return await chapters_api.batch_generate_chapters_in_order(
            project_id,
            _make_batch_request(),
            _make_request(),
            session,
        )


@pytest.mark.anyio
async def test_fresh_running_task_blocks_new_batch(tmp_path, patch_dependencies):
    """同项目已有新鲜心跳的 running 任务 → 409，不新增任务、不启动协程。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _seed_project(factory, "p-run")
        await _add_task(
            factory,
            _make_task("b-run", "p-run", status="running", heartbeat_at=datetime.now()),
        )

        with pytest.raises(ApiError) as excinfo:
            await _start_batch(factory, "p-run")

        assert excinfo.value.code == "conflict.batch_generation_running"
        assert excinfo.value.status == 409
        assert await _task_count(factory, "p-run") == 1
        assert patch_dependencies.batch_ids == []
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_pending_task_blocks_new_batch(tmp_path, patch_dependencies):
    """同项目已有 pending 任务 → 409。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _seed_project(factory, "p-pending")
        await _add_task(factory, _make_task("b-pending", "p-pending", status="pending"))

        with pytest.raises(ApiError) as excinfo:
            await _start_batch(factory, "p-pending")

        assert excinfo.value.code == "conflict.batch_generation_running"
        assert await _task_count(factory, "p-pending") == 1
        assert patch_dependencies.batch_ids == []
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_stale_running_task_is_recovered_then_new_batch_starts(
    tmp_path, patch_dependencies
):
    """陈旧 running 无存活 worker → 回收 failed，新任务正常创建并返回 200。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _seed_project(factory, "p-stale")
        await _add_task(
            factory,
            _make_task(
                "b-stale",
                "p-stale",
                status="running",
                heartbeat_at=datetime.now() - timedelta(minutes=11),
            ),
        )

        response = await _start_batch(factory, "p-stale")

        assert response.batch_id
        assert len(patch_dependencies.batch_ids) == 1

        async with factory() as session:
            old = await session.get(BatchGenerationTask, "b-stale")
            assert old.status == "failed"
            assert old.completed_at is not None

            rows = (
                await session.execute(
                    select(BatchGenerationTask).where(
                        BatchGenerationTask.project_id == "p-stale"
                    )
                )
            ).scalars().all()
            assert len(rows) == 2
            new_task = next(t for t in rows if t.id != "b-stale")
            assert new_task.status == "pending"
            assert new_task.id == response.batch_id
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_mutex_is_scoped_per_project(tmp_path, patch_dependencies):
    """项目 A 有 running 任务不阻挡项目 B 启动自己的批量任务。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _seed_project(factory, "p-a")
        await _seed_project(factory, "p-b")
        await _add_task(
            factory,
            _make_task("b-a", "p-a", status="running", heartbeat_at=datetime.now()),
        )

        response = await _start_batch(factory, "p-b")

        assert response.batch_id
        assert len(patch_dependencies.batch_ids) == 1
        assert await _task_count(factory, "p-b") == 1
        assert await _task_count(factory, "p-a") == 1
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("initial_status", ["pending", "running"])
async def test_cancel_active_task(tmp_path, initial_status):
    """pending / running 任务均可取消，落 cancelled 且写 completed_at。"""
    engine, factory = await _make_env(tmp_path)
    try:
        heartbeat = datetime.now() if initial_status == "running" else None
        await _add_task(
            factory,
            _make_task(
                "b-cancel",
                "p-cancel",
                status=initial_status,
                heartbeat_at=heartbeat,
            ),
        )

        async with factory() as session:
            result = await chapters_api.cancel_batch_generation(
                "b-cancel", _make_request(), session
            )

        assert result["batch_id"] == "b-cancel"

        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-cancel")
            assert task.status == "cancelled"
            assert task.completed_at is not None
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_cancel_rejects_completed_with_analysis_pending(tmp_path):
    """`completed_with_analysis_pending` 属终态：不可取消，返回 400 且状态不变。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _add_task(
            factory,
            _make_task("b-ap", "p-ap", status="completed_with_analysis_pending"),
        )

        async with factory() as session:
            with pytest.raises(ApiError) as excinfo:
                await chapters_api.cancel_batch_generation(
                    "b-ap", _make_request(), session
                )

        assert excinfo.value.code == "task.cancel_invalid_status"
        assert excinfo.value.status == 400
        assert excinfo.value.params.get("status") == "completed_with_analysis_pending"

        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-ap")
            assert task.status == "completed_with_analysis_pending"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_status_endpoint_returns_analysis_failed_chapters(tmp_path):
    """状态接口须如实返回后置分析失败章节，且不与正文失败混淆。"""
    engine, factory = await _make_env(tmp_path)
    try:
        analysis_failed = [
            {
                "chapter_id": "p-status-c1",
                "chapter_number": 1,
                "title": "stub",
                "error": "分析任务超时（超过10分钟）",
                "retry_count": 2,
                "stage": "analysis",
            }
        ]
        task = _make_task(
            "b-status", "p-status", status="completed_with_analysis_pending"
        )
        task.total_chapters = 2
        task.completed_chapters = 1
        task.analysis_failed_chapters = analysis_failed
        task.failed_chapters = []
        await _add_task(factory, task)

        async with factory() as session:
            status = await chapters_api.get_batch_generation_status(
                "b-status", _make_request(), session
            )

        assert status.status == "completed_with_analysis_pending"
        assert status.completed == 1
        assert status.total == 2
        assert (status.failed_chapters or []) == []
        assert status.analysis_failed_chapters == analysis_failed
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_cancel_still_allowed_while_running_after_analysis_pending_change(tmp_path):
    """回归护栏：running 仍可取消（新增终态不得连带挡住 running）。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _add_task(
            factory,
            _make_task(
                "b-run2",
                "p-run2",
                status="running",
                heartbeat_at=datetime.now(),
            ),
        )

        async with factory() as session:
            result = await chapters_api.cancel_batch_generation(
                "b-run2", _make_request(), session
            )

        assert result["batch_id"] == "b-run2"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_cancel_does_not_overwrite_terminal_state_in_race(
    monkeypatch, tmp_path
):
    """TOCTOU 回归：校验后、条件 UPDATE 前另一连接落 completed → 不覆写，返回 400。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _add_task(factory, _make_task("b-race", "p-race", status="pending"))

        endpoint_session = factory()
        await endpoint_session.__aenter__()

        real_get_lock = chapters_api.get_db_write_lock
        terminal_at = datetime.now()

        async def _racing_get_lock(user_id):
            # 模拟「读取校验已通过、条件 UPDATE 尚未执行」的窗口：结束当前只读事务，
            # 让另一条连接把任务原子更新为 completed。
            await endpoint_session.rollback()
            async with factory() as other:
                await other.execute(
                    update(BatchGenerationTask)
                    .where(BatchGenerationTask.id == "b-race")
                    .values(status="completed", completed_at=terminal_at)
                )
                await other.commit()
            return await real_get_lock(user_id)

        monkeypatch.setattr(chapters_api, "get_db_write_lock", _racing_get_lock)

        try:
            with pytest.raises(ApiError) as excinfo:
                await chapters_api.cancel_batch_generation(
                    "b-race", _make_request(), endpoint_session
                )
        finally:
            await endpoint_session.__aexit__(None, None, None)

        error = excinfo.value
        assert error.code == "task.cancel_invalid_status"
        assert error.status == 400
        assert error.params.get("status") == "completed"

        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-race")
            assert task.status == "completed", "条件 UPDATE 覆写了他人终态"
            assert task.completed_at == terminal_at
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_batch_task_data_for_analysis_pending(tmp_path):
    """`completed_with_analysis_pending` 在任务面板的数据形状（issue #289 审核）。

    必须：中文 status_message 含已保存章数与待重试章数；can_delete=True；
    can_cancel=False；progress_details 透出两类失败清单。
    """
    engine, factory = await _make_env(tmp_path)
    try:
        analysis_failed = [
            {
                "chapter_id": "p-data-c1",
                "chapter_number": 1,
                "title": "stub",
                "error": "分析任务超时（超过10分钟）",
                "retry_count": 2,
                "stage": "analysis",
            }
        ]
        failed = [
            {
                "chapter_id": "p-data-c2",
                "chapter_number": 2,
                "title": "stub2",
                "error": "生成失败",
                "retry_count": 0,
            }
        ]
        task = _make_task(
            "b-data", "p-data", status="completed_with_analysis_pending"
        )
        task.total_chapters = 3
        task.completed_chapters = 2
        task.analysis_failed_chapters = analysis_failed
        task.failed_chapters = failed
        await _add_task(factory, task)

        async with factory() as session:
            stored = await session.get(BatchGenerationTask, "b-data")
            data = tasks_api._batch_task_data(stored)

        assert data["status"] == "completed_with_analysis_pending"
        assert data["status_message"] == "已保存 2/3 章，1 章分析待重试"
        assert data["can_delete"] is True
        assert data["can_cancel"] is False
        details = data["progress_details"]
        assert details["analysis_failed_chapters"] == analysis_failed
        assert details["failed_chapters"] == failed
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_clear_project_tasks_removes_analysis_pending(tmp_path):
    """清理接口须把 `completed_with_analysis_pending` 视为已结束任务一并清理。"""
    engine, factory = await _make_env(tmp_path)
    try:
        await _add_task(
            factory,
            _make_task("b-clear", "p-clear", status="completed_with_analysis_pending"),
        )
        await _add_task(factory, _make_task("b-clear-run", "p-clear", status="running"))

        async with factory() as session:
            result = await tasks_api.clear_project_tasks(
                "p-clear",
                SimpleNamespace(state=SimpleNamespace(user_id=USER_ID)),
                session,
            )

        assert result["deleted_count"] >= 1
        remaining = {
            task.id
            for task in (
                await _fetch_batch_tasks(factory, "p-clear")
            )
        }
        assert remaining == {"b-clear-run"}
    finally:
        await engine.dispose()


async def _fetch_batch_tasks(factory, project_id: str) -> list[BatchGenerationTask]:
    async with factory() as session:
        return list(
            (
                await session.execute(
                    select(BatchGenerationTask).where(
                        BatchGenerationTask.project_id == project_id
                    )
                )
            ).scalars().all()
        )


@pytest.mark.anyio
async def test_resolve_task_snapshot_marks_analysis_pending_finished(tmp_path):
    """计划执行器轮询 chapter_batch 时，分析待重试必须视为已结束（MAJOR-1）。

    否则 `_await_sub_task` 会一直轮询到 900s 超时才失败。
    """
    engine, factory = await _make_env(tmp_path)
    try:
        task = _make_task(
            "b-snap", "p-snap", status="completed_with_analysis_pending"
        )
        task.analysis_failed_chapters = [{"chapter_number": 1}]
        await _add_task(factory, task)

        async with factory() as session:
            snapshot = await agent_plan_runner.resolve_task_snapshot(
                session, task_type="chapter_batch", task_id="b-snap"
            )

        assert snapshot is not None
        assert snapshot.status == "completed_with_analysis_pending"
        assert snapshot.finished is True
    finally:
        await engine.dispose()

