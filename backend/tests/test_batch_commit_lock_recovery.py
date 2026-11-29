"""issue #327：批量单章落库失败后必须回滚，不得再打死整批。

事故形态：`generate_single_chapter_for_batch` 在 commit 时遇到 `database is locked`，
会话进入 pending-rollback；内层 `except` 不 `rollback()` 就 `refresh(task)`，二次抛
`PendingRollbackError` 击穿单章重试与整批循环；外层 `except` 复用同一失效会话写
`status='failed'` 再抛错并被吞，协程正常返回 ⇒ 兜底回调失效 ⇒ 任务假死 10 分钟后被
误标「服务重启」，已生成正文丢失。

本文件钉两条契约：
1. 单章 commit 失败（任何使事务失效的异常）→ 回滚后批次仍能继续跑完后续章节；
2. 批量协程真抛异常时，终态由独立短会话写入真实原因（不得变成「心跳超时」）。

夹具全部为中性占位，不含任何导入原文（AGENTS.md 脱敏硬约束）。
"""
import asyncio
from datetime import datetime

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.database
from app.api import chapters as chapters_api
from app.database import Base
from app.models.batch_generation_task import BatchGenerationTask
from app.models.chapter import Chapter
from app.models.project import Project

NOW = datetime.now()


def _make_task(task_id: str, chapter_ids, **kwargs) -> BatchGenerationTask:
    return BatchGenerationTask(
        id=task_id,
        project_id="p-lock",
        user_id="u-lock",
        start_chapter_number=1,
        chapter_count=2,
        chapter_ids=chapter_ids,
        total_chapters=2,
        status="pending",
        max_retries=1,
        enable_analysis=False,
        created_at=NOW,
        **kwargs,
    )


async def _make_env(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'batch-lock.db'}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with factory() as session:
        session.add(Project(id="p-lock", user_id="u-lock", title="stub"))
        session.add(
            Chapter(
                id="c-lock-1", project_id="p-lock", chapter_number=1, title="stub-1"
            )
        )
        session.add(
            Chapter(
                id="c-lock-2", project_id="p-lock", chapter_number=2, title="stub-2"
            )
        )
        await session.commit()
    return engine, factory


def _patch_common(monkeypatch, engine):
    async def _fake_get_engine(user_id: str):
        return engine

    async def _prerequisites_ok(db, chapter):
        return True, "", []

    async def _analysis_ready(db, chapter):
        return True, ""

    async def _no_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
    monkeypatch.setattr(chapters_api, "check_prerequisites", _prerequisites_ok)
    monkeypatch.setattr(chapters_api, "check_previous_analysis_ready", _analysis_ready)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)


@pytest.mark.anyio
async def test_commit_failure_rolls_back_and_keeps_batch_alive(tmp_path, monkeypatch):
    """单章 commit 失败 → 回滚后重试并按上限记账，批次继续跑完后续章节。"""
    engine, factory = await _make_env(tmp_path)
    _patch_common(monkeypatch, engine)

    async with factory() as session:
        session.add(_make_task("b-lock", ["c-lock-1", "c-lock-2"]))
        await session.commit()

    calls = {"n": 0}

    async def _fake_generate(db_session, chapter, **kwargs):
        calls["n"] += 1
        # 制造「事务失效」：flush 期违反 NOT NULL 约束（与 database is locked 同为
        # 需要 rollback 才能继续的失败形态，旧代码在此之后 refresh 必抛 PendingRollbackError）
        db_session.add(
            Chapter(
                id=f"c-bad-{calls['n']}",
                project_id="p-lock",
                chapter_number=None,
                title="stub",
            )
        )
        await db_session.commit()
        return {"summary": "ok"}

    monkeypatch.setattr(
        chapters_api, "generate_single_chapter_for_batch", _fake_generate
    )

    await chapters_api.execute_batch_generation_in_order(
        batch_id="b-lock",
        user_id="u-lock",
        ai_service=object(),
        enable_mcp=False,
    )

    # max_retries=1 ⇒ 每章 1 次尝试 + 1 次重试；两章都跑过 ⇒ 整批未被单章失败打死
    assert calls["n"] == 4, f"未按预期重试：{calls['n']} 次调用"

    async with factory() as session:
        row = await session.get(BatchGenerationTask, "b-lock")
        assert row.status == "failed"
        assert row.completed_chapters == 0
        failures = row.failed_chapters or []
        assert len(failures) == 2, failures
        assert {f["chapter_id"] for f in failures} == {"c-lock-1", "c-lock-2"}
        assert all("NOT NULL" in f["error"] for f in failures), failures
        # 真实原因必须落库，不得退化成心跳超时
        assert "心跳超时" not in (row.error_message or "")

    await engine.dispose()


@pytest.mark.anyio
async def test_generated_content_is_preserved_when_save_fails(tmp_path, monkeypatch):
    """落库彻底失败时正文必须写进断点草稿（这一条对应事故里 7709 字白丢）。"""
    engine, factory = await _make_env(tmp_path)

    async def _always_locked(*args, **kwargs):
        raise OperationalError(
            "UPDATE chapters", {}, Exception("database is locked")
        )

    async def _no_sleep(*args, **kwargs):
        return None

    monkeypatch.setattr(chapters_api, "_write_batch_chapter_once", _always_locked)
    monkeypatch.setattr(chapters_api, "BATCH_SAVE_ATTEMPTS", 2)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    body = "生" * 600
    async with factory() as session:
        with pytest.raises(OperationalError):
            await chapters_api._save_batch_chapter_content(
                session,
                write_lock=asyncio.Lock(),
                chapter_id="c-lock-1",
                project_id="p-lock",
                content=body,
                history_prompt="stub",
            )

    async with factory() as session:
        chapter = await session.get(Chapter, "c-lock-1")
        assert chapter.content == body, "落库失败时正文必须已写入断点草稿"
        assert chapter.status == "writing"
    await engine.dispose()


@pytest.mark.anyio
async def test_batch_creates_and_closes_own_ai_session(tmp_path, monkeypatch):
    """后台批量任务必须自建 AI 会话并在结束时关闭（不得复用请求级 session）。"""
    import app.api.settings as settings_api
    from sqlalchemy.ext.asyncio import AsyncSession

    engine, factory = await _make_env(tmp_path)
    _patch_common(monkeypatch, engine)

    async with factory() as session:
        session.add(_make_task("b-ai", ["c-lock-1"]))
        await session.commit()

    recorded = {}

    async def _fake_ai_service(*, user_id, db, usage="default"):
        recorded["db"] = db
        return object()

    monkeypatch.setattr(
        settings_api, "get_user_ai_service_from_db_by_usage", _fake_ai_service
    )

    closed = []
    original_close = AsyncSession.close

    async def _record_close(self):
        closed.append(self)
        await original_close(self)

    monkeypatch.setattr(AsyncSession, "close", _record_close)

    async def _fake_generate(*args, **kwargs):
        return {"summary": "ok"}

    monkeypatch.setattr(
        chapters_api, "generate_single_chapter_for_batch", _fake_generate
    )

    await chapters_api.execute_batch_generation_in_order(
        batch_id="b-ai",
        user_id="u-lock",
        ai_service=None,
        enable_mcp=False,
    )

    assert "db" in recorded, "未在后台自建 AI 服务"
    assert recorded["db"] in closed, "后台 AI 会话未关闭（NullPool 连接泄漏）"
    await engine.dispose()


@pytest.mark.anyio
async def test_batch_level_crash_records_real_reason(tmp_path, monkeypatch):
    """批量协程真抛异常（非锁）→ 独立短会话落 failed，error_message 记录真实原因。"""
    engine, factory = await _make_env(tmp_path)
    _patch_common(monkeypatch, engine)

    async with factory() as session:
        # chapter_ids 不是列表 ⇒ 循环外 TypeError，走批量级 except
        session.add(_make_task("b-crash", chapter_ids=12345))
        await session.commit()

    async def _never_called(*args, **kwargs):
        raise AssertionError("不应进入单章生成")

    monkeypatch.setattr(
        chapters_api, "generate_single_chapter_for_batch", _never_called
    )

    await chapters_api.execute_batch_generation_in_order(
        batch_id="b-crash",
        user_id="u-lock",
        ai_service=object(),
        enable_mcp=False,
    )

    async with factory() as session:
        row = await session.get(BatchGenerationTask, "b-crash")
        assert row.status == "failed"
        assert "TypeError" in row.error_message
        assert "心跳超时" not in row.error_message
        assert "服务重启" not in row.error_message

    await engine.dispose()
