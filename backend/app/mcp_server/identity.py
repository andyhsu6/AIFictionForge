"""每次工具调用时的活动用户解析与项目归属校验。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.database  # noqa: F401  # 确保在 app.models 前初始化 Base，避免冷启动循环导入
from app.mcp_server.config import MCPServerConfig
from app.models.project import Project
from app.models.user import User


async def resolve_active_user(session: AsyncSession, config: MCPServerConfig) -> User:
    """按 user_id > username > 单活动用户自动绑定解析当前用户，拒绝禁用账号。"""
    if config.user_id:
        user = (
            await session.execute(select(User).where(User.user_id == config.user_id))
        ).scalar_one_or_none()
        if user is None:
            raise ValueError(f"未找到指定用户 user_id={config.user_id}")
        if user.trust_level == -1:
            raise ValueError(f"用户 {user.username}（{user.user_id}）已被禁用")
        return user

    if config.username:
        user = (
            await session.execute(select(User).where(User.username == config.username))
        ).scalar_one_or_none()
        if user is None:
            raise ValueError(f"未找到指定用户 username={config.username}")
        if user.trust_level == -1:
            raise ValueError(f"用户 {user.username}（{user.user_id}）已被禁用")
        return user

    active_users = (
        await session.execute(
            select(User).where(User.trust_level != -1).order_by(User.username.asc())
        )
    ).scalars().all()

    if not active_users:
        raise ValueError("数据库中没有可用用户，请先通过 Web 应用登录初始化账号")
    if len(active_users) == 1:
        return active_users[0]

    names = ", ".join(sorted(u.username for u in active_users))
    raise ValueError(
        f"检测到多个可用用户（{names}），拒绝猜测身份；请通过 --username / "
        "AIFICTIONFORGE_MCP_USERNAME 或 --user-id / AIFICTIONFORGE_MCP_USER_ID 显式指定"
    )


async def resolve_user_project(
    session: AsyncSession,
    user_id: str,
    project_id: str | None,
    default_project_id: str | None,
) -> Project:
    """解析目标项目并强制校验 user_id 归属。"""
    candidate = project_id.strip() if isinstance(project_id, str) else ""
    if not candidate and isinstance(default_project_id, str):
        candidate = default_project_id.strip()
    if not candidate:
        raise ValueError("缺少 project_id，可先调用 list_projects 获取")

    project = (
        await session.execute(
            select(Project).where(
                Project.id == candidate,
                Project.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if project is None:
        raise ValueError(f"未找到当前用户可访问的项目：{candidate}")
    return project
