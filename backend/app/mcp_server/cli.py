"""本地 stdio MCP Server CLI 入口（严格遵守导入前 stdout 卫生与 DATABASE_URL 设置）。"""
from __future__ import annotations

import argparse
from io import TextIOWrapper
import logging
import os
import sys
from typing import Sequence

import anyio


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.mcp_server",
        description="AIFictionForge 本地 stdio MCP Server（零常驻后台，短事务 SQLite WAL 协同）",
    )
    parser.add_argument("--user-id", default=None, help="显式指定活动用户 user_id（优先于环境变量）")
    parser.add_argument("--username", default=None, help="显式指定活动用户 username（优先于环境变量）")
    parser.add_argument("--project-id", default=None, help="可选默认 project_id（配置后工具调用可省略 project_id）")
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=None,
        help="启用只读模式（仅暴露只读工具并在运行期拦截所有写工具）",
    )
    parser.add_argument("--database-url", default=None, help="显式指定 SQLite DATABASE_URL")
    return parser.parse_args(argv)


def _configure_stdio_hygiene() -> object:
    """捕获原始 stdout 并将 sys.stdout 与根日志全部重定向到 stderr。"""
    raw_stdout = sys.stdout
    sys.stdout = sys.stderr

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    root_logger.addHandler(stderr_handler)
    if root_logger.level == logging.NOTSET:
        root_logger.setLevel(logging.WARNING)
    return raw_stdout


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)

    # 必须在导入任何 app.* 模块之前写入 DATABASE_URL 并隔离 stdout
    if args.database_url:
        os.environ["DATABASE_URL"] = args.database_url
    raw_stdout = _configure_stdio_hygiene()

    from mcp.server.stdio import stdio_server
    from app.mcp_server.config import build_config
    from app.mcp_server.server import create_mcp_server

    config = build_config(
        database_url=args.database_url,
        user_id=args.user_id,
        username=args.username,
        default_project_id=args.project_id,
        read_only=args.read_only,
    )
    mcp_app = create_mcp_server(config)

    async def _serve() -> None:
        protocol_text = TextIOWrapper(raw_stdout.buffer, encoding="utf-8")
        protocol_stdout = anyio.wrap_file(protocol_text)
        try:
            async with stdio_server(stdout=protocol_stdout) as (read_stream, write_stream):
                await mcp_app.server.run(
                    read_stream,
                    write_stream,
                    mcp_app.server.create_initialization_options(),
                )
        finally:
            await mcp_app.close()
            try:
                protocol_text.flush()
            finally:
                protocol_text.detach()

    anyio.run(_serve)
    return 0
