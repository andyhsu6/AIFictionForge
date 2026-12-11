"""真实子进程 stdio MCP 端到端握手、中文直出与 stdout 零污染测试。"""
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.project import Project
from app.models.user import User


@pytest.mark.anyio
async def test_stdio_e2e_from_external_cwd_with_clean_stdout(tmp_path):
    db_path = tmp_path / f"stdio_e2e_{uuid.uuid4().hex}.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as s:
        s.add(User(user_id="u-e2e", username="tester", display_name="测试员", linuxdo_id="le2e", trust_level=0))
        s.add(Project(id="p-e2e", user_id="u-e2e", title="云端测试集", genre="科幻", status="writing"))
        await s.commit()
    await engine.dispose()

    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(backend_dir),
        "ONNX_EMBEDDING_OFFLINE": "1",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server", "--database-url", db_url],
        env=env,
        cwd=str(tmp_path),  # non-repo CWD
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "aifictionforge"

            listed = await session.list_tools()
            assert len(listed.tools) == 51

            projects_res = await session.call_tool("list_projects", {})
            assert not projects_res.isError
            text = projects_res.content[0].text
            assert "云端测试集" in text and "\\u" not in text

            overview_res = await session.call_tool("get_project_overview", {"project_id": "p-e2e"})
            assert not overview_res.isError
            overview = json.loads(overview_res.content[0].text)
            assert overview["project"]["title"] == "云端测试集"

            # Wire-level verification of validate_input=False + flat-field normalization + dry_run wrapper + UTF-8
            dry_res = await session.call_tool(
                "manage_foreshadow",
                {
                    "project_id": "p-e2e",
                    "action": "create",
                    "dry_run": True,
                    "title": "端到端伏笔",
                    "content": "验证归一化穿透",
                    "plant_chapter_number": 1,
                },
            )
            assert not dry_res.isError
            dry_text = dry_res.content[0].text
            assert "端到端伏笔" in dry_text and "\\u" not in dry_text
            dry_payload = json.loads(dry_text)
            assert dry_payload["dry_run"] is True
            assert dry_payload["preview"]["changes"]["plant_chapter_number"]["after"] == 1
