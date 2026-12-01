"""TDD 回归测试：world_rules 超长截断告警、【硬红线】确定性提取与生成链路尾块装配。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from app.api.chapters import (
    _append_generation_context_blocks,
    _append_generation_tail_blocks,
    _append_hard_limits_tail,
    _extract_anchor_block,
)
from app.services.chapter_context_service import (
    _build_world_context,
    extract_world_hard_limits,
)
from app.services.style_anchors import ANCHOR_HEADER


SAMPLE_STYLE_WITH_ANCHOR = f"""本书文笔画像（测试样本）

## 整体印象
> 叙述克制平实，节奏紧凑。

## 句式节奏与场景切换
- 全书统计参考：平均句长：26.0 字，短句占比：30%，对话占比：25%，段落长度中位：40 字

{ANCHOR_HEADER}
（片段一）他推开木门，檐下雨水顺着瓦槽滴落，院中青石板泛着冷光。
"""


def test_build_world_context_warns_when_rules_exceed_max_chars(caplog):
    long_rules = "规" * 1300
    project = SimpleNamespace(
        world_rules=long_rules,
        world_atmosphere="",
        world_location="",
        world_time_period="",
    )
    with caplog.at_level(logging.WARNING, logger="app.services.chapter_context_service"):
        ctx = _build_world_context(project, max_rules_chars=1200)

    assert ctx is not None
    assert "规" * 1200 in ctx
    assert "规" * 1201 not in ctx
    assert any(
        record.levelno == logging.WARNING and "1300" in record.getMessage() and "1200" in record.getMessage()
        for record in caplog.records
    )


def test_build_world_context_no_warning_within_limit(caplog):
    project = SimpleNamespace(
        world_rules="规" * 1200,
        world_atmosphere="",
        world_location="",
        world_time_period="",
    )
    with caplog.at_level(logging.WARNING, logger="app.services.chapter_context_service"):
        ctx = _build_world_context(project, max_rules_chars=1200)

    assert ctx is not None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_extract_world_hard_limits_multiline_and_next_section():
    rules = "【硬红线】\n禁止修仙词；单次爆发限于三丈内。\n\n【力量体系】\n内劲分三境。"
    assert extract_world_hard_limits(rules) == "禁止修仙词；单次爆发限于三丈内。"


def test_extract_world_hard_limits_same_line():
    rules = "【硬红线】严禁御剑飞行。\n【其他】说明"
    assert extract_world_hard_limits(rules) == "严禁御剑飞行。"


def test_extract_world_hard_limits_eof_missing_and_empty():
    assert extract_world_hard_limits(None) == ""
    assert extract_world_hard_limits("") == ""
    assert extract_world_hard_limits("【力量体系】\n纯武学设定。") == ""
    assert extract_world_hard_limits("【硬红线】\n\n【力量体系】\n纯武学设定。") == ""
    assert (
        extract_world_hard_limits("【力量体系】\n纯武学。\n【硬红线】\n不可跨题材。")
        == "不可跨题材。"
    )


def test_extract_world_hard_limits_truncates_with_warning(caplog):
    long_limit = "限" * 125
    rules = f"【硬红线】\n{long_limit}\n【其他】背景"
    with caplog.at_level(logging.WARNING, logger="app.services.chapter_context_service"):
        extracted = extract_world_hard_limits(rules, max_chars=100)

    assert extracted == "限" * 100
    assert any(
        record.levelno == logging.WARNING and "125" in record.getMessage() and "100" in record.getMessage()
        for record in caplog.records
    )


def test_append_hard_limits_tail_noop_and_render():
    assert _append_hard_limits_tail("基础提示词", None) == "基础提示词"
    assert _append_hard_limits_tail("基础提示词", "   ") == "基础提示词"

    rendered = _append_hard_limits_tail("基础提示词", "严禁跨题材修仙词。")
    assert '<hard_limits priority="P0">' in rendered
    assert "【世界规则硬红线 - 严禁突破】" in rendered
    assert "严禁跨题材修仙词。" in rendered
    assert "</hard_limits>" in rendered


def test_generation_context_and_tail_helpers_preserve_order_and_anchor_isolation():
    chapter_context = SimpleNamespace(
        full_book_context="全书背景片段",
        volume_context="分卷主线片段",
        world_context="世界观规则片段",
        continuation_point="上一章结尾：门外脚步声渐近。",
    )
    prompt = _append_generation_context_blocks(
        "基础提示词",
        chapter_context,
        chapter_number=2,
        language="zh",
    )
    world_rules = "【硬红线】\n严禁出现修仙体系与过度破坏尺度。\n【力量体系】\n纯冷兵器与内劲。"
    established_names = "【已出场专有名词表】\n- 人物：甲某、乙某"
    prompt = _append_generation_tail_blocks(
        prompt,
        established_names=established_names,
        world_rules=world_rules,
        style_content=SAMPLE_STYLE_WITH_ANCHOR,
        target_chars=3000,
    )

    markers = [
        '<full_book_context priority="P1">',
        '<volume_context priority="P0">',
        '<world_rules priority="P0">',
        "【硬衔接锚点：上一章结尾原文】",
        "【已出场专有名词表】",
        '<hard_limits priority="P0">',
        ANCHOR_HEADER,
    ]
    positions = [prompt.index(m) for m in markers]
    assert positions == sorted(positions), f"块顺序不符合单调契约: {list(zip(markers, positions))}"

    # 确认 <hard_limits> 仅出现一次，且 _extract_anchor_block 不会吞入 <hard_limits>
    assert prompt.count('<hard_limits priority="P0">') == 1
    anchor_only = _extract_anchor_block(SAMPLE_STYLE_WITH_ANCHOR)
    assert ANCHOR_HEADER in anchor_only
    assert "<hard_limits" not in anchor_only
    assert "严禁出现修仙体系" not in anchor_only


def test_tail_helper_forwards_target_chars_to_length_floor_note():
    """``target_chars`` 必须真的走到篇幅尾注（源码守卫的行为面兜底）。

    守卫测试只能证明 helper 调用处"写了 target_chars="；漏在 helper 内部转发时，
    行数下限尾注会静默消失、正文退回 2,200–2,600 字，而所有断言仍全绿。这里直接
    断言目标 3,000 字对应的引导区间真的出现在 prompt 里。
    """
    prompt = _append_generation_tail_blocks(
        "基础提示词",
        established_names=None,
        world_rules="【硬红线】\n严禁跨题材修仙词。",
        style_content="",  # 本项目无画像：尾块只剩篇幅引导
        target_chars=3000,
    )
    assert "【篇幅引导】" in prompt
    assert "2600" in prompt and "3500" in prompt


def test_tail_helper_omits_length_note_without_target_chars():
    prompt = _append_generation_tail_blocks("基础提示词", style_content="")
    assert "【篇幅引导】" not in prompt
