"""本地 MCP Server 配置加载（CLI 优先于环境变量优先于默认 SQLite 路径）。"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Mapping


_TRUTHY = frozenset({"1", "true", "yes", "on"})


def default_database_url() -> str:
    """基于包位置计算默认 SQLite 路径，不提前导入 app.config。"""
    db_path = Path(__file__).resolve().parents[2] / "data" / "mumuai_novel.db"
    return f"sqlite+aiosqlite:///{db_path}"


def _clean_opt(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _parse_bool_env(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in _TRUTHY


@dataclass(frozen=True)
class MCPServerConfig:
    database_url: str
    user_id: str | None = None
    username: str | None = None
    default_project_id: str | None = None
    read_only: bool = False


def build_config(
    *,
    database_url: str | None = None,
    user_id: str | None = None,
    username: str | None = None,
    default_project_id: str | None = None,
    read_only: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> MCPServerConfig:
    """按 CLI > 环境变量 > 默认值顺序构建不可变配置。"""
    source = os.environ if env is None else env
    resolved_db = _clean_opt(database_url) or _clean_opt(source.get("DATABASE_URL")) or default_database_url()
    resolved_user_id = _clean_opt(user_id) or _clean_opt(source.get("AIFICTIONFORGE_MCP_USER_ID"))
    resolved_username = _clean_opt(username) or _clean_opt(source.get("AIFICTIONFORGE_MCP_USERNAME"))
    resolved_project_id = _clean_opt(default_project_id) or _clean_opt(source.get("AIFICTIONFORGE_MCP_PROJECT_ID"))
    resolved_read_only = (
        read_only
        if read_only is not None
        else _parse_bool_env(source.get("AIFICTIONFORGE_MCP_READ_ONLY"))
    )
    return MCPServerConfig(
        database_url=resolved_db,
        user_id=resolved_user_id,
        username=resolved_username,
        default_project_id=resolved_project_id,
        read_only=resolved_read_only,
    )
