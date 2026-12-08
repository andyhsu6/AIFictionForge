"""Anthropic 客户端"""
from typing import Any, AsyncGenerator, Dict, Optional

from anthropic import AsyncAnthropic

from app.logger import get_logger
from app.services.ai_config import AIClientConfig, default_config

from .openai_client import (
    mark_required_tool_choice_unsupported,
    mentions_unsupported_tool_choice,
    required_tool_choice_supported,
)

logger = get_logger(__name__)


class AnthropicClient:
    """Anthropic API 客户端"""

    def __init__(self, api_key: str, base_url: Optional[str] = None, config: Optional[AIClientConfig] = None):
        self.config = config or default_config
        kwargs = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        self.client = AsyncAnthropic(**kwargs)
        # 未显式传 base_url 时用 SDK 实例的真实默认端点，使 base_url=None 与
        # 显式传官方端点归一化到同一个 (网关, 模型) 记忆键。
        self.base_url = (base_url or str(self.client.base_url)).strip()

    def _resolve_tool_choice(self, tool_choice: Optional[str], model: str) -> Optional[Dict[str, str]]:
        """把项目通用 tool_choice 语义映射为 Anthropic 形态。

        required -> {"type": "any"}，但该 (base_url, model) 已被证明不接受强制
        tool_choice 时直接降级为 {"type": "auto"}（与 OpenAI 侧共享记忆口径）。
        """
        if tool_choice == "required":
            return (
                {"type": "any"}
                if required_tool_choice_supported(self.base_url, model)
                else {"type": "auto"}
            )
        if tool_choice == "auto":
            return {"type": "auto"}
        return None

    @staticmethod
    def _convert_tools(tools: list) -> list:
        """同时接受项目内通用的 OpenAI function tool 格式。"""
        converted = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if function:
                converted.append({
                    "name": function.get("name"),
                    "description": function.get("description", ""),
                    "input_schema": function.get("parameters") or {
                        "type": "object",
                        "properties": {},
                    },
                })
            else:
                converted.append(tool)
        return converted

    async def chat_completion(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
        system_prompt: Optional[str] = None,
        tools: Optional[list] = None,
        tool_choice: Optional[str] = None,
    ) -> Dict[str, Any]:
        kwargs = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": messages,
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        if tools:
            kwargs["tools"] = self._convert_tools(tools)
            resolved_tool_choice = self._resolve_tool_choice(tool_choice, model)
            if resolved_tool_choice is not None:
                kwargs["tool_choice"] = resolved_tool_choice

        try:
            response = await self.client.messages.create(**kwargs)
        except Exception as e:
            if (
                kwargs.get("tool_choice") == {"type": "any"}
                and getattr(e, "status_code", None) == 400
                and mentions_unsupported_tool_choice(str(e))
            ):
                mark_required_tool_choice_unsupported(self.base_url, model)
                logger.warning(
                    "Anthropic 网关/模型不接受 tool_choice=any，降级为 auto 重试一次: "
                    "model=%s, status=400, body=%s",
                    model,
                    str(e)[:200],
                )
                kwargs["tool_choice"] = {"type": "auto"}
                response = await self.client.messages.create(**kwargs)
            else:
                raise

        tool_calls = []
        content = ""
        for block in response.content:
            if block.type == "tool_use":
                tool_calls.append({
                    "id": block.id,
                    "type": "function",
                    "function": {"name": block.name, "arguments": block.input},
                })
            elif block.type == "text":
                content += block.text

        usage = getattr(response, "usage", None)
        return {
            "content": content,
            "tool_calls": tool_calls if tool_calls else None,
            "finish_reason": response.stop_reason,
            "usage": {
                "prompt_tokens": getattr(usage, "input_tokens", None),
                "completion_tokens": getattr(usage, "output_tokens", None),
                "total_tokens": (
                    (getattr(usage, "input_tokens", 0) or 0) +
                    (getattr(usage, "output_tokens", 0) or 0)
                ) if usage else None,
            },
        }

    async def chat_completion_stream(
        self,
        messages: list,
        model: str,
        temperature: float,
        max_tokens: int,
        system_prompt: Optional[str] = None,
        tools: Optional[list] = None,
        tool_choice: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        流式生成，支持工具调用
        
        Yields:
            Dict with keys:
            - content: str - 文本内容块
            - tool_calls: list - 工具调用列表（如果有）
            - done: bool - 是否结束
        """
        kwargs = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": messages,
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        if tools:
            kwargs["tools"] = self._convert_tools(tools)
            resolved_tool_choice = self._resolve_tool_choice(tool_choice, model)
            if resolved_tool_choice is not None:
                kwargs["tool_choice"] = resolved_tool_choice

        # 强制 tool_choice 被网关以 400 拒绝时，仅在「尚未向调用方 yield 任何块」的
        # 前提下原地降级为 auto 重试一次。有界 2 轮，绝不无限重试。
        yielded_any = False
        for _attempt in range(2):
            try:
                async with self.client.messages.stream(**kwargs) as stream:
                    try:
                        tool_calls = []
                        async for chunk in stream:
                            # 处理不同类型的块
                            if chunk.type == "text_delta":
                                yielded_any = True
                                yield {"content": chunk.text}
                            elif chunk.type == "tool_use_delta":
                                # 工具调用增量
                                if not tool_calls or tool_calls[-1].get("id") != chunk.id:
                                    tool_calls.append({
                                        "id": chunk.id,
                                        "type": "function",
                                        "function": {
                                            "name": chunk.name,
                                            "arguments": ""
                                        }
                                    })
                                # 追加参数
                                if tool_calls[-1]["function"]["arguments"] is None:
                                    tool_calls[-1]["function"]["arguments"] = ""
                                tool_calls[-1]["function"]["arguments"] += chunk.input_gets_new_text or ""
                            elif chunk.type == "message_delta":
                                if chunk.stop_reason:
                                    # 流结束
                                    if tool_calls:
                                        yielded_any = True
                                        yield {"tool_calls": tool_calls}
                                    yielded_any = True
                                    yield {"done": True, "finish_reason": chunk.stop_reason}
                    except GeneratorExit:
                        # 生成器被关闭，这是正常的清理过程
                        logger.debug("Anthropic 流式响应生成器被关闭(GeneratorExit)")
                        raise
                    except Exception as iter_error:
                        logger.error(f"Anthropic 流式响应迭代出错: {str(iter_error)}")
                        raise
                return
            except GeneratorExit:
                # 重新抛出GeneratorExit，让调用方处理
                raise
            except Exception as e:
                if (
                    not yielded_any
                    and _attempt == 0
                    and kwargs.get("tool_choice") == {"type": "any"}
                    and getattr(e, "status_code", None) == 400
                    and mentions_unsupported_tool_choice(str(e))
                ):
                    mark_required_tool_choice_unsupported(self.base_url, model)
                    logger.warning(
                        "Anthropic 网关/模型不接受 tool_choice=any，降级为 auto 重试一次: "
                        "model=%s, status=400, body=%s",
                        model,
                        str(e)[:200],
                    )
                    kwargs["tool_choice"] = {"type": "auto"}
                    continue
                logger.error(f"Anthropic 流式请求出错: {str(e)}")
                raise
