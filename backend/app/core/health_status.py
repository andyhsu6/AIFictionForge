"""/health 用的轻量状态探测：活跃任务计数 + 代理路由模式。

本模块刻意不依赖 FastAPI 主入口、API 路由层与记忆服务（后者导入期即初始化 ONNX
模型：CI 在 ONNX_EMBEDDING_OFFLINE=1 且无模型目录时导入它直接 FileNotFoundError）。
这里只依赖 sqlalchemy、标准库与纯 dataclass 配置。
"""
from __future__ import annotations

from typing import Dict
from urllib.request import getproxies

from sqlalchemy import func, select

from app.services.ai_config import HTTPClientConfig

_ACTIVE_STATUSES = ("pending", "running")


async def count_active_tasks(engine=None) -> Dict[str, int]:
    """统计三张任务表里 pending/running 的行数。

    `background` 排除 `task_type == "agent_plan"`：那部分由 /health 的
    `plans_running` 单独统计，否则会与计划计数重复。异常不在这里吞，
    由调用方（/health）降级为 None。
    """
    from app.models.analysis_task import AnalysisTask
    from app.models.background_task import BackgroundTask
    from app.models.batch_generation_task import BatchGenerationTask

    if engine is None:
        from app.database import get_engine

        engine = await get_engine("system")

    async def _count(conn, stmt) -> int:
        return int((await conn.execute(stmt)).scalar_one())

    async with engine.connect() as conn:
        analysis = await _count(
            conn,
            select(func.count())
            .select_from(AnalysisTask)
            .where(AnalysisTask.status.in_(_ACTIVE_STATUSES)),
        )
        batch = await _count(
            conn,
            select(func.count())
            .select_from(BatchGenerationTask)
            .where(BatchGenerationTask.status.in_(_ACTIVE_STATUSES)),
        )
        background = await _count(
            conn,
            select(func.count())
            .select_from(BackgroundTask)
            .where(
                BackgroundTask.status.in_(_ACTIVE_STATUSES),
                BackgroundTask.task_type != "agent_plan",
            ),
        )

    return {"analysis": analysis, "batch": batch, "background": background}


def get_http_proxy_mode() -> str:
    """返回 "direct" 或 "env_proxy"，永不抛异常、永不返回代理 URL/凭据。

    动态构造 `HTTPClientConfig()`（不读导入期固化的 default_config），
    这样运行期改环境变量后语义与真实客户端一致。
    """
    try:
        trust_env = bool(getattr(HTTPClientConfig(), "trust_env", True))
        if not trust_env:
            return "direct"
        proxies = getproxies() or {}
        # NO_PROXY 含 "*"（可与其他条目并列）时 httpx 会忽略全部代理，此时不能报假阳性
        no_proxy_entries = str(proxies.get("no", "") or "").split(",")
        if any(entry.strip() == "*" for entry in no_proxy_entries):
            return "direct"
        for scheme in ("http", "https", "all"):
            if str(proxies.get(scheme, "") or "").strip():
                return "env_proxy"
        return "direct"
    except Exception:  # noqa: BLE001 —— 探测失败绝不能影响 /health
        return "direct"
