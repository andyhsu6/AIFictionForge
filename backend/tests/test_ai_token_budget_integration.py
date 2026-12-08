"""通用路径窗口派生分档预算的集成测试（issue #278）。

历史背景：本文件原用于验证 #13 Step 1 的「思考型模型按模型名把默认预算提升到
64000」启发式。issue #278 已删除该按模型名/网关域名分支的启发式，通用路径统一改为
「实测窗口 + 调用类型分档」预算（``plan_generic_output_budget``）。本文件随之迁移为：

- 未绑定用户/会话的实例（无实测窗口）安全回退 ``default_max_tokens``，与模型名无关；
- 显式 ``max_tokens`` 原样透传；
- 绑定用户/会话并拿到实测窗口后，任意模型名都得到完全一致的分档预算。
"""
from types import SimpleNamespace

import pytest

from app.services import ai_service as ai_service_module
from app.services.ai_service import AIService


class _RecordingProvider:
    """记录传给 generate / generate_stream 的 max_tokens 的假 provider。"""

    def __init__(self):
        self.calls = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return {"content": "{}", "finish_reason": "stop", "usage": {}}

    def generate_stream(self, **kwargs):
        self.calls.append(kwargs)

        async def _gen():
            yield "{}"

        return _gen()


def _make_service(provider, *, max_tokens=32000, model="deepseek-v4-flash", bound=False):
    svc = AIService(default_model=model, default_max_tokens=max_tokens)
    # 绕过 __init__ 的 provider 初始化（需要 key），直接注入假 provider
    svc._openai_provider = provider
    svc.api_provider = "openai"
    if bound:
        svc.user_id = "u-budget"
        svc.db_session = SimpleNamespace()
    return svc


@pytest.mark.anyio
async def test_unbound_service_falls_back_to_default_regardless_of_model_name():
    """未绑定实例无实测窗口：无论模型名如何都安全回退 default_max_tokens。"""
    for model in ("deepseek-v4-flash", "gpt-4o"):
        rec = _RecordingProvider()
        svc = _make_service(rec, max_tokens=32000, model=model)

        await svc.generate_text(prompt="生成 5 个角色 JSON", auto_mcp=False)

        assert rec.calls[0]["max_tokens"] == 32000


@pytest.mark.anyio
async def test_generate_text_respects_explicit_max_tokens():
    rec = _RecordingProvider()
    svc = _make_service(rec, max_tokens=32000, model="deepseek-v4-flash")

    await svc.generate_text(prompt="生成", max_tokens=20000, auto_mcp=False)

    assert rec.calls[0]["max_tokens"] == 20000


@pytest.mark.anyio
async def test_bound_service_uses_window_tiered_budget_regardless_of_model_name(monkeypatch):
    """绑定实例拿到 1M 实测窗口后：不同模型名得到完全一致的分档预算。"""

    async def fake_ensure_model_allowed(**kwargs):
        return None

    async def fake_get_effective_context_window(*args, **kwargs):
        return 1_000_000

    monkeypatch.setattr(ai_service_module, "ensure_model_allowed", fake_ensure_model_allowed)
    monkeypatch.setattr(
        ai_service_module, "get_effective_context_window", fake_get_effective_context_window
    )

    for model in ("deepseek-v4-flash", "gpt-4o"):
        rec = _RecordingProvider()
        svc = _make_service(rec, max_tokens=32000, model=model, bound=True)

        # generate_text 无 tools -> text_generation：1M * 0.08 撞上限 65,536
        await svc.generate_text(prompt="生成", auto_mcp=False)
        assert rec.calls[0]["max_tokens"] == 65_536

        # generate_text_stream -> stream_generation：1M * 0.12 = 120,000
        async for _ in svc.generate_text_stream(prompt="生成", auto_mcp=False):
            pass
        assert rec.calls[-1]["max_tokens"] == 120_000
