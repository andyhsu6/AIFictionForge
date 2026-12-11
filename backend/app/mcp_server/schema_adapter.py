"""将 ProjectAgentTool 目录适配为 MCP Tool（注入 project_id、dry_run 与 ToolAnnotations）。"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

import mcp.types as mcp_types

from app.services.project_agent_tools import ProjectAgentTool, build_tool_catalog


LIST_PROJECTS_TOOL_NAME = "list_projects"

_READ_ONLY_ANNOTATIONS = mcp_types.ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

_WRITE_ANNOTATIONS = mcp_types.ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


def build_list_projects_tool() -> mcp_types.Tool:
    """构建用户级项目枚举工具 list_projects。"""
    return mcp_types.Tool(
        name=LIST_PROJECTS_TOOL_NAME,
        description="列出当前用户可访问的项目（用于获取 project_id，支持按关键词和状态筛选）。",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "按项目标题或简介关键词筛选"},
                "status": {"type": "string", "description": "按项目状态筛选"},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 50,
                    "description": "返回条数上限（1-100，默认 50）",
                },
            },
            "additionalProperties": False,
        },
        annotations=_READ_ONLY_ANNOTATIONS,
    )


def adapt_project_tool(
    tool: ProjectAgentTool,
    *,
    has_default_project: bool,
) -> mcp_types.Tool:
    """深拷贝单个 ProjectAgentTool Schema，注入 project_id、dry_run（写工具）和 ToolAnnotations。"""
    schema: dict[str, Any] = deepcopy(tool.parameters)
    properties = dict(schema.get("properties") or {})
    properties["project_id"] = {
        "type": "string",
        "minLength": 1,
        "description": "目标项目 ID（可通过 list_projects 获取；若已配置默认项目可省略）",
    }

    description = tool.description
    is_write = tool.risk_level > 0
    if is_write:
        properties["dry_run"] = {
            "type": "boolean",
            "default": False,
            "description": "设为 true 时仅预览变更差异而不写入数据库",
        }
        description = f"{description} 支持传 dry_run=true 先预览变更差异。"

    schema["properties"] = properties

    if not has_default_project:
        required = list(schema.get("required") or [])
        if "project_id" not in required:
            required.append("project_id")
        schema["required"] = required

    return mcp_types.Tool(
        name=tool.name,
        description=description,
        inputSchema=schema,
        annotations=_WRITE_ANNOTATIONS if is_write else _READ_ONLY_ANNOTATIONS,
    )


def build_mcp_tools(
    *,
    default_project_id: str | None = None,
    read_only: bool = False,
) -> list[mcp_types.Tool]:
    """构建本地 MCP Server 对外暴露的完整工具列表。"""
    has_default_project = bool(default_project_id and default_project_id.strip())
    tools: list[mcp_types.Tool] = [build_list_projects_tool()]
    for tool in build_tool_catalog("mcp_local"):
        if read_only and tool.risk_level > 0:
            continue
        tools.append(adapt_project_tool(tool, has_default_project=has_default_project))
    return tools
