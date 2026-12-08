"""OpenAI 客户端"""
import json
from typing import Any, AsyncGenerator, Dict, Optional

import httpx

from app.logger import get_logger, summarize_log_value
from app.services.ai_clients.output_caps import (
    clamp_to_known_ceiling,
    learn_output_ceiling,
    remember_output_ceiling,
)
from app.services.ai_config import AIClientConfig
from app.utils.reasoning_text import (
    split_content_and_reasoning,
    sse_data_payload,
    strip_think_tags,
    uses_minimax_api,
)
from .base_client import (
    BaseAIClient,
    _enrich_http_status_error,
    describe_transport_route,
    format_exception_chain,
)

logger = get_logger(__name__)

# 已知不接受 `stream_options.include_usage` 的网关（按 base_url 归一化后缓存）。
# 目的：第一次撞 400 后学习一次，后续请求不再重复「先失败一次」。
_STREAM_USAGE_UNSUPPORTED_BASE_URLS: set = set()


def _stream_usage_cache_key(base_url: Optional[str]) -> str:
    return (base_url or "").strip().rstrip("/").lower()


def stream_usage_supported(base_url: Optional[str]) -> bool:
    """该网关是否还没被证明「不支持 stream_options.include_usage」。"""
    return _stream_usage_cache_key(base_url) not in _STREAM_USAGE_UNSUPPORTED_BASE_URLS


def mark_stream_usage_unsupported(base_url: Optional[str]) -> None:
    _STREAM_USAGE_UNSUPPORTED_BASE_URLS.add(_stream_usage_cache_key(base_url))


# 已知不接受顶层 `reasoning_effort` 的网关（按 base_url 归一化后缓存）。
# 该字段现在默认随每次章节生成发出，若某网关对未知字段回 400 而这里不降级，
# 整章生成会直接失败且用户无法关闭 —— 与 stream_options 同一类风险，同一套处置。
_REASONING_EFFORT_UNSUPPORTED_BASE_URLS: set = set()


def reasoning_effort_supported(base_url: Optional[str]) -> bool:
    """该网关是否还没被证明「不接受 reasoning_effort」。"""
    return _stream_usage_cache_key(base_url) not in _REASONING_EFFORT_UNSUPPORTED_BASE_URLS


def mark_reasoning_effort_unsupported(base_url: Optional[str]) -> None:
    _REASONING_EFFORT_UNSUPPORTED_BASE_URLS.add(_stream_usage_cache_key(base_url))


def _mentions_reasoning_effort(error_text: str) -> bool:
    """400 的 body 是否在抱怨 reasoning_effort 字段。"""
    text = (error_text or "").lower()
    return "reasoning_effort" in text or "reasoning effort" in text


# 已知不接受 `tool_choice="required"` 的 (网关, 模型) 组合（按归一化键缓存）。
# 思考型网关（如 DeepSeek / Command Code）会以 HTTP 400 拒收强制 tool_choice：
# "Thinking mode does not support this tool_choice"。按实测 400 记忆并原地降级
# 为 "auto"，取代按模型名/域名猜测的 is_thinking_model_active（issue #278）。
_REQUIRED_TOOL_CHOICE_UNSUPPORTED: set = set()


def _required_tool_choice_key(base_url: Optional[str], model: Optional[str]) -> tuple:
    return (_stream_usage_cache_key(base_url), (model or "").strip())


def required_tool_choice_supported(base_url: Optional[str], model: Optional[str]) -> bool:
    """该 (网关, 模型) 是否尚未被证明「不接受 tool_choice=required」。"""
    return _required_tool_choice_key(base_url, model) not in _REQUIRED_TOOL_CHOICE_UNSUPPORTED


def mark_required_tool_choice_unsupported(base_url: Optional[str], model: Optional[str]) -> None:
    _REQUIRED_TOOL_CHOICE_UNSUPPORTED.add(_required_tool_choice_key(base_url, model))


def clear_required_tool_choice_memo() -> None:
    """测试隔离用：清空已学到的 tool_choice=required 不支持记忆。"""
    _REQUIRED_TOOL_CHOICE_UNSUPPORTED.clear()


def mentions_unsupported_tool_choice(error_text: str) -> bool:
    """400 的 body 是否在抱怨 tool_choice=required/any 不受支持或与思考模式冲突。"""
    text = (error_text or "").lower()
    if "tool_choice" not in text and "tool choice" not in text:
        return False
    return any(
        hint in text
        for hint in (
            "not support",
            "unsupported",
            "does not",
            "not allow",
            "cannot",
            "can't",
            "thinking",
            "invalid",
            "required",
            "force",
            "any",
        )
    )


# 网关拒绝 max_tokens 但不报具体上限时（实测 gpt-6-luna：
# "The value of 'max_tokens' is above this model's limit. Lower it and retry."），
# 没有数字可学，只能退到一个保守预算再试一次，否则整章生成直接失败。
_MAX_TOKENS_REJECTION_FALLBACK = 64000


def _mentions_max_tokens_limit(error_text: str) -> bool:
    text = (error_text or "").lower()
    return "max_tokens" in text and any(
        hint in text for hint in ("limit", "above", "exceed", "too large", "too long")
    )


def _mentions_stream_options(error_text: str) -> bool:
    """400 的 body 是否在抱怨 stream_options / include_usage 这两个字段。"""
    text = (error_text or "").lower()
    return "stream_options" in text or "include_usage" in text


def _message_content_length(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    return len(json.dumps(content, ensure_ascii=False, default=str))


def _log_request_summary(payload: Dict[str, Any]) -> None:
    messages = payload.get("messages") or []
    message_chars = sum(_message_content_length(message.get("content")) for message in messages if isinstance(message, dict))
    logger.debug(
        "📤 OpenAI 请求摘要: model=%s, messages=%s, message_chars=%s, tools=%s, stream=%s, max_tokens=%s",
        payload.get("model"),
        len(messages),
        message_chars,
        len(payload.get("tools") or []),
        bool(payload.get("stream")),
        payload.get("max_tokens"),
    )


def _log_response_summary(data: Dict[str, Any]) -> None:
    choices = data.get("choices") or []
    first_choice = choices[0] if choices else {}
    message = first_choice.get("message") or {}
    content = message.get("content") or ""
    tool_calls = message.get("tool_calls") or []
    usage = data.get("usage") or {}
    logger.debug(
        "📥 OpenAI 响应摘要: choices=%s, finish_reason=%s, content_length=%s, tool_calls=%s, usage=%s",
        len(choices),
        first_choice.get("finish_reason"),
        len(content) if isinstance(content, str) else _message_content_length(content),
        len(tool_calls),
        summarize_log_value(usage),
    )


class OpenAIClient(BaseAIClient):
    """OpenAI API 客户端"""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        config: Optional[AIClientConfig] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ):
        """
        Args:
            extra_body: 额外合并到请求体顶层的参数（如 vLLM 的 chat_template_kwargs），
                        仅对支持这些字段的 OpenAI 兼容服务端生效
        """
        super().__init__(api_key, base_url, config)
        self.extra_body = extra_body or {}

    def _build_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _build_payload(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
        tools: Optional[list] = None,
        tool_choice: Optional[str] = None,
        stream: bool = False,
        response_format: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        # 输出上限按 (网关, 模型) 钳制，且只用网关自己报出的数字（issue #147）。
        # 这里曾是一个按网关写死的 384000：同一网关不同模型的输出上限并不相同，
        # 于是「换一个模型就每个请求吃 400」。
        max_tokens = clamp_to_known_ceiling(self.base_url, model, max_tokens)
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # API 级 JSON 强制：服务端保证输出合法 JSON，仅当显式传入时生效
        if response_format:
            payload["response_format"] = response_format
        # 合并额外请求体参数（如关闭思考: chat_template_kwargs={"enable_thinking": False}）
        if self.extra_body:
            payload.update(self.extra_body)
        if stream:
            payload["stream"] = True
            # 流式 usage（含 completion_tokens_details.reasoning_tokens）默认不返回，
            # 必须显式开启；不支持该字段的网关在下面按 400 降级并记忆。
            if stream_usage_supported(self.base_url):
                payload["stream_options"] = {"include_usage": True}
        if uses_minimax_api(model, self.base_url):
            # MiniMax otherwise embeds <think> in the visible chapter text.
            # extra_body is the SDK name; the HTTP JSON body uses the raw field.
            payload["reasoning_split"] = False
        if tools:
            # 清理 $schema 字段
            cleaned = []
            for t in tools:
                tc = t.copy()
                if "function" in tc and "parameters" in tc["function"]:
                    tc["function"]["parameters"] = {
                        k: v for k, v in tc["function"]["parameters"].items() if k != "$schema"
                    }
                cleaned.append(tc)
            payload["tools"] = cleaned
            if tool_choice:
                effective_tool_choice = (
                    "auto"
                    if tool_choice == "required"
                    and not required_tool_choice_supported(self.base_url, model)
                    else tool_choice
                )
                payload["tool_choice"] = effective_tool_choice
        return payload

    def _adapt_payload_on_400(
        self, payload: Dict[str, Any], error_text: str
    ) -> Optional[Dict[str, Any]]:
        if (
            payload.get("tool_choice") == "required"
            and mentions_unsupported_tool_choice(error_text)
        ):
            model = payload.get("model")
            mark_required_tool_choice_unsupported(self.base_url, model)
            logger.warning(
                "网关/模型不接受 tool_choice=required，降级为 auto 重试一次: "
                "model=%s, status=400, body=%s",
                model,
                (error_text or "")[:200],
            )
            retry_payload = {**payload, "tool_choice": "auto"}
            _log_request_summary(retry_payload)
            return retry_payload
        return None

    async def chat_completion(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
        tools: Optional[list] = None,
        tool_choice: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = self._build_payload(messages, model, temperature, max_tokens, tools, tool_choice)
        
        _log_request_summary(payload)
        
        try:
            data = await self._request_with_retry("POST", "/chat/completions", payload)
        except httpx.HTTPStatusError as e:
            status_code = getattr(e.response, "status_code", None)
            if (
                payload.get("tool_choice") == "required"
                and required_tool_choice_supported(self.base_url, model)
                and status_code == 400
                and mentions_unsupported_tool_choice(str(e))
            ):
                mark_required_tool_choice_unsupported(self.base_url, model)
                logger.warning(
                    "网关/模型不接受 tool_choice=required，降级为 auto 重试一次: "
                    "model=%s, status=%s, body=%s",
                    model,
                    status_code,
                    str(e)[:200],
                )
                retry_payload = {**payload, "tool_choice": "auto"}
                _log_request_summary(retry_payload)
                data = await self._request_with_retry("POST", "/chat/completions", retry_payload)
            else:
                raise
        
        _log_response_summary(data)

        choices = data.get("choices", [])
        if not choices or len(choices) == 0:
            raise ValueError("API 返回空 choices 或 choices 为空列表")

        choice = choices[0]
        message = choice.get("message", {})
        usage = data.get("usage") or {}
        content, reasoning = split_content_and_reasoning(message)
        content = strip_think_tags(content)
        if not content and reasoning:
            logger.warning(
                "非流式响应正文为空，已丢弃推理内容以免污染 JSON: model=%s reasoning_chars=%s finish_reason=%s",
                model,
                len(reasoning),
                choice.get("finish_reason"),
            )
        return {
            "content": content,
            "tool_calls": message.get("tool_calls"),
            "finish_reason": choice.get("finish_reason"),
            "usage": {
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens"),
                "completion_tokens_details": usage.get("completion_tokens_details"),
            },
        }

    async def chat_completion_stream(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
        tools: Optional[list] = None,
        tool_choice: Optional[str] = None,
        response_format: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        流式生成，支持工具调用
        
        Yields:
            Dict with keys:
            - content: str - 文本内容块
            - tool_calls: list - 工具调用列表（如果有）
            - done: bool - 是否结束
        """
        payload = self._build_payload(messages, model, temperature, max_tokens, tools, tool_choice, stream=True, response_format=response_format)
        # 思考强度档位（OpenAI 兼容网关透传）：实测同一提示词下 low 档推理量从
        # 1.9-3.6 万 token 降到 100-300，是本项目章节生成延迟的主控变量。
        # 该网关已被证明不接受此字段时不再发（否则每次生成都要先吃一次 400）。
        if reasoning_effort and reasoning_effort_supported(self.base_url):
            payload["reasoning_effort"] = reasoning_effort

        tool_calls_buffer = {}  # 收集工具调用块
        content_chars = 0
        reasoning_chars = 0
        finish_reason = None

        # 降级重试所需的参数必须带到 async with 之外：信号量在退出流上下文时才释放，
        # 递归重试若发生在上下文内就会自死锁（max_concurrent_requests=1 时必现）。
        stream_client: Optional[httpx.AsyncClient] = None
        retry_kwargs: Optional[Dict[str, Any]] = None
        remember_ceiling_after_success: Optional[int] = None
        # 终态事件（tool_calls / done）延后到信号量释放之后再抛给调用方：
        # 调用方收到 tool_calls 会去跑 MCP 并再次发起流式请求，持有槽位时会重入死锁。
        terminal_events: list = []
        stage = "connect_or_headers"
        cf_ray: Optional[str] = None
        x_request_id: Optional[str] = None

        try:
            async with self._stream_with_retry("POST", "/chat/completions", payload) as (
                response,
                stream_client,
            ):
                cf_ray = response.headers.get("cf-ray")
                x_request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as e:
                    # 必须在流上下文内 await 读取 body，退出 async with 后将无法再读取
                    enriched = await _enrich_http_status_error(e)
                    status_code = getattr(e.response, "status_code", None)
                    # 兼容不支持 stream_options.include_usage 的网关：去掉该字段重试一次。
                    # 先记忆 base_url 再递归，嵌套调用的 _build_payload 就不会再加回来，
                    # 因此不会无限递归；该 base_url 后续请求也不再先撞一次 400。
                    if "stream_options" in payload and _mentions_stream_options(str(enriched)):
                        mark_stream_usage_unsupported(self.base_url)
                        logger.warning(
                            "网关不接受 stream_options.include_usage，去掉该字段重试一次: "
                            "model=%s, status=%s, body=%s",
                            model,
                            status_code,
                            str(enriched)[:200],
                        )
                        retry_kwargs = {
                            "messages": messages,
                            "model": model,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "tools": tools,
                            "tool_choice": tool_choice,
                            "response_format": response_format,
                            "reasoning_effort": reasoning_effort,
                        }
                    elif reasoning_effort and _mentions_reasoning_effort(str(enriched)):
                        # 网关不认这个字段：记忆到 base_url，去掉字段原地重试一次。
                        # 递归有界：重试时 reasoning_effort=None，不再进入本分支。
                        mark_reasoning_effort_unsupported(self.base_url)
                        logger.warning(
                            "网关不接受 reasoning_effort，去掉该字段重试一次: "
                            "model=%s, effort=%s, status=%s, body=%s",
                            model,
                            reasoning_effort,
                            status_code,
                            str(enriched)[:200],
                        )
                        retry_kwargs = {
                            "messages": messages,
                            "model": model,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "tools": tools,
                            "tool_choice": tool_choice,
                            "response_format": response_format,
                            "reasoning_effort": None,
                        }
                    elif (
                        payload.get("tool_choice") == "required"
                        and status_code == 400
                        and mentions_unsupported_tool_choice(str(enriched))
                    ):
                        # 网关/模型不接受 tool_choice=required：记忆到 (base_url, model)
                        # 并降级为 auto 原地重试一次（递归有界：重试时 tool_choice="auto"）。
                        mark_required_tool_choice_unsupported(self.base_url, model)
                        logger.warning(
                            "网关/模型不接受 tool_choice=required，降级为 auto 重试一次: "
                            "model=%s, status=%s, body=%s",
                            model,
                            status_code,
                            str(enriched)[:200],
                        )
                        retry_kwargs = {
                            "messages": messages,
                            "model": model,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "tools": tools,
                            "tool_choice": "auto",
                            "response_format": response_format,
                            "reasoning_effort": reasoning_effort,
                        }
                    elif (
                        response_format
                        and status_code == 400
                        and "response_format" in str(enriched).lower()
                    ):
                        # 网关/模型不接受 response_format：去掉该字段原地重试一次。
                        # 递归有界：重试时 response_format=None，不再进入本分支。
                        logger.warning(
                            "网关不接受 response_format，去掉该字段重试一次: "
                            "model=%s, status=%s, body=%s",
                            model,
                            status_code,
                            str(enriched)[:200],
                        )
                        retry_kwargs = {
                            "messages": messages,
                            "model": model,
                            "temperature": temperature,
                            "max_tokens": max_tokens,
                            "tools": tools,
                            "tool_choice": tool_choice,
                            "response_format": None,
                            "reasoning_effort": reasoning_effort,
                        }
                    else:
                        # 网关报出了更低的上限（issue #147）：预算给足后第一次撞上就在这里
                        # 原地重发，不让这次生成白失败。`clamp_to_known_ceiling` 保证下一次
                        # payload 的 max_tokens <= learned；学到同值不会再次变小（learn 只在
                        # value < requested 时记录），故递归有界。
                        learned = learn_output_ceiling(
                            base_url=self.base_url,
                            model=model,
                            body=str(enriched),
                            requested_max_tokens=payload["max_tokens"],
                        )
                        if (
                            learned is None
                            and payload["max_tokens"] > _MAX_TOKENS_REJECTION_FALLBACK
                            and _mentions_max_tokens_limit(str(enriched))
                        ):
                            # 报错没给数字（学不到上限）：退到保守预算原地重试一次。
                            # 递归有界：退到 64000 后再被拒时该分支不再成立，直接抛错。
                            # 下界：请求值本身 ≤ 64000 时不走这条（否则等于空试一次），
                            # 这类模型维持原来的"拒绝即失败"行为。
                            logger.warning(
                                "网关拒绝 max_tokens 但未报出上限，退到保守预算重试一次: "
                                "model=%s, max_tokens=%s -> %s, body=%s",
                                model,
                                payload["max_tokens"],
                                _MAX_TOKENS_REJECTION_FALLBACK,
                                str(enriched)[:200],
                            )
                            retry_kwargs = {
                                "messages": messages,
                                "model": model,
                                "temperature": temperature,
                                "max_tokens": _MAX_TOKENS_REJECTION_FALLBACK,
                                "tools": tools,
                                "tool_choice": tool_choice,
                                "response_format": response_format,
                                "reasoning_effort": reasoning_effort,
                            }
                            # 重试成功才记：该 (网关, 模型) 下次直接用已验证的预算，
                            # 不再固定多付一次注定失败的 400。失败时绝不污染缓存。
                            remember_ceiling_after_success = _MAX_TOKENS_REJECTION_FALLBACK
                        elif learned is not None and learned < payload["max_tokens"]:
                            logger.warning(
                                "网关报出更低的输出上限，按该上限原地重试一次: "
                                "model=%s, max_tokens=%s -> %s, status=%s, body=%s",
                                model,
                                payload["max_tokens"],
                                learned,
                                status_code,
                                str(enriched)[:200],
                            )
                            retry_kwargs = {
                                "messages": messages,
                                "model": model,
                                "temperature": temperature,
                                "max_tokens": learned,
                                "tools": tools,
                                "tool_choice": tool_choice,
                                "response_format": response_format,
                                "reasoning_effort": reasoning_effort,
                            }
                        else:
                            raise enriched from e

                if retry_kwargs is None:
                    stage = "stream_body"
                    try:
                        async for line in response.aiter_lines():
                            data_str = sse_data_payload(line)
                            if data_str is None:
                                continue
                            if data_str == "[DONE]":
                                if tool_calls_buffer:
                                    terminal_events.append(
                                        {"tool_calls": list(tool_calls_buffer.values()), "done": True}
                                    )
                                if not content_chars:
                                    logger.warning(
                                        "流式响应结束但正文为空: model=%s reasoning_chars=%s finish_reason=%s tool_calls=%s",
                                        model,
                                        reasoning_chars,
                                        finish_reason,
                                        bool(tool_calls_buffer),
                                    )
                                terminal_events.append({"done": True, "finish_reason": finish_reason})
                                break
                            try:
                                data = json.loads(data_str)
                                choices = data.get("choices", [])
                                # usage 必须在 choices 之外解析：开启 include_usage 后，
                                # 携带 usage 的最后一个 chunk 是 `choices: []`（实测 glm 网关），
                                # 放在 if choices 里会把它整个丢掉 → reasoning_tokens 永远拿不到。
                                usage = data.get("usage")
                                if usage:
                                    yield {
                                        "usage": {
                                            "prompt_tokens": usage.get("prompt_tokens"),
                                            "completion_tokens": usage.get("completion_tokens"),
                                            "total_tokens": usage.get("total_tokens"),
                                            "completion_tokens_details": usage.get("completion_tokens_details"),
                                        }
                                    }
                                if choices and len(choices) > 0:
                                    choice = choices[0]
                                    finish_reason = choice.get("finish_reason") or finish_reason
                                    delta = choice.get("delta") or {}
                                    content, reasoning = split_content_and_reasoning(delta)
                                    if not content:
                                        content = ""

                                    # 检查工具调用
                                    tc_list = delta.get("tool_calls")
                                    if tc_list:
                                        for tc in tc_list:
                                            index = tc.get("index", 0)
                                            if index not in tool_calls_buffer:
                                                tool_calls_buffer[index] = tc
                                            else:
                                                existing = tool_calls_buffer[index]
                                                # 合并 function.arguments
                                                if "function" in tc and "function" in existing:
                                                    if tc["function"].get("arguments"):
                                                        existing["function"]["arguments"] = (
                                                            existing["function"].get("arguments", "") +
                                                            tc["function"]["arguments"]
                                                        )

                                    if reasoning:
                                        reasoning_chars += len(reasoning)
                                        logger.debug(
                                            "丢弃推理增量以免混入正文: model=%s reasoning_chars=%s",
                                            model,
                                            len(reasoning),
                                        )

                                    if content:
                                        content = strip_think_tags(content)
                                        if content:
                                            content_chars += len(content)
                                            yield {"content": content}

                            except json.JSONDecodeError:
                                continue
                    except GeneratorExit:
                        # 生成器被关闭，这是正常的清理过程
                        logger.debug("流式响应生成器被关闭(GeneratorExit)")
                        raise
                    except Exception as iter_error:
                        logger.error(
                            "流式响应迭代出错: stage=stream_body exception_chain=%s",
                            format_exception_chain(iter_error),
                        )
                        raise
        except GeneratorExit:
            # 重新抛出GeneratorExit，让调用方处理
            raise
        except Exception as e:
            # 仅当流上下文确实进入过（stream_client 不为 None）才重置连接池：
            # 建连阶段已在 _stream_with_retry 内按次重置，这里再重置会二次淘汰
            # 刚建好的客户端，把一次正常运行变成无池可用。
            if stream_client is not None and isinstance(e, httpx.TransportError):
                self._reset_http_client(stream_client)
            logger.error(
                "流式请求出错: stage=%s endpoint=/chat/completions model=%s route=%s trust_env=%s "
                "cf_ray=%s x_request_id=%s reasoning_chars=%s content_chars=%s exception_chain=%s",
                stage,
                model,
                describe_transport_route(
                    stream_client or self.http_client,
                    f"{self.base_url}/chat/completions",
                ),
                self.config.http.trust_env,
                cf_ray,
                x_request_id,
                reasoning_chars,
                content_chars,
                format_exception_chain(e),
            )
            raise

        # 走到这里说明流上下文已退出、信号量已释放：可以安全地递归重试或交付终态事件。
        if retry_kwargs is not None:
            retry_stream = self.chat_completion_stream(**retry_kwargs)
            try:
                async for retry_chunk in retry_stream:
                    yield retry_chunk
            finally:
                # 调用方提前 break 时也要把嵌套生成器关掉，否则它持有信号量到 GC。
                await retry_stream.aclose()
            if remember_ceiling_after_success is not None:
                remember_output_ceiling(
                    base_url=self.base_url,
                    model=model,
                    ceiling=remember_ceiling_after_success,
                )
            return

        for evt in terminal_events:
            yield evt
