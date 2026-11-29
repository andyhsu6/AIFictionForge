"""写事务持锁时长看门狗（issue #327）。

背景：SQLite 全库只有一个写者。任何在脏会话上触发的 ``SELECT``（``autoflush=True``）
都会把未提交的 ``UPDATE`` 刷进库并占住写锁；如果随后 ``await`` AI 网络调用，这个锁会
持续数分钟，而且完全绕过进程内的 ``db_write_lock``，导致断点保存、成稿提交、任务心跳、
新建批量任务全部 30s 超时。事故现场（持锁 4 分 45 秒）只能靠日志时间线反推，事后无法
直接定位持锁者。

本模块只增加**可观察性**，不改变任何执行语义，提供两个告警点：

1. 某条连接上的写事务已持有超过阈值时，任何后续语句执行前打 ``WARNING``，附已持有时长、
   协程名与调用栈——这正是「脏会话被后续 SELECT 触发 autoflush」的现场；
2. ``commit`` / ``rollback`` 时若写事务已持有超过阈值，打 ``WARNING`` 记录实际持有时长。

阈值由 ``DB_WRITE_TXN_WARN_SECONDS`` 控制（默认 5 秒）。同一连接 5 秒内最多告警一次，
避免长事务期间每条语句都刷日志。
"""
from __future__ import annotations

import asyncio
import os
import time
import traceback
from pathlib import Path
from weakref import WeakSet

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from app.logger import get_logger

logger = get_logger(__name__)

# 写事务持有超过该秒数即告警。测试可 monkeypatch 本模块的同名属性。
WRITE_TXN_WARN_SECONDS = float(os.getenv("DB_WRITE_TXN_WARN_SECONDS", "5"))

# 同一连接的最短告警间隔（秒），防止长事务期间语句刷屏。
_WARN_COOLDOWN_SECONDS = 5.0

_WRITE_STARTED_KEY = "_tx_watchdog_write_started_at"
_LAST_WARN_KEY = "_tx_watchdog_last_warn_at"

# 已安装事件监听器的 sync_engine（异步引擎的 sync_engine 可被弱引用）。
_INSTALLED: "WeakSet" = WeakSet()

_WRITE_STATEMENT_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE")


def _is_write_statement(statement: str) -> bool:
    head = statement.lstrip()[:8].upper()
    return head.startswith(_WRITE_STATEMENT_PREFIXES)


def _current_task_name() -> str:
    try:
        task = asyncio.current_task()
    except RuntimeError:  # 无事件循环（同步上下文）
        return "-"
    return task.get_name() if task is not None else "-"


def _stack_summary(limit: int = 8) -> str:
    """压缩调用栈为 `file:line <- ...`，只保留最近的 N 帧。"""
    frames = traceback.extract_stack(limit=limit + 2)[:-2]
    return " <- ".join(
        f"{Path(frame.filename).name}:{frame.lineno}" for frame in reversed(frames)
    )


def _should_warn(conn, now: float) -> bool:
    last = conn.info.get(_LAST_WARN_KEY)
    if last is not None and now - last < _WARN_COOLDOWN_SECONDS:
        return False
    conn.info[_LAST_WARN_KEY] = now
    return True


def _on_begin(conn) -> None:
    """新事务开始时清掉残留计时器。

    计时器存在 `connection.info` 上（随连接记录持久）；若某条连接未经 commit/rollback
    就被归还/复用，旧计时器会留到下一次 checkout 造成误报。
    """
    conn.info.pop(_WRITE_STARTED_KEY, None)
    conn.info.pop(_LAST_WARN_KEY, None)


def _on_before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    now = time.monotonic()
    started = conn.info.get(_WRITE_STARTED_KEY)

    if started is None:
        # 只有真正写入才计入；纯 SELECT 的隐式事务不算（WAL 下不占写锁）。
        if _is_write_statement(statement) and conn.in_transaction():
            conn.info[_WRITE_STARTED_KEY] = now
        return

    elapsed = now - started
    if elapsed < WRITE_TXN_WARN_SECONDS or not _should_warn(conn, now):
        return

    head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else "?"
    logger.warning(
        "🐢 写事务已持有 %.1fs，本次语句 %s 前执行（协程=%s，阈值=%.1fs）：%s",
        elapsed,
        head,
        _current_task_name(),
        WRITE_TXN_WARN_SECONDS,
        _stack_summary(),
    )


def _finish_write_txn(conn, how: str) -> None:
    started = conn.info.pop(_WRITE_STARTED_KEY, None)
    if started is None:
        return
    elapsed = time.monotonic() - started
    if elapsed < WRITE_TXN_WARN_SECONDS:
        return
    logger.warning(
        "🐢 写事务%s前已持锁 %.1fs（协程=%s，阈值=%.1fs）：%s",
        how,
        elapsed,
        _current_task_name(),
        WRITE_TXN_WARN_SECONDS,
        _stack_summary(),
    )


def _on_after_commit(conn) -> None:
    _finish_write_txn(conn, "提交")


def _on_after_rollback(conn) -> None:
    _finish_write_txn(conn, "回滚")


def install_tx_watchdog(engine: AsyncEngine) -> None:
    """给引擎安装写事务看门狗；同一引擎重复调用无副作用。"""
    sync_engine = engine.sync_engine
    if sync_engine in _INSTALLED:
        return

    event.listen(sync_engine, "before_cursor_execute", _on_before_cursor_execute)
    event.listen(sync_engine, "begin", _on_begin)
    # ConnectionEvents 用 "commit" / "rollback"（"after_commit" 属于 SessionEvents）。
    event.listen(sync_engine, "commit", _on_after_commit)
    event.listen(sync_engine, "rollback", _on_after_rollback)
    _INSTALLED.add(sync_engine)
