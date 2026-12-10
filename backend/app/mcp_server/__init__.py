"""AIFictionForge 本地 stdio MCP Server。

保持包导入零副作用（PEP 562 延迟导出），确保 `python -m app.mcp_server` 在
`cli.py` 完成 stdout 隔离与 DATABASE_URL 设置前不会触发任何 `app.*` 导入。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.mcp_server.config import MCPServerConfig, build_config
    from app.mcp_server.server import LocalMCPServer, create_mcp_engine, create_mcp_server

__all__ = [
    "LocalMCPServer",
    "MCPServerConfig",
    "build_config",
    "create_mcp_engine",
    "create_mcp_server",
]


def __getattr__(name: str) -> Any:
    if name in ("MCPServerConfig", "build_config"):
        from app.mcp_server import config as _config
        return getattr(_config, name)
    if name in ("LocalMCPServer", "create_mcp_engine", "create_mcp_server"):
        from app.mcp_server import server as _server
        return getattr(_server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
