"""L2 轻量剧情契约核对服务单元测试。

测试文本全部使用中性占位词，不出现任何题材词、真实书名、角色名或小说正文。
"""
from __future__ import annotations

import copy
import logging
import os
from typing import Any, Optional

import pytest

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.services.chapter_contract_l2 import (
    build_contract_l2_prompt,
    merge_l2_targets_into_gate_report,
    parse_contract_l2_response,
    run_contract_check_l2,
)
from app.services.chapter_verify_gate import PatchTarget, SOURCE_PRIORITY


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _FakeAIService:
    def __init__(
        self,
        *,
        response: Any = None,
        error: Optional[Exception] = None,
        default_model: Optional[str] = "standard-model-v1",
        base_url: Optional[str] = "https://api.example.com/v1",
    ) -> None:
        self._response = response
        self._error = error
        self.default_model = default_model
        self.base_url = base_url
        self.calls: list[dict[str, Any]] = []

    async def generate_text(
        self,
        *,
        prompt: str,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        auto_mcp: bool = True,
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {
                "prompt": prompt,
                "model": model,
                "max_tokens": max_tokens,
                "auto_mcp": auto_mcp,
                "kwargs": kwargs,
            }
        )
        if self._error is not None:
            raise self._error
        return self._response


def test_build_contract_l2_prompt_zh_and_en() -> None:
    zh_prompt = build_contract_l2_prompt(
        chapter_outline="完成文件交接并离开广场。",
        world_hard_limits="夜间禁止越过界碑。",
        characters_info="角色甲：信使；角色乙：接应人。",
        previous_ending="角色甲收好信封，准备天亮前出发。",
        numbered_paragraphs="[0] 角色甲走向广场。\n[1] 角色乙在石柱旁等候。",
        language="zh",
    )
    assert "完成文件交接并离开广场。" in zh_prompt
    assert "夜间禁止越过界碑。" in zh_prompt
    assert "角色甲：信使；角色乙：接应人。" in zh_prompt
    assert "角色甲收好信封，准备天亮前出发。" in zh_prompt
    assert "[0] 角色甲走向广场。" in zh_prompt
    assert "issues" in zh_prompt

    en_prompt = build_contract_l2_prompt(
        chapter_outline="Deliver the sealed parcel before dawn.",
        world_hard_limits="No crossing the boundary stone after sunset.",
        characters_info="",
        previous_ending="",
        numbered_paragraphs="[0] Character A walks to the plaza.",
        language="en",
    )
    assert "Deliver the sealed parcel before dawn." in en_prompt
    assert "No crossing the boundary stone after sunset." in en_prompt
    assert "[0] Character A walks to the plaza." in en_prompt
    assert "high" in en_prompt


def test_parse_contract_l2_response_valid_structures() -> None:
    raw = (
        '{"issues": [{'
        '"paragraph_index": 1, '
        '"severity": "high", '
        '"reason": "遗漏本章核心交接动作", '
        '"fix_hint": "补写角色甲将信封交予角色乙的段落", '
        '"matched_text": "角色甲转身离开"'
        "}]}"
    )
    targets = parse_contract_l2_response(raw, max_paragraph_index=2)
    assert len(targets) == 1
    target = targets[0]
    assert isinstance(target, PatchTarget)
    assert target.paragraph_index == 1
    assert target.source == "contract_l2"
    assert target.severity == "high"
    assert target.reason == "遗漏本章核心交接动作"
    assert target.fix_hint == "补写角色甲将信封交予角色乙的段落"
    assert target.matched_text == "角色甲转身离开"

    # 支持 patch_targets 键、直接数组与缺失 fix_hint 自动补全
    array_raw = (
        '[{"paragraph_index": 0, "severity": " HIGH ", "reason": "人物称谓越界"}]'
    )
    array_targets = parse_contract_l2_response(array_raw, max_paragraph_index=1)
    assert len(array_targets) == 1
    assert array_targets[0].source == "contract_l2"
    assert array_targets[0].severity == "high"
    assert array_targets[0].fix_hint.strip() != ""

    wrapped_raw = (
        '{"patch_targets": [{"paragraph_index": 0, "severity": "high", '
        '"reason": "时间线倒流重演上一章结尾", "fix_hint": "改为承接出发后场景"}]}'
    )
    wrapped_targets = parse_contract_l2_response(wrapped_raw, max_paragraph_index=0)
    assert len(wrapped_targets) == 1
    assert wrapped_targets[0].reason == "时间线倒流重演上一章结尾"


def test_parse_contract_l2_response_strict_filtering() -> None:
    raw = """{
      "issues": [
        {"paragraph_index": 0, "severity": "medium", "reason": "中危应过滤"},
        {"paragraph_index": 0, "severity": "low", "reason": "低危应过滤"},
        {"paragraph_index": -1, "severity": "high", "reason": "负索引应过滤"},
        {"paragraph_index": 3, "severity": "high", "reason": "越界索引应过滤"},
        {"paragraph_index": true, "severity": "high", "reason": "布尔索引应过滤"},
        {"paragraph_index": "0", "severity": "high", "reason": "字符串索引应过滤"},
        {"paragraph_index": 1, "severity": "high", "reason": "   "},
        "not_a_dict",
        {"paragraph_index": 1, "severity": "high", "reason": "唯一有效条目", "fix_hint": "按大纲修改"}
      ]
    }"""
    targets = parse_contract_l2_response(raw, max_paragraph_index=2)
    assert len(targets) == 1
    assert targets[0].paragraph_index == 1
    assert targets[0].reason == "唯一有效条目"


def test_parse_contract_l2_response_fenced_and_fault_tolerant() -> None:
    fenced = (
        "核对结果如下：\n"
        "```json\n"
        '{"issues": [{"paragraph_index": 0, "severity": "high", "reason": "明显抢写下一章", "fix_hint": "删除末尾超前情节"}]}\n'
        "```\n"
        "以上为全部高危问题。"
    )
    targets = parse_contract_l2_response(fenced, max_paragraph_index=1)
    assert len(targets) == 1
    assert targets[0].reason == "明显抢写下一章"

    embedded = (
        '分析完毕，输出 JSON：{"issues": [{"paragraph_index": 1, "severity": "high", '
        '"reason": "设定硬红线冲突"}]} 结束。'
    )
    embedded_targets = parse_contract_l2_response(embedded, max_paragraph_index=1)
    assert len(embedded_targets) == 1
    assert embedded_targets[0].paragraph_index == 1

    # 前文说明引用段落编号 [0] 时，不能把 [0] 误当成最终结果而截断真正的 issues JSON
    with_bracket_ref = (
        "核对说明：段落 [0] 符合大纲要求，未见异常；高危问题见下方 JSON：\n"
        '{"issues": [{"paragraph_index": 1, "severity": "high", '
        '"reason": "遗漏核心目标", "fix_hint": "补写核心目标"}]}'
    )
    bracket_targets = parse_contract_l2_response(with_bracket_ref, max_paragraph_index=2)
    assert len(bracket_targets) == 1
    assert bracket_targets[0].paragraph_index == 1
    assert bracket_targets[0].reason == "遗漏核心目标"

    assert parse_contract_l2_response("", max_paragraph_index=1) == []
    assert parse_contract_l2_response("   ", max_paragraph_index=1) == []
    assert parse_contract_l2_response(None, max_paragraph_index=1) == []  # type: ignore[arg-type]
    assert parse_contract_l2_response("{broken json", max_paragraph_index=1) == []
    assert parse_contract_l2_response("这段写得很好，没有发现问题。", max_paragraph_index=1) == []


@pytest.mark.anyio
async def test_run_contract_check_l2_prompt_and_auto_mcp() -> None:
    fake_ai = _FakeAIService(
        response={
            "content": (
                '{"issues": [{"paragraph_index": 1, "severity": "high", '
                '"reason": "角色乙状态与设定冲突", "fix_hint": "修正角色乙的当前状态"}]}'
            )
        }
    )
    results = await run_contract_check_l2(
        ai_service=fake_ai,
        content="第一段：角色甲到达约定地点。\n\n第二段：角色乙直接忽略界碑规则。",
        chapter_outline="本章要点：角色甲与角色乙核对清单。",
        world_hard_limits="硬红线：任何人不可擅自跨过界碑。",
        characters_info="角色甲：待命；角色乙：守卫。",
        previous_ending="上一章结尾：角色甲收到清晨启程指令。",
        language="zh",
    )
    assert len(fake_ai.calls) == 1
    call = fake_ai.calls[0]
    assert call["auto_mcp"] is False
    assert "本章要点：角色甲与角色乙核对清单。" in call["prompt"]
    assert "硬红线：任何人不可擅自跨过界碑。" in call["prompt"]
    assert "角色甲：待命；角色乙：守卫。" in call["prompt"]
    assert "上一章结尾：角色甲收到清晨启程指令。" in call["prompt"]
    assert "[0] 第一段：角色甲到达约定地点。" in call["prompt"]
    assert "[1] 第二段：角色乙直接忽略界碑规则。" in call["prompt"]

    assert len(results) == 1
    assert results[0]["source"] == "contract_l2"
    assert results[0]["severity"] == "high"
    assert results[0]["paragraph_index"] == 1


@pytest.mark.anyio
async def test_run_contract_check_l2_degrades_safely_without_leaking_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_chapter_text = "敏感占位正文片段XYZ123。\n\n第二段正文内容ABC456。"
    fake_ai = _FakeAIService(
        error=RuntimeError(f"upstream failed on: {secret_chapter_text}")
    )
    with caplog.at_level(logging.WARNING):
        results = await run_contract_check_l2(
            ai_service=fake_ai,
            content=secret_chapter_text,
            chapter_outline="大纲占位",
            world_hard_limits="硬红线占位",
        )
    assert results == []
    assert any("RuntimeError" in record.getMessage() for record in caplog.records)
    for record in caplog.records:
        msg = record.getMessage()
        assert "敏感占位正文片段XYZ123" not in msg
        assert "第二段正文内容ABC456" not in msg

    # ai_service=None 或空白正文直接返回 []
    assert await run_contract_check_l2(ai_service=None, content=secret_chapter_text) == []
    assert await run_contract_check_l2(ai_service=fake_ai, content="   \n  ") == []


@pytest.mark.anyio
async def test_run_contract_check_l2_thinking_vs_normal_model_budget() -> None:
    # 1. 显式传入 deepseek-reasoner -> max_tokens=None
    ai_reasoner = _FakeAIService(response={"content": '{"issues": []}'})
    await run_contract_check_l2(
        ai_service=ai_reasoner,
        content="段落占位一。",
        model="deepseek-reasoner",
        max_tokens=512,
    )
    assert ai_reasoner.calls[0]["max_tokens"] is None

    # 2. 网关含 commandcode.ai -> max_tokens=None
    ai_commandcode = _FakeAIService(
        response={"content": '{"issues": []}'},
        default_model="standard-model",
        base_url="https://gateway.commandcode.ai/v1",
    )
    await run_contract_check_l2(
        ai_service=ai_commandcode,
        content="段落占位二。",
        model=None,
        max_tokens=512,
    )
    assert ai_commandcode.calls[0]["max_tokens"] is None

    # 3. 普通模型 -> 保留 max_tokens=512
    ai_normal = _FakeAIService(
        response={"content": '{"issues": []}'},
        default_model="standard-model",
        base_url="https://api.example.com/v1",
    )
    await run_contract_check_l2(
        ai_service=ai_normal,
        content="段落占位三。",
        model="standard-model",
        max_tokens=512,
    )
    assert ai_normal.calls[0]["max_tokens"] == 512


class _FakeStreamAIService:
    """模拟支持 generate_text_stream 的 AI 服务（用于验证流式 + reasoning_effort + 超时）。"""

    def __init__(
        self,
        *,
        chunks: Optional[list[str]] = None,
        delay_seconds: float = 0.0,
        default_model: str = "deepseek/deepseek-v4.1-flash",
        base_url: str = "https://api.example.com/v1",
    ) -> None:
        self._chunks = chunks if chunks is not None else ['{"issues": []}']
        self._delay_seconds = delay_seconds
        self.default_model = default_model
        self.base_url = base_url
        self.stream_calls: list[dict[str, Any]] = []
        self.generate_text_called = False

    async def generate_text(self, **kwargs: Any) -> Any:
        self.generate_text_called = True
        raise AssertionError("支持流式时不应回退到非流式 generate_text")

    async def generate_text_stream(self, **kwargs: Any):
        import asyncio

        self.stream_calls.append(kwargs)
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        for chunk in self._chunks:
            yield chunk


@pytest.mark.anyio
async def test_run_contract_check_l2_streams_with_low_reasoning_effort_and_json_format() -> None:
    stream_ai = _FakeStreamAIService(
        chunks=[
            '{"issues": [{"paragraph_index": 0, "severity": "high", ',
            '"reason": "时间线倒流", "fix_hint": "改为承接上章结尾"}]}',
        ]
    )
    results = await run_contract_check_l2(
        ai_service=stream_ai,
        content="第一段占位正文。",
        chapter_outline="本章大纲占位。",
    )
    assert stream_ai.generate_text_called is False
    assert len(stream_ai.stream_calls) == 1
    call = stream_ai.stream_calls[0]
    assert call["auto_mcp"] is False
    assert call["reasoning_effort"] == "low"
    assert call["response_format"] == {"type": "json_object"}
    assert len(results) == 1
    assert results[0]["reason"] == "时间线倒流"


@pytest.mark.anyio
async def test_run_contract_check_l2_timeout_degrades_safely(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slow_ai = _FakeStreamAIService(delay_seconds=0.5)
    with caplog.at_level(logging.WARNING):
        results = await run_contract_check_l2(
            ai_service=slow_ai,
            content="敏感占位正文绝不泄露。",
            timeout_seconds=0.05,
        )
    assert results == []
    assert any("超时" in r.getMessage() for r in caplog.records)
    assert all("敏感占位正文" not in r.getMessage() for r in caplog.records)


def test_merge_l2_targets_into_gate_report_sorting_and_immutability() -> None:
    original_report = {
        "available": True,
        "passed": True,
        "level": "L1",
        "hard_hit_count": 0,
        "script_hit_count": 0,
        "cliche_alert_count": 1,
        "repetition_hit_count": 0,
        "patch_targets": [
            {
                "paragraph_index": 0,
                "source": "cliche_quota",
                "severity": "medium",
                "reason": "套话密度过高",
                "fix_hint": "改为具体动作",
                "matched_text": "占位词",
                "source_chapters": [],
            },
            {
                "paragraph_index": 2,
                "source": "lexicon",
                "severity": "high",
                "reason": "禁用词命中",
                "fix_hint": "替换词",
                "matched_text": "禁用占位",
                "source_chapters": [],
            },
            {
                "paragraph_index": 1,
                "source": "repetition",
                "severity": "high",
                "reason": "跨章复读",
                "fix_hint": "改写",
                "matched_text": "复读占位",
                "source_chapters": [1],
            },
            {
                "paragraph_index": 3,
                "source": "script",
                "severity": "high",
                "reason": "异体字混用",
                "fix_hint": "统一写法",
                "matched_text": "字形占位",
                "source_chapters": [],
            },
        ],
        "elapsed_ms": 1.2,
        "error": None,
    }
    snapshot = copy.deepcopy(original_report)

    l2_target_obj = PatchTarget(
        paragraph_index=0,
        source="contract_l2",
        severity="high",
        reason="遗漏大纲要点",
        fix_hint="补写要点",
        matched_text="",
    )
    merged = merge_l2_targets_into_gate_report(original_report, [l2_target_obj])

    # 原入参未被原地修改
    assert original_report == snapshot
    assert merged is not original_report
    assert merged["patch_targets"] is not original_report["patch_targets"]

    assert merged["level"] == "L1+L2"
    assert merged["contract_l2_hit_count"] == 1
    assert merged["passed"] is False

    sources = [t["source"] for t in merged["patch_targets"]]
    assert sources == ["lexicon", "script", "repetition", "contract_l2", "cliche_quota"]
    assert [SOURCE_PRIORITY[s] for s in sources] == [0, 1, 2, 3, 4]

    # 无 L2 命中时保持 passed 原状（True 保持 True，False 保持 False）
    merged_empty_pass = merge_l2_targets_into_gate_report(original_report, [])
    assert merged_empty_pass["level"] == "L1+L2"
    assert merged_empty_pass["contract_l2_hit_count"] == 0
    assert merged_empty_pass["passed"] is True

    failed_report = copy.deepcopy(original_report)
    failed_report["passed"] = False
    merged_empty_fail = merge_l2_targets_into_gate_report(failed_report, [])
    assert merged_empty_fail["passed"] is False


class _ClosableStream:
    """可显式关闭的异步迭代器：先产出一个 chunk，随后挂起触发超时。"""

    def __init__(self) -> None:
        self.closed = False
        self._step = 0

    def __aiter__(self) -> "_ClosableStream":
        return self

    async def __anext__(self) -> str:
        import asyncio

        self._step += 1
        if self._step == 1:
            return '{"issues": ['
        await asyncio.sleep(0.5)
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _ClosableStreamAIService:
    """模拟返回可关闭异步迭代器的 AI 服务。"""

    def __init__(self) -> None:
        self.stream = _ClosableStream()
        self.default_model = "standard-model-v1"
        self.base_url = "https://api.example.com/v1"

    async def generate_text(self, **kwargs: Any) -> Any:
        raise AssertionError("支持流式时不应回退到非流式 generate_text")

    def generate_text_stream(self, **kwargs: Any) -> _ClosableStream:
        return self.stream


@pytest.mark.anyio
async def test_run_contract_check_l2_timeout_closes_stream_explicitly() -> None:
    """流已产出部分 chunk 后超时，仍需显式 aclose() 释放底层并发槽位。"""
    fake_ai = _ClosableStreamAIService()

    results = await run_contract_check_l2(
        ai_service=fake_ai,
        content="段落占位正文，仅用于触发流式超时路径。",
        timeout_seconds=0.05,
    )

    assert results == []
    assert fake_ai.stream._step >= 2  # 已产出首个 chunk 并进入第二次等待
    assert fake_ai.stream.closed is True
