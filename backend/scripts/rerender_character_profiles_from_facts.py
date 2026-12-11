#!/usr/bin/env python3
"""存量角色档案从 profile_facts 幂等重渲染脚本。

默认以 dry-run 模式运行（只读，不修改数据库）；显式传入 --apply 才落库。
严格尊重 ai_profile_snapshot：用户手改过的字段（current != snapshot[field]）
以及无快照且已有非空值的历史字段均原样保留。
"""

from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.profile_facts import (  # noqa: E402
    FACT_FIELDS,
    filter_org_profile_values,
    merge_profile_facts,
    render_profile,
)


def _load_json_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def rerender_project_profiles(
    db_path: Path,
    project_id: str,
    *,
    apply: bool = False,
) -> dict[str, int]:
    """按存量 profile_facts 重渲染项目内角色/组织档案字段。"""
    if not db_path.exists():
        raise FileNotFoundError(f"数据库文件不存在：{db_path}")

    if apply:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
    else:
        uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)

    conn.row_factory = sqlite3.Row
    stats = {
        "characters_scanned": 0,
        "characters_updated": 0,
        "fields_changed": 0,
        "fields_preserved": 0,
    }
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        field_cols = ", ".join(FACT_FIELDS)
        rows = conn.execute(
            f"""
            SELECT id, is_organization, {field_cols},
                   profile_facts, ai_profile_snapshot
            FROM characters
            WHERE project_id = ? AND profile_facts IS NOT NULL AND TRIM(profile_facts) != ''
            """,
            (project_id,),
        ).fetchall()

        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for row in rows:
            stats["characters_scanned"] += 1
            is_org = bool(row["is_organization"])
            kind = "organization" if is_org else "character"

            merged_raw = merge_profile_facts(row["profile_facts"], [])
            if not merged_raw:
                continue
            merged_facts = json.loads(merged_raw)
            rendered = filter_org_profile_values(
                render_profile(merged_facts, kind=kind), is_org
            )
            snapshot = _load_json_dict(row["ai_profile_snapshot"])

            updates: dict[str, Any] = {}
            snapshot_changed = False
            for field in FACT_FIELDS:
                if field not in rendered:
                    continue
                new_val = rendered[field]
                current = row[field]
                if field not in snapshot:
                    if current:
                        stats["fields_preserved"] += 1
                        continue
                    updates[field] = new_val
                    snapshot[field] = new_val
                    snapshot_changed = True
                    stats["fields_changed"] += 1
                    continue
                if current != snapshot.get(field):
                    stats["fields_preserved"] += 1
                    continue
                if current != new_val:
                    updates[field] = new_val
                    snapshot[field] = new_val
                    snapshot_changed = True
                    stats["fields_changed"] += 1

            if updates:
                stats["characters_updated"] += 1
                if apply:
                    set_clauses = [f"{col} = ?" for col in updates]
                    params: list[Any] = list(updates.values())
                    if snapshot_changed:
                        set_clauses.append("ai_profile_snapshot = ?")
                        params.append(json.dumps(snapshot, ensure_ascii=False))
                    if merged_raw != row["profile_facts"]:
                        set_clauses.append("profile_facts = ?")
                        params.append(merged_raw)
                    set_clauses.append("updated_at = ?")
                    params.append(now)
                    params.append(row["id"])
                    conn.execute(
                        f"UPDATE characters SET {', '.join(set_clauses)} WHERE id = ?",
                        params,
                    )

        if apply and stats["characters_updated"] > 0:
            conn.commit()
    finally:
        conn.close()

    return stats


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="从存量 profile_facts 幂等重渲染角色档案字段")
    parser.add_argument("--db", required=True, type=Path, help="SQLite 数据库路径")
    parser.add_argument("--project-id", required=True, type=str, help="项目 ID")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="写入数据库（默认仅 dry-run 预检）",
    )
    args = parser.parse_args(argv)

    stats = rerender_project_profiles(args.db, args.project_id, apply=args.apply)
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(
        f"[{mode}] 扫描实体 {stats['characters_scanned']} 个，"
        f"可更新/已更新实体 {stats['characters_updated']} 个，"
        f"字段变更 {stats['fields_changed']} 处，手改/历史保留 {stats['fields_preserved']} 处。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
