"""统一项目上下文组装器。

目标：不同入口（章节生成 / 情节展开 / 单角色 / 单组织）不再各自拼接世界观、
角色、大纲、前文与记忆，而是复用同一套取数与格式化口径；同时为后续对接
`okf-grid` 只读适配器预留 `reference_knowledge` 槽位。

注意：本模块**不得在顶层 import chapter_context_service**（后者需要
`ProjectContextPack` 做 to_context_pack，会形成循环导入），相关 helper 一律在
函数体内延迟导入。
"""
from __future__ import annotations

from typing import Any, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.character import Character
from app.models.relationship import Organization, OrganizationMember
from app.services.context_pack_types import ProjectContextPack
from app.services.relationship_service import load_and_format_character_relationships


class ProjectContextPackBuilder:
    """按块构建项目上下文，并统一单实体生成的项目概览口径。"""

    # ------------------------------------------------------------------
    # 世界观
    # ------------------------------------------------------------------

    @staticmethod
    def build_world_block(project: Any) -> tuple:
        """返回 (world_summary, world_hard_limits)；两者均可能为空/None。"""
        from app.services.chapter_context_service import (
            _build_world_context,
            extract_world_hard_limits,
        )

        world_summary = _build_world_context(project) or ""
        hard_limits = extract_world_hard_limits(getattr(project, "world_rules", None)) or None
        return world_summary, hard_limits

    # ------------------------------------------------------------------
    # 项目概览（单角色 / 单组织生成共用）
    # ------------------------------------------------------------------

    @staticmethod
    def build_project_overview_text(project: Any, existing_entities_text: str = "") -> str:
        return f"""
项目信息：
- 书名：{project.title}
- 主题：{project.theme or '未设定'}
- 类型：{project.genre or '未设定'}
- 时间背景：{project.world_time_period or '未设定'}
- 地理位置：{project.world_location or '未设定'}
- 氛围基调：{project.world_atmosphere or '未设定'}
- 世界规则：{project.world_rules or '未设定'}
{existing_entities_text}
"""

    # ------------------------------------------------------------------
    # 角色 / 组织
    # ------------------------------------------------------------------

    @classmethod
    async def build_characters_block(
        cls,
        db: AsyncSession,
        *,
        project_id: str,
        character_ids: Optional[Sequence[str]] = None,
        target_chapter: Optional[int] = None,
        include_relationships: bool = True,
        max_characters: Optional[int] = None,
    ) -> str:
        """构建带当前状态 / 关系 / 组织归属的角色上下文（无 N+1）。

        默认不截断（与原拼接口径一致，避免大 cast 项目静默丢角色）；
        需要控预算时显式传 `max_characters`，此时按主角 → 反派 → 配角 → 其它
        的固定优先级 + 创建时间排序，保证"截断哪些"是确定的。
        """
        from sqlalchemy import case

        stmt = select(Character).where(Character.project_id == project_id)
        if character_ids is not None:
            ids = [cid for cid in character_ids if cid]
            if not ids:
                return ""
            stmt = stmt.where(Character.id.in_(ids))

        role_priority = case(
            (Character.role_type == "protagonist", 0),
            (Character.role_type == "antagonist", 1),
            (Character.role_type == "supporting", 2),
            else_=3,
        )
        stmt = stmt.order_by(role_priority, Character.created_at.asc())
        if max_characters is not None:
            stmt = stmt.limit(max_characters)

        characters = (await db.execute(stmt)).scalars().all()
        if not characters:
            return ""

        char_ids = [c.id for c in characters]
        name_map = {c.id: c.name for c in characters}

        rel_lines: dict[str, list] = {}
        if include_relationships:
            rel_lines = await load_and_format_character_relationships(
                db,
                project_id=project_id,
                character_ids=char_ids,
                char_name_map=name_map,
                target_chapter=target_chapter,
            )

        # 组织归属：一次 join 查回（组织名取自其对应的 Character 行）
        org_map: dict[str, list] = {}
        org_rows = (
            await db.execute(
                select(
                    OrganizationMember.character_id,
                    Character.name,
                    OrganizationMember.position,
                )
                .join(Organization, OrganizationMember.organization_id == Organization.id)
                .join(Character, Organization.character_id == Character.id)
                .where(OrganizationMember.character_id.in_(char_ids))
            )
        ).all()
        for character_id, org_name, position in org_rows:
            org_map.setdefault(character_id, []).append(f"{org_name}（{position}）")

        role_type_map = {"protagonist": "主角", "antagonist": "反派", "supporting": "配角"}
        lines = []
        for c in characters:
            entity_type = "组织" if c.is_organization else "角色"
            role_type = role_type_map.get(c.role_type, c.role_type or "配角")
            parts = [f"- {c.name}({entity_type}, {role_type})"]

            if c.current_state and (
                target_chapter is None
                or c.state_updated_chapter is None
                or c.state_updated_chapter <= target_chapter
            ):
                state = c.current_state[:60]
                if c.state_updated_chapter:
                    state += f"(第{c.state_updated_chapter}章)"
                parts.append(f"当前状态: {state}")

            if c.personality:
                parts.append(f"性格: {c.personality[:100]}")
            if c.background:
                parts.append(f"背景: {c.background[:120]}")

            if rel_lines.get(c.id):
                parts.append(f"关系: {'；'.join(rel_lines[c.id])}")
            if org_map.get(c.id):
                parts.append(f"所属组织: {'、'.join(org_map[c.id][:3])}")

            lines.append(" | ".join(parts))
        return "【角色与组织信息】\n" + "\n".join(lines)

    # ------------------------------------------------------------------
    # 汇总
    # ------------------------------------------------------------------

    @classmethod
    async def build_pack(
        cls,
        db: Optional[AsyncSession] = None,
        *,
        project: Any = None,
        project_id: Optional[str] = None,
        character_ids: Optional[Sequence[str]] = None,
        target_chapter: Optional[int] = None,
        outline_context: str = "",
        previous_context: str = "",
        memories: str = "",
        foreshadows: str = "",
        reference_knowledge: str = "",
    ) -> ProjectContextPack:
        world_summary, world_hard_limits = ("", None)
        if project is not None:
            world_summary, world_hard_limits = cls.build_world_block(project)

        characters_summary = ""
        if db is not None and project_id:
            characters_summary = await cls.build_characters_block(
                db,
                project_id=project_id,
                character_ids=character_ids,
                target_chapter=target_chapter,
            )
        elif db is not None and project is not None:
            characters_summary = await cls.build_characters_block(
                db, project_id=project.id, character_ids=character_ids, target_chapter=target_chapter
            )

        return ProjectContextPack(
            world_summary=world_summary,
            world_hard_limits=world_hard_limits,
            characters_summary=characters_summary,
            outline_context=outline_context,
            previous_context=previous_context,
            memories=memories,
            foreshadows=foreshadows,
            reference_knowledge=reference_knowledge,
        )
