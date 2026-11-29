"""HTTPStatusError 上游 body 增强测试（todo 1）。

修复背景：大纲生成遇上游模型网关 400 时，异常消息只有
"Client error '400 Bad Request' for url ..."，上游返回的真实原因被吞掉。
base_client._enrich_http_status_error 把响应 body（error.message 或原文预览）
附加到 "上游响应: " 标记之后；call_with_json_retry 的 response_format 降级
判定只在标记之前匹配，避免上游 body 恰含 "response_format" 字样时误降级。
"""
import datetime
import json

import httpx
import pytest

from app.services.ai_clients.base_client import (
    UPSTREAM_BODY_MARKER,
    BaseAIClient,
    _enrich_http_status_error,
    _http_client_pool,
)
from app.services.ai_clients.gemini_client import GeminiClient
from app.services.ai_clients.openai_client import OpenAIClient
from app.services.ai_config import AIClientConfig, RateLimitConfig, RetryConfig
from app.services.ai_service import AIService

SHORT_URL = "https://u.test/v1/c"


def _make_status_error(body, status_code=400, as_json=False):
    """构造带 request/response 的 HTTPStatusError（非流式，body 已读）。"""
    request = httpx.Request("POST", SHORT_URL)
    if as_json:
        response = httpx.Response(status_code, json=body, request=request)
        text = response.text
    else:
        response = httpx.Response(status_code, text=body, request=request)
        text = body
    error = httpx.HTTPStatusError(
        f"Client error '{status_code} Bad Request' for url '{SHORT_URL}'",
        request=request,
        response=response,
    )
    return error, response, text


# (a) JSON body → error.message 附加在标记后，异常属性完整保留
@pytest.mark.anyio
async def test_json_error_message_appended_after_marker():
    payload = {
        "error": {
            "message": "model 'qwen-x' does not support json_object",
            "type": "invalid_request_error",
        }
    }
    error, response, _ = _make_status_error(payload, as_json=True)

    enriched = await _enrich_http_status_error(error)
    msg = str(enriched)

    assert isinstance(enriched, httpx.HTTPStatusError)
    assert enriched is not error
    assert UPSTREAM_BODY_MARKER in msg
    assert msg.split(UPSTREAM_BODY_MARKER, 1)[1] == payload["error"]["message"]
    assert enriched.response is response
    assert enriched.request is error.request
    assert enriched.response.status_code == 400


# (b) 非 JSON body → 标记后为 ≤200 字符原文预览
@pytest.mark.anyio
async def test_non_json_body_preview_capped_at_200():
    body = "<html><body>" + "e" * 300 + "</body></html>"
    error, _, _ = _make_status_error(body)

    enriched = await _enrich_http_status_error(error)
    msg = str(enriched)

    assert UPSTREAM_BODY_MARKER in msg
    preview = msg.split(UPSTREAM_BODY_MARKER, 1)[1]
    assert preview == body[:200]
    assert len(preview) <= 200


# (c) 超长 body → 总消息 ≤450 字符（background_tasks.status_message 列宽约束）
@pytest.mark.anyio
async def test_long_body_total_message_within_450():
    payload = {"error": {"message": "x" * 5000}}
    error, _, _ = _make_status_error(payload, as_json=True)

    enriched = await _enrich_http_status_error(error)
    msg = str(enriched)

    assert len(msg) <= 450
    assert UPSTREAM_BODY_MARKER in msg


# (d) 流式响应体未读 → aread 防护，无 ResponseNotRead 逃逸
class _UnreadStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.anyio
async def test_streamed_unread_body_aread_guard():
    body = json.dumps({"error": {"message": "late streamed detail"}}).encode()
    request = httpx.Request("POST", SHORT_URL)
    response = httpx.Response(400, stream=_UnreadStream([body]), request=request)
    with pytest.raises(httpx.ResponseNotRead):
        response.text

    error = httpx.HTTPStatusError(
        f"Client error '400 Bad Request' for url '{SHORT_URL}'",
        request=request,
        response=response,
    )
    enriched = await _enrich_http_status_error(error)

    assert "late streamed detail" in str(enriched)
    assert enriched.response is response


# _request_with_retry 集成：两处最终 raise 均走增强助手
class _StubClient(BaseAIClient):
    def _build_headers(self):
        return {}

    async def chat_completion(self, messages, model, temperature, max_tokens, tools=None, tool_choice=None):
        raise NotImplementedError

    async def chat_completion_stream(self, messages, model, temperature, max_tokens):
        yield ""
        raise NotImplementedError


def _fast_config():
    return AIClientConfig(
        retry=RetryConfig(max_retries=2, base_delay=0.0, stream_connect_base_delay=0.0),
        rate_limit=RateLimitConfig(request_delay=0.0),
    )


async def _stub_client(handler):
    client = _StubClient(api_key="enrich-test-key", base_url="https://u.test", config=_fast_config())
    pooled = client.http_client
    client.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, pooled


# 非重试码分支（raise site 1）：403 首次即增强抛出、不重试
@pytest.mark.anyio
async def test_request_with_retry_non_retryable_raises_enriched():
    calls = []

    def handler(request):
        calls.append(request)
        response = httpx.Response(403, json={"error": {"message": "quota exceeded for model"}})
        response.elapsed = datetime.timedelta(0)
        return response

    client, pooled = await _stub_client(handler)
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client._request_with_retry("POST", "/v1/c", {"model": "m"})
    finally:
        await client.http_client.aclose()
        await pooled.aclose()
        _http_client_pool.pop(client._get_client_key(), None)

    msg = str(exc_info.value)
    assert UPSTREAM_BODY_MARKER in msg
    assert "quota exceeded for model" in msg
    assert exc_info.value.response.status_code == 403
    assert len(calls) == 1


# 末轮分支（raise site 2）：400 重试耗尽后增强抛出
@pytest.mark.anyio
async def test_request_with_retry_final_round_raises_enriched():
    calls = []

    def handler(request):
        calls.append(request)
        response = httpx.Response(400, json={"error": {"message": "unsupported parameter in body"}})
        response.elapsed = datetime.timedelta(0)
        return response

    client, pooled = await _stub_client(handler)
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client._request_with_retry("POST", "/v1/c", {"model": "m"})
    finally:
        await client.http_client.aclose()
        await pooled.aclose()
        _http_client_pool.pop(client._get_client_key(), None)

    msg = str(exc_info.value)
    assert UPSTREAM_BODY_MARKER in msg
    assert "unsupported parameter in body" in msg
    assert exc_info.value.response.status_code == 400
    assert len(calls) == 2


# (e) 降级回归：上游 400 body 含 "response_format"（标记之后）→ 不触发降级，原样 raise
class _RaisingProvider:
    def __init__(self, errors):
        self.errors = errors
        self.calls = []

    async def generate(self, **kwargs):
        raise AssertionError("不应走非流式路径")

    def generate_stream(self, **kwargs):
        self.calls.append(kwargs)
        index = len(self.calls) - 1
        error = self.errors[index] if index < len(self.errors) else None

        async def _gen():
            if error is not None:
                raise error
            yield '{"ok": true}'

        return _gen()


def _make_service(provider):
    svc = AIService(default_model="gpt-4o", default_max_tokens=32000)
    svc._openai_provider = provider
    svc.api_provider = "openai"
    return svc


@pytest.mark.anyio
async def test_no_false_degrade_when_upstream_body_mentions_response_format():
    payload = {"error": {"message": "Unsupported parameter: 'response_format' is not supported by this model"}}
    error, _, _ = _make_status_error(payload, as_json=True)
    enriched = await _enrich_http_status_error(error)
    assert "response_format" in str(enriched)
    assert "response_format" not in str(enriched).split(UPSTREAM_BODY_MARKER, 1)[0]

    provider = _RaisingProvider([enriched])
    svc = _make_service(provider)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await svc.call_with_json_retry(prompt="测试提示词", expected_type="object")

    assert exc_info.value is enriched
    assert provider.calls[0]["response_format"] == {"type": "json_object"}
    assert len(provider.calls) == 1


# 对照组：原始异常文本（标记之前/无标记）含 "response_format" 的真实不支持错误仍正常降级重试
@pytest.mark.anyio
async def test_genuine_response_format_error_still_degrades():
    request = httpx.Request("POST", SHORT_URL)
    response = httpx.Response(400, text="bad parameter", request=request)
    genuine = httpx.HTTPStatusError(
        f"Client error '400 Bad Request' for url '{SHORT_URL}'\n"
        "Error code: 400 - Unsupported parameter: response_format",
        request=request,
        response=response,
    )

    provider = _RaisingProvider([genuine])
    svc = _make_service(provider)

    result = await svc.call_with_json_retry(prompt="测试提示词", expected_type="object")

    assert result == {"ok": True}
    assert len(provider.calls) == 2
    assert provider.calls[0]["response_format"] == {"type": "json_object"}
    assert provider.calls[1]["response_format"] is None


# ── todo 2：流式站点应用增强（openai_client / gemini_client 的流式 raise_for_status）──
# 契约：上游 400 在流式路径同样抛出 httpx.HTTPStatusError，消息含上游 error.message，
# .response/.request 指向原始响应对象；2xx 流式的 chunk/usage/finish_reason 逐字节不变。

_STREAM_SITES = ("openai", "gemini")


def _attach_mock_transport(site, handler):
    """把真实 provider 客户端的 HTTP client 换成 MockTransport（其余逻辑走生产代码）。"""
    if site == "openai":
        client = OpenAIClient(api_key=f"{site}-stream-key", base_url="https://u.test/v1", config=_fast_config())
        pooled = client.http_client
        client.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    else:
        client = GeminiClient(api_key=f"{site}-stream-key", base_url="https://u.test/v1", config=_fast_config())
        pooled = client.client
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, pooled


async def _close_stream_clients(site, client, pooled):
    active = client.http_client if site == "openai" else client.client
    await active.aclose()
    await pooled.aclose()
    if site == "openai":
        _http_client_pool.pop(client._get_client_key(), None)


async def _drain(client):
    chunks = []
    async for chunk in client.chat_completion_stream(
        [{"role": "user", "content": "hi"}], "test-model", 0.7, 100
    ):
        chunks.append(chunk)
    return chunks


def _sse(events):
    return "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode()


# 流式 400：两站点均抛出增强后的 HTTPStatusError（body 未读，走 aread 防护）
@pytest.mark.parametrize("site", _STREAM_SITES)
@pytest.mark.anyio
async def test_stream_site_raises_enriched_upstream_error(site):
    upstream_message = f"{site} gateway rejected the requested model"
    captured = {}
    calls = []

    def handler(request):
        calls.append(request)
        body = json.dumps({"error": {"message": upstream_message}}).encode()
        captured["response"] = httpx.Response(400, stream=_UnreadStream([body]))
        return captured["response"]

    client, pooled = _attach_mock_transport(site, handler)
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await _drain(client)
    finally:
        await _close_stream_clients(site, client, pooled)

    enriched = exc_info.value
    msg = str(enriched)
    assert isinstance(enriched, httpx.HTTPStatusError)
    assert UPSTREAM_BODY_MARKER in msg
    assert msg.split(UPSTREAM_BODY_MARKER, 1)[1] == upstream_message
    assert enriched.response is captured["response"]
    assert enriched.response.status_code == 400
    assert enriched.request is calls[0]
    assert enriched.__cause__ is not None
    assert len(calls) == 1  # 流式错误不引入额外重试


# 流式 200：成功路径产出的 chunk / usage / finish_reason 与增强前完全一致
@pytest.mark.parametrize(
    "site,events,expected",
    [
        (
            "openai",
            [
                {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
                {"choices": [{"index": 0, "delta": {"content": "Hello"}}]},
                {"choices": [{"index": 0, "delta": {"content": " world"}}]},
                {
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
                },
            ],
            [
                {"content": "Hello"},
                {"content": " world"},
                # 2026-11-08：usage 增加 completion_tokens_details 原样透传（推理用量
                # 走该子字段）；上游未给时值为 None，成功路径其余形状不变。
                {
                    "usage": {
                        "prompt_tokens": 2,
                        "completion_tokens": 3,
                        "total_tokens": 5,
                        "completion_tokens_details": None,
                    }
                },
                {"done": True, "finish_reason": "stop"},
            ],
        ),
        (
            "gemini",
            [
                {"candidates": [{"content": {"parts": [{"text": "Hello"}]}}]},
                {
                    "candidates": [{"content": {"parts": [{"text": " world"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3, "totalTokenCount": 5},
                },
            ],
            [
                {"content": "Hello"},
                {"usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}},
                {"content": " world"},
                {"done": True, "finish_reason": "stop"},
            ],
        ),
    ],
)
@pytest.mark.anyio
async def test_stream_success_path_unchanged(site, events, expected):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200,
            stream=_UnreadStream([_sse(events) + b"data: [DONE]\n\n"]),
            headers={"content-type": "text/event-stream"},
        )

    client, pooled = _attach_mock_transport(site, handler)
    try:
        chunks = await _drain(client)
    finally:
        await _close_stream_clients(site, client, pooled)

    assert chunks == expected
    assert len(calls) == 1


@pytest.mark.anyio
async def test_openai_client_resets_pooled_client_on_transport_error(monkeypatch):
    """流式与非流式遇 httpx.TransportError 时应淘汰受损池客户端并支持 RemoteProtocolError 重试。"""
    stream_calls = 0

    def stream_handler(request):
        nonlocal stream_calls
        stream_calls += 1
        raise httpx.RemoteProtocolError("peer closed connection")

    client = OpenAIClient(
        api_key="pool-reset-key",
        base_url="https://pool-reset.test/v1",
        # 本用例聚焦「单次流式传输错误后重置连接池」契约：
        # 建连重试置 0，避免对 MockTransport 反复发起注定失败的请求。
        config=AIClientConfig(
            retry=RetryConfig(
                max_retries=2,
                base_delay=0.0,
                stream_connect_base_delay=0.0,
                stream_connect_max_retries=0,
            ),
            rate_limit=RateLimitConfig(request_delay=0.0),
        ),
    )
    key = client._get_client_key()
    await client.http_client.aclose()
    mock_stream_client = httpx.AsyncClient(transport=httpx.MockTransport(stream_handler))
    client.http_client = mock_stream_client
    _http_client_pool[key] = mock_stream_client
    created_clients: list[httpx.AsyncClient] = [mock_stream_client]
    try:
        with pytest.raises(httpx.RemoteProtocolError):
            await _drain(client)

        assert client.http_client is not mock_stream_client
        assert _http_client_pool.get(key) is client.http_client
        assert stream_calls == 1
        created_clients.append(client.http_client)

        # 非流式遇到 RemoteProtocolError 应淘汰旧池客户端并重试成功
        non_stream_calls = 0

        def chat_handler(request):
            nonlocal non_stream_calls
            non_stream_calls += 1
            if non_stream_calls == 1:
                raise httpx.RemoteProtocolError("incomplete chunked read")
            resp = httpx.Response(
                200,
                json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
            )
            resp.elapsed = datetime.timedelta(0)
            return resp

        def _make_mock_chat_client() -> httpx.AsyncClient:
            if key in _http_client_pool and not _http_client_pool[key].is_closed:
                return _http_client_pool[key]
            c = httpx.AsyncClient(transport=httpx.MockTransport(chat_handler))
            _http_client_pool[key] = c
            created_clients.append(c)
            return c

        monkeypatch.setattr(client, "_get_or_create_client", _make_mock_chat_client)
        _http_client_pool.pop(key, None)
        first_chat_client = _make_mock_chat_client()
        client.http_client = first_chat_client

        res = await client.chat_completion(
            [{"role": "user", "content": "hi"}], "test-model", 0.7, 100
        )
        assert res["content"] == "ok"
        assert non_stream_calls == 2
        assert client.http_client is not first_chat_client
        assert _http_client_pool.get(key) is client.http_client
    finally:
        for c in created_clients:
            if not c.is_closed:
                await c.aclose()
        _http_client_pool.pop(key, None)


@pytest.mark.anyio
async def test_openai_stream_midstream_transport_error_resets_pool_once_and_degrades_response_format(monkeypatch):
    """流式 aiter_lines 中途断流仅重置 1 次连接池；网关 400 拒绝 response_format 时自动去掉该字段重试。"""

    class _MidStreamFail(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
            raise httpx.RemoteProtocolError("peer closed mid-stream")

        async def aclose(self):
            return None

    client = OpenAIClient(
        api_key="midstream-reset-key",
        base_url="https://midstream-reset.test/v1",
        config=_fast_config(),
    )
    key = client._get_client_key()
    await client.http_client.aclose()

    reset_calls = 0
    orig_reset = client._reset_http_client

    def _spy_reset(failed_client=None):
        nonlocal reset_calls
        reset_calls += 1
        return orig_reset(failed_client)

    monkeypatch.setattr(client, "_reset_http_client", _spy_reset)

    def midstream_handler(request):
        return httpx.Response(
            200,
            stream=_MidStreamFail(),
            headers={"content-type": "text/event-stream"},
        )

    mid_client = httpx.AsyncClient(transport=httpx.MockTransport(midstream_handler))
    client.http_client = mid_client
    _http_client_pool[key] = mid_client
    created = [mid_client]
    try:
        with pytest.raises(httpx.RemoteProtocolError):
            await _drain(client)
        assert reset_calls == 1
        assert client.http_client is not mid_client
        created.append(client.http_client)

        # 验证 400 拒绝 response_format 时自动降级去掉 response_format 重试一次
        import json as _json
        payloads = []

        def rf_handler(request):
            body = _json.loads(request.content.decode("utf-8"))
            payloads.append(body)
            if "response_format" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unsupported parameter: response_format"}},
                    request=request,
                )
            return httpx.Response(
                200,
                stream=_UnreadStream([_sse([{"choices": [{"index": 0, "delta": {"content": "{}"}}]}]) + b"data: [DONE]\n\n"]),
                headers={"content-type": "text/event-stream"},
                request=request,
            )

        await client.http_client.aclose()
        rf_client = httpx.AsyncClient(transport=httpx.MockTransport(rf_handler))
        client.http_client = rf_client
        _http_client_pool[key] = rf_client
        created.append(rf_client)

        chunks = []
        async for ch in client.chat_completion_stream(
            [{"role": "user", "content": "hi"}],
            "test-model",
            0.3,
            100,
            response_format={"type": "json_object"},
        ):
            if ch.get("content"):
                chunks.append(ch["content"])

        assert chunks == ["{}"]
        assert len(payloads) == 2
        assert payloads[0]["response_format"] == {"type": "json_object"}
        assert "response_format" not in payloads[1]
    finally:
        for c in created:
            if not c.is_closed:
                await c.aclose()
        _http_client_pool.pop(key, None)
