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
import datetime
import json
import pathlib
from types import SimpleNamespace

import httpx
import pytest

import anthropic

from app.services import ai_service as ai_service_module
from app.services.ai_clients.anthropic_client import AnthropicClient
from app.services.ai_clients.base_client import _http_client_pool
from app.services.ai_clients.openai_client import (
    OpenAIClient,
    clear_required_tool_choice_memo,
    mentions_unsupported_tool_choice,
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
    # 用户显式配置了 200_000 默认预算：有实测窗口时不得突破各调用类型 ceiling
    expected_by_tier = {
        "tool_round": 65_536,
        "text_generation": 65_536,
        "stream_generation": 131_072,
        "stream_full": 131_072,
    }
    for call_type, expected in expected_by_tier.items():
        assert (
            plan_generic_output_budget(
                call_type=call_type,
                requested=None,
                default=200_000,
                model="gpt-4o",
                base_url=GW,
                input_tokens=50_000,
                context_window=WINDOW_1M,
            )
            == expected
        )

    # 200K 窗口下 tool_round 派生为 16384；用户默认 32000 在 65536 ceiling 内，
    # 因此尊重用户默认值 32000。
    assert (
        plan_generic_output_budget(
            call_type="tool_round",
            requested=None,
            default=32_000,
            model="gpt-4o",
            base_url=GW,
            input_tokens=50_000,
            context_window=200_000,
        )
        == 32_000
    )


def test_small_window_clamps_even_when_input_tokens_zero_or_none():
    # input_tokens=None 按 0 计：max_tokens 仍受小窗口剩余空间钳制。
    assert (
        plan_generic_output_budget(
            call_type="tool_round",
            requested=None,
            default=100_000,
            model=None,
            input_tokens=None,
            context_window=32_768,
        )
        == 32_768 - _OUTPUT_BUDGET_CONTEXT_MARGIN
    )

    # input_tokens=0 同样不得绕过窗口钳制。
    assert (
        plan_generic_output_budget(
            call_type="stream_generation",
            requested=None,
            default=32_000,
            model=None,
            input_tokens=0,
            context_window=16_384,
        )
        == 16_384 - _OUTPUT_BUDGET_CONTEXT_MARGIN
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
    # 无实测窗口（未绑定实例）时安全回退 default_max_tokens，与模型名无关。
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
            == 32_000
        )

    # default 无效/非正时才退回档位 fallback_tokens，仍与模型名无关。
    for model in ("gpt-4o", "deepseek-r1", "unknown-model"):
        assert (
            plan_generic_output_budget(
                call_type="tool_round",
                requested=None,
                default=0,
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

    # 5) _handle_tool_calls：第 1 轮带工具（tool_round），第 2 轮强制回答（text_generation）
    from app.mcp import mcp_client

    async def fake_batch_call_tools(*args, **kwargs):
        return [{"name": "ping", "result": "pong"}]

    def fake_build_tool_context(*args, **kwargs):
        return "tool ctx"

    monkeypatch.setattr(mcp_client, "batch_call_tools", fake_batch_call_tools)
    monkeypatch.setattr(mcp_client, "build_tool_context", fake_build_tool_context)

    svc._cached_tools = [{"type": "function", "function": {"name": "ping"}}]
    tool_round_calls: list[dict] = []

    async def fake_tool_generate(**kwargs):
        tool_round_calls.append(kwargs)
        if len(tool_round_calls) == 1:
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "ping", "arguments": "{}"},
                    }
                ],
                "finish_reason": "tool_calls",
                "usage": {},
            }
        return {"content": "done", "tool_calls": None, "finish_reason": "stop", "usage": {}}

    svc._openai_provider = SimpleNamespace(
        generate=fake_tool_generate,
        generate_stream=fake_generate_stream,
    )

    tool_result = await svc._handle_tool_calls(
        original_prompt="ping please",
        response={
            "content": "",
            "tool_calls": [
                {
                    "id": "call-root",
                    "type": "function",
                    "function": {"name": "ping", "arguments": "{}"},
                }
            ],
            "finish_reason": "tool_calls",
            "usage": {},
        },
        max_rounds=2,
        model="any-model-name",
    )

    assert len(tool_round_calls) == 2
    # 第 1 轮：next_tools 为缓存工具列表 -> tool_round (1M * 0.06 = 60000)
    assert tool_round_calls[0]["tools"] == svc._cached_tools
    assert tool_round_calls[0]["tool_choice"] == "auto"
    assert tool_round_calls[0]["max_tokens"] == 60_000
    # 第 2 轮：最后一轮 tool_choice="none" 且 tools=None -> text_generation (65536)
    assert tool_round_calls[1]["tools"] is None
    assert tool_round_calls[1]["tool_choice"] == "none"
    assert tool_round_calls[1]["max_tokens"] == 65_536
    assert tool_result["content"] == "done"


# ---------------------------------------------------------------------------
# 3. OpenAIClient：tool_choice="required" 400 降级学习与按 (base_url, model) 记忆
# ---------------------------------------------------------------------------


def _mock_http_response(
    request: httpx.Request,
    status_code: int,
    *,
    json_body: dict | None = None,
    content: bytes | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    """构造带 elapsed 的 MockTransport 响应。

    `base_client._request_with_retry` 会读取 ``response.elapsed``；httpx 在
    真实传输层之外不会自动填充该字段，缺省读取会抛 ``RuntimeError``。
    """
    if json_body is not None:
        response = httpx.Response(status_code, request=request, json=json_body, headers=headers)
    else:
        response = httpx.Response(status_code, request=request, content=content, headers=headers)
    response.elapsed = datetime.timedelta(0)
    return response


@pytest.mark.anyio
async def test_openai_client_learns_required_tool_choice_400_and_retries_with_auto():
    client = OpenAIClient(api_key="test-key", base_url=GW)
    seen_tool_choices: list = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_tool_choices.append(payload.get("tool_choice"))
        if payload.get("tool_choice") == "required":
            return _mock_http_response(
                request,
                400,
                json_body={"error": {"message": "Thinking mode does not support this tool_choice"}},
            )
        return _mock_http_response(
            request,
            200,
            json_body={
                "choices": [
                    {"message": {"content": "ok", "tool_calls": None}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    key = client._get_client_key()
    original_client = client.http_client
    _http_client_pool.pop(key, None)
    await original_client.aclose()
    mock_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.http_client = mock_http_client

    tools = [{"type": "function", "function": {"name": "propose_plan", "parameters": {}}}]
    try:
        # 第一次：先发 required -> 400 -> 记忆并自动用 auto 重试成功（仅 2 次 HTTP）
        res1 = await client.chat_completion(
            messages=[{"role": "user", "content": "plan"}],
            model="thinking-model-x",
            temperature=0.7,
            max_tokens=60_000,
            tools=tools,
            tool_choice="required",
        )
        assert res1["content"] == "ok"
        assert seen_tool_choices == ["required", "auto"]
        assert required_tool_choice_supported(GW, "thinking-model-x") is False
        # 同网关的另一个模型不受影响
        assert required_tool_choice_supported(GW, "other-model-y") is True

        # 第二次：直接发 auto，不再多吃一次 400
        seen_tool_choices.clear()
        res2 = await client.chat_completion(
            messages=[{"role": "user", "content": "plan again"}],
            model="thinking-model-x",
            temperature=0.7,
            max_tokens=60_000,
            tools=tools,
            tool_choice="required",
        )
        assert res2["content"] == "ok"
        assert seen_tool_choices == ["auto"]
    finally:
        await client.http_client.aclose()
        _http_client_pool.pop(key, None)


@pytest.mark.anyio
async def test_openai_client_stream_learns_required_tool_choice_400_and_retries_with_auto():
    client = OpenAIClient(api_key="test-key", base_url=GW)
    seen_tool_choices: list = []
    sse_body = (
        'data: {"choices":[{"delta":{"content":"stream-ok"},"finish_reason":"stop"}]}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_tool_choices.append(payload.get("tool_choice"))
        if payload.get("tool_choice") == "required":
            return _mock_http_response(
                request,
                400,
                json_body={"error": {"message": "Thinking mode does not support this tool_choice"}},
            )
        return _mock_http_response(
            request,
            200,
            content=sse_body,
            headers={"content-type": "text/event-stream"},
        )

    key = client._get_client_key()
    original_client = client.http_client
    _http_client_pool.pop(key, None)
    await original_client.aclose()
    mock_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.http_client = mock_http_client

    tools = [{"type": "function", "function": {"name": "propose_plan", "parameters": {}}}]

    async def consume() -> list[str]:
        chunks: list[str] = []
        async for chunk in client.chat_completion_stream(
            messages=[{"role": "user", "content": "plan"}],
            model="thinking-model-x",
            temperature=0.7,
            max_tokens=60_000,
            tools=tools,
            tool_choice="required",
        ):
            if chunk.get("content"):
                chunks.append(chunk["content"])
        return chunks

    try:
        # 第一次：required -> 400 -> 降级 auto 重试并成功，仅 2 次 HTTP
        assert await consume() == ["stream-ok"]
        assert seen_tool_choices == ["required", "auto"]
        assert required_tool_choice_supported(GW, "thinking-model-x") is False

        # 第二次：记忆生效，直接发 auto（1 次 HTTP）
        seen_tool_choices.clear()
        assert await consume() == ["stream-ok"]
        assert seen_tool_choices == ["auto"]
    finally:
        await client.http_client.aclose()
        _http_client_pool.pop(key, None)


def _anthropic_bad_request(message: str) -> anthropic.BadRequestError:
    """构造真实 anthropic.BadRequestError（status_code 取自 response）。"""
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(400, request=request, json={"error": {"message": message}})
    return anthropic.BadRequestError(
        message, response=response, body={"error": {"message": message}}
    )


class _FakeAnthropicStream:
    """最小 async context manager + async iterator 伪流。

    按顺序产出 chunks；若给定了 error，则在所有 chunk 产出后抛该异常
    （用于模拟「已经 yield 过块之后才报 400」的场景）。
    """

    def __init__(self, chunks=(), error: Exception | None = None):
        self._chunks = list(chunks)
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error


class _FakeAnthropicMessages:
    """记录每次 messages.stream 的 tool_choice，按 behaviors 顺序返回/抛出。"""

    def __init__(self, behaviors):
        self._behaviors = list(behaviors)
        self.tool_choices: list = []

    def stream(self, **kwargs):
        self.tool_choices.append(kwargs.get("tool_choice"))
        behavior = self._behaviors.pop(0)
        if isinstance(behavior, BaseException):
            raise behavior
        return behavior


@pytest.mark.anyio
async def test_anthropic_client_learns_required_tool_choice_400_and_retries_with_auto():
    client = AnthropicClient(api_key="test-key", base_url=GW)
    seen_tool_choices: list = []

    async def fake_create(**kwargs):
        seen_tool_choices.append(kwargs.get("tool_choice"))
        if kwargs.get("tool_choice") == {"type": "any"}:
            raise _anthropic_bad_request(
                "Thinking may not be enabled when tool_choice forces tool use"
            )
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="anthropic-ok")],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    client.client = SimpleNamespace(messages=SimpleNamespace(create=fake_create))
    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]

    # 第一次：{"type": "any"} -> 400 -> 记忆并降级 {"type": "auto"} 重试
    res1 = await client.chat_completion(
        messages=[{"role": "user", "content": "plan"}],
        model="thinking-model-x",
        temperature=0.7,
        max_tokens=60_000,
        tools=tools,
        tool_choice="required",
    )
    assert res1["content"] == "anthropic-ok"
    assert seen_tool_choices == [{"type": "any"}, {"type": "auto"}]
    assert required_tool_choice_supported(GW, "thinking-model-x") is False

    # 第二次：记忆生效，直接发 {"type": "auto"}
    seen_tool_choices.clear()
    res2 = await client.chat_completion(
        messages=[{"role": "user", "content": "plan again"}],
        model="thinking-model-x",
        temperature=0.7,
        max_tokens=60_000,
        tools=tools,
        tool_choice="required",
    )
    assert res2["content"] == "anthropic-ok"
    assert seen_tool_choices == [{"type": "auto"}]


@pytest.mark.anyio
async def test_anthropic_client_stream_learns_required_tool_choice_400_and_retries_with_auto():
    client = AnthropicClient(api_key="test-key", base_url=GW)
    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]

    success_stream = _FakeAnthropicStream(
        chunks=[
            SimpleNamespace(type="text_delta", text="hello"),
            SimpleNamespace(type="message_delta", stop_reason="end_turn"),
        ]
    )
    messages = _FakeAnthropicMessages(
        [
            _anthropic_bad_request(
                "Thinking may not be enabled when tool_choice forces tool use"
            ),
            success_stream,
        ]
    )
    client.client = SimpleNamespace(messages=messages)

    async def consume() -> list[dict]:
        return [
            chunk
            async for chunk in client.chat_completion_stream(
                messages=[{"role": "user", "content": "plan"}],
                model="thinking-model-x",
                temperature=0.7,
                max_tokens=60_000,
                tools=tools,
                tool_choice="required",
            )
        ]

    # 第一次：{"type": "any"} -> 真实 400 -> 降级 {"type": "auto"} 原地重试成功
    chunks = await consume()
    assert [c.get("content") for c in chunks if c.get("content")] == ["hello"]
    assert any(c.get("done") is True for c in chunks)
    assert messages.tool_choices == [{"type": "any"}, {"type": "auto"}]
    assert required_tool_choice_supported(GW, "thinking-model-x") is False

    # 第二次：记忆生效，直接发 {"type": "auto"}（1 次调用）
    messages2 = _FakeAnthropicMessages(
        [
            _FakeAnthropicStream(
                chunks=[
                    SimpleNamespace(type="text_delta", text="again"),
                    SimpleNamespace(type="message_delta", stop_reason="end_turn"),
                ]
            )
        ]
    )
    client.client = SimpleNamespace(messages=messages2)
    chunks2 = await consume()
    assert [c.get("content") for c in chunks2 if c.get("content")] == ["again"]
    assert any(c.get("done") is True for c in chunks2)
    assert messages2.tool_choices == [{"type": "auto"}]


@pytest.mark.anyio
async def test_anthropic_client_stream_does_not_retry_after_yielding_chunk():
    client = AnthropicClient(api_key="test-key", base_url=GW)
    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]

    stream = _FakeAnthropicStream(
        chunks=[SimpleNamespace(type="text_delta", text="partial")],
        error=_anthropic_bad_request(
            "Thinking may not be enabled when tool_choice forces tool use"
        ),
    )
    messages = _FakeAnthropicMessages([stream])
    client.client = SimpleNamespace(messages=messages)

    received: list[dict] = []
    with pytest.raises(anthropic.BadRequestError):
        async for chunk in client.chat_completion_stream(
            messages=[{"role": "user", "content": "plan"}],
            model="thinking-model-x",
            temperature=0.7,
            max_tokens=60_000,
            tools=tools,
            tool_choice="required",
        ):
            received.append(chunk)

    # 已经向调用方 yield 过块：绝不重试，异常原样上抛
    assert received == [{"content": "partial"}]
    assert messages.tool_choices == [{"type": "any"}]
    # 也不得写入 memo：该 (网关, 模型) 仍视为支持 required
    assert required_tool_choice_supported(GW, "thinking-model-x") is True


@pytest.mark.anyio
async def test_unrelated_400_does_not_mark_required_tool_choice_unsupported():
    client = OpenAIClient(api_key="test-key", base_url=GW)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _mock_http_response(
            request,
            400,
            json_body={"error": {"message": "prompt exceeds max length"}},
        )

    key = client._get_client_key()
    original_client = client.http_client
    _http_client_pool.pop(key, None)
    await original_client.aclose()
    mock_http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.http_client = mock_http_client

    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.chat_completion(
                messages=[{"role": "user", "content": "plan"}],
                model="unrelated-model-z",
                temperature=0.7,
                max_tokens=60_000,
                tools=tools,
                tool_choice="required",
            )
        # 与 tool_choice 无关的 400 不得污染 memo
        assert required_tool_choice_supported(GW, "unrelated-model-z") is True
    finally:
        await client.http_client.aclose()
        _http_client_pool.pop(key, None)

    # 直接校验收紧后的匹配器
    assert (
        mentions_unsupported_tool_choice(
            "unrelated payload error about tool_choice field docs"
        )
        is False
    )
    assert (
        mentions_unsupported_tool_choice("Thinking mode does not support this tool_choice")
        is True
    )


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
