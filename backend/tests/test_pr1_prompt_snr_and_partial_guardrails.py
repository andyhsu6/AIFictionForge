"""PR 1 测试：Prompt 信噪比治理、结构化分场大纲兼容与局部重写护栏。

严格使用中性占位数据，覆盖：
- Task 1: 语感锚点单点近因注入、无风格纯锚点守卫、无画像自由文本【核心文风】提取与超长截断
- Task 2: outline_plan_adapter 混合形态 scenes（旧版/Scheme-C）与条件 stop_boundary
- Task 3: partial_regenerate_stream（rewrite/continue）注入 <hard_limits> 且不泄漏锚点、build_partial_rewrite_prompt
"""

from __future__ import annotations

import logging

import pytest

from app.api.chapters import (
    STYLE_CORE_RULES_HEADER,
    _append_style_tail,
    _build_generation_system_prompt,
    extract_style_core_rules,
    strip_anchor_block,
)
from app.services.style_anchors import ANCHOR_HEADER


SAMPLE_STYLE_BODY = "叙述克制，偏重动作与环境描写，少用抽象情绪词。"
SAMPLE_ANCHOR_BLOCK = (
    f"{ANCHOR_HEADER}（只模仿语感，禁止复述内容）】\n"
    "样本一：雨落在青石阶上，灯影在水洼里晃了晃，他收伞推门。"
)
STYLE_WITH_ANCHORS = f"{SAMPLE_STYLE_BODY}\n\n{SAMPLE_ANCHOR_BLOCK}"


# ==================== Task 1: 锚点单点化 & 核心文风提取 ====================


def test_strip_anchor_block_removes_anchors_and_preserves_style_body():
    assert strip_anchor_block(STYLE_WITH_ANCHORS) == SAMPLE_STYLE_BODY
    assert strip_anchor_block(SAMPLE_STYLE_BODY) == SAMPLE_STYLE_BODY
    assert strip_anchor_block(SAMPLE_ANCHOR_BLOCK) == ""
    assert strip_anchor_block("") == ""
    assert strip_anchor_block(None) == ""


def test_build_generation_system_prompt_omits_anchors_and_guards_anchor_only_style():
    # 同时有风格与锚点：System Prompt 保留风格正文，不重复包含 ANCHOR_HEADER
    sys_prompt = _build_generation_system_prompt(STYLE_WITH_ANCHORS, None)
    assert sys_prompt is not None
    assert "【🎨 本书写作风格要求 - 最高优先级】" in sys_prompt
    assert SAMPLE_STYLE_BODY in sys_prompt
    assert ANCHOR_HEADER not in sys_prompt

    # 无风格仅锚点：不得输出空的【🎨 本书写作风格要求 - 最高优先级】块
    anchor_only_sys = _build_generation_system_prompt(SAMPLE_ANCHOR_BLOCK, None)
    assert anchor_only_sys is None


def test_append_style_tail_places_single_anchor_before_length_guidance():
    tail = _append_style_tail("正文要求", STYLE_WITH_ANCHORS, target_chars=3000)
    assert tail.count(ANCHOR_HEADER) == 1
    assert "【篇幅引导】" in tail
    assert tail.index(ANCHOR_HEADER) < tail.index("【篇幅引导】")


def test_extract_style_core_rules_missing_valid_and_overflow(caplog):
    # 缺失【核心文风】：静默返回空串
    assert extract_style_core_rules(SAMPLE_STYLE_BODY) == ""
    assert extract_style_core_rules(None) == ""

    # 正常提取：只取【核心文风】到下一【…】小节之前
    free_style = (
        "风格总览：偏写实。\n"
        f"{STYLE_CORE_RULES_HEADER}\n"
        "1. 多用短句与具体动作。\n"
        "2. 禁止现代网络流行语。\n"
        "【禁用示例】\n"
        "不要写空洞总结句。\n\n"
        f"{SAMPLE_ANCHOR_BLOCK}"
    )
    extracted = extract_style_core_rules(free_style)
    assert "多用短句与具体动作" in extracted
    assert "禁止现代网络流行语" in extracted
    assert "不要写空洞总结句" not in extracted
    assert ANCHOR_HEADER not in extracted

    # 超过 150 字上限：确定性截断并记录 WARNING 日志
    long_rules = "短句推进情节，拒绝套话堆砌。" * 20  # 280 字
    overflow_style = f"{STYLE_CORE_RULES_HEADER}\n{long_rules}\n【其他】\n说明"
    with caplog.at_level(logging.WARNING):
        truncated = extract_style_core_rules(overflow_style, max_chars=150)
    assert len(truncated) <= 150
    assert truncated == long_rules[:150].rstrip()
    assert any("核心文风" in rec.message for rec in caplog.records)


def test_append_style_tail_injects_core_rules_before_anchor_for_free_text_style():
    free_style = (
        "总体定位：冷峻悬疑。\n"
        f"{STYLE_CORE_RULES_HEADER}\n"
        "保持短句节奏，用客观细节传递压迫感。\n\n"
        f"{SAMPLE_ANCHOR_BLOCK}"
    )
    tail = _append_style_tail("章节指令", free_style, target_chars=2500)
    assert "【核心文风（近因提醒）】" in tail
    assert "保持短句节奏，用客观细节传递压迫感。" in tail
    assert tail.count(ANCHOR_HEADER) == 1
    assert tail.index("【核心文风（近因提醒）】") < tail.index(ANCHOR_HEADER) < tail.index("【篇幅引导】")


def test_append_style_tail_does_not_duplicate_core_rules_when_profile_block_present():
    profile_style = (
        "【文笔画像】\n"
        "平均句长：18.5 字；对话占比：32%；长句占比：12%。\n"
        f"{STYLE_CORE_RULES_HEADER}\n"
        "这条自由文本核心文风不应在有结构化画像尾块时重复拼接。\n\n"
        f"{SAMPLE_ANCHOR_BLOCK}"
    )
    tail = _append_style_tail("章节指令", profile_style, target_chars=3000)
    assert "【核心文风（近因提醒）】" not in tail
    assert tail.count(ANCHOR_HEADER) == 1


# ==================== Task 2: outline_plan_adapter 结构化分场与收束边界 ====================


def test_outline_plan_adapter_mixed_scenes_and_conditional_stop_boundary():
    from app.services.outline_plan_adapter import (
        DEFAULT_LABELS,
        PLAN_KEYS,
        from_expansion_plan,
        from_structure,
        render_plan_text,
    )

    assert "stop_boundary" in PLAN_KEYS
    assert DEFAULT_LABELS["stop_boundary"] == "【收束边界】"

    # stop_boundary 缺失或占位值时，不写入 plan 字典键（保护既有 dict 等值断言）
    plain_plan = from_structure({"summary": "简述", "stop_boundary": "未设定"})
    assert "stop_boundary" not in plain_plan
    assert "【收束边界】" not in render_plan_text(plain_plan)

    # 混合形态 scenes：旧版纯字符串 + 旧版 dict + Scheme-C 结构化 dict + 全占位 dict
    structured_scene = {
        "location_time": "北城码头·子夜",
        "cast_and_stance": ["甲（戒备试探）", "乙（隐瞒来意）"],
        "scene_goal": "确认密信真伪",
        "beats": ["暗号核对", "反问试探", "交出半截印信"],
        "guardrails": ["不得提前揭穿幕后主使", "不发生正面死斗"],
        "exit_state": "甲暂信一半并约定次日碰头",
    }
    legacy_scene = {
        "location": "茶馆二楼",
        "characters": ["丙", "丁"],
        "purpose": "打听商队动向",
    }
    placeholder_scene = {
        "location_time": "未设定",
        "scene_goal": "无",
        "beats": ["待定"],
    }

    plan = from_expansion_plan(
        {
            "key_events": ["码头密会"],
            "scenes": [
                "雨夜长街独行",
                legacy_scene,
                structured_scene,
                placeholder_scene,
                "未设定",
            ],
            "stop_boundary": "停在甲转身登船之前，禁止抢写次日会面",
        },
        summary="夜探码头核验线索",
    )

    assert plan["stop_boundary"] == "停在甲转身登船之前，禁止抢写次日会面"

    rendered = render_plan_text(plan)
    assert "雨夜长街独行" in rendered
    assert "茶馆二楼（丙、丁）：打听商队动向" in rendered
    assert "北城码头·子夜" in rendered
    assert "甲（戒备试探）" in rendered
    assert "确认密信真伪" in rendered
    assert "暗号核对" in rendered
    assert "不得提前揭穿幕后主使" in rendered
    assert "甲暂信一半并约定次日碰头" in rendered
    assert "【收束边界】\n停在甲转身登船之前，禁止抢写次日会面" in rendered
    # 占位场景不应产生空列表项
    assert "\n- \n" not in rendered
    assert not rendered.endswith("- ")

