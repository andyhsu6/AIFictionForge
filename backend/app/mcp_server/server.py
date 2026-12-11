"""本地 stdio MCP Server 核心实现：独立 SQLite WAL 引擎与短事务调度。"""
from __future__ import annotations

import json
import logging
from typing import Any

import mcp.types as mcp_types
from mcp.server.lowlevel import Server
from sqlalchemy import event, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.mcp_server.config import MCPServerConfig
from app.mcp_server.identity import resolve_active_user, resolve_user_project
from app.mcp_server.schema_adapter import LIST_PROJECTS_TOOL_NAME, build_mcp_tools
from app.models.project import Project
from app.services.project_agent_tools import ProjectAgentToolRegistry, build_tool_catalog


logger = logging.getLogger(__name__)


def _ok_result(payload: Any) -> mcp_types.CallToolResult:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=text)],
        isError=False,
    )


def _error_result(message: str) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=message)],
        isError=True,
    )


def create_mcp_engine(database_url: str) -> AsyncEngine:
    """为本地 MCP Server 创建独立的 SQLite WAL AsyncEngine，不触碰全局引擎缓存。"""
    if "sqlite" not in database_url.lower():
        raise ValueError(f"本地 MCP Server 仅支持 SQLite 数据库，当前 URL：{database_url}")

    engine = create_async_engine(
        database_url,
        echo=False,
        echo_pool=False,
        pool_pre_ping=True,
        connect_args={
            "check_same_thread": False,
            "timeout": 30.0,
        },
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_wal(dbapi_conn: Any, _: Any) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA cache_size=-64000")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()

    return engine


class LocalMCPServer:
    """基于 mcp.server.lowlevel.Server 的本地短事务 MCP Server。"""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        self.config = config
        self._owns_engine = engine is None
        self.engine = engine if engine is not None else create_mcp_engine(config.database_url)
        self._session_factory = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._catalog = {tool.name: tool for tool in build_tool_catalog("mcp_local")}
        self._tools = build_mcp_tools(
            default_project_id=config.default_project_id,
            read_only=config.read_only,
        )
        self.server = Server("aifictionforge")

        @self.server.list_tools()
        async def _handle_list_tools() -> list[mcp_types.Tool]:
            return await self.list_tools()

        @self.server.call_tool(validate_input=False)
        async def _handle_call_tool(
            name: str,
            arguments: dict[str, Any] | None,
        ) -> mcp_types.CallToolResult:
            return await self.call_tool(name, arguments)

    async def list_tools(self) -> list[mcp_types.Tool]:
        return list(self._tools)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
    ) -> mcp_types.CallToolResult:
        if name != LIST_PROJECTS_TOOL_NAME and name not in self._catalog:
            return _error_result(f"未知或当前 MCP 配置未开放的工具：{name}")

        is_write = name != LIST_PROJECTS_TOOL_NAME and self._catalog[name].risk_level > 0
        if self.config.read_only and is_write:
            return _error_result(f"当前 MCP Server 处于只读模式，禁止调用写入工具：{name}")

        if arguments is not None and not isinstance(arguments, dict):
            return _error_result("工具参数必须是 JSON 对象")

        args = dict(arguments or {})
        dry_run = args.pop("dry_run", False)
        if not isinstance(dry_run, bool):
            return _error_result("dry_run 必须是布尔值（true/false）")
        if dry_run and not is_write:
            return _error_result("只读工具不支持 dry_run")

        async with self._session_factory() as session:
            try:
                user = await resolve_active_user(session, self.config)

                if name == LIST_PROJECTS_TOOL_NAME:
                    payload = await self._list_projects(session, user.user_id, args)
                    return _ok_result(payload)

                project_id = args.pop("project_id", None)
                project = await resolve_user_project(
                    session,
                    user.user_id,
                    project_id,
                    self.config.default_project_id,
                )
                registry = ProjectAgentToolRegistry(project, session, profile="mcp_local")

                if dry_run:
                    preview_result = await registry.preview(name, args)
                    return _ok_result({"dry_run": True, "preview": preview_result})

                payload = await registry.execute(name, args)
                if is_write and session.in_transaction():
                    await session.commit()
                return _ok_result(payload)
            except ValueError as exc:
                if session.in_transaction():
                    await session.rollback()
                return _error_result(str(exc))
            except Exception as exc:
                logger.exception("MCP tool call failed: %s", name)
                if session.in_transaction():
                    await session.rollback()
                return _error_result(f"工具执行失败：{exc}")
            finally:
                if dry_run and session.in_transaction():
                    await session.rollback()

    async def _list_projects(
        self,
        session: AsyncSession,
        user_id: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        raw_limit = arguments.get("limit", 50)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise ValueError("limit 必须是整数")
        limit = min(max(raw_limit, 1), 100)

        conditions = [Project.user_id == user_id]
        keyword = str(arguments.get("query") or "").strip()
        if keyword:
            pattern = f"%{keyword}%"
            conditions.append(or_(Project.title.ilike(pattern), Project.description.ilike(pattern)))
        status = str(arguments.get("status") or "").strip()
        if status:
            conditions.append(Project.status == status)

        rows = (
            await session.execute(
                select(Project)
                .where(*conditions)
                .order_by(Project.updated_at.desc(), Project.id.asc())
                .limit(limit)
            )
        ).scalars().all()

        return {
            "total": len(rows),
            "items": [
                {
                    "id": row.id,
                    "title": row.title,
                    "genre": row.genre,
                    "status": row.status,
                    "outline_mode": row.outline_mode,
                    "current_words": row.current_words,
                    "target_words": row.target_words,
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                }
                for row in rows
            ],
        }

    async def close(self) -> None:
        if self._owns_engine:
            await self.engine.dispose()


def create_mcp_server(
    config: MCPServerConfig,
    *,
    engine: AsyncEngine | None = None,
) -> LocalMCPServer:
    """构造 LocalMCPServer 实例。"""
    return LocalMCPServer(config, engine=engine)
