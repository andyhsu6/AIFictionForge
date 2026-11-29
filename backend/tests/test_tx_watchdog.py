"""issue #327：写事务持锁时长看门狗的契约测试。

事故形态（实测 4 分 45 秒）：脏会话上的一次普通 SELECT 触发 autoflush，把未提交
UPDATE 刷进库并占住 SQLite 写锁，随后 await 网络调用，全库写入 30s 超时。修复前
只能靠日志时间线反推持锁者；本模块要求「持锁超阈值」在**语句执行前**与**提交/回滚时**
都留下带协程名与调用栈的 WARNING。

夹具全部为中性占位，不含任何导入原文（AGENTS.md 脱敏硬约束）。
"""
import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import tx_watchdog


class _Recorder:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, msg, *args):
        self.warnings.append(msg % args if args else str(msg))

    def info(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass


async def _make_engine(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wd.db'}")
    tx_watchdog.install_tx_watchdog(engine)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE probe (id INTEGER PRIMARY KEY, v TEXT)"))
    return engine


@pytest.mark.anyio
async def test_warns_before_statement_when_write_txn_held(tmp_path, monkeypatch):
    """脏写事务持锁超阈值后，任何后续语句执行前必须告警（这正是 autoflush 现场）。"""
    recorder = _Recorder()
    monkeypatch.setattr(tx_watchdog, "logger", recorder)
    monkeypatch.setattr(tx_watchdog, "WRITE_TXN_WARN_SECONDS", 0.05)

    engine = await _make_engine(tmp_path)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await session.execute(text("INSERT INTO probe (id, v) VALUES (1, 'a')"))
            await session.commit()

            await session.execute(text("UPDATE probe SET v='dirty' WHERE id=1"))
            await asyncio.sleep(0.12)
            await session.execute(text("SELECT 1"))
            await session.rollback()
    finally:
        await engine.dispose()

    assert any("写事务已持有" in w for w in recorder.warnings), recorder.warnings
    assert any("SELECT" in w for w in recorder.warnings), recorder.warnings


@pytest.mark.anyio
async def test_warns_on_commit_when_held_long(tmp_path, monkeypatch):
    """commit 时若写事务已持有超阈值，记录实际持有时长。"""
    recorder = _Recorder()
    monkeypatch.setattr(tx_watchdog, "logger", recorder)
    monkeypatch.setattr(tx_watchdog, "WRITE_TXN_WARN_SECONDS", 0.05)

    engine = await _make_engine(tmp_path)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await session.execute(text("INSERT INTO probe (id, v) VALUES (2, 'b')"))
            await asyncio.sleep(0.12)
            await session.commit()
    finally:
        await engine.dispose()

    assert any("提交前已持锁" in w for w in recorder.warnings), recorder.warnings


@pytest.mark.anyio
async def test_no_warning_for_short_write_txn(tmp_path, monkeypatch):
    """短写事务不得刷告警（阈值内静默）。"""
    recorder = _Recorder()
    monkeypatch.setattr(tx_watchdog, "logger", recorder)
    monkeypatch.setattr(tx_watchdog, "WRITE_TXN_WARN_SECONDS", 5.0)

    engine = await _make_engine(tmp_path)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await session.execute(text("INSERT INTO probe (id, v) VALUES (3, 'c')"))
            await session.commit()
            await session.execute(text("SELECT * FROM probe"))
            await session.rollback()
    finally:
        await engine.dispose()

    assert recorder.warnings == [], recorder.warnings


@pytest.mark.anyio
async def test_begin_clears_stale_timer(tmp_path):
    """事务开始时清掉残留计时器，避免连接复用后误报（审核 MINOR-3）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wd3.db'}")
    tx_watchdog.install_tx_watchdog(engine)
    try:
        async with engine.connect() as conn:
            conn.info[tx_watchdog._WRITE_STARTED_KEY] = 1.0
            conn.info[tx_watchdog._LAST_WARN_KEY] = 1.0
            await conn.execute(text("SELECT 1"))  # 触发 autobegin
            assert tx_watchdog._WRITE_STARTED_KEY not in conn.info
            assert tx_watchdog._LAST_WARN_KEY not in conn.info
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_install_is_idempotent(tmp_path):
    """同一引擎重复安装不得重复触发（防止告警翻倍）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wd2.db'}")
    try:
        tx_watchdog.install_tx_watchdog(engine)
        tx_watchdog.install_tx_watchdog(engine)
        assert engine.sync_engine in tx_watchdog._INSTALLED
    finally:
        tx_watchdog._INSTALLED.discard(engine.sync_engine)
        await engine.dispose()
