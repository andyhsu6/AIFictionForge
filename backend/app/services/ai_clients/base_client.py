"""AI 客户端基类"""
import asyncio
import hashlib
import json
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, AsyncIterator, Dict, Optional

import httpx

from app.logger import get_logger, safe_preview
from app.services.ai_clients.output_caps import learn_output_ceiling
from app.services.ai_config import AIClientConfig, default_config
from app.utils.reasoning_text import split_content_and_reasoning, strip_think_tags

logger = get_logger(__name__)

# 全局 HTTP 客户端池
_http_client_pool: Dict[str, httpx.AsyncClient] = {}
_global_semaphore: Optional[asyncio.Semaphore] = None


DEBUG_RESPONSE_HEADER_KEYS = (
    "content-type",
    "content-length",
    "x-request-id",
    "request-id",
    "cf-ray",
    "openai-processing-ms",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests",
)
RAW_RESPONSE_LOG_CHUNK_CHARS = 1200
RAW_RESPONSE_LOG_MAX_CHARS = 20000

# 异常消息中上游响应体的分隔标记：降级判定等下游逻辑据此区分「原始异常文本」与「附加的上游 body」
UPSTREAM_BODY_MARKER = "上游响应: "
UPSTREAM_BODY_PREVIEW_CHARS = 200
# 配合 TaskProgressTracker.error 前缀「失败: 」不超 status_message String(500)（models/background_task.py）
UPSTREAM_ENRICHED_MAX_CHARS = 450


def format_exception_chain(exc: Optional[BaseException], max_depth: int = 6) -> str:
    """沿 __cause__ / __context__ 拼接异常链。

    httpx 抛出的 ConnectError('') / ConnectTimeout('') 常常自身没有 message，
    真正的成因（EndOfStream / TimeoutError）只在异常链里。日志不带链就等于悬案。
    """
    parts: list = []
    seen: set = set()
    current = exc
    while current is not None and len(parts) < max_depth and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__
        message = str(current).strip()
        parts.append(f"{name}: {message}" if message else name)
        current = current.__cause__ or current.__context__
    return " -> ".join(parts) if parts else "unknown"


def _decode_route_part(value: Any) -> str:
    """把 httpx URL 的 bytes/str/int 片段解码为纯文本（仅用于脱敏展示）。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", "replace")
        except Exception:
            return ""
    return str(value)


def describe_transport_route(client: httpx.AsyncClient, url: str) -> str:
    """描述请求实际走的传输路由（脱敏）：direct / proxy(scheme://host:port)。

    兼容直连（pool 无 _proxy_url）、MockTransport（transport 无 _pool）、
    HTTP/SOCKS5 代理（URL 通常含 user:pass@）。刻意只取 scheme/host/port，
    绝不读取或输出 userinfo，任何反射失败都降级为 unknown 而不是抛错。
    """
    try:
        transport_for_url = getattr(client, "_transport_for_url", None)
        transport = transport_for_url(httpx.URL(url)) if callable(transport_for_url) else None
        pool = getattr(transport, "_pool", None)
        proxy_url = getattr(pool, "_proxy_url", None)
        if proxy_url is None:
            return "direct"
        scheme = _decode_route_part(getattr(proxy_url, "scheme", None))
        host = _decode_route_part(getattr(proxy_url, "host", None))
        port = _decode_route_part(getattr(proxy_url, "port", None))
        if not host:
            return "proxy"
        if scheme and port:
            return f"proxy({scheme}://{host}:{port})"
        if scheme:
            return f"proxy({scheme}://{host})"
        return "proxy"
    except Exception:
        return "unknown"


def _debug_response_headers(response: httpx.Response) -> Dict[str, Optional[str]]:
    """提取排查上游响应问题所需的安全响应头。"""
    return {
        key: response.headers.get(key)
        for key in DEBUG_RESPONSE_HEADER_KEYS
        if response.headers.get(key) is not None
    }


def _classify_json_decode_failure(response: httpx.Response) -> str:
    """根据响应体和 Content-Type 粗略判断 JSON 解析失败原因。"""
    body = response.text or ""
    content_type = response.headers.get("content-type") or ""
    stripped_body = body.strip()

    if not stripped_body:
        return "响应体为空或仅包含空白字符"
    if "json" not in content_type.lower():
        return f"响应 Content-Type 非 JSON: {content_type or '未提供'}"
    return "响应体不是合法 JSON"


def _log_raw_response_body(response: httpx.Response, reason: str) -> None:
    """失败时分片输出上游原始响应，避免单条日志被截断。"""
    body = response.text or ""
    total_chars = len(body)
    total_bytes = len(response.content or b"")

    logger.error(
        "AI HTTP 原始响应体开始: reason=%s status=%s total_bytes=%s total_chars=%s log_max_chars=%s",
        reason,
        response.status_code,
        total_bytes,
        total_chars,
        RAW_RESPONSE_LOG_MAX_CHARS,
    )

    if not body:
        logger.error("AI HTTP 原始响应体[empty]: ''")
        return

    logged_body = body[:RAW_RESPONSE_LOG_MAX_CHARS]
    chunk_total = (len(logged_body) + RAW_RESPONSE_LOG_CHUNK_CHARS - 1) // RAW_RESPONSE_LOG_CHUNK_CHARS
    for index in range(chunk_total):
        start = index * RAW_RESPONSE_LOG_CHUNK_CHARS
        end = start + RAW_RESPONSE_LOG_CHUNK_CHARS
        logger.error(
            "AI HTTP 原始响应体[%s/%s]: %r",
            index + 1,
            chunk_total,
            logged_body[start:end],
        )

    if total_chars > RAW_RESPONSE_LOG_MAX_CHARS:
        logger.error(
            "AI HTTP 原始响应体已截断: logged_chars=%s total_chars=%s",
            RAW_RESPONSE_LOG_MAX_CHARS,
            total_chars,
        )


async def _enrich_http_status_error(e: httpx.HTTPStatusError) -> httpx.HTTPStatusError:
    """把上游响应 body 附加进 HTTPStatusError 消息，保留 request/response。

    流式响应体未读时 .text 抛 ResponseNotRead，先 aread()（幂等缓存）再取；
    提取优先 JSON body 的 error.message / error 字段，否则原文预览 ≤200 字符；
    整体消息截断 ≤450 字符以适配 background_tasks.status_message 列宽。
    """
    try:
        text = e.response.text
    except httpx.ResponseNotRead:
        try:
            await e.response.aread()
            text = e.response.text
        except Exception:
            text = ""

    extracted = ""
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict) and error.get("message") is not None:
                extracted = str(error["message"])
            elif isinstance(error, str):
                extracted = error
        if not extracted:
            extracted = text[:UPSTREAM_BODY_PREVIEW_CHARS]

    message = f"{str(e)}\n{UPSTREAM_BODY_MARKER}{extracted}"[:UPSTREAM_ENRICHED_MAX_CHARS]
    return httpx.HTTPStatusError(message=message, request=e.request, response=e.response)


def _is_sse_response(response: httpx.Response) -> bool:
    """判断响应是否为 Server-Sent Events 格式。"""
    content_type = (response.headers.get("content-type") or "").lower()
    return "text/event-stream" in content_type or (response.text or "").lstrip().startswith("data:")


def _merge_tool_call_delta(tool_calls: Dict[int, Dict[str, Any]], delta: Dict[str, Any]) -> None:
    """合并 OpenAI 流式 tool_call 增量。"""
    index = delta.get("index", len(tool_calls))
    current = tool_calls.setdefault(
        index,
        {
            "id": delta.get("id"),
            "type": delta.get("type") or "function",
            "function": {"name": "", "arguments": ""},
        },
    )

    if delta.get("id"):
        current["id"] = delta.get("id")
    if delta.get("type"):
        current["type"] = delta.get("type")

    function_delta = delta.get("function") or {}
    current_function = current.setdefault("function", {"name": "", "arguments": ""})
    if function_delta.get("name"):
        current_function["name"] = function_delta.get("name")
    if function_delta.get("arguments"):
        current_function["arguments"] = (
            current_function.get("arguments", "") + function_delta.get("arguments", "")
        )


def _parse_sse_chat_completion_response(response: httpx.Response) -> Dict[str, Any]:
    """将已完整返回的 OpenAI SSE 响应聚合为非流式 chat completion 格式。"""
    content_parts = []
    tool_calls: Dict[int, Dict[str, Any]] = {}
    role = "assistant"
    finish_reason = None
    usage = None
    response_id = None
    created = None
    model = None

    for line in (response.text or "").splitlines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue

        data_str = line[len("data:"):].strip()
        if data_str == "[DONE]":
            break

        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            logger.debug("跳过无法解析的 SSE 数据行: %s", safe_preview(data_str, 300))
            continue

        response_id = response_id or chunk.get("id")
        created = created or chunk.get("created")
        model = model or chunk.get("model")
        usage = chunk.get("usage") or usage

        choices = chunk.get("choices") or []
        if not choices:
            continue

        choice = choices[0]
        finish_reason = choice.get("finish_reason") or finish_reason
        delta = choice.get("delta") or {}

        if delta.get("role"):
            role = delta.get("role")
        content, _reasoning = split_content_and_reasoning(delta)
        if content:
            content_parts.append(content)
        for tool_call_delta in delta.get("tool_calls") or []:
            _merge_tool_call_delta(tool_calls, tool_call_delta)

    message: Dict[str, Any] = {"role": role, "content": strip_think_tags("".join(content_parts))}
    if tool_calls:
        message["tool_calls"] = [tool_calls[index] for index in sorted(tool_calls)]

    logger.debug(
        "AI HTTP SSE 响应已聚合为非流式结果: chunks_content_length=%s tool_calls=%s finish_reason=%s usage=%s",
        len(message["content"]),
        len(tool_calls),
        finish_reason,
        bool(usage),
    )

    return {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage or {},
    }


# --- 并发排队可观测（PR-4）---------------------------------------------------
# max_concurrent_requests=5（app/services/ai_config.py:31）是全局单例许可，
# 计划执行器一次跑 N 步会把它吃满；届时症状是"排队变慢"而不是报错。
# 下面的计数与日志就是为了让这种症状在一份日志里可归因。
QUEUE_WAIT_WARN_SECONDS = 2.0

_queue_stats: dict[str, float] = {
    "max_concurrent_requests": 0,   # 实际生效的全局许可数（首次创建者决定）
    "waiters": 0,                   # 当前正在等许可的请求数
    "active": 0,                    # 当前持有许可的请求数
    "acquire_total": 0,             # 累计成功获取次数
    "queue_wait_total_seconds": 0.0,
    "queue_wait_max_seconds": 0.0,
    "slow_acquires": 0,             # 排队时长 >= QUEUE_WAIT_WARN_SECONDS 的次数
}


def get_queue_stats() -> dict[str, float]:
    """排队计数快照（只读拷贝，供日志/健康检查/测试消费）。"""
    return dict(_queue_stats)


def reset_queue_stats() -> None:
    """测试隔离用：清零累计计数。"""
    for key in _queue_stats:
        _queue_stats[key] = 0


def _record_queue_wait(endpoint: str, waited: float) -> None:
    """累计一次许可获取的排队时长，并按阈值决定日志级别。"""
    _queue_stats["acquire_total"] += 1
    _queue_stats["queue_wait_total_seconds"] += waited
    if waited > _queue_stats["queue_wait_max_seconds"]:
        _queue_stats["queue_wait_max_seconds"] = waited
    if waited >= QUEUE_WAIT_WARN_SECONDS:
        _queue_stats["slow_acquires"] += 1
        logger.warning(
            "AI queue wait exceeds threshold: endpoint=%s queue_wait=%.3fs waiters=%s "
            "active=%s max_concurrent=%s slow_acquires=%s",
            endpoint,
            waited,
            int(_queue_stats["waiters"]),
            int(_queue_stats["active"]),
            int(_queue_stats["max_concurrent_requests"]),
            int(_queue_stats["slow_acquires"]),
        )
    elif waited > 0:
        logger.debug(
            "AI queue wait: endpoint=%s queue_wait=%.3fs active=%s max_concurrent=%s",
            endpoint,
            waited,
            int(_queue_stats["active"]),
            int(_queue_stats["max_concurrent_requests"]),
        )


@asynccontextmanager
async def _acquire_slot(semaphore: asyncio.Semaphore, max_concurrent: int, endpoint: str):
    """带排队计数的信号量获取。

    刻意不读 asyncio.Semaphore 的私有属性（_value/_waiters 属 CPython 实现细节，
    版本会变），改为自持 waiters/active 计数。获取失败（取消）也必须把 waiters 减回去。
    """
    if not _queue_stats["max_concurrent_requests"]:
        _queue_stats["max_concurrent_requests"] = max_concurrent
    _queue_stats["waiters"] += 1
    started = time.monotonic()
    try:
        await semaphore.acquire()
    except BaseException:
        _queue_stats["waiters"] -= 1
        raise
    _queue_stats["waiters"] -= 1
    _queue_stats["active"] += 1
    try:
        _record_queue_wait(endpoint, time.monotonic() - started)
        yield
    finally:
        _queue_stats["active"] -= 1
        semaphore.release()


def _get_semaphore(max_concurrent: int) -> asyncio.Semaphore:
    """获取全局信号量。

    ⚠️ 单例语义（既有行为，本 PR 不改）：第一个调用者的 max_concurrent 生效，
    后续不同值只会被记录为"实际生效值"，不会重建信号量。计划排队归因时以此为准。
    """
    global _global_semaphore
    if _global_semaphore is None:
        _global_semaphore = asyncio.Semaphore(max_concurrent)
    elif max_concurrent != _queue_stats["max_concurrent_requests"] and _queue_stats["max_concurrent_requests"]:
        logger.warning(
            "AI 并发上限配置不一致，实际生效仍为 max_concurrent=%s（本次请求期望 %s）",
            int(_queue_stats["max_concurrent_requests"]),
            max_concurrent,
        )
    return _global_semaphore


class BaseAIClient(ABC):
    """AI HTTP 客户端基类"""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        config: Optional[AIClientConfig] = None,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.config = config or default_config
        self.http_client = self._get_or_create_client()

    def _get_client_key(self) -> str:
        """生成客户端唯一键（含 trust_env 标识，避免同一 (base_url, api_key) 串池）"""
        key_hash = hashlib.md5(self.api_key.encode()).hexdigest()[:8]
        env_tag = "env" if self.config.http.trust_env else "direct"
        return f"{self.__class__.__name__}_{self.base_url}_{key_hash}_{env_tag}"

    def _get_or_create_client(self) -> httpx.AsyncClient:
        """获取或创建 HTTP 客户端"""
        client_key = self._get_client_key()

        if client_key in _http_client_pool:
            client = _http_client_pool[client_key]
            if not client.is_closed:
                return client
            del _http_client_pool[client_key]

        http_cfg = self.config.http
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=http_cfg.connect_timeout,
                read=http_cfg.read_timeout,
                write=http_cfg.write_timeout,
                pool=http_cfg.pool_timeout,
            ),
            limits=httpx.Limits(
                max_keepalive_connections=http_cfg.max_keepalive_connections,
                max_connections=http_cfg.max_connections,
                keepalive_expiry=http_cfg.keepalive_expiry,
            ),
            trust_env=http_cfg.trust_env,
        )
        _http_client_pool[client_key] = client
        logger.info(
            "✅ 创建 HTTP 客户端: %s (trust_env=%s, route=%s)",
            client_key,
            http_cfg.trust_env,
            describe_transport_route(client, self.base_url),
        )
        return client

    def _reset_http_client(self, failed_client: Optional[httpx.AsyncClient] = None) -> httpx.AsyncClient:
        """在传输层异常后丢弃受损连接池条目的引用并重建客户端（不强行 aclose，避免中断同池并发请求）"""
        if failed_client is not None and self.http_client is not failed_client:
            return self.http_client
        client_key = self._get_client_key()
        old_client = failed_client or self.http_client
        if _http_client_pool.get(client_key) is old_client:
            _http_client_pool.pop(client_key, None)
        self.http_client = self._get_or_create_client()
        logger.warning(f"🔄 传输层异常，已重置 HTTP 客户端连接池条目: {client_key}")
        return self.http_client

    @abstractmethod
    def _build_headers(self) -> Dict[str, str]:
        """构建请求头"""
        pass

    def _adapt_payload_on_400(
        self, payload: Dict[str, Any], error_text: str
    ) -> Optional[Dict[str, Any]]:
        """子类可覆盖：当非流式请求收到 HTTP 400 时按错误体原地改写 payload。

        返回新 payload 表示已改写并应立即无延迟重试；返回 None 表示不改写。
        """
        return None

    async def _request_with_retry(
        self,
        method: str,
        endpoint: str,
        payload: Dict[str, Any],
        stream: bool = False,
    ) -> Any:
        """带重试的 HTTP 请求"""
        url = f"{self.base_url}{endpoint}"
        headers = self._build_headers()
        retry_cfg = self.config.retry
        rate_cfg = self.config.rate_limit

        semaphore = _get_semaphore(rate_cfg.max_concurrent_requests)

        async with _acquire_slot(semaphore, rate_cfg.max_concurrent_requests, endpoint):
            await asyncio.sleep(rate_cfg.request_delay)

            _retry_without_delay = False
            for attempt in range(retry_cfg.max_retries):
                req_client = self.http_client
                try:
                    if attempt > 0:
                        if _retry_without_delay:
                            _retry_without_delay = False
                        else:
                            delay = min(
                                retry_cfg.base_delay * (retry_cfg.exponential_base ** attempt),
                                retry_cfg.max_delay,
                            )
                            logger.warning(f"⚠️ 重试 {attempt + 1}/{retry_cfg.max_retries}，等待 {delay}s")
                            await asyncio.sleep(delay)

                    if stream:
                        return req_client.stream(method, url, headers=headers, json=payload)

                    response = await req_client.request(method, url, headers=headers, json=payload)
                    logger.debug(
                        "AI HTTP 响应: method=%s endpoint=%s status=%s elapsed=%.2fs headers=%s body_bytes=%s body_chars=%s",
                        method,
                        endpoint,
                        response.status_code,
                        response.elapsed.total_seconds(),
                        _debug_response_headers(response),
                        len(response.content or b""),
                        len(response.text or ""),
                    )
                    response.raise_for_status()
                    if _is_sse_response(response):
                        return _parse_sse_chat_completion_response(response)

                    try:
                        return response.json()
                    except ValueError:
                        parse_failure_reason = _classify_json_decode_failure(response)
                        logger.error(
                            "AI HTTP 响应 JSON 解析失败: method=%s endpoint=%s status=%s reason=%s headers=%s body_preview=%s",
                            method,
                            endpoint,
                            response.status_code,
                            parse_failure_reason,
                            _debug_response_headers(response),
                            safe_preview(response.text, 1000),
                            exc_info=True,
                        )
                        _log_raw_response_body(response, f"json_decode_failed:{parse_failure_reason}")
                        raise

                except httpx.HTTPStatusError as e:
                    status_code = e.response.status_code if e.response is not None else None
                    logger.error(
                        "AI HTTP 状态错误: method=%s endpoint=%s status=%s headers=%s body_preview=%s",
                        method,
                        endpoint,
                        status_code,
                        _debug_response_headers(e.response) if e.response is not None else {},
                        safe_preview(e.response.text, 1000) if e.response is not None else None,
                    )
                    if e.response is not None:
                        _log_raw_response_body(e.response, "http_status_error")
                    # 上游点名了「单次输出」上限（issue #147）：按它钳制后在本次调用内
                    # 重发。只改本地副本，绝不写回调用方的 payload。
                    # 流式请求到不了这里（_request_with_retry 在读到状态码前就把
                    # context manager 交给了调用方），那一侧在 openai_client 里记。
                    _output_cap_corrected = False
                    _payload_adapted = False
                    if status_code == 400 and not stream and e.response is not None:
                        _requested_budget = payload.get("max_tokens")
                        if isinstance(_requested_budget, int) and _requested_budget > 0:
                            try:
                                _learned = learn_output_ceiling(
                                    base_url=self.base_url,
                                    model=payload.get("model"),
                                    body=e.response.text,
                                    requested_max_tokens=_requested_budget,
                                )
                            except Exception:  # 报错形态千奇百怪，读不出就不钳
                                _learned = None
                            if _learned is not None:
                                payload = {**payload, "max_tokens": _learned}
                                _output_cap_corrected = True
                        _payload_adapted = _output_cap_corrected
                        if not _payload_adapted and attempt < retry_cfg.max_retries - 1:
                            adapted = self._adapt_payload_on_400(payload, e.response.text)
                            if adapted is not None:
                                payload = adapted
                                _payload_adapted = True
                    if status_code in retry_cfg.non_retryable_status_codes:
                        raise await _enrich_http_status_error(e) from e
                    if _payload_adapted and attempt < retry_cfg.max_retries - 1:
                        _retry_without_delay = True
                    if attempt == retry_cfg.max_retries - 1:
                        raise await _enrich_http_status_error(e) from e
                except httpx.TransportError as e:
                    self._reset_http_client(req_client)
                    if attempt == retry_cfg.max_retries - 1:
                        raise

    @asynccontextmanager
    async def _stream_with_retry(
        self,
        method: str,
        endpoint: str,
        payload: Dict[str, Any],
    ) -> AsyncIterator[tuple]:
        """建立流式连接，并在建连阶段独立重试。

        语义：总建连尝试 = 1 + retry.stream_connect_max_retries；只有
        httpx.TransportError（建连/取响应头失败）才重试，退避 1s/2s/4s。
        信号量覆盖整个流式响应生命周期（yield 结束后才释放），因此真实并发
        受 rate_limit.max_concurrent_requests 约束。

        调用方必须在响应体迭代完毕后正常退出；若在 yield 中抛错，这里负责
        关闭响应流，绝不对未进入的上下文管理器调用 __aexit__。
        """
        url = f"{self.base_url}{endpoint}"
        headers = self._build_headers()
        retry_cfg = self.config.retry
        rate_cfg = self.config.rate_limit
        semaphore = _get_semaphore(rate_cfg.max_concurrent_requests)
        total_attempts = 1 + max(0, int(retry_cfg.stream_connect_max_retries))

        async with _acquire_slot(semaphore, rate_cfg.max_concurrent_requests, endpoint):
            await asyncio.sleep(rate_cfg.request_delay)

            for attempt in range(total_attempts):
                if attempt > 0:
                    delay = min(
                        retry_cfg.stream_connect_base_delay
                        * (retry_cfg.exponential_base ** (attempt - 1)),
                        retry_cfg.max_delay,
                    )
                    logger.warning(
                        "⚠️ 流式建连重试 %s/%s，等待 %.1fs",
                        attempt,
                        total_attempts - 1,
                        delay,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)

                req_client = self.http_client
                stream_cm = req_client.stream(method, url, headers=headers, json=payload)
                try:
                    response = await stream_cm.__aenter__()
                except httpx.TransportError as e:
                    self._reset_http_client(req_client)
                    logger.error(
                        "流式建连失败: stage=connect_or_headers attempt=%s/%s endpoint=%s "
                        "route=%s trust_env=%s exception_chain=%s",
                        attempt + 1,
                        total_attempts,
                        endpoint,
                        describe_transport_route(req_client, url),
                        self.config.http.trust_env,
                        format_exception_chain(e),
                    )
                    if attempt == total_attempts - 1:
                        raise
                    continue

                try:
                    yield response, req_client
                except BaseException as e:
                    await stream_cm.__aexit__(type(e), e, e.__traceback__)
                    raise
                else:
                    await stream_cm.__aexit__(None, None, None)
                return

    @abstractmethod
    async def chat_completion(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
        tools: Optional[list] = None,
        tool_choice: Optional[str] = None,
    ) -> Dict[str, Any]:
        """聊天补全"""
        pass

    @abstractmethod
    async def chat_completion_stream(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
    ) -> AsyncGenerator[str, None]:
        """流式聊天补全"""
        pass


async def cleanup_all_clients():
    """清理所有 HTTP 客户端"""
    for key, client in list(_http_client_pool.items()):
        if not client.is_closed:
            await client.aclose()
    _http_client_pool.clear()
    logger.info("✅ HTTP 客户端池已清理")
