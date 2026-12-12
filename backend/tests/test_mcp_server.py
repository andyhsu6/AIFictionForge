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
    assert len(tools) == 47  # list_projects + 46 mcp_local tools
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
    assert len(ro_tools) == 31  # list_projects + 30 read tools
    assert all(t.annotations.readOnlyHint is True for t in ro_tools)


@pytest.mark.anyio
async def test_mcp_server_dispatch_transactions_dry_run_and_guardrails():
    import json
    import mcp.types as mcp_types
    import app.database as app_db
    from app.mcp_server.server import create_mcp_server

    db_path = f"/tmp/test_mcp_server_{uuid.uuid4().hex}.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    cache_before = dict(app_db._engine_cache)
    mcp_app = create_mcp_server(MCPServerConfig(database_url=db_url))
    try:
        # Engine isolation: never mutates app.database._engine_cache
        assert dict(app_db._engine_cache) == cache_before

        async with mcp_app.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=mcp_app.engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as s:
            s.add(User(user_id="u1", username="writer", display_name="作者", linuxdo_id="l1", trust_level=0))
            s.add(Project(id="p1", user_id="u1", title="山海奇谭", genre="奇幻", status="writing"))
            await s.commit()

        # 1. list_projects returns unescaped Chinese JSON (ensure_ascii=False)
        res = await mcp_app.call_tool("list_projects", {})
        assert res.isError is False
        raw_text = res.content[0].text
        assert "山海奇谭" in raw_text and "\\u" not in raw_text
        payload = json.loads(raw_text)
        assert payload["total"] == 1 and payload["items"][0]["id"] == "p1"

        # 2. unknown / hidden tools fail fast
        for bad_name in ("start_project_task", "manage_project_cover", "no_such_tool"):
            err = await mcp_app.call_tool(bad_name, {"project_id": "p1"})
            assert err.isError is True

        # 3. empty/whitespace project_id fails clearly
        err_empty = await mcp_app.call_tool("get_project_overview", {"project_id": "   "})
        assert err_empty.isError is True

        # 4. non-bool dry_run & dry_run=True on read-only tools rejected (Review Focus)
        err_dry = await mcp_app.call_tool(
            "manage_foreshadow",
            {"project_id": "p1", "action": "create", "dry_run": "false", "data": {"title": "伏笔一", "content": "内容"}},
        )
        assert err_dry.isError is True
        for ro_name, ro_args in (
            ("list_projects", {"dry_run": True}),
            ("get_project_overview", {"project_id": "p1", "dry_run": True}),
        ):
            err_ro_dry = await mcp_app.call_tool(ro_name, ro_args)
            assert err_ro_dry.isError is True

        # 5. Lowlevel SDK CallToolRequest handler pins validate_input=False + flat-field normalization + dry_run wrapper
        handler = mcp_app.server.request_handlers[mcp_types.CallToolRequest]
        sdk_resp = await handler(
            mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(
                    name="manage_foreshadow",
                    arguments={
                        "project_id": "p1",
                        "action": "create",
                        "dry_run": True,
                        "title": "玉佩伏笔",
                        "content": "初现端倪",
                        "plant_chapter_number": 1,
                    },
                ),
            )
        )
        assert sdk_resp.root.isError is False
        dry_payload = json.loads(sdk_resp.root.content[0].text)
        assert dry_payload["dry_run"] is True
        assert dry_payload["preview"]["changes"]["plant_chapter_number"]["after"] == 1
        check_empty = await mcp_app.call_tool("list_foreshadows", {"project_id": "p1"})
        assert json.loads(check_empty.content[0].text)["total"] == 0

        # 6. dry_run=False commits to independent session and normalizes DATA_KEY_ALIASES (plant_chapter -> plant_chapter_number)
        write_res = await mcp_app.call_tool(
            "manage_foreshadow",
            {
                "project_id": "p1",
                "action": "create",
                "dry_run": False,
                "data": {"title": "玉佩伏笔", "content": "初现端倪", "plant_chapter": 1},
            },
        )
        assert write_res.isError is False
        assert json.loads(write_res.content[0].text)["after"]["plant_chapter_number"] == 1
        check_saved = await mcp_app.call_tool("list_foreshadows", {"project_id": "p1"})
        assert json.loads(check_saved.content[0].text)["total"] == 1

        # 7. invalid write returns isError=True and rolls back cleanly
        bad_write = await mcp_app.call_tool(
            "update_project",
            {"project_id": "p1", "status": "invalid_status"},
        )
        assert bad_write.isError is True
        after_bad = await mcp_app.call_tool("get_project_overview", {"project_id": "p1"})
        assert json.loads(after_bad.content[0].text)["project"]["status"] == "writing"

        # 8. read_only=True runtime guard blocks writes even when called directly
        ro_app = create_mcp_server(MCPServerConfig(database_url=db_url, read_only=True))
        try:
            ro_err = await ro_app.call_tool(
                "update_project",
                {"project_id": "p1", "title": "不应被修改"},
            )
            assert ro_err.isError is True
        finally:
            await ro_app.close()

        # 9. live user disable (trust_level=-1) immediately rejects next call_tool (Review Focus)
        async with Session() as s:
            u = await s.get(User, "u1")
            u.trust_level = -1
            await s.commit()
        disabled_res = await mcp_app.call_tool("list_projects", {})
        assert disabled_res.isError is True
    finally:
        await mcp_app.close()
        if os.path.exists(db_path):
            os.remove(db_path)


