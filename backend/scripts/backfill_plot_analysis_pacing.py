#!/usr/bin/env python3
"""回填存量剧情分析的 pacing 枚举值（issue #439，默认 dry-run）。

将 `plot_analysis.pacing` 中遗留的自由文本/空值按 `normalize_pacing` 同口径
收敛为 `slow` / `moderate` / `fast` / `varied`。默认只打印计划，加 `--apply`
才写库；已合法的行不会被 SQL 选中，因此可重复执行且严格幂等。

用法::

    backend/.venv/bin/python backend/scripts/backfill_plot_analysis_pacing.py
    backend/.venv/bin/python backend/scripts/backfill_plot_analysis_pacing.py --apply
    backend/.venv/bin/python backend/scripts/backfill_plot_analysis_pacing.py --db /path/to/db --apply
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# 允许 `python backend/scripts/backfill_plot_analysis_pacing.py` 直接运行（sys.path[0] 是 scripts/）
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.database  # noqa: E402,F401 —— 必须先于 models 导入，避免 app.models 循环导入
from app.services.plot_analyzer import normalize_pacing  # noqa: E402

DEFAULT_DB = "backend/data/mumuai_novel.db"


def plan_updates(conn: sqlite3.Connection) -> list[tuple[str, str | None, str]]:
    """列出需要收敛 pacing 的行：(id, 旧值, 新值)。"""
    rows = conn.execute(
        "SELECT id, pacing FROM plot_analysis "
        "WHERE pacing IS NULL OR pacing NOT IN ('slow', 'moderate', 'fast', 'varied')"
    ).fetchall()
    planned: list[tuple[str, str | None, str]] = []
    for analysis_id, pacing in rows:
        normalized = normalize_pacing(pacing)
        if normalized != pacing:
            planned.append((analysis_id, pacing, normalized))
    return planned


def apply_updates(
    conn: sqlite3.Connection,
    planned: list[tuple[str, str | None, str]],
) -> int:
    """写入计划好的 pacing（幂等）；返回实际写入条数。"""
    if not planned:
        return 0
    conn.executemany(
        "UPDATE plot_analysis SET pacing = ? WHERE id = ?",
        [(new_pacing, analysis_id) for analysis_id, _old, new_pacing in planned],
    )
    conn.commit()
    return len(planned)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回填 plot_analysis.pacing 枚举值（issue #439）")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite 路径（默认 {DEFAULT_DB}）")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", help="显式 dry-run（默认即 dry-run）")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"错误：数据库不存在：{args.db}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(args.db)
    try:
        try:
            planned = plan_updates(conn)
        except sqlite3.OperationalError as exc:
            print(f"错误：读取 plot_analysis 表失败：{exc}", file=sys.stderr)
            return 2
        print(f"待回填行数：{len(planned)}（db={args.db}）")
        for analysis_id, old_pacing, new_pacing in planned[:10]:
            old_preview = "NULL" if old_pacing is None else old_pacing[:24]
            print(f"  {analysis_id}: {old_preview} -> {new_pacing}")
        if len(planned) > 10:
            print(f"  …其余 {len(planned) - 10} 行")
        if not args.apply or args.dry_run:
            print("dry-run：未写库；加 --apply 执行。")
            return 0
        written = apply_updates(conn, planned)
        print(f"已回填 {written} 行 pacing。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
