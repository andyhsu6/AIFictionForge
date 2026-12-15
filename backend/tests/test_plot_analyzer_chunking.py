"""#414 回归测试：剧情分析超长章的切片、分段头与全字段确定性归并。

背景：`PlotAnalyzer.analyze_chapter` 曾硬截断 `content[:8000]`，超长章后半段
完全不被分析。本文件锁定：

1. `split_plot_analysis_chunks` 的无损切片不变量（优先自然段、防碎切标题）；
2. `format_plot_analysis_segment` 的分段头格式（透视台与实发 Prompt 同源）；
3. `_merge_chunk_analyses` 逐字段对齐真实下游结构（scenes 无 content 键、
   relationship_changes 保持 dict、power_change 排除 bool、deceased 锁定等）；
4. `analyze_chapter` 的分段调用、fail-fast 与全文单次静态扫描。
"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from app.services.plot_analyzer import (
    VALID_PACING_VALUES,
    _merge_chunk_analyses,
    format_plot_analysis_segment,
    normalize_pacing,
    split_plot_analysis_chunks,
)


# --------------------------------------------------------------------------- #
# Task 2.1: 切片与分段头
# --------------------------------------------------------------------------- #

def test_split_chunks_single_pass_under_limit():
    content = "文" * 20_000
    assert split_plot_analysis_chunks(content) == [content]
    assert split_plot_analysis_chunks("") == [""]


def test_split_chunks_prefers_paragraph_boundaries():
    content = "甲" * 40_000 + "\n\n" + "乙" * 40_000
    chunks = split_plot_analysis_chunks(content, max_chars=60_000)

    assert len(chunks) == 2
    assert chunks[0].endswith("\n\n")
    assert "".join(chunks) == content
    assert all(1 <= len(chunk) <= 60_000 for chunk in chunks)


def test_split_chunks_ignores_tiny_leading_header_before_long_body():
    content = "第一章 标题\n\n" + "文" * 90_000
    chunks = split_plot_analysis_chunks(content, max_chars=60_000)

    assert len(chunks) == 2
    assert len(chunks[0]) == 60_000
    assert "".join(chunks) == content
    assert all(len(chunk) > 10 for chunk in chunks)


def test_split_chunks_handles_no_newline_wall_of_text():
    content = "文" * 125_000
    chunks = split_plot_analysis_chunks(content, max_chars=60_000)

    assert [len(chunk) for chunk in chunks] == [60_000, 60_000, 5_000]
    assert "".join(chunks) == content


def test_split_chunks_rejects_non_positive_max_chars():
    with pytest.raises(ValueError):
        split_plot_analysis_chunks("正文", max_chars=0)
    with pytest.raises(ValueError):
        split_plot_analysis_chunks("正文", max_chars=-1)


def test_format_plot_analysis_segment():
    assert format_plot_analysis_segment("正文", 1, 1) == "正文"
    assert (
        format_plot_analysis_segment("正文", 1, 2)
        == "[本章超长，当前为第 1/2 段]\n正文"
    )


# --------------------------------------------------------------------------- #
# Task 2.1: 全字段归并
# --------------------------------------------------------------------------- #

def _two_segments() -> tuple[list[Dict[str, Any]], list[int]]:
    first: Dict[str, Any] = {
        "scores": {
            "overall": 8.0,
            "pacing": 6.0,
            "engagement": 7.0,
            "coherence": 7.0,
            "score_justification": "j1",
        },
        "dialogue_ratio": 0.4,
        "description_ratio": 0.3,
        "conflict": {
            "level": 5,
            "types": ["人与人"],
            "parties": ["甲-复仇"],
            "description": "d1",
            "resolution_progress": 0.2,
        },
        "emotional_arc": {
            "primary_emotion": "紧张",
            "intensity": 8,
            "curve": "平静→紧张",
            "secondary_emotions": ["期待"],
        },
        "plot_stage": "发展",
        "pacing": "moderate",
        "hooks": [
            {"type": "悬念", "content": "钩子一", "keyword": "k1"},
            {"type": "反转", "content": "钩子二", "keyword": "k2"},
        ],
        "plot_points": [
            {"type": "revelation", "content": "情节点一", "keyword": "p1"},
        ],
        "scenes": [
            {"location": "地点甲", "atmosphere": "压抑", "duration": "1h"},
        ],
        "suggestions": ["s1", "s2"],
        "character_states": [
            {
                "character_name": "甲",
                "state_before": "犹豫",
                "state_after": "",
                "survival_status": "deceased",
                "psychological_change": "p1",
                "key_event": "e1",
                "relationship_changes": {"乙": "关系改善"},
                "organization_changes": [
                    {
                        "organization_name": "门派",
                        "change_type": "promoted",
                        "new_position": "长老",
                    }
                ],
            }
        ],
        "organization_states": [
            {
                "organization_name": "门派",
                "power_change": 60,
                "is_destroyed": False,
                "new_location": "甲地",
                "new_purpose": "",
                "status_description": "s1",
                "key_event": "k1",
            }
        ],
        "foreshadows": [
            {"type": "planted", "title": "伏笔甲", "strength": 3},
        ],
        "editorial_issues": [
            {"category": "c1", "severity": "low", "excerpt": "e1", "reason": "r1"},
            {"category": "c2", "severity": "medium", "excerpt": "e2", "reason": "r2"},
            {"category": "c3", "severity": "high", "excerpt": "e3", "reason": "r3"},
            {"category": "c4", "severity": "critical", "excerpt": "e4", "reason": "r4"},
            {"category": "c5", "severity": "low", "excerpt": "e5", "reason": "r5"},
        ],
    }
    second: Dict[str, Any] = {
        "scores": {
            "overall": 6.0,
            "pacing": 8.0,
            "engagement": 5.0,
            "coherence": 5.0,
            "score_justification": "j2",
        },
        "dialogue_ratio": 0.5,
        "description_ratio": 0.4,
        "conflict": {
            "level": 8,
            "types": ["人与人", "人与己"],
            "parties": ["乙-维护现状"],
            "description": "d2",
            "resolution_progress": 0.6,
        },
        "emotional_arc": {
            "primary_emotion": "焦虑",
            "intensity": 6,
            "curve": "焦虑→释放",
            "secondary_emotions": ["焦虑", "期待"],
        },
        "plot_stage": "高潮",
        "pacing": "fast",
        "hooks": [
            {"type": "悬念", "content": "钩子一", "keyword": "k1"},
        ],
        "plot_points": [
            {"type": "revelation", "content": "情节点一", "keyword": "p1"},
            {"type": "twist", "content": "情节点二", "keyword": "p2"},
        ],
        "scenes": [
            {"location": "地点甲", "atmosphere": "压抑", "duration": "3h"},
            {"location": "地点乙", "atmosphere": "明亮", "duration": "2h"},
        ],
        "suggestions": ["s2", "s3"],
        "character_states": [
            {
                "character_name": "甲",
                "state_before": "动摇",
                "state_after": "决绝",
                "survival_status": "missing",
                "psychological_change": "p2",
                "key_event": "e2",
                "relationship_changes": {"乙": "关系恶化", "丙": "结盟"},
                "organization_changes": [
                    {
                        "organization_name": "门派",
                        "change_type": "promoted",
                        "new_position": "长老",
                    },
                    {
                        "organization_name": "门派",
                        "change_type": "demoted",
                        "new_position": "",
                    },
                ],
            }
        ],
        "organization_states": [
            {
                "organization_name": "门派",
                "power_change": 70,
                "is_destroyed": False,
                "new_location": "乙地",
                "new_purpose": "扩张",
                "status_description": "s2",
                "key_event": "k1",
            },
            {
                "organization_name": "帮派",
                "power_change": True,
                "is_destroyed": True,
                "new_location": "",
                "new_purpose": "",
                "status_description": "",
                "key_event": "k2",
            },
        ],
        "foreshadows": [
            {"type": "planted", "title": "伏笔甲", "strength": 9},
        ],
        "editorial_issues": [
            {"category": "c6", "severity": "medium", "excerpt": "e6", "reason": "r6"},
            {"category": "c7", "severity": "high", "excerpt": "e7", "reason": "r7"},
            {"category": "c8", "severity": "critical", "excerpt": "e8", "reason": "r8"},
            {"category": "c9", "severity": "low", "excerpt": "e9", "reason": "r9"},
            {"category": "c10", "severity": "medium", "excerpt": "e10", "reason": "r10"},
        ],
    }
    return [first, second], [60_000, 30_000]


def test_merge_chunk_analyses_covers_all_real_downstream_fields():
    results, lengths = _two_segments()
    merged = _merge_chunk_analyses(results, lengths)

    # ---- scores：按段长加权平均 + justification 拼接 ----
    assert merged["scores"]["overall"] == 7.3
    assert merged["scores"]["pacing"] == 6.7
    assert merged["scores"]["engagement"] == 6.3
    assert merged["scores"]["coherence"] == 6.3
    assert merged["scores"]["score_justification"] == "j1；j2"

    # ---- 比例与情感弧 ----
    assert merged["dialogue_ratio"] == 0.43
    assert merged["description_ratio"] == 0.33
    arc = merged["emotional_arc"]
    assert arc["primary_emotion"] == "紧张"
    assert arc["intensity"] == 7
    assert arc["curve"] == "平静→紧张→焦虑→释放"
    assert arc["secondary_emotions"] == ["期待", "焦虑"]

    # ---- 冲突：最大 level、并集、末段有效 resolution_progress ----
    conflict = merged["conflict"]
    assert conflict["level"] == 8
    assert conflict["types"] == ["人与人", "人与己"]
    assert conflict["parties"] == ["甲-复仇", "乙-维护现状"]
    assert conflict["description"] == "d1；d2"
    assert conflict["resolution_progress"] == 0.6

    # ---- 阶段 / 节奏取末段 ----
    assert merged["plot_stage"] == "高潮"
    assert merged["pacing"] == "fast"

    # ---- 列表类去重（scenes 按 location+atmosphere，不看 content） ----
    assert len(merged["hooks"]) == 2
    assert len(merged["plot_points"]) == 2
    assert [scene["location"] for scene in merged["scenes"]] == ["地点甲", "地点乙"]
    assert merged["suggestions"] == ["s1", "s2", "s3"]

    # ---- character_states：首段 state_before、末段 state_after、deceased 锁定 ----
    states = merged["character_states"]
    assert len(states) == 1
    state = states[0]
    assert state["character_name"] == "甲"
    assert state["state_before"] == "犹豫"
    assert state["state_after"] == "决绝"
    assert state["survival_status"] == "deceased"
    assert isinstance(state["relationship_changes"], dict)
    assert state["relationship_changes"]["乙"] == "关系改善；关系恶化"
    assert state["relationship_changes"]["丙"] == "结盟"
    assert isinstance(state["organization_changes"], list)
    assert len(state["organization_changes"]) == 2
    assert all(isinstance(item, dict) for item in state["organization_changes"])

    # ---- organization_states：power_change 累加 clamp、忽略 bool、末段字段 ----
    orgs = {org["organization_name"]: org for org in merged["organization_states"]}
    assert orgs["门派"]["power_change"] == 100
    assert orgs["门派"]["new_location"] == "乙地"
    assert orgs["门派"]["new_purpose"] == "扩张"
    assert orgs["门派"]["status_description"] == "s2"
    assert orgs["帮派"]["power_change"] == 0
    assert orgs["帮派"]["is_destroyed"] is True

    # ---- 伏笔保留强度更高者、硬审问题严重度排序并截断 ----
    assert len(merged["foreshadows"]) == 1
    assert merged["foreshadows"][0]["strength"] == 9
    severities = [issue["severity"] for issue in merged["editorial_issues"]]
    assert len(severities) == 8
    assert severities[:2] == ["critical", "critical"]
    assert severities[2:4] == ["high", "high"]

    # ---- 无 summary 时不注入空键（保留 plot_points 回退语义） ----
    assert "summary" not in merged


# --------------------------------------------------------------------------- #
# Task 2.2: analyze_chapter 分段调用与 fail-fast
# --------------------------------------------------------------------------- #

class _RecordingAI:
    """按调用顺序返回预置响应，并记录每次收到的 prompt。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []
        self.calls = 0

    def _clean_json_response(self, text: str) -> str:
        return text

    async def generate_text_stream(self, **kwargs):
        self.prompts.append(kwargs.get("prompt", ""))
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        yield self.responses[index]


def _analysis_payload(**overrides: Any) -> str:
    import json

    payload: Dict[str, Any] = {
        "hooks": [],
        "plot_points": [],
        "scores": {"overall": 8.0, "pacing": 7.0, "engagement": 7.0, "coherence": 8.0},
        "suggestions": [],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


@pytest.mark.anyio
async def test_analyze_chapter_20k_sent_in_full_single_call():
    from app.services.plot_analyzer import PlotAnalyzer

    content = "文" * 20_000
    ai = _RecordingAI([_analysis_payload()])
    analyzer = PlotAnalyzer(ai)

    result = await analyzer.analyze_chapter(1, "第一章", content, len(content))

    assert result is not None
    assert ai.calls == 1
    assert content in ai.prompts[0]
    assert "[本章超长" not in ai.prompts[0]


@pytest.mark.anyio
async def test_analyze_chapter_90k_chunks_merges_recaps_scores_and_runs_static_scan_once(
    monkeypatch,
):
    from app.services.plot_analyzer import PlotAnalyzer

    content = "甲" * 45_000 + "\n\n" + "乙" * 45_000
    critical_payload = _analysis_payload(
        scores={
            "overall": 8.0,
            "pacing": 6.0,
            "engagement": 7.0,
            "coherence": 7.0,
        },
        editorial_issues=[
            {
                "category": "硬审",
                "severity": "critical",
                "excerpt": "问题片段",
                "reason": "违反硬约束",
                "fix_direction": "改写",
            }
        ],
        suggestions=["重复建议", "重复建议"],
    )
    second_payload = _analysis_payload(
        scores={
            "overall": 8.5,
            "pacing": 7.0,
            "engagement": 7.0,
            "coherence": 8.0,
        },
    )
    ai = _RecordingAI([critical_payload, second_payload])
    analyzer = PlotAnalyzer(ai)

    scanned: list[int] = []

    def _fake_scan(self, analysis_result, *, chapter_number, title, content, **kwargs):
        scanned.append(len(content))

    monkeypatch.setattr(PlotAnalyzer, "_merge_static_scan", _fake_scan)

    result = await analyzer.analyze_chapter(1, "第一章", content, len(content))

    assert result is not None
    assert ai.calls == 2
    assert "[本章超长，当前为第 1/2 段]\n" in ai.prompts[0]
    assert "[本章超长，当前为第 2/2 段]\n" in ai.prompts[1]
    assert result["scores"]["overall"] <= 6.0
    assert result["scores"]["coherence"] <= 5.5
    suggestions = result["suggestions"]
    assert len(suggestions) == len(set(suggestions))
    assert scanned == [len(content)]


@pytest.mark.anyio
async def test_analyze_chapter_chunked_fails_fast_when_any_chunk_fails(monkeypatch):
    from app.services.plot_analyzer import PlotAnalyzer

    content = "甲" * 45_000 + "\n\n" + "乙" * 45_000
    ai = _RecordingAI([_analysis_payload(), ""])
    analyzer = PlotAnalyzer(ai)

    scanned: list[int] = []
    monkeypatch.setattr(
        PlotAnalyzer,
        "_merge_static_scan",
        lambda self, analysis_result, **kwargs: scanned.append(len(kwargs["content"])),
    )

    result = await analyzer.analyze_chapter(
        1, "第一章", content, len(content), max_retries=1
    )

    assert result is None
    assert scanned == []
    assert analyzer.last_error


# --------------------------------------------------------------------------- #
# Task 4.1: PlotAnalysis.pacing 枚举收敛与 normalize_pacing
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 精确英文枚举（含大小写/空白与 medium 别名）
        ("slow", "slow"),
        ("moderate", "moderate"),
        ("fast", "fast"),
        ("varied", "varied"),
        ("medium", "moderate"),
        (" FAST ", "fast"),
        # 波动/多变类优先于单一快慢
        ("先慢后快", "varied"),
        ("张弛有度", "varied"),
        ("快慢交替", "varied"),
        ("起伏较大", "varied"),
        ("节奏先缓后快，尾段加快", "varied"),
        ("先紧后松", "varied"),
        ("舒缓但不失紧凑", "varied"),
        # 偏快 / 偏慢
        ("紧凑", "fast"),
        ("偏快", "fast"),
        ("中快", "fast"),
        ("舒缓", "slow"),
        ("中慢", "slow"),
        ("偏慢", "slow"),
        # 适中
        ("适中", "moderate"),
        ("平稳", "moderate"),
        ("中等", "moderate"),
        # 兜底
        (None, "moderate"),
        ("", "moderate"),
        (123, "moderate"),
        (
            "作者的叙事风格独树一帜，文字细腻，情节铺陈颇具匠心，颇有韵味",
            "moderate",
        ),
    ],
)
def test_normalize_pacing_priority_branches(raw, expected):
    assert normalize_pacing(raw) == expected
    assert normalize_pacing(raw) in VALID_PACING_VALUES


def test_parse_analysis_response_normalizes_pacing():
    from app.services.plot_analyzer import PlotAnalyzer

    ai = _RecordingAI([])
    analyzer = PlotAnalyzer(ai)

    payload = {
        "hooks": [],
        "plot_points": [],
        "scores": {"overall": 8.0, "pacing": 7.0},
        "pacing": "中快",
    }
    result = analyzer._parse_analysis_response(json.dumps(payload, ensure_ascii=False))
    assert result is not None
    assert result["pacing"] == "fast"

    payload.pop("pacing")
    missing_result = analyzer._parse_analysis_response(
        json.dumps(payload, ensure_ascii=False)
    )
    assert missing_result is not None
    assert missing_result["pacing"] == "moderate"


def test_merge_chunk_analyses_normalizes_pacing_last_segment_and_valid_enum():
    merged = _merge_chunk_analyses(
        [{"pacing": "慢"}, {"pacing": "中快"}, {"pacing": "张弛有度"}],
        [100, 100, 100],
    )
    assert merged["pacing"] == "varied"
    assert merged["pacing"] in VALID_PACING_VALUES

    # 单段与缺失 pacing 的合并输出也必须落在合法枚举内
    for results in (
        [{"pacing": "先慢后快"}],
        [{"pacing": "中慢"}],
        [{}],
        [{"pacing": "紧凑"}, {}],
    ):
        output = _merge_chunk_analyses(results, [100] * len(results))
        assert output["pacing"] in VALID_PACING_VALUES


def test_plot_analysis_prompt_enforces_pacing_enum():
    from app.services.prompt_service import PromptService

    template = PromptService.PLOT_ANALYSIS
    assert "叙事节奏(pacing: slow/moderate/fast/varied)" in template
    assert "叙事节奏(快/中/慢)" not in template
    assert "pacing严格枚举" in template
    for value in ("slow", "moderate", "fast", "varied"):
        assert value in template


# --------------------------------------------------------------------------- #
# Task 4.2: 存量 plot_analysis.pacing 幂等回填脚本
# --------------------------------------------------------------------------- #

_DIRTY_PACING_ROWS = {
    "d1": None,
    "d2": "",
    "d3": "中快",
    "d4": "先慢后快",
    "d5": "medium",
    "d6": "作者的叙事风格独树一帜，文字细腻，情节铺陈颇具匠心，颇有韵味",
}
_VALID_PACING_ROWS = {"ok1": "fast", "ok2": "varied"}
_EXPECTED_PACING = {
    "d1": "moderate",
    "d2": "moderate",
    "d3": "fast",
    "d4": "varied",
    "d5": "moderate",
    "d6": "moderate",
    "ok1": "fast",
    "ok2": "varied",
}


def _create_plot_analyses_db(db_path: Path) -> None:
    from app.models.memory import PlotAnalysis

    table = PlotAnalysis.__tablename__
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, pacing TEXT)")
        conn.executemany(
            f"INSERT INTO {table} (id, pacing) VALUES (?, ?)",
            list(_DIRTY_PACING_ROWS.items()) + list(_VALID_PACING_ROWS.items()),
        )
        conn.commit()
    finally:
        conn.close()


def _read_pacing_rows(db_path: Path) -> Dict[str, Any]:
    from app.models.memory import PlotAnalysis

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            f"SELECT id, pacing FROM {PlotAnalysis.__tablename__}"
        ).fetchall()
        return dict(rows)
    finally:
        conn.close()


def test_backfill_script_plan_apply_and_idempotent(tmp_path):
    import importlib.util

    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "backfill_plot_analysis_pacing.py"
    )
    spec = importlib.util.spec_from_file_location(
        "backfill_plot_analysis_pacing", script_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    db_path = tmp_path / "test.db"
    _create_plot_analyses_db(db_path)

    conn = sqlite3.connect(db_path)
    try:
        planned = module.plan_updates(conn)
        assert len(planned) == len(_DIRTY_PACING_ROWS)
        applied = module.apply_updates(conn, planned)
        assert applied == len(_DIRTY_PACING_ROWS)
        assert _read_pacing_rows(db_path) == _EXPECTED_PACING
        # 严格幂等：第二次计划变更数为 0
        assert module.plan_updates(conn) == []
        assert module.apply_updates(conn, []) == 0
    finally:
        conn.close()


def test_backfill_cli_dry_run_apply_and_idempotent_without_pythonpath(tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "backend" / "scripts" / "backfill_plot_analysis_pacing.py"
    db_path = tmp_path / "cli.db"
    _create_plot_analyses_db(db_path)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    dry = subprocess.run(
        [sys.executable, str(script_path), "--db", str(db_path)],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert dry.returncode == 0, dry.stderr
    assert _read_pacing_rows(db_path) == {
        **_DIRTY_PACING_ROWS,
        **_VALID_PACING_ROWS,
    }

    applied = subprocess.run(
        [sys.executable, str(script_path), "--db", str(db_path), "--apply"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr
    assert _read_pacing_rows(db_path) == _EXPECTED_PACING

    again = subprocess.run(
        [sys.executable, str(script_path), "--db", str(db_path), "--apply"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert again.returncode == 0, again.stderr
    assert "待回填行数：0" in again.stdout
    assert _read_pacing_rows(db_path) == _EXPECTED_PACING
