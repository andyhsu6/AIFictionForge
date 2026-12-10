"""服务重启后后台任务与创作助手运行中步骤的统一中断清扫。"""
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.errors import ERROR_REGISTRY as ERROR_MESSAGES
from app.database import Base
from app.main import _sweep_interrupted_tasks
from app.models.background_task import BackgroundTask

CODE = "progress.agent_plan_interrupted"


@pytest.fixture
async def session_factory():
    db_path = f"/tmp/test_startup_interruption_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()
    if os.path.exists(db_path):
        os.remove(db_path)


def _bg_row(**overrides):
    kwargs = {
        "id": uuid.uuid4().hex,
        "user_id": "u-test",
        "project_id": "p-test",
        "task_type": "chapter_write",
        "status": "running",
        "progress": 40,
        "status_message": "处理中",
    }
    kwargs.update(overrides)
    return BackgroundTask(**kwargs)


async def _seed(session_factory, *rows):
    async with session_factory() as session:
        session.add_all(rows)
        await session.commit()


async def _fetch(session_factory, row_id):
    async with session_factory() as session:
        return await session.get(BackgroundTask, row_id)


@pytest.mark.anyio
async def test_interrupted_background_rows_marked_failed_with_legacy_note(session_factory):
    """普通后台任务与历史 agent_plan 行统一走默认中断标记，不再依赖已删除的计划引擎。"""
    normal = _bg_row(task_type="chapter_write", status="pending")
    legacy_plan = _bg_row(task_type="agent_plan", status="running")
    await _seed(session_factory, normal, legacy_plan)

    swept = await _sweep_interrupted_tasks(engine=session_factory.kw["bind"])

    assert swept == 2
    for row in (normal, legacy_plan):
        saved = await _fetch(session_factory, row.id)
        assert saved.status == "failed"
        assert saved.status_message == "服务重启，任务已中断，请重新发起"
        assert saved.error_message == "服务重启，后台任务已中断"


@pytest.mark.anyio
async def test_interrupted_row_timestamps_are_naive_utc(session_factory):
    """#120：启动期收尾写的 completed_at/updated_at 必须与 created_at 同基准(UTC)。"""
    row = _bg_row()
    await _seed(session_factory, row)

    await _sweep_interrupted_tasks(engine=session_factory.kw["bind"])
    reference = datetime.now(timezone.utc).replace(tzinfo=None)

    saved = await _fetch(session_factory, row.id)
    for column in ("completed_at", "updated_at"):
        stamp = getattr(saved, column)
        assert stamp is not None and stamp.tzinfo is None, f"{column} 未按 naive UTC 写入"
        drift = abs((stamp - reference).total_seconds())
        assert drift <= 60, (
            f"{column}={stamp} 与真实 UTC 相差 {drift:.0f}s ⇒ 启动期收尾落的是本地墙钟"
        )
    assert abs((saved.completed_at - saved.created_at).total_seconds()) <= 60


@pytest.mark.anyio
async def test_terminal_rows_are_untouched(session_factory):
    done = _bg_row(status="completed", progress=100)
    cancelled = _bg_row(status="cancelled")
    await _seed(session_factory, done, cancelled)

    assert await _sweep_interrupted_tasks(engine=session_factory.kw["bind"]) == 0

    assert (await _fetch(session_factory, done.id)).status == "completed"
    assert (await _fetch(session_factory, cancelled.id)).status == "cancelled"


def test_error_code_registered_bilingually():
    """历史中断记录仍可能带 progress.agent_plan_interrupted，保留双语文案供只读展示。"""
    assert CODE in ERROR_MESSAGES
    text, http_status = ERROR_MESSAGES[CODE]
    assert http_status == 200
    assert "{{steps_done}}" in text and "{{steps_total}}" in text
    for locale_ns in ("zh", "en"):
        path = Path(__file__).resolve().parents[2] / "frontend/src/locales" / locale_ns / "errors.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert "agent_plan_interrupted" in payload.get("progress", {}), f"{locale_ns} 缺 {CODE}"


@pytest.mark.anyio
async def test_all_running_agent_steps_and_executing_calls_failed_on_restart(session_factory):
    """issue #257：重启后全部遗留的 running 步骤（含历史无 user_message_id 行）与 executing 工具调用都必须判失败。"""
    from app.models.project_agent import AgentExecutionStep, AgentToolCall

    turn_step = AgentExecutionStep(
        conversation_id="conv-1",
        user_message_id="um-1",
        sequence=2,
        step_type="thought",
        category="analysis",
        title="分析第 3 步",
        content="正在判断是否需要读取项目数据……",
        status="running",
    )
    legacy_step = AgentExecutionStep(
        conversation_id="conv-1",
        user_message_id=None,
        sequence=0,
        step_type="tool",
        category="project",
        title="legacy step",
        content="running legacy step",
        status="running",
    )
    tool_call = AgentToolCall(
        conversation_id="conv-1",
        user_id="u-test",
        project_id="p-test",
        tool_name="reg_read",
        arguments={},
        risk_level=0,
        requires_confirmation=False,
        status="executing",
    )
    async with session_factory() as session:
        session.add_all([turn_step, legacy_step, tool_call])
        await session.commit()

    await _sweep_interrupted_tasks(engine=session_factory.kw["bind"])

    async with session_factory() as session:
        saved_turn = await session.get(AgentExecutionStep, turn_step.id)
        saved_legacy = await session.get(AgentExecutionStep, legacy_step.id)
        saved_call = await session.get(AgentToolCall, tool_call.id)
    assert saved_turn.status == "failed"
    assert "服务重启" in (saved_turn.content or "")
    assert saved_legacy.status == "failed"
    assert saved_call.status == "failed"
