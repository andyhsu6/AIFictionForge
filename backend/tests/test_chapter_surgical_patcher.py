"""PR 3 局部外科自愈（ChapterSurgicalPatcher）单元测试。"""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.chapter_surgical_patcher import (
    PatchBlock,
    apply_patch_blocks,
    run_surgical_self_heal,
    select_patch_blocks,
)
from app.services.chapter_verify_gate import PatchTarget
from app.services.style_anchors import ANCHOR_HEADER


def _make_numbered_paragraphs(count: int, sep: str = "\n\n") -> str:
    return sep.join(f"第{idx}段占位正文甲乙丙丁戊己庚辛壬癸。" for idx in range(count))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_project(*, world_rules: str = "") -> SimpleNamespace:
    return SimpleNamespace(id="proj-1", world_rules=world_rules)


def _make_chapter() -> SimpleNamespace:
    return SimpleNamespace(id="chap-1", chapter_number=1, title="第一章")


def _make_ai_service(
    *,
    default_model: str = "gpt-4o",
    base_url: str = "https://api.example.com/v1",
    response_factory=None,
    side_effect=None,
) -> SimpleNamespace:
    if side_effect is not None:
        gen = AsyncMock(side_effect=side_effect)
    elif response_factory is not None:
        gen = AsyncMock(side_effect=response_factory)
    else:
        gen = AsyncMock(return_value={"content": ""})
    return SimpleNamespace(
        default_model=default_model,
        base_url=base_url,
        generate_text=gen,
    )


# ---------------------------------------------------------------------------
# 1. select_patch_blocks
# ---------------------------------------------------------------------------


def test_select_patch_blocks_filters_high_merges_adjacent_and_preserves_offsets():
    paragraphs = [f"段落{idx:02d}中性测试内容。" for idx in range(20)]
    # 第 5、6 段之间刻意用 \r\n\r\n，第 18 段前后用 \n\n，验证切片保真换行符
    parts = []
    for idx, p in enumerate(paragraphs):
        parts.append(p)
        if idx < len(paragraphs) - 1:
            parts.append("\r\n\r\n" if idx == 5 else "\n\n")
    content = "".join(parts)

    targets = [
        # medium 应被过滤
        {
            "paragraph_index": 2,
            "source": "cliche_quota",
            "severity": "medium",
            "reason": "套话偏多",
            "fix_hint": "改写细节",
        },
        # 越界/非法应被过滤
        {
            "paragraph_index": -1,
            "source": "lexicon",
            "severity": "high",
            "reason": "越界负索引",
            "fix_hint": "忽略",
        },
        {
            "paragraph_index": 999,
            "source": "lexicon",
            "severity": "high",
            "reason": "越界大索引",
            "fix_hint": "忽略",
        },
        # 第 5、6 段相邻（也兼容 PatchTarget 实例）
        PatchTarget(
            paragraph_index=5,
            source="lexicon",
            severity="high",
            reason="禁用词甲",
            fix_hint="替换为中性词",
            matched_text="甲",
        ),
        {
            "paragraph_index": 6,
            "source": "script",
            "severity": "high",
            "reason": "字形混用",
            "fix_hint": "统一字形",
        },
        # 第 18 段独立成块
        {
            "paragraph_index": 18,
            "source": "repetition",
            "severity": "high",
            "reason": "跨章复读",
            "fix_hint": "换一种写法",
        },
    ]

    blocks = select_patch_blocks(content, targets, max_blocks=3, max_merged_span=2)
    assert len(blocks) == 2
    assert isinstance(blocks[0], PatchBlock)

    b0, b1 = blocks
    assert (b0.start_para, b0.end_para) == (5, 6)
    assert b0.selected_text == content[b0.start_offset : b0.end_offset]
    assert b0.selected_text == f"{paragraphs[5]}\r\n\r\n{paragraphs[6]}"
    assert b0.context_before == paragraphs[4]
    assert b0.context_after == paragraphs[7]
    assert len(b0.targets) == 2
    assert all(isinstance(t, dict) for t in b0.targets)

    assert (b1.start_para, b1.end_para) == (18, 18)
    assert b1.selected_text == paragraphs[18]
    assert b1.context_before == paragraphs[17]
    assert b1.context_after == paragraphs[19]


def test_select_patch_blocks_respects_priority_max_blocks_and_edge_contexts():
    content = _make_numbered_paragraphs(10)
    targets = [
        # 段落 0（边界：无 context_before），优先级最低 (contract_l2=3)
        {"paragraph_index": 0, "source": "contract_l2", "severity": "high", "reason": "r0", "fix_hint": "h0"},
        # 段落 2，优先级 repetition=2
        {"paragraph_index": 2, "source": "repetition", "severity": "high", "reason": "r2", "fix_hint": "h2"},
        # 段落 4，优先级 script=1
        {"paragraph_index": 4, "source": "script", "severity": "high", "reason": "r4", "fix_hint": "h4"},
        # 段落 9（边界：无 context_after），优先级最高 lexicon=0
        {"paragraph_index": 9, "source": "lexicon", "severity": "high", "reason": "r9", "fix_hint": "h9"},
    ]

    blocks = select_patch_blocks(content, targets, max_blocks=3, max_merged_span=2)
    # 选中优先级最高的 3 个：lexicon(9), script(4), repetition(2)，且最终按 start_para 升序返回
    assert [(b.start_para, b.end_para) for b in blocks] == [(2, 2), (4, 4), (9, 9)]
    assert blocks[2].context_after == ""

    # 单独验证第 0 段边界
    edge_blocks = select_patch_blocks(content, [targets[0]], max_blocks=1)
    assert edge_blocks[0].context_before == ""
    assert edge_blocks[0].context_after != ""

    # 验证 max_merged_span=2 时连续 3 段 [5, 6, 7] 拆分为 (5, 6) 与 (7, 7)
    span_targets = [
        {"paragraph_index": p, "source": "lexicon", "severity": "high", "reason": f"r{p}", "fix_hint": f"h{p}"}
        for p in (5, 6, 7)
    ]
    span_blocks = select_patch_blocks(content, span_targets, max_blocks=3, max_merged_span=2)
    assert [(b.start_para, b.end_para) for b in span_blocks] == [(5, 6), (7, 7)]


# ---------------------------------------------------------------------------
# 2. apply_patch_blocks
# ---------------------------------------------------------------------------


def test_apply_patch_blocks_preserves_untouched_paragraphs_and_mixed_newlines():
    original = "第零段保持不变。\n\n第一段待修改。\r\n\r\n第二段保持不变。\n\n第三段待修改。\r\n\r\n第四段保持不变。"
    targets = [
        {"paragraph_index": 1, "source": "lexicon", "severity": "high", "reason": "r1", "fix_hint": "h1"},
        {"paragraph_index": 3, "source": "script", "severity": "high", "reason": "r3", "fix_hint": "h3"},
    ]
    blocks = select_patch_blocks(original, targets)
    assert len(blocks) == 2

    patched = apply_patch_blocks(
        original,
        [
            (blocks[0], "第一段已修正（加长一点测试偏移）。"),
            (blocks[1], "第三段已修正。"),
        ],
    )
    expected = "第零段保持不变。\n\n第一段已修正（加长一点测试偏移）。\r\n\r\n第二段保持不变。\n\n第三段已修正。\r\n\r\n第四段保持不变。"
    assert patched == expected


# ---------------------------------------------------------------------------
# 3. run_surgical_self_heal 跳过路径
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_run_surgical_self_heal_skips_when_passed_or_only_medium_alerts():
    content = _make_numbered_paragraphs(5)
    project = _make_project()
    chapter = _make_chapter()
    ai_service = _make_ai_service()

    passed_report = {
        "available": True,
        "passed": True,
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "cliche_alert_count": 0,
        "patch_targets": [],
    }
    res_content, res_report = await run_surgical_self_heal(
        MagicMock(),
        ai_service=ai_service,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=passed_report,
    )
    assert res_content == content
    assert "self_heal" not in passed_report  # 不原地修改入参
    assert res_report["self_heal"] == {
        "attempted": False,
        "patched_blocks": 0,
        "patched_paragraphs": [],
        "rolled_back": False,
        "rollback_reason": None,
        "before_high_hits": 0,
        "after_high_hits": 0,
        "l2_reverified": None,
    }
    ai_service.generate_text.assert_not_called()

    medium_only_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "cliche_alert_count": 1,
        "patch_targets": [
            {
                "paragraph_index": 1,
                "source": "cliche_quota",
                "severity": "medium",
                "reason": "套话超标",
                "fix_hint": "改为动作描写",
            }
        ],
    }
    res_content2, res_report2 = await run_surgical_self_heal(
        MagicMock(),
        ai_service=ai_service,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=medium_only_report,
    )
    assert res_content2 == content
    assert res_report2["self_heal"]["attempted"] is False
    assert res_report2["self_heal"]["before_high_hits"] == 0
    ai_service.generate_text.assert_not_called()

    # available=False 与 ai_service=None 也必须跳过且零 LLM 调用
    unavail_report = {"available": False, "passed": False, "hard_hit_count": 1, "patch_targets": [{"paragraph_index": 0, "source": "lexicon", "severity": "high", "reason": "r", "fix_hint": "h"}]}
    res_c3, res_r3 = await run_surgical_self_heal(
        MagicMock(),
        ai_service=ai_service,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=unavail_report,
    )
    assert res_c3 == content
    assert res_r3["self_heal"]["attempted"] is False

    failed_report = {"available": True, "passed": False, "hard_hit_count": 1, "patch_targets": [{"paragraph_index": 0, "source": "lexicon", "severity": "high", "reason": "r", "fix_hint": "h"}]}
    res_c4, res_r4 = await run_surgical_self_heal(
        MagicMock(),
        ai_service=None,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=failed_report,
    )
    assert res_c4 == content
    assert res_r4["self_heal"]["attempted"] is False
    assert res_r4["self_heal"]["before_high_hits"] == 1
    ai_service.generate_text.assert_not_called()


# ---------------------------------------------------------------------------
# 4. run_surgical_self_heal 正常修复路径
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_run_surgical_self_heal_normal_repair_strips_anchors_injects_hard_limits_and_respects_thinking_budget():
    content = _make_numbered_paragraphs(6)
    style_with_anchor = (
        "【核心文风】\n克制白描，叙事连贯。\n\n"
        f"{ANCHOR_HEADER}\n"
        "这是样本原文句段，绝不应出现在局部自愈 Prompt 中。"
    )
    project = _make_project(world_rules="普通背景设定。\n【硬红线】\n严禁使用现代电子设备术语。")
    chapter = _make_chapter()
    initial_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 1,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "cliche_alert_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 2,
                "source": "lexicon",
                "severity": "high",
                "reason": "第3段命中项目禁忌表达「信号塔」",
                "fix_hint": "替换为通用描述",
            },
            {
                "paragraph_index": 4,
                "source": "contract_l2",
                "severity": "high",
                "reason": "与前文物品状态冲突",
                "fix_hint": "保持物体状态一致",
            },
        ],
    }
    initial_snapshot = copy.deepcopy(initial_report)

    captured_calls: list[dict] = []

    async def _fake_generate(**kwargs):
        captured_calls.append(kwargs)
        return {"content": "改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。"}

    thinking_ai = _make_ai_service(
        default_model="deepseek-reasoner",
        base_url="https://api.example.com/v1",
        response_factory=_fake_generate,
    )
    recheck_report = {
        "available": True,
        "passed": True,
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "cliche_alert_count": 0,
        "patch_targets": [],
    }

    with patch(
        "app.services.chapter_surgical_patcher.run_chapter_verify_gate_l1",
        new=AsyncMock(return_value=recheck_report),
    ) as mock_recheck:
        patched, updated = await run_surgical_self_heal(
            MagicMock(),
            ai_service=thinking_ai,
            user_id="u1",
            project=project,
            chapter=chapter,
            content=content,
            gate_report=initial_report,
            style_content=style_with_anchor,
            content_language="zh",
        )

    # 不改入参
    assert initial_report == initial_snapshot
    # 2 个不相邻块，硬上限 1 轮 => 恰 2 次调用
    assert len(captured_calls) == 2
    assert mock_recheck.await_count == 1
    assert patched != content

    for call in captured_calls:
        assert call["auto_mcp"] is False
        assert call["max_tokens"] is None  # 思考型模型
        assert "<hard_limits" in call["prompt"]
        assert "严禁使用现代电子设备术语" in call["prompt"]
        assert ANCHOR_HEADER not in call["prompt"]
        assert "样本原文句段" not in call["prompt"]

    assert updated["self_heal"] == {
        "attempted": True,
        "patched_blocks": 2,
        "patched_paragraphs": [2, 4],
        "rolled_back": False,
        "rollback_reason": None,
        "before_high_hits": 2,  # 1 hard + 1 contract_l2
        "after_high_hits": 0,
        "l2_reverified": False,  # 含 contract_l2 目标
    }

    # 验证非思考型模型 max_tokens 上限，以及无 contract_l2 时 l2_reverified=None
    non_thinking_calls: list[dict] = []

    async def _fake_gen_non_thinking(**kwargs):
        non_thinking_calls.append(kwargs)
        return {"content": "改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。"}

    non_thinking_ai = _make_ai_service(
        default_model="gpt-4o",
        base_url="https://api.openai.com/v1",
        response_factory=_fake_gen_non_thinking,
    )
    l1_only_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 1,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [initial_report["patch_targets"][0]],
    }
    with patch(
        "app.services.chapter_surgical_patcher.run_chapter_verify_gate_l1",
        new=AsyncMock(return_value=recheck_report),
    ):
        _, updated_l1 = await run_surgical_self_heal(
            MagicMock(),
            ai_service=non_thinking_ai,
            user_id="u1",
            project=project,
            chapter=chapter,
            content=content,
            gate_report=l1_only_report,
            style_content=style_with_anchor,
        )

    assert len(non_thinking_calls) == 1
    assert non_thinking_calls[0]["max_tokens"] >= 512
    assert non_thinking_calls[0]["max_tokens"] is not None
    assert updated_l1["self_heal"]["l2_reverified"] is None


# ---------------------------------------------------------------------------
# 5. run_surgical_self_heal 全部回退守卫
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case_name, ai_kwargs, recheck_report",
    [
        ("llm_exception", {"side_effect": RuntimeError("gateway error")}, None),
        ("empty_output", {"response_factory": lambda **kw: {"content": "重写后：   "}}, None),
        ("too_short", {"response_factory": lambda **kw: {"content": "太短"}}, None),
        ("too_long", {"response_factory": lambda **kw: {"content": "扩写" * 300}}, None),
        (
            "reverify_hard_script_regression",
            {"response_factory": lambda **kw: {"content": "改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。"}},
            {
                "available": True,
                "passed": False,
                "hard_hit_count": 2,
                "script_hit_count": 0,
                "repetition_hit_count": 0,
                "patch_targets": [],
            },
        ),
        (
            "reverify_total_l1_regression",
            {"response_factory": lambda **kw: {"content": "改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。"}},
            {
                "available": True,
                "passed": False,
                "hard_hit_count": 1,
                "script_hit_count": 0,
                "repetition_hit_count": 1,
                "patch_targets": [],
            },
        ),
        (
            "reverify_unavailable",
            {"response_factory": lambda **kw: {"content": "改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。"}},
            {"available": False, "passed": True},
        ),
    ],
)
async def test_run_surgical_self_heal_rollback_guards(case_name, ai_kwargs, recheck_report):
    content = _make_numbered_paragraphs(4)
    project = _make_project()
    chapter = _make_chapter()
    initial_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 1,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 1,
                "source": "lexicon",
                "severity": "high",
                "reason": "命中禁忌词",
                "fix_hint": "换用中性表述",
            }
        ],
    }
    ai_service = _make_ai_service(**ai_kwargs)
    mock_recheck = AsyncMock(return_value=recheck_report or {})

    with patch(
        "app.services.chapter_surgical_patcher.run_chapter_verify_gate_l1",
        new=mock_recheck,
    ):
        final_content, final_report = await run_surgical_self_heal(
            MagicMock(),
            ai_service=ai_service,
            user_id="u1",
            project=project,
            chapter=chapter,
            content=content,
            gate_report=initial_report,
        )

    assert final_content == content, f"{case_name} 必须完整保留初稿"
    heal = final_report["self_heal"]
    assert heal["attempted"] is True
    assert heal["patched_blocks"] == 0
    assert heal["patched_paragraphs"] == []
    assert heal["rolled_back"] is True
    assert heal["rollback_reason"]
    assert heal["before_high_hits"] == 1
    assert heal["after_high_hits"] == 1


@pytest.mark.anyio
async def test_run_surgical_self_heal_preserves_l1_l2_level_and_unpatched_l2_targets():
    """高优 L1 占满 max_blocks 时，未修补的高危 contract_l2 目标不得丢失或误报 passed=True。"""
    paragraphs = [f"第{i}段中性占位正文内容一二三四五六七八。" for i in range(7)]
    content = "\n\n".join(paragraphs)
    project = SimpleNamespace(id="proj-l2-keep", world_rules="")
    chapter = SimpleNamespace(id="ch-l2-keep", chapter_number=2, title="第二章")

    # 3 个不相邻高优 lexicon（0/2/4）占满 max_blocks=3，另有不相邻的第 6 段未覆盖 contract_l2
    initial_report = {
        "available": True,
        "passed": False,
        "level": "L1+L2",
        "hard_hit_count": 3,
        "script_hit_count": 0,
        "cliche_alert_count": 0,
        "repetition_hit_count": 0,
        "contract_l2_hit_count": 1,
        "patch_targets": [
            {"paragraph_index": 0, "source": "lexicon", "severity": "high", "reason": "禁词0", "fix_hint": "替换"},
            {"paragraph_index": 2, "source": "lexicon", "severity": "high", "reason": "禁词2", "fix_hint": "替换"},
            {"paragraph_index": 4, "source": "lexicon", "severity": "high", "reason": "禁词4", "fix_hint": "替换"},
            {
                "paragraph_index": 6,
                "source": "contract_l2",
                "severity": "high",
                "reason": "遗漏本章收束要点",
                "fix_hint": "补齐收束要点",
            },
        ],
    }
    clean_l1_recheck = {
        "available": True,
        "passed": True,
        "level": "L1",
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "cliche_alert_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [],
    }
    ai_service = _make_ai_service(
        response_factory=lambda **kw: {"content": "改写后的中性占位正文内容一二三四五六七八。"}
    )

    with patch(
        "app.services.chapter_surgical_patcher.run_chapter_verify_gate_l1",
        new=AsyncMock(return_value=clean_l1_recheck),
    ):
        patched, updated = await run_surgical_self_heal(
            MagicMock(),
            ai_service=ai_service,
            user_id="u1",
            project=project,
            chapter=chapter,
            content=content,
            gate_report=initial_report,
            max_blocks=3,
        )

    assert patched != content
    assert updated["level"] == "L1+L2"
    assert updated["passed"] is False
    assert updated["contract_l2_hit_count"] == 1
    assert any(t["source"] == "contract_l2" and t["paragraph_index"] == 6 for t in updated["patch_targets"])
    assert updated["self_heal"]["rolled_back"] is False
    assert updated["self_heal"]["before_high_hits"] == 4
    assert updated["self_heal"]["after_high_hits"] == 1
    assert updated["self_heal"]["l2_reverified"] is None

    # 若全部 L2 目标都被覆盖修补，也应保留 level="L1+L2" 与 contract_l2_hit_count=0
    covered_l2_report = {
        "available": True,
        "passed": False,
        "level": "L1+L2",
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "cliche_alert_count": 0,
        "repetition_hit_count": 0,
        "contract_l2_hit_count": 1,
        "patch_targets": [
            {
                "paragraph_index": 5,
                "source": "contract_l2",
                "severity": "high",
                "reason": "遗漏本章收束要点",
                "fix_hint": "补齐收束要点",
            }
        ],
    }
    with patch(
        "app.services.chapter_surgical_patcher.run_chapter_verify_gate_l1",
        new=AsyncMock(return_value=clean_l1_recheck),
    ):
        _, updated_covered = await run_surgical_self_heal(
            MagicMock(),
            ai_service=ai_service,
            user_id="u1",
            project=project,
            chapter=chapter,
            content=content,
            gate_report=covered_l2_report,
        )

    assert updated_covered["level"] == "L1+L2"
    assert updated_covered["contract_l2_hit_count"] == 0
    assert updated_covered["self_heal"]["l2_reverified"] is False
    assert updated_covered["self_heal"]["after_high_hits"] == 0


class _FakeStreamHealAI:
    """模拟支持 generate_text_stream 的 AI 服务，验证局部自愈流式与超时回退。"""

    def __init__(
        self,
        *,
        chunks: list[str] | None = None,
        delay_seconds: float = 0.0,
        default_model: str = "deepseek/deepseek-v4.1-flash",
        base_url: str = "https://api.example.com/v1",
    ) -> None:
        self._chunks = chunks or ["改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。"]
        self._delay_seconds = delay_seconds
        self.default_model = default_model
        self.base_url = base_url
        self.stream_calls: list[dict] = []

    async def generate_text_stream(self, **kwargs):
        import asyncio

        self.stream_calls.append(kwargs)
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        for chunk in self._chunks:
            yield chunk


@pytest.mark.anyio
async def test_run_surgical_self_heal_streams_with_low_reasoning_effort():
    content = _make_numbered_paragraphs(4)
    project = _make_project()
    chapter = _make_chapter()
    initial_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 1,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 1,
                "source": "lexicon",
                "severity": "high",
                "reason": "命中禁忌词",
                "fix_hint": "换用中性表述",
            }
        ],
    }
    clean_recheck = {
        "available": True,
        "passed": True,
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [],
    }
    stream_ai = _FakeStreamHealAI()
    with patch(
        "app.services.chapter_surgical_patcher.run_chapter_verify_gate_l1",
        new=AsyncMock(return_value=clean_recheck),
    ):
        patched, updated = await run_surgical_self_heal(
            MagicMock(),
            ai_service=stream_ai,
            user_id="u1",
            project=project,
            chapter=chapter,
            content=content,
            gate_report=initial_report,
        )

    assert len(stream_ai.stream_calls) == 1
    call = stream_ai.stream_calls[0]
    assert call["auto_mcp"] is False
    assert call["reasoning_effort"] == "low"
    assert patched != content
    assert updated["self_heal"]["rolled_back"] is False


@pytest.mark.anyio
async def test_run_surgical_self_heal_timeout_rolls_back_cleanly():
    content = _make_numbered_paragraphs(4)
    project = _make_project()
    chapter = _make_chapter()
    initial_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 1,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 1,
                "source": "lexicon",
                "severity": "high",
                "reason": "命中禁忌词",
                "fix_hint": "换用中性表述",
            }
        ],
    }
    slow_ai = _FakeStreamHealAI(delay_seconds=0.5)
    final_content, final_report = await run_surgical_self_heal(
        MagicMock(),
        ai_service=slow_ai,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=initial_report,
        block_timeout_seconds=0.05,
    )

    assert final_content == content
    assert final_report["self_heal"]["attempted"] is True
    assert final_report["self_heal"]["rolled_back"] is True
    assert final_report["self_heal"]["rollback_reason"] == "llm_timeout"


class _ClosableSlowStream:
    """自定义流式异步迭代器：首个 chunk 立即可用，第二个 chunk 前长阻塞，可记录显式关闭。"""

    def __init__(self, *, chunks: list[str], delay_seconds: float = 0.0) -> None:
        self._chunks = chunks
        self._delay_seconds = delay_seconds
        self._idx = 0
        self.closed = False

    def __aiter__(self) -> "_ClosableSlowStream":
        return self

    async def __anext__(self) -> str:
        if self._idx == 0:
            self._idx += 1
            return self._chunks[0]
        if self._idx == 1:
            self._idx += 1
            await asyncio.sleep(self._delay_seconds)
            return self._chunks[1] if len(self._chunks) > 1 else ""
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _ClosableSlowStreamAI:
    """每次流式调用返回一个新的可关闭慢流，便于断言显式 aclose。"""

    def __init__(
        self,
        *,
        chunks: list[str],
        delay_seconds: float = 0.0,
        default_model: str = "gpt-4o",
        base_url: str = "https://api.example.com/v1",
    ) -> None:
        self._chunks = chunks
        self._delay_seconds = delay_seconds
        self.default_model = default_model
        self.base_url = base_url
        self.streams: list[_ClosableSlowStream] = []

    def generate_text_stream(self, **kwargs) -> _ClosableSlowStream:
        stream = _ClosableSlowStream(
            chunks=self._chunks, delay_seconds=self._delay_seconds
        )
        self.streams.append(stream)
        return stream


@pytest.mark.anyio
async def test_run_surgical_self_heal_timeout_closes_stream_explicitly():
    content = _make_numbered_paragraphs(4)
    project = _make_project()
    chapter = _make_chapter()
    initial_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 1,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 1,
                "source": "lexicon",
                "severity": "high",
                "reason": "命中禁忌词",
                "fix_hint": "换用中性表述",
            }
        ],
    }
    stream_ai = _ClosableSlowStreamAI(
        chunks=["改写后的段落正文甲乙丙丁戊己庚辛壬癸子丑。", "追加正文。"],
        delay_seconds=0.5,
    )

    final_content, final_report = await run_surgical_self_heal(
        MagicMock(),
        ai_service=stream_ai,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=initial_report,
        block_timeout_seconds=0.05,
    )

    assert final_content == content
    assert final_report["self_heal"]["rolled_back"] is True
    assert final_report["self_heal"]["rollback_reason"] == "llm_timeout"
    assert len(stream_ai.streams) == 1
    assert stream_ai.streams[0].closed is True


@pytest.mark.anyio
async def test_run_surgical_self_heal_total_timeout_rolls_back_across_blocks():
    content = _make_numbered_paragraphs(5)
    project = _make_project()
    chapter = _make_chapter()
    initial_report = {
        "available": True,
        "passed": False,
        "hard_hit_count": 2,
        "script_hit_count": 0,
        "repetition_hit_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 0,
                "source": "lexicon",
                "severity": "high",
                "reason": "命中禁忌词甲",
                "fix_hint": "换用中性表述",
            },
            {
                "paragraph_index": 3,
                "source": "lexicon",
                "severity": "high",
                "reason": "命中禁忌词乙",
                "fix_hint": "换用中性表述",
            },
        ],
    }
    # 每块约 0.06s，单块远未达 1.0s，但两块累计超过总预算 0.09s
    stream_ai = _ClosableSlowStreamAI(
        chunks=["改写后的中性占位正文甲乙丙丁戊己庚辛壬癸。", ""],
        delay_seconds=0.06,
    )

    final_content, final_report = await run_surgical_self_heal(
        MagicMock(),
        ai_service=stream_ai,
        user_id="u1",
        project=project,
        chapter=chapter,
        content=content,
        gate_report=initial_report,
        block_timeout_seconds=1.0,
        total_timeout_seconds=0.09,
    )

    assert final_content == content
    assert final_report["self_heal"]["rolled_back"] is True
    assert final_report["self_heal"]["rollback_reason"] == "llm_timeout"
    # 第二块若已启动，其流也必须被显式关闭
    assert len(stream_ai.streams) >= 1
    assert all(stream.closed is True for stream in stream_ai.streams)
