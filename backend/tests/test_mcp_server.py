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
