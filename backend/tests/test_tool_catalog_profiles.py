"""无状态工具目录与 mcp_local/web_advisor/full profile 隔离测试。"""
import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.project import Project
from app.services.project_agent_tools import (
    MCP_LOCAL_HIDDEN_TOOLS,
    ProjectAgentToolRegistry,
    WEB_ADVISOR_HIDDEN_TOOLS,
    build_tool_catalog,
)


def test_build_tool_catalog_counts_and_boundaries():
    full_tools = build_tool_catalog("full")
    web_tools = build_tool_catalog("web_advisor")
    mcp_tools = build_tool_catalog("mcp_local")

    assert isinstance(full_tools, tuple)
    assert len(full_tools) == 52
    assert len(web_tools) == 43
    assert len(mcp_tools) == 50

    full_names = {t.name for t in full_tools}
    web_names = {t.name for t in web_tools}
    mcp_names = {t.name for t in mcp_tools}

    assert MCP_LOCAL_HIDDEN_TOOLS == frozenset({"start_project_task", "manage_project_cover"})
    assert web_names == full_names - WEB_ADVISOR_HIDDEN_TOOLS
    assert mcp_names == full_names - MCP_LOCAL_HIDDEN_TOOLS
    assert {
        "manage_chapter", "manage_writing_style", "manage_background_task",
        "repair_project_consistency", "import_outlines_json",
        "import_characters_json", "manage_story_memories",
    } <= mcp_names


def test_build_tool_catalog_rejects_invalid_profile():
    with pytest.raises(ValueError, match="不支持的工具 profile"):
        build_tool_catalog("invalid")  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_mcp_local_registry_blocks_hidden_tools_on_all_paths():
    db_path = f"/tmp/test_mcp_catalog_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as session:
            project = Project(id="p-1", user_id="u-1", title="测试书")
            registry = ProjectAgentToolRegistry(project, session, profile="mcp_local")
            names = {item["function"]["name"] for item in registry.definitions()}
            assert len(names) == 50
            for blocked in ("start_project_task", "manage_project_cover"):
                assert blocked not in names
                with pytest.raises(ValueError):
                    registry.get(blocked)
                with pytest.raises(ValueError):
                    await registry.preview(blocked, {})
                with pytest.raises(ValueError):
                    await registry.execute(blocked, {})
    finally:
        await engine.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)
