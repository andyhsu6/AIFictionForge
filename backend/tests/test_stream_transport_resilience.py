"""流式传输韧性回归测试（issue #320）。

覆盖计划锁定的 6 类边界场景：
1. 流式建连失败按 `1 + stream_connect_max_retries` 独立重试，连接池按次重置；
2. 建连耗尽时不发生外层二次重置（`_reset_http_client` 恰好 N 次）；
3. 信号量覆盖整个流式生命周期，`max_concurrent_requests` 是真实并发上限；
4. 5 条 HTTPStatusError 降级分支在 `max_concurrent_requests=1` 下不重入死锁，
   且保守降级仅在重试成功后才写缓存；
5. MCP 工具回调（收到 tool_calls → 调工具 → 下一轮流式）不重入死锁；
6. `format_exception_chain` / `describe_transport_route` / `trust_env` 池隔离 /
   `/health` 计数（本文件全部走 `app/core/health_status.py`，零 ONNX 依赖）。
"""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.services.ai_clients import base_client
from app.services.ai_clients import openai_client as openai_client_module
from app.services.ai_clients.base_client import (
    BaseAIClient,
    describe_transport_route,
    format_exception_chain,
    reset_queue_stats,
)
from app.services.ai_clients.openai_client import OpenAIClient
from app.services.ai_clients.output_caps import (
    clear_output_ceiling_memo,
    resolve_output_ceiling,
)
from app.services.ai_config import (
    AIClientConfig,
    HTTPClientConfig,
    RateLimitConfig,
    RetryConfig,
)
from app.services.ai_providers.openai_provider import OpenAIProvider


SSE_DONE = b"data: [DONE]\n\n"


class _UnreadStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def _sse(events) -> bytes:
    return "".join(
        f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events
    ).encode()


def _ok_stream(events, *, finish_reason="stop"):
    payload = list(events)
    if finish_reason is not None:
        payload.append(
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]}
        )
    return httpx.Response(
        200,
        stream=_UnreadStream([_sse(payload) + SSE_DONE]),
        headers={"content-type": "text/event-stream"},
    )


def _config(
    *,
    max_concurrent: int = 1,
    stream_connect_max_retries: int = 0,
    stream_connect_base_delay: float = 0.0,
    max_retries: int = 2,
) -> AIClientConfig:
    return AIClientConfig(
        retry=RetryConfig(
            max_retries=max_retries,
            base_delay=0.0,
            stream_connect_max_retries=stream_connect_max_retries,
            stream_connect_base_delay=stream_connect_base_delay,
        ),
        rate_limit=RateLimitConfig(
            max_concurrent_requests=max_concurrent, request_delay=0.0
        ),
    )


def _make_client(handler, base_url: str, config: AIClientConfig):
    """构造 OpenAIClient，并把连接池客户端替换为 MockTransport。"""
    client = OpenAIClient(api_key="resilience-key", base_url=base_url, config=config)
    pooled = client.http_client
    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.http_client = mock
    return client, pooled, mock


def _patch_client_factory(monkeypatch, client, handler):
    """建连失败后 `_reset_http_client` 会重建客户端：让重建也走 MockTransport。"""
    created = []

    def factory():
        new_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        created.append(new_client)
        return new_client

    monkeypatch.setattr(client, "_get_or_create_client", factory)
    return created


async def _drain(client, *, timeout: float = 2.0, **overrides):
    params = {
        "messages": [{"role": "user", "content": "hi"}],
        "model": "resilience-model",
        "temperature": 0.7,
        "max_tokens": 1000,
    }
    params.update(overrides)

    async def _collect():
        return [chunk async for chunk in client.chat_completion_stream(**params)]

    return await asyncio.wait_for(_collect(), timeout)


@pytest.fixture(autouse=True)
def _isolate_process_state(monkeypatch):
    """进程级信号量与缓存隔离，避免串用例导致假绿/假红。"""
    base_client._global_semaphore = None
    reset_queue_stats()
    clear_output_ceiling_memo()
    monkeypatch.setattr(openai_client_module, "_STREAM_USAGE_UNSUPPORTED_BASE_URLS", set())
    monkeypatch.setattr(openai_client_module, "_REASONING_EFFORT_UNSUPPORTED_BASE_URLS", set())
    yield
    base_client._global_semaphore = None
    reset_queue_stats()
    clear_output_ceiling_memo()


# ---------------------------------------------------------------------------
# 1/2. 建连重试与耗尽语义
# ---------------------------------------------------------------------------
@pytest.mark.anyio
async def test_stream_connect_retries_until_success(monkeypatch):
    """2 次 ConnectError + 1 次 ConnectTimeout 后第 4 次成功（1 + 3 次重试）。"""
    calls = []

    def handler(request):
        calls.append(request.url)
        attempt = len(calls)
        if attempt == 1:
            raise httpx.ConnectError("", request=request)
        if attempt == 2:
            raise httpx.ConnectError("", request=request)
        if attempt == 3:
            raise httpx.ConnectTimeout("", request=request)
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler,
        "https://stream-retry.test/v1",
        _config(stream_connect_max_retries=3),
    )
    _patch_client_factory(monkeypatch, client, handler)
    try:
        chunks = await _drain(client)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert len(calls) == 4
    assert {"content": "正文"} in chunks
    assert any(chunk.get("done") for chunk in chunks)


@pytest.mark.anyio
async def test_stream_connect_exhaustion_resets_once_per_attempt(monkeypatch):
    """建连全部耗尽：抛 TransportError，且每次失败重置 1 次、外层不再二次重置。"""
    calls = []
    resets = []

    def handler(request):
        calls.append(request.url)
        raise httpx.ConnectError("", request=request)

    original_reset = BaseAIClient._reset_http_client

    def counting_reset(self, failed_client=None):
        resets.append(failed_client)
        return original_reset(self, failed_client)

    monkeypatch.setattr(BaseAIClient, "_reset_http_client", counting_reset)

    client, pooled, mock = _make_client(
        handler,
        "https://stream-exhaust.test/v1",
        _config(stream_connect_max_retries=3),
    )
    _patch_client_factory(monkeypatch, client, handler)
    try:
        with pytest.raises(httpx.TransportError):
            await _drain(client)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert len(calls) == 4
    assert len(resets) == 4


# ---------------------------------------------------------------------------
# 3. 真实并发限流
# ---------------------------------------------------------------------------
class _SlowTransport(httpx.AsyncBaseTransport):
    def __init__(self, delay: float = 0.05):
        self.delay = delay
        self.active = 0
        self.peak = 0
        self.requests = 0

    async def handle_async_request(self, request):
        self.requests += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            return _ok_stream(
                [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
            )
        finally:
            self.active -= 1


@pytest.mark.anyio
async def test_max_concurrent_requests_limits_streams():
    """4 个并发流式请求在 max_concurrent_requests=2 下峰值活跃数严格 ≤ 2。"""
    transport = _SlowTransport()
    client = OpenAIClient(
        api_key="resilience-key",
        base_url="https://stream-concurrency.test/v1",
        config=_config(max_concurrent=2),
    )
    pooled = client.http_client
    client.http_client = httpx.AsyncClient(transport=transport)
    try:
        results = await asyncio.gather(*[_drain(client) for _ in range(4)])
    finally:
        await client.http_client.aclose()
        await pooled.aclose()

    assert len(results) == 4
    assert transport.requests == 4
    assert transport.peak <= 2
    assert transport.peak == 2


@pytest.mark.anyio
async def test_cancelling_stream_releases_slot_immediately():
    """消费方读 1 个 chunk 后 aclose：槽位必须立即释放，下一次请求不得排队死等。"""
    calls = []

    def handler(request):
        calls.append(request.url)
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler, "https://stream-cancel-release.test/v1", _config(max_concurrent=1)
    )
    stream = client.chat_completion_stream(
        messages=[{"role": "user", "content": "hi"}],
        model="resilience-model",
        temperature=0.7,
        max_tokens=1000,
    )
    try:
        first = await asyncio.wait_for(stream.__anext__(), timeout=1.0)
        assert first == {"content": "正文"}
        await stream.aclose()

        # 若槽位未释放，这里会卡到 timeout；abort 后应为毫秒级完成。
        await asyncio.wait_for(_drain(client), timeout=1.0)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 4. 5 条 HTTPStatusError 降级分支（max_concurrent_requests=1 不重入死锁）
# ---------------------------------------------------------------------------
@pytest.mark.anyio
async def test_stream_options_degrade_does_not_deadlock():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(
                400, json={"error": {"message": "stream_options is not supported"}}
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler, "https://degrade-stream-options.test/v1", _config(max_concurrent=1)
    )
    try:
        chunks = await _drain(client)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert len(bodies) == 2
    assert "stream_options" not in bodies[1]
    assert {"content": "正文"} in chunks


@pytest.mark.anyio
async def test_reasoning_effort_degrade_does_not_deadlock():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(
                400, json={"error": {"message": "reasoning_effort is not supported"}}
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler, "https://degrade-reasoning.test/v1", _config(max_concurrent=1)
    )
    try:
        chunks = await _drain(client, reasoning_effort="low")
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert len(bodies) == 2
    assert bodies[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in bodies[1]
    assert {"content": "正文"} in chunks


@pytest.mark.anyio
async def test_response_format_degrade_does_not_deadlock():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(
                400, json={"error": {"message": "response_format is unsupported"}}
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler, "https://degrade-response-format.test/v1", _config(max_concurrent=1)
    )
    try:
        chunks = await _drain(
            client, response_format={"type": "json_object"}
        )
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert len(bodies) == 2
    assert "response_format" not in bodies[1]
    assert {"content": "正文"} in chunks


@pytest.mark.anyio
async def test_max_tokens_fallback_memoized_only_after_success():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body["max_tokens"] > 64000:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "The value of 'max_tokens' is above this model's limit. "
                            "Lower it and retry."
                        )
                    }
                },
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler, "https://degrade-max-tokens.test/v1", _config(max_concurrent=1)
    )
    try:
        chunks = await _drain(client, max_tokens=100000)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert [body["max_tokens"] for body in bodies] == [100000, 64000]
    assert {"content": "正文"} in chunks
    assert (
        resolve_output_ceiling("https://degrade-max-tokens.test/v1", "resilience-model")
        == 64000
    )


@pytest.mark.anyio
async def test_max_tokens_fallback_failure_does_not_pollute_memo():
    def handler(request):
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        "The value of 'max_tokens' is above this model's limit. "
                        "Lower it and retry."
                    )
                }
            },
        )

    client, pooled, mock = _make_client(
        handler, "https://degrade-max-tokens-fail.test/v1", _config(max_concurrent=1)
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await _drain(client, max_tokens=100000)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert (
        resolve_output_ceiling(
            "https://degrade-max-tokens-fail.test/v1", "resilience-model"
        )
        is None
    )


@pytest.mark.anyio
async def test_learned_output_ceiling_retry_does_not_deadlock():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body["max_tokens"])
        if body["max_tokens"] > 90000:
            return httpx.Response(
                400,
                text=(
                    "参数校验失败: \n"
                    f"/max_tokens: {body['max_tokens']} is not less or equal to 90000\n"
                ),
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    client, pooled, mock = _make_client(
        handler, "https://degrade-learned.test/v1", _config(max_concurrent=1)
    )
    try:
        chunks = await _drain(client, max_tokens=100000)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert bodies == [100000, 90000]
    assert {"content": "正文"} in chunks
    assert (
        resolve_output_ceiling("https://degrade-learned.test/v1", "resilience-model")
        == 90000
    )


@pytest.mark.anyio
async def test_aborting_during_fallback_retry_does_not_pollute_memo():
    """保守降级重试尚未跑完就被调用方 aclose：不得写入 64000 缓存。"""
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body["max_tokens"])
        if body["max_tokens"] > 64000:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "The value of 'max_tokens' is above this model's limit. "
                            "Lower it and retry."
                        )
                    }
                },
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "正文"}}]}]
        )

    base_url = "https://degrade-max-tokens-abort.test/v1"
    client, pooled, mock = _make_client(
        handler, base_url, _config(max_concurrent=1)
    )
    stream = client.chat_completion_stream(
        messages=[{"role": "user", "content": "hi"}],
        model="resilience-model",
        temperature=0.7,
        max_tokens=100000,
    )
    try:
        first = await asyncio.wait_for(stream.__anext__(), timeout=1.0)
        assert first == {"content": "正文"}
        await stream.aclose()
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert bodies == [100000, 64000]
    assert resolve_output_ceiling(base_url, "resilience-model") is None


# ---------------------------------------------------------------------------
# 5. MCP 工具回调不重入死锁
# ---------------------------------------------------------------------------
@pytest.mark.anyio
async def test_mcp_tool_callback_does_not_deadlock(monkeypatch):
    calls = {"requests": 0, "tool_calls": 0}

    def handler(request):
        calls["requests"] += 1
        if calls["requests"] == 1:
            return _ok_stream(
                [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "lookup",
                                                "arguments": "{}",
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ]
            )
        return _ok_stream(
            [{"choices": [{"index": 0, "delta": {"content": "最终答案"}}]}]
        )

    from app.mcp import mcp_client

    async def fake_batch_call_tools(user_id, tool_calls):
        calls["tool_calls"] += 1
        return []

    monkeypatch.setattr(mcp_client, "batch_call_tools", fake_batch_call_tools)
    monkeypatch.setattr(
        mcp_client, "build_tool_context", lambda results, format="markdown": "工具结果"
    )

    client, pooled, mock = _make_client(
        handler, "https://mcp-tool-callback.test/v1", _config(max_concurrent=1)
    )
    provider = OpenAIProvider(client)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    async def _run():
        return [
            chunk
            async for chunk in provider.generate_stream(
                prompt="hi",
                model="resilience-model",
                temperature=0.7,
                max_tokens=1000,
                tools=tools,
                user_id="u1",
            )
        ]

    try:
        chunks = await asyncio.wait_for(_run(), timeout=3.0)
    finally:
        await mock.aclose()
        await pooled.aclose()

    assert calls["tool_calls"] == 1
    assert calls["requests"] == 2
    assert any(isinstance(chunk, str) and "最终答案" in chunk for chunk in chunks)


# ---------------------------------------------------------------------------
# 6. 异常链 / 路由描述 / 配置与池隔离
# ---------------------------------------------------------------------------
def test_format_exception_chain_includes_cause():
    cause = TimeoutError("handshake timeout")
    error = httpx.ConnectTimeout("")
    error.__cause__ = cause

    chain = format_exception_chain(error)
    assert chain.startswith("ConnectTimeout")
    assert "TimeoutError: handshake timeout" in chain


def test_format_exception_chain_stops_on_cycles():
    first = ValueError("a")
    second = RuntimeError("b")
    first.__cause__ = second
    second.__cause__ = first

    chain = format_exception_chain(first)
    assert chain.count(" -> ") == 1
    assert "ValueError: a" in chain and "RuntimeError: b" in chain


def test_describe_transport_route_direct_and_mock():
    direct = httpx.AsyncClient(trust_env=False)
    assert describe_transport_route(direct, "https://api.example.com/v1") == "direct"

    mock = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    )
    assert describe_transport_route(mock, "https://api.example.com/v1") == "direct"


def test_describe_transport_route_masks_proxy_credentials():
    proxy_client = httpx.AsyncClient(
        proxy="http://alice:s3cret@127.0.0.1:10808"
    )
    route = describe_transport_route(proxy_client, "https://api.example.com/v1")

    assert "127.0.0.1:10808" in route
    assert "alice" not in route
    assert "s3cret" not in route


def test_client_pool_key_separates_trust_env():
    with_env = OpenAIClient(
        api_key="same-key",
        base_url="https://pool-key.test/v1",
        config=AIClientConfig(http=HTTPClientConfig(trust_env=True)),
    )
    direct = OpenAIClient(
        api_key="same-key",
        base_url="https://pool-key.test/v1",
        config=AIClientConfig(http=HTTPClientConfig(trust_env=False)),
    )

    assert with_env._get_client_key() != direct._get_client_key()
    assert with_env._get_client_key().endswith("_env")
    assert direct._get_client_key().endswith("_direct")


def test_http_client_defaults_are_stream_friendly():
    config = HTTPClientConfig()
    assert config.connect_timeout == 15.0
    assert config.pool_timeout == 30.0
    assert config.read_timeout == 300.0


def test_ai_http_trust_env_switch(monkeypatch):
    monkeypatch.setenv("AI_HTTP_TRUST_ENV", "false")
    assert HTTPClientConfig().trust_env is False

    monkeypatch.setenv("AI_HTTP_TRUST_ENV", " OFF ")
    assert HTTPClientConfig().trust_env is False

    monkeypatch.setenv("AI_HTTP_TRUST_ENV", "1")
    assert HTTPClientConfig().trust_env is True

    monkeypatch.delenv("AI_HTTP_TRUST_ENV")
    assert HTTPClientConfig().trust_env is True


def test_health_status_module_has_no_onnx_dependency():
    from app.core import health_status

    source = Path(health_status.__file__).read_text()
    assert "memory_service" not in source
    assert "from app.main" not in source


# ---------------------------------------------------------------------------
# /health 计数与代理模式（零 ONNX）
# ---------------------------------------------------------------------------
async def _make_task_engine():
    import app.models  # noqa: F401  # 注册全部 ORM 表到 Base.metadata
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.database import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


@pytest.mark.anyio
async def test_count_active_tasks_counts_all_background_rows():
    from app.core.health_status import count_active_tasks
    from app.models.analysis_task import AnalysisTask
    from app.models.background_task import BackgroundTask
    from app.models.batch_generation_task import BatchGenerationTask

    engine = await _make_task_engine()
    try:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            session.add_all(
                [
                    AnalysisTask(
                        id="a1",
                        chapter_id="c1",
                        user_id="u1",
                        project_id="p1",
                        status="pending",
                    ),
                    AnalysisTask(
                        id="a2",
                        chapter_id="c2",
                        user_id="u1",
                        project_id="p1",
                        status="running",
                    ),
                    AnalysisTask(
                        id="a3",
                        chapter_id="c3",
                        user_id="u1",
                        project_id="p1",
                        status="completed",
                    ),
                    BatchGenerationTask(
                        id="b1",
                        project_id="p1",
                        user_id="u1",
                        start_chapter_number=1,
                        chapter_count=1,
                        chapter_ids=["c1"],
                        status="running",
                    ),
                    BatchGenerationTask(
                        id="b2",
                        project_id="p1",
                        user_id="u1",
                        start_chapter_number=2,
                        chapter_count=1,
                        chapter_ids=["c2"],
                        status="completed",
                    ),
                    BackgroundTask(
                        id="g1",
                        user_id="u1",
                        project_id="p1",
                        task_type="chapter_generate",
                        status="pending",
                    ),
                    BackgroundTask(
                        id="g2",
                        user_id="u1",
                        project_id="p1",
                        task_type="agent_plan",
                        status="running",
                    ),
                ]
            )
            await session.commit()
        counts = await count_active_tasks(engine=engine)
    finally:
        await engine.dispose()

    assert counts == {"analysis": 2, "batch": 1, "background": 2}


def test_get_http_proxy_mode_respects_trust_env_and_no_proxy(monkeypatch):
    from app.core.health_status import get_http_proxy_mode

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:10808")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("AI_HTTP_TRUST_ENV", raising=False)
    assert get_http_proxy_mode() == "env_proxy"

    monkeypatch.setenv("NO_PROXY", "*")
    assert get_http_proxy_mode() == "direct"

    # httpx 把 "*,localhost" 这种并列条目也视为全部直连
    monkeypatch.setenv("NO_PROXY", "localhost,*")
    assert get_http_proxy_mode() == "direct"

    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("AI_HTTP_TRUST_ENV", "false")
    assert get_http_proxy_mode() == "direct"
