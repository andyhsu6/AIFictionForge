#!/usr/bin/env python3
"""独立只读章节约束体检 CLI。

支持两种只读输入模式（绝不修改数据库或文件）：
1. 本地文本/草稿文件：`--file path/to/draft.md`（可重复）
2. 本地 SQLite 项目章节：`--db backend/data/mumuai_novel.db --project-id <id>`
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.constraint_checker import (  # noqa: E402
    ChapterCheckResult,
    check_chapter_text,
    format_check_report,
)


def _load_chapters_from_db(
    db_path: Path,
    project_id: str,
    *,
    chapter_number: Optional[int] = None,
    from_chapter: Optional[int] = None,
) -> List[tuple[str, str]]:
    if not db_path.exists():
        raise FileNotFoundError(f"数据库文件不存在：{db_path}")
    uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        sql = (
            "SELECT chapter_number, title, content FROM chapters "
            "WHERE project_id = ? AND content IS NOT NULL AND TRIM(content) != ''"
        )
        params: list[object] = [project_id]
        if chapter_number is not None:
            sql += " AND chapter_number = ?"
            params.append(chapter_number)
        if from_chapter is not None:
            sql += " AND chapter_number >= ?"
            params.append(from_chapter)
        sql += " ORDER BY chapter_number ASC"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    items: List[tuple[str, str]] = []
    for num, title, content in rows:
        label = f"第{num}章《{title or '无题'}》"
        items.append((label, content or ""))
    return items


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="章节世界观硬红线与跨题材只读体检工具")
    parser.add_argument("--db", type=Path, help="本地 SQLite 数据库路径（只读打开）")
    parser.add_argument("--project-id", type=str, help="项目 ID（配合 --db 使用）")
    parser.add_argument("--chapter", type=int, help="仅检查指定章号（配合 --db 使用）")
    parser.add_argument("--from-chapter", type=int, help="从指定章号起检查（配合 --db 使用）")
    parser.add_argument("--file", action="append", default=[], type=Path, help="本地草稿文件路径（可重复）")
    parser.add_argument("--extra-term", action="append", default=[], help="额外禁用词（可重复）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出结果")
    parser.add_argument("--no-fail", action="store_true", help="即使有命中也返回退出码 0")
    args = parser.parse_args(argv)

    if not args.file and not (args.db and args.project_id):
        parser.error("请至少提供 --file 或 (--db 与 --project-id)")

    targets: List[tuple[str, str]] = []
    if args.db and args.project_id:
        targets.extend(
            _load_chapters_from_db(
                args.db,
                args.project_id,
                chapter_number=args.chapter,
                from_chapter=args.from_chapter,
            )
        )
    for file_path in args.file:
        targets.append((str(file_path), file_path.read_text(encoding="utf-8")))

    results: List[ChapterCheckResult] = [
        check_chapter_text(
            content,
            label=label,
            extra_forbidden_terms=args.extra_term,
        )
        for label, content in targets
    ]

    if args.as_json:
        payload = {
            "total_chapters": len(results),
            "flagged_chapters": sum(1 for r in results if not r.passed),
            "total_hits": sum(len(r.hits) for r in results),
            "results": [
                {
                    "label": r.label,
                    "char_count": r.char_count,
                    "passed": r.passed,
                    "hits": [asdict(h) for h in r.hits],
                }
                for r in results
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_check_report(results))

    has_hits = any(not r.passed for r in results)
    return 0 if (not has_hits or args.no_fail) else 1


if __name__ == "__main__":
    raise SystemExit(main())
