"""AI 服务配置管理"""
import os
from dataclasses import dataclass, field
from typing import Optional

# AI_HTTP_TRUST_ENV 的「关闭」取值（忽略大小写/空白），其余一律视为开启。
_TRUST_ENV_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _default_trust_env() -> bool:
    """是否继承环境代理（HTTP(S)_PROXY / NO_PROXY）。

    默认 True（与 httpx 行为一致）；设 AI_HTTP_TRUST_ENV=false 时强制直连，
    用于排除本机代理/出口节点排障。显式关闭是唯一的覆盖方式。
    """
    raw = os.getenv("AI_HTTP_TRUST_ENV")
    if raw is None:
        return True
    return raw.strip().lower() not in _TRUST_ENV_FALSE_VALUES


@dataclass
class HTTPClientConfig:
    """HTTP 客户端配置

    建连/pool 超时取短值：外网建连正常在 1s 内完成，90s 只会在链路抖动时
    白等并吃掉业务重试窗口（见 docs/handoffs 的 RCA）。
    """
    connect_timeout: float = 15.0
    read_timeout: float = 300.0
    write_timeout: float = 90.0
    pool_timeout: float = 30.0
    max_keepalive_connections: int = 50
    max_connections: int = 100
    keepalive_expiry: float = 60.0
    trust_env: bool = field(default_factory=_default_trust_env)


@dataclass
class RetryConfig:
    """重试配置"""
    max_retries: int = 3
    base_delay: float = 0.2
    max_delay: float = 10.0
    exponential_base: int = 2
    non_retryable_status_codes: tuple = field(default_factory=lambda: (401, 403, 404))
    # 流式建连专用：语义是「失败后的最大重试次数」，总尝试 = 1 + 该值。
    # 只覆盖建连/取响应头阶段，响应体中途断开不算建连失败。
    stream_connect_max_retries: int = 3
    stream_connect_base_delay: float = 1.0


@dataclass
class RateLimitConfig:
    """限流配置"""
    max_concurrent_requests: int = 5
    request_delay: float = 0.2


@dataclass
class AIClientConfig:
    """AI 客户端完整配置"""
    http: HTTPClientConfig = field(default_factory=HTTPClientConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)


# 全局默认配置
default_config = AIClientConfig()