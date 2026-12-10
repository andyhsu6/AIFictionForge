"""本地 MCP Server 配置、身份解析、Schema 适配与调度测试。"""
import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.mcp_server.config import MCPServerConfig, build_config
from app.mcp_server.identity import resolve_active_user, resolve_user_project
from app.models.project import Project
from app.models.user import User


def test_build_config_cli_overrides_env_and_defaults():
    env = {
        "DATABASE_URL": "sqlite+aiosqlite:////tmp/env.db",
        "AIFICTIONFORGE_MCP_USER_ID": "u-env",
        "AIFICTIONFORGE_MCP_USERNAME": "env_user",
        "AIFICTIONFORGE_MCP_PROJECT_ID": "p-env",
        "AIFICTIONFORGE_MCP_READ_ONLY": "1",
    }
    cfg = build_config(env=env)
    assert cfg.database_url == "sqlite+aiosqlite:////tmp/env.db"
    assert cfg.user_id == "u-env"
    assert cfg.username == "env_user"
    assert cfg.default_project_id == "p-env"
    assert cfg.read_only is True

    cfg_override = build_config(
        database_url="sqlite+aiosqlite:////tmp/cli.db",
        user_id="u-cli",
        default_project_id="p-cli",
        read_only=False,
        env=env,
    )
    assert cfg_override.database_url == "sqlite+aiosqlite:////tmp/cli.db"
    assert cfg_override.user_id == "u-cli"
    assert cfg_override.default_project_id == "p-cli"
    assert cfg_override.read_only is False


@pytest.mark.anyio
async def test_identity_resolution_cases_and_live_disable():
    db_path = f"/tmp/test_mcp_identity_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        cfg = MCPServerConfig(database_url=f"sqlite+aiosqlite:///{db_path}")
        # 0 users -> clear guidance error
        async with Session() as s:
            with pytest.raises(ValueError, match="初始化"):
                await resolve_active_user(s, cfg)

        # 1 active user -> auto-bind
        async with Session() as s:
            s.add(User(user_id="local_1", username="alice", display_name="Alice", linuxdo_id="l1", trust_level=0))
            s.add(Project(id="p-alice", user_id="local_1", title="甲项目"))
            await s.commit()
        async with Session() as s:
            user = await resolve_active_user(s, cfg)
            assert user.user_id == "local_1"
            proj = await resolve_user_project(s, user.user_id, "p-alice", None)
            assert proj.id == "p-alice"

        # 2 active users without explicit selector -> refuse to guess and list usernames
        async with Session() as s:
            s.add(User(user_id="local_2", username="bob", display_name="Bob", linuxdo_id="l2", trust_level=0))
            s.add(Project(id="p-bob", user_id="local_2", title="乙项目"))
            await s.commit()
        async with Session() as s:
            with pytest.raises(ValueError, match="alice") as exc_info:
                await resolve_active_user(s, cfg)
            assert "bob" in str(exc_info.value)

        # explicit username & cross-user project rejection
        cfg_bob = MCPServerConfig(database_url=cfg.database_url, username="bob")
        async with Session() as s:
            bob = await resolve_active_user(s, cfg_bob)
            assert bob.user_id == "local_2"
            with pytest.raises(ValueError):
                await resolve_user_project(s, bob.user_id, "p-alice", None)

        # live disable (trust_level = -1) takes effect immediately on next call
        async with Session() as s:
            bob_row = await s.get(User, "local_2")
            bob_row.trust_level = -1
            await s.commit()
        async with Session() as s:
            with pytest.raises(ValueError):
                await resolve_active_user(s, cfg_bob)
    finally:
        await engine.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)


def test_build_mcp_tools_counts_annotations_and_injection():
    from app.mcp_server.schema_adapter import LIST_PROJECTS_TOOL_NAME, build_mcp_tools

    tools = build_mcp_tools(default_project_id=None, read_only=False)
    assert len(tools) == 51  # list_projects + 50 mcp_local tools
    by_name = {t.name: t for t in tools}

    lp = by_name[LIST_PROJECTS_TOOL_NAME]
    assert lp.annotations.readOnlyHint is True
    assert lp.annotations.destructiveHint is False
    assert lp.annotations.openWorldHint is False
    assert "project_id" not in lp.inputSchema["properties"]

    read_tool = by_name["get_project_overview"]
    assert "project_id" in read_tool.inputSchema["properties"]
    assert "project_id" in read_tool.inputSchema.get("required", [])
    assert "dry_run" not in read_tool.inputSchema["properties"]
    assert read_tool.annotations.readOnlyHint is True
    assert read_tool.annotations.destructiveHint is False

    write_tool = by_name["manage_foreshadow"]
    assert "project_id" in write_tool.inputSchema["properties"]
    assert "project_id" in write_tool.inputSchema.get("required", [])
    assert write_tool.inputSchema["properties"]["dry_run"]["type"] == "boolean"
    assert "dry_run" in write_tool.description
    assert write_tool.annotations.readOnlyHint is False
    assert write_tool.annotations.destructiveHint is True
    assert write_tool.annotations.openWorldHint is False


def test_build_mcp_tools_default_project_makes_project_id_optional_and_read_only_filters():
    from app.mcp_server.schema_adapter import build_mcp_tools

    tools_with_default = build_mcp_tools(default_project_id="p-1", read_only=False)
    overview = next(t for t in tools_with_default if t.name == "get_project_overview")
    assert "project_id" not in overview.inputSchema.get("required", [])

    ro_tools = build_mcp_tools(default_project_id=None, read_only=True)
    assert len(ro_tools) == 34  # list_projects + 33 read tools
    assert all(t.annotations.readOnlyHint is True for t in ro_tools)

