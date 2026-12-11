"""存量角色档案从 profile_facts 幂等重渲染脚本测试。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from scripts.rerender_character_profiles_from_facts import (
    rerender_project_profiles,
)


def _init_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE characters (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            name TEXT NOT NULL,
            is_organization INTEGER DEFAULT 0,
            personality TEXT,
            background TEXT,
            appearance TEXT,
            preferences TEXT,
            profile_facts TEXT,
            ai_profile_snapshot TEXT,
            updated_at TEXT
        )
        """
    )
    facts_a = [
        {"field": "personality", "claim": "沉稳克制", "quote": "引文甲", "chapter_number": 1, "inferred": False},
        {"field": "personality", "claim": "重情守信", "quote": "引文乙", "chapter_number": 10, "inferred": False},
        {"field": "background", "claim": "出身寒门", "quote": "引文丙", "chapter_number": 1, "inferred": False},
        {"field": "background", "claim": "接掌边城防务", "quote": "引文丁", "chapter_number": 10, "inferred": False},
        {"field": "preferences", "claim": "惯用青玉镇纸", "quote": "引文庚", "chapter_number": 3, "inferred": False},
    ]
    # 角色甲：personality 与 background 均被旧 Bug 顶成单条，但 snapshot 与当前值一致（属于 AI 写回）
    conn.execute(
        """
        INSERT INTO characters (id, project_id, name, is_organization, personality, background, appearance, preferences, profile_facts, ai_profile_snapshot)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "c1",
            "p1",
            "角色甲",
            0,
            "重情守信",
            "接掌边城防务",
            "用户手改外貌",
            None,
            json.dumps(facts_a, ensure_ascii=False),
            json.dumps(
                {
                    "personality": "重情守信",
                    "background": "接掌边城防务",
                    "appearance": "AI旧外貌",
                },
                ensure_ascii=False,
            ),
        ),
    )
    # 组织乙：含历史脏 personality 与 preferences 事实，均不得写回
    facts_org = [
        {"field": "personality", "claim": "冷酷无情", "quote": "引文戊", "chapter_number": 1, "inferred": False},
        {"field": "background", "claim": "盘踞北境山谷", "quote": "引文己", "chapter_number": 2, "inferred": False},
        {"field": "preferences", "claim": "组织不应写入的偏好", "quote": "引文辛", "chapter_number": 3, "inferred": False},
    ]
    conn.execute(
        """
        INSERT INTO characters (id, project_id, name, is_organization, personality, background, appearance, preferences, profile_facts, ai_profile_snapshot)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "o1",
            "p1",
            "组织乙",
            1,
            None,
            "旧背景",
            None,
            None,
            json.dumps(facts_org, ensure_ascii=False),
            json.dumps({"background": "旧背景"}, ensure_ascii=False),
        ),
    )
    conn.commit()
    conn.close()


def test_dry_run_does_not_modify_database(tmp_path: Path):
    db_path = tmp_path / "test.db"
    _init_db(db_path)

    stats = rerender_project_profiles(db_path, "p1", apply=False)
    assert stats["characters_scanned"] == 2
    assert stats["fields_changed"] == 4  # c1.personality, c1.background, c1.preferences, o1.background
    assert stats["fields_preserved"] == 0

    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT personality, background, appearance, preferences FROM characters WHERE id='c1'").fetchone()
    conn.close()
    assert row == ("重情守信", "接掌边城防务", "用户手改外貌", None)


def test_apply_restores_ai_fields_and_preserves_manual_edits(tmp_path: Path):
    db_path = tmp_path / "test.db"
    _init_db(db_path)

    stats = rerender_project_profiles(db_path, "p1", apply=True)
    assert stats["fields_changed"] == 4

    conn = sqlite3.connect(db_path)
    c1 = conn.execute(
        "SELECT personality, background, appearance, preferences, ai_profile_snapshot FROM characters WHERE id='c1'"
    ).fetchone()
    o1 = conn.execute(
        "SELECT personality, background, preferences FROM characters WHERE id='o1'"
    ).fetchone()
    conn.close()

    assert c1[0] == "沉稳克制、重情守信"
    assert c1[1] == "出身寒门、接掌边城防务"
    assert c1[2] == "用户手改外貌"  # 手改字段不受影响
    assert c1[3] == "惯用青玉镇纸"
    snap = json.loads(c1[4])
    assert snap["personality"] == "沉稳克制、重情守信"
    assert snap["background"] == "出身寒门、接掌边城防务"
    assert snap["appearance"] == "AI旧外貌"
    assert snap["preferences"] == "惯用青玉镇纸"
    assert o1 == (None, "盘踞北境山谷", None)

    # 幂等性：再次执行无变更
    second = rerender_project_profiles(db_path, "p1", apply=True)
    assert second["fields_changed"] == 0
