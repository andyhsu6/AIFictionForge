"""通用路径窗口派生分档预算、tool_choice 400 降级学习与源码守卫测试（issue #278）。

背景：issue #272 / #276 已将章节生成、章内续写与局部重写迁移至实测能力预算；
issue #278 完成收口：
1. `AIService` 4 处通用路径（`_handle_tool_calls` / `generate_text` /
   `generate_text_stream` / `generate_text_stream_full`）迁至按调用类型分档的
   窗口派生预算（`plan_generic_output_budget`），完全独立于模型名与网关域名；
2. `OpenAIClient` 通过 400 响应实测学习 `(base_url, model)` 是否拒绝
   `tool_choice="required"` 并自动降级为 `"auto"`；
3. 删除 `resolve_effective_max_tokens`、`is_thinking_model` 与
   `AIService.is_thinking_model_active`，并用全仓 AST 源码守卫防止回归。
"""
from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import ai_service as ai_service_module
from app.services.ai_clients.openai_client import (
    OpenAIClient,
    clear_required_tool_choice_memo,
    required_tool_choice_supported,
)
from app.services.ai_clients.output_caps import (
    clear_output_ceiling_memo,
    learn_output_ceiling,
)
from app.services.ai_service import (
    AIService,
    GENERIC_OUTPUT_BUDGET_TIERS,
    THINKING_MODEL_DEFAULT_MAX_TOKENS,
    _OUTPUT_BUDGET_CONTEXT_MARGIN,
    _OUTPUT_BUDGET_MIN_TOKENS,
    plan_generic_output_budget,
)

WINDOW_1M = 1_000_000
GW = "https://api.example.test/v1"


@pytest.fixture(autouse=True)
def _clean_memos():
    clear_output_ceiling_memo()
    clear_required_tool_choice_memo()
    yield
    clear_output_ceiling_memo()
    clear_required_tool_choice_memo()


# ---------------------------------------------------------------------------
# 1. plan_generic_output_budget：按调用类型分档 + 模型名无关性
# ---------------------------------------------------------------------------


def test_explicit_max_tokens_always_wins():
    for call_type in GENERIC_OUTPUT_BUDGET_TIERS:
        assert (
            plan_generic_output_budget(
                call_type=call_type,
                requested=500,
                default=32_000,
                model="deepseek-v4-flash",
                base_url="https://api.commandcode.ai/v1",
                input_tokens=10_000,
                context_window=WINDOW_1M,
            )
            == 500
        )
        assert (
            plan_generic_output_budget(
                call_type=call_type,
                requested=200_000,
                default=32_000,
                model=None,
                input_tokens=10_000,
                context_window=WINDOW_1M,
            )
            == 200_000
        )


def test_tiered_budget_for_1m_window_is_identical_across_model_names_and_gateways():
    expected_by_tier = {
        "tool_round": 60_000,          # 1M * 0.06 = 60,000 in [16384, 65536]
        "text_generation": 65_536,     # 1M * 0.08 = 80,000 -> clamped to 65,536
        "stream_generation": 120_000,  # 1M * 0.12 = 120,000 in [32768, 131072]
        "stream_full": 120_000,        # 1M * 0.12 = 120,000 in [32768, 131072]
    }
    identities = [
        ("deepseek-v4-flash", "https://api.commandcode.ai/v1"),
        ("deepseek-r1", "https://api.openai.com/v1"),
        ("gpt-4o", "https://api.openai.com/v1"),
        ("brand-new-unknown-model-9000", "https://custom.gateway.test/v1"),
        (None, None),
    ]
    for call_type, expected in expected_by_tier.items():
        results = {
            plan_generic_output_budget(
                call_type=call_type,
                requested=None,
                default=32_000,
                model=model,
                base_url=url,
                input_tokens=20_000,
                context_window=WINDOW_1M,
            )
            for model, url in identities
        }
        assert results == {expected}, f"{call_type}: 预算不应受模型名或网关域名影响，实际 {results}"


def test_high_user_default_is_respected_within_window_room():
    # 用户显式配置了 200_000 默认预算，1M 窗口下不降级到档位目标
    assert (
        plan_generic_output_budget(
            call_type="tool_round",
            requested=None,
            default=200_000,
            model="gpt-4o",
            base_url=GW,
            input_tokens=50_000,
            context_window=WINDOW_1M,
        )
        == 200_000
    )


def test_gateway_output_ceiling_and_context_room_clamp_generic_budget():
    learn_output_ceiling(
        base_url=GW,
        model="m1",
        body="/max_tokens: 120000 is not less or equal to 32768",
        requested_max_tokens=120_000,
    )
    assert (
        plan_generic_output_budget(
            call_type="stream_generation",
            requested=None,
            default=32_000,
            model="m1",
            base_url=GW,
            input_tokens=20_000,
            context_window=WINDOW_1M,
        )
        == 32_768
    )

    # 剩余窗口比实测上限更小：按剩余窗口钳制
    assert (
        plan_generic_output_budget(
            call_type="stream_generation",
            requested=None,
            default=32_000,
            model="m1",
            base_url=GW,
            input_tokens=WINDOW_1M - 10_000,
            context_window=WINDOW_1M,
        )
        == 10_000 - _OUTPUT_BUDGET_CONTEXT_MARGIN
    )

    # 输入已超窗：钳到下限 _OUTPUT_BUDGET_MIN_TOKENS，不返回负数
    assert (
        plan_generic_output_budget(
            call_type="tool_round",
            requested=None,
            default=32_000,
            model="m1",
            base_url=GW,
            input_tokens=WINDOW_1M + 5_000,
            context_window=WINDOW_1M,
        )
        == _OUTPUT_BUDGET_MIN_TOKENS
    )


def test_unprobed_window_falls_back_to_tier_fallback_without_model_name_branch():
    for model in ("gpt-4o", "deepseek-r1", "unknown-model"):
        assert (
            plan_generic_output_budget(
                call_type="tool_round",
                requested=None,
                default=32_000,
                model=model,
                base_url=GW,
                input_tokens=1_000,
                context_window=None,
            )
            == THINKING_MODEL_DEFAULT_MAX_TOKENS
        )


# ---------------------------------------------------------------------------
# 2. AIService 4 处通用路径接线验证
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ai_service_four_generic_paths_use_window_tiered_budget(monkeypatch):
    svc = AIService(
        api_provider="openai",
        api_key="test-key",
        api_base_url=GW,
        default_model="any-model-name",
        default_max_tokens=32_000,
        user_id="u-budget",
        db_session=SimpleNamespace(),
        enable_mcp=False,
    )

    async def fake_ensure_model_allowed(**kwargs):
        return None

    async def fake_get_effective_context_window(*args, **kwargs):
        return WINDOW_1M

    monkeypatch.setattr(ai_service_module, "ensure_model_allowed", fake_ensure_model_allowed)
    monkeypatch.setattr(
        ai_service_module, "get_effective_context_window", fake_get_effective_context_window
    )

    seen_generate: list[dict] = []
    seen_stream: list[dict] = []

    async def fake_generate(**kwargs):
        seen_generate.append(kwargs)
        return {"content": "ok", "tool_calls": None, "finish_reason": "stop", "usage": {}}

    async def fake_generate_stream(**kwargs):
        seen_stream.append(kwargs)
        yield "ok"

    fake_provider = SimpleNamespace(
        generate=fake_generate,
        generate_stream=fake_generate_stream,
    )
    svc._openai_provider = fake_provider

    # 1) generate_text (tool_round)
    await svc.generate_text(
        prompt="检查项目状态",
        tools=[{"type": "function", "function": {"name": "ping"}}],
        auto_mcp=False,
    )
    assert seen_generate[-1]["max_tokens"] == 60_000

    # 2) generate_text (text_generation, no tools)
    await svc.generate_text(prompt="总结一下", auto_mcp=False)
    assert seen_generate[-1]["max_tokens"] == 65_536

    # 3) generate_text_stream (stream_generation)
    chunks = [c async for c in svc.generate_text_stream(prompt="流式生成", auto_mcp=False)]
    assert chunks == ["ok"]
    assert seen_stream[-1]["max_tokens"] == 120_000

    # 4) generate_text_stream_full (stream_full)
    full = await svc.generate_text_stream_full(prompt="最终回答", auto_mcp=False)
    assert full["content"] == "ok"
    assert seen_stream[-1]["max_tokens"] == 120_000


# ---------------------------------------------------------------------------
# 3. OpenAIClient：tool_choice="required" 400 降级学习与按 (base_url, model) 记忆
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_openai_client_learns_required_tool_choice_400_and_retries_with_auto():
    client = OpenAIClient(api_key="test-key", base_url=GW)
    seen_payloads: list[dict] = []

    async def fake_request(method, endpoint, payload, stream=False):
        seen_payloads.append(dict(payload))
        if payload.get("tool_choice") == "required":
            req = httpx.Request("POST", f"{GW}{endpoint}")
            resp = httpx.Response(
                400,
                request=req,
                text='{"error":{"message":"Thinking mode does not support this tool_choice"}}',
            )
            raise httpx.HTTPStatusError(
                "400 Bad Request\n上游响应: Thinking mode does not support this tool_choice",
                request=req,
                response=resp,
            )
        return {
            "choices": [{"message": {"content": "ok", "tool_calls": None}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    client._request_with_retry = AsyncMock(side_effect=fake_request)
    tools = [{"type": "function", "function": {"name": "propose_plan", "parameters": {}}}]

    # 第一次：先发 required -> 400 -> 记忆并自动用 auto 重试成功
    res1 = await client.chat_completion(
        messages=[{"role": "user", "content": "plan"}],
        model="thinking-model-x",
        temperature=0.7,
        max_tokens=60_000,
        tools=tools,
        tool_choice="required",
    )
    assert res1["content"] == "ok"
    assert [p["tool_choice"] for p in seen_payloads] == ["required", "auto"]
    assert required_tool_choice_supported(GW, "thinking-model-x") is False
    # 同网关的另一个模型不受影响
    assert required_tool_choice_supported(GW, "other-model-y") is True

    # 第二次：直接发 auto，不再多吃一次 400
    seen_payloads.clear()
    res2 = await client.chat_completion(
        messages=[{"role": "user", "content": "plan again"}],
        model="thinking-model-x",
        temperature=0.7,
        max_tokens=60_000,
        tools=tools,
        tool_choice="required",
    )
    assert res2["content"] == "ok"
    assert [p["tool_choice"] for p in seen_payloads] == ["auto"]


# ---------------------------------------------------------------------------
# 4. 全仓 AST 源码守卫：遗留启发式符号彻底消失且不可回归
# ---------------------------------------------------------------------------


def _ast_code_symbols(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.alias):
            names.add(node.name)
            if node.asname:
                names.add(node.asname)
    return names


def test_legacy_thinking_and_max_tokens_heuristics_are_completely_removed():
    forbidden = {
        "ensure_thinking_model_min_tokens",
        "resolve_effective_max_tokens",
        "is_thinking_model",
        "is_thinking_model_active",
    }
    for symbol in forbidden:
        assert not hasattr(ai_service_module, symbol), f"ai_service 仍导出遗留符号 {symbol}"
    assert not hasattr(AIService, "is_thinking_model_active")

    app_dir = pathlib.Path(__file__).resolve().parents[1] / "app"
    py_files = sorted(app_dir.rglob("*.py"))
    assert len(py_files) > 50, "backend/app 路径解析异常，守卫不得真空通过"

    offenders: dict[str, list[str]] = {}
    for py_file in py_files:
        hits = sorted(forbidden & _ast_code_symbols(py_file))
        if hits:
            offenders[py_file.relative_to(app_dir.parent).as_posix()] = hits

    assert not offenders, f"backend/app 中仍存在遗留思考型/预算启发式引用: {offenders}"
