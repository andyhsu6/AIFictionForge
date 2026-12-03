"""项目智能体的扩展项目域工具。"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.career import Career, CharacterCareer
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.foreshadow import Foreshadow
from app.models.outline import Outline
from app.models.project import Project
from app.models.relationship import (
    CharacterRelationship,
    Organization,
    OrganizationMember,
    RelationshipType,
)
from app.services.relationship_service import relationship_display_names, resolve_relationship_type_ids, sync_relationship_links
from app.services.cascade_cleanup import (
    delete_chapter_children,
    delete_character_owned_organizations,
    delete_organization_children,
    delete_relationship_links,
)
from app.services.profile_facts import drop_org_personality_field
from app.services.outline_plan_adapter import to_storage_plan
from app.services.project_agent_selectors import (
    clean_identifier,
    find_career,
    find_chapter,
    find_character,
    find_foreshadow,
    find_organization,
    merge_flat_data_fields,
)


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        result["required"] = required
    return result


ID = {"type": "string", "minLength": 1, "pattern": r".*\S.*"}
DATA = {"type": "object", "additionalProperties": True}


def _data_schema(description: str) -> dict[str, Any]:
    """写工具的 data 声明：必须给出可读字段说明。

    裸 `{"type": "object"}` 会诱导模型编字段名——实测出现过 `start_chapter` /
    `end_chapter` / `instructions` 这类根本不存在的键，代价是两次模型往返后失败。
    """
    return {"type": "object", "additionalProperties": True, "description": description}


# 大纲结构化元数据：顶层扁平字段（不进 data），manage_outline.create 与
# update_outline 共用同一份声明，避免两处 schema 各自漂移。
OUTLINE_METADATA_FIELDS = (
    "scenes", "characters", "key_points", "key_events", "emotion", "goal",
)
OUTLINE_CHARACTER_TYPES = ("character", "organization")
_OUTLINE_STRING_LIST_FIELDS = ("scenes", "key_points", "key_events")
OUTLINE_METADATA_PROPERTIES: dict[str, Any] = {
    "scenes": {
        "type": "array",
        "items": {"type": "string"},
        "description": "场景列表，按出镜顺序写；可省略。",
    },
    "characters": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "角色或组织名称"},
                "type": {
                    "type": "string",
                    "enum": list(OUTLINE_CHARACTER_TYPES),
                    "description": "实体类型，默认 character",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "description": "本大纲涉及的角色/组织，每项给 name 与 type；可省略。",
    },
    "key_points": {
        "type": "array",
        "items": {"type": "string"},
        "description": "关键要点列表；可省略。",
    },
    "key_events": {
        "type": "array",
        "items": {"type": "string"},
        "description": "关键事件列表；可省略。",
    },
    "emotion": {"type": "string", "description": "该段基调情绪；可省略。"},
    "goal": {"type": "string", "description": "该段的叙事目标；可省略。"},
}


def normalize_outline_metadata(arguments: dict[str, Any]) -> dict[str, Any]:
    """提取并规范化顶层结构化元数据。

    只返回**实际提供**的字段（未提供/null 表示不改动已有值）。类型不合法时
    抛 `ValueError`，错误信息面向用户。`characters` 的规则：丢弃空 name，
    type 只接受 character/organization（其余归为 character），按 (name, type) 去重。
    """
    metadata: dict[str, Any] = {}
    for field in _OUTLINE_STRING_LIST_FIELDS:
        value = arguments.get(field)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ValueError(f"{field} 必须是字符串数组")
        items: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"{field} 必须是字符串数组，第 {len(items) + 1} 项不是字符串")
            text = item.strip()
            if text:
                items.append(text)
        metadata[field] = items
    characters = arguments.get("characters")
    if characters is not None:
        if not isinstance(characters, list):
            raise ValueError("characters 必须是对象数组，每项包含 name 和 type")
        normalized_characters: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for index, item in enumerate(characters, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"characters 第 {index} 项必须是对象，包含 name 和 type")
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            raw_type = item.get("type")
            entity_type = raw_type.strip() if isinstance(raw_type, str) else ""
            if entity_type not in OUTLINE_CHARACTER_TYPES:
                entity_type = OUTLINE_CHARACTER_TYPES[0]
            key = (name, entity_type)
            if key in seen:
                continue
            seen.add(key)
            normalized_characters.append({"name": name, "type": entity_type})
        metadata["characters"] = normalized_characters
    for field in ("emotion", "goal"):
        value = arguments.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{field} 必须是字符串")
        metadata[field] = value.strip()
    return metadata


# 伏笔「写库字段」（issue #223）：create/update 真正落进 Foreshadow 模型的 21 个字段。
# 与 ProjectAgentExtendedTools.FORESHADOW_FIELDS / STRICT_DATA_FIELDS 同源。
_FORESHADOW_WRITE_FIELD_SCHEMAS: dict[str, Any] = {
    "title": {"type": "string", "description": "伏笔标题"},
    "content": {"type": "string", "description": "伏笔详细内容"},
    "hint_text": {"type": "string", "description": "埋入时的暗示文本"},
    "resolution_text": {"type": "string", "description": "回收时的揭示文本"},
    "plant_chapter_number": {"type": "integer", "minimum": 1, "description": "计划埋入章节号（create/update）"},
    "target_resolve_chapter_number": {"type": "integer", "minimum": 1, "description": "计划回收章节号（create/update）"},
    "status": {
        "type": "string",
        "enum": ["pending", "planted", "resolved", "partially_resolved", "abandoned"],
        "description": "伏笔状态",
    },
    "is_long_term": {"type": "boolean", "description": "是否长线伏笔"},
    "importance": {"type": "number", "minimum": 0, "maximum": 1, "description": "重要性 0-1"},
    "strength": {"type": "integer", "minimum": 1, "maximum": 10, "description": "伏笔强度 1-10"},
    "subtlety": {"type": "integer", "minimum": 1, "maximum": 10, "description": "隐藏度 1-10"},
    "urgency": {"type": "integer", "minimum": 0, "maximum": 2, "description": "紧急度 0-2"},
    "related_characters": {"type": "array", "items": {"type": "string"}, "description": "关联角色名列表"},
    "related_foreshadow_ids": {"type": "array", "items": {"type": "string"}, "description": "关联伏笔ID列表"},
    "tags": {"type": "array", "items": {"type": "string"}, "description": "标签列表"},
    "category": {"type": "string", "description": "分类"},
    "notes": {"type": "string", "description": "创作备注"},
    "resolution_notes": {"type": "string", "description": "回收方式说明"},
    "auto_remind": {"type": "boolean", "description": "章节生成时是否自动提醒"},
    "remind_before_chapters": {"type": "integer", "minimum": 0, "description": "提前几章提醒回收"},
    "include_in_context": {"type": "boolean", "description": "是否包含在生成上下文中"},
}

# plant/resolve/abandon 的「上下文键」：运行期由 handler 从 data 直接读取，不写进
# Foreshadow 模型，因此**不得**并入 FORESHADOW_FIELDS（否则 create/update 会把它们
# 当写库字段塞进模型构造）。但必须出现在 schema 的 properties 里：plant/resolve
# 的章节定位用的是 chapter_id / chapter_number，若模型只看到 plant_chapter_number
# 且描述说“章节号只能用 plant_chapter_number”，就会写出提案期通过、执行期必失败的
# 步骤（PR review 实测复现）。is_partial 用于 resolve，reason 用于 abandon/delete。
_FORESHADOW_CONTEXT_FIELD_SCHEMAS: dict[str, Any] = {
    "chapter_id": {"type": "string", "description": "plant/resolve 定位的实际章节 ID"},
    "chapter_number": {"type": "integer", "minimum": 1, "description": "plant/resolve 定位的实际章节号"},
    "is_partial": {"type": "boolean", "description": "resolve 是否只部分回收"},
    "reason": {"type": "string", "description": "abandon/delete 的退役原因"},
}

# additionalProperties 保持 true：plant/resolve/abandon/delete 运行期只读已知键，
# 提案期必须继续 fail-open（见 test_plan_step_argument_contract.py 的 (g5)）；
# create/update 的严格性由 STRICT_DATA_FIELDS 在提案期同判，不靠 JSON Schema。
FORESHADOW_DATA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **_FORESHADOW_WRITE_FIELD_SCHEMAS,
        **_FORESHADOW_CONTEXT_FIELD_SCHEMAS,
    },
    "additionalProperties": True,
}

# 关系工具 data 字段显式 Schema，避免 LLM 猜错字段名
RELATIONSHIP_DATA = {
    "type": "object",
    "properties": {
        "character_from_id": {"type": "string", "description": "关系来源角色ID"},
        "character_to_id": {"type": "string", "description": "关系目标角色ID"},
        "relationship_type_id": {"type": "integer", "description": "关系类型ID（来自 get_relationship_types）"},
        "relationship_type_ids": {"type": "array", "items": {"type": "integer"}, "description": "关系类型ID列表（可多选）"},
        "relationship_type_names": {"type": "array", "items": {"type": "string"}, "description": "关系类型名称列表（不存在自动补录）"},
        "relationship_name": {"type": "string", "description": "关系名称（可选）"},
        "intimacy_level": {"type": "integer", "minimum": -100, "maximum": 100, "description": "亲密度，-100 到 100"},
        "status": {"type": "string", "enum": ["active", "broken", "past", "complicated"], "description": "关系状态"},
        "description": {"type": "string", "description": "关系描述"},
        "started_at": {"type": "string", "description": "关系开始时间（可选）"},
        "ended_at": {"type": "string", "description": "关系结束时间（可选）"},
    },
    "required": ["character_from_id", "character_to_id", "relationship_type_id"],
    "additionalProperties": False,
}


EXTENDED_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_organizations",
        "description": "查询当前项目的结构化组织及势力属性；limit 上限 500，默认 50。",
        "parameters": _schema({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}),
    },
    {
        "name": "get_organization_detail",
        "description": "获取组织详情和成员列表。",
        "parameters": _schema({"organization_id": ID, "name": {"type": "string"}}),
    },
    {
        "name": "list_careers",
        "description": "查询当前项目的主职业和副职业体系；limit 上限 500，默认 50。",
        "parameters": _schema({"career_type": {"type": "string", "enum": ["all", "main", "sub"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}),
    },
    {
        "name": "get_career_detail",
        "description": "按职业ID或名称获取职业阶段与能力详情。",
        "parameters": _schema({"career_id": ID, "name": {"type": "string"}}),
    },
    {
        "name": "get_character_careers",
        "description": "查询角色的主职业、副职业和阶段进度。",
        "parameters": _schema({"character_id": ID, "character_name": {"type": "string"}}),
    },
    {
        "name": "get_relationship_types",
        "description": "获取可用的角色关系类型。",
        "parameters": _schema({}),
    },
    {
        "name": "get_relationship_graph",
        "description": "获取当前项目的角色/组织关系图谱。",
        "parameters": _schema({}),
    },
    {
        "name": "get_foreshadow_detail",
        "description": "按ID或标题获取伏笔完整详情。",
        "parameters": _schema({"foreshadow_id": ID, "title": {"type": "string"}}),
    },
    {
        "name": "get_foreshadow_stats",
        "description": "统计当前项目各状态伏笔及超期情况。",
        "parameters": _schema({}),
    },
    {
        "name": "get_foreshadow_context",
        "description": "获取指定章节应埋入、回收或关注的伏笔上下文。",
        "parameters": _schema({"chapter_number": {"type": "integer", "minimum": 1}}, ["chapter_number"]),
    },
    {
        "name": "manage_outline",
        "description": (
            "创建、删除或重新排序大纲；执行前必须确认。更新内容请使用 update_outline。"
            "create 可同时提供结构化元数据（scenes/characters/key_points/key_events/emotion/goal），"
            "它们不是必填，必须放在参数顶层（不要包进 data）。"
        ),
        "parameters": _schema({
            "action": {"type": "string", "enum": ["create", "delete", "reorder"]},
            "outline_id": ID,
            "title": {"type": "string"},
            "content": {"type": "string"},
            "order_index": {"type": "integer", "minimum": 1},
            "ordered_ids": {"type": "array", "items": ID},
            **OUTLINE_METADATA_PROPERTIES,
        }, ["action"]),
        "risk_level": 2,
        "resources": ("outlines", "chapters"),
    },
    {
        "name": "manage_character",
        "description": "创建或删除角色/旧版组织记录；执行前必须确认。更新请使用 update_character。",
        "parameters": _schema({"action": {"type": "string", "enum": ["create", "delete"]}, "character_id": ID, "data": _data_schema(
            "角色字段：name（必填）、age、gender、role_type、personality、background、"
            "appearance、preferences、current_state、status、traits；组织实体设 is_organization=true，"
            "并可给 organization_type / organization_purpose。"
        )}, ["action"]),
        "risk_level": 2,
        "resources": ("characters", "organizations", "relationships", "careers"),
    },
    {
        "name": "manage_chapter",
        "description": "创建、删除章节，或更新章节正文/展开规划；执行前必须确认。元数据更新请使用 update_chapter。",
        "parameters": _schema({"action": {"type": "string", "enum": ["create", "delete", "update_content", "update_plan"]}, "chapter_id": ID, "chapter_number": {"type": "integer", "minimum": 1}, "data": _data_schema(
            "章节字段：create 需要 title 与 chapter_number（也可放顶层 chapter_number），"
            "可同时给 content / summary / status / outline_id；update_content 需要 content；"
            "update_plan 用 expansion_plan。"
        )}, ["action"]),
        "risk_level": 2,
        "resources": ("chapters", "projects"),
    },
    {
        "name": "manage_relationship",
        "description": "创建、更新或删除当前项目的角色关系；执行前必须确认。",
        "parameters": _schema({"action": {"type": "string", "enum": ["create", "update", "delete"]}, "relationship_id": ID, "data": RELATIONSHIP_DATA}, ["action"]),
        "risk_level": 2,
        "resources": ("relationships",),
    },
    {
        "name": "manage_organization",
        "description": "创建、更新、删除结构化组织，或管理组织成员；执行前必须确认。add_member 可单条（data.character_id + data.position）或批量（data.members 数组，每项必须给 position）；同一家组织的多名成员应一步批量提交，不要拆成多步。",
        "parameters": _schema({"action": {"type": "string", "enum": ["create", "update", "delete", "add_member", "update_member", "remove_member"]}, "organization_id": ID, "member_id": ID, "data": _data_schema(
            "组织详情字段：create 需要 character_id（指向已存在的组织角色），"
            "可给 parent_org_id / level / power_level / location / motto / color；"
            "add_member 用 character_id + position（单条）或 members 数组（批量，每项含 position）。"
        )}, ["action"]),
        "risk_level": 2,
        "resources": ("organizations", "characters"),
    },
    {
        "name": "manage_foreshadow",
        "description": (
            "创建、更新、删除、埋入、回收或废弃伏笔；执行前必须确认。"
            "重复、孤儿或失效的条目必须主动退役，不要只改内容而留着状态："
            "优先 action=\"abandon\"（保留行与痕迹，原因写入 data.reason，落库到 resolution_notes），"
            "确需从台账彻底移除时才用 action=\"delete\"（行被删除，原因只保留在结果消息里）；"
            "两个动作都必须给出目标自身的 foreshadow_id（支持唯一前缀），"
            "并在 data.reason 写明退役原因。"
            "data 的合法字段见本工具 schema 的 properties："
            "create/update 用 plant_chapter_number / target_resolve_chapter_number 指定计划章节；"
            "plant/resolve 用 chapter_id 或 chapter_number 指定实际发生的章节；"
            "abandon/delete 的退役原因写入 data.reason。"
        ),
        "parameters": _schema({"action": {"type": "string", "enum": ["create", "update", "delete", "plant", "resolve", "abandon"]}, "foreshadow_id": ID, "data": FORESHADOW_DATA}, ["action"]),
        "risk_level": 2,
        "resources": ("foreshadows",),
    },
    {
        "name": "manage_career",
        "description": "创建、更新、删除职业，或设置角色职业和阶段；执行前必须确认。",
        "parameters": _schema({"action": {"type": "string", "enum": ["create", "update", "delete", "set_main", "add_sub", "update_stage", "remove_sub"]}, "career_id": ID, "character_id": ID, "data": _data_schema(
            "职业字段：create 需要 name、type（main 或 sub）和 stages（非空阶段列表），"
            "可给 description / category / max_stage / requirements / special_abilities / "
            "worldview_rules / attribute_bonuses；set_main/add_sub 用 character_id 定位角色。"
        )}, ["action"]),
        "risk_level": 2,
        "resources": ("careers", "characters"),
    },
    {
        "name": "check_project_consistency",
        "description": "检查项目内一对一大纲/章节标题、孤立关联和计数字段的一致性，不修改数据。",
        "parameters": _schema({}),
    },
]


READ_TOOL_NAMES = {
    spec["name"] for spec in EXTENDED_TOOL_SPECS if not spec.get("risk_level")
}
WRITE_TOOL_NAMES = {
    spec["name"] for spec in EXTENDED_TOOL_SPECS if spec.get("risk_level")
}


def _value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _snapshot(entity: Any, fields: set[str] | list[str]) -> dict[str, Any]:
    return {field: _value(getattr(entity, field, None)) for field in fields}


def _preview_value(value: Any, limit: int = 800) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return f"{value[:limit]}…（共 {len(value)} 字符）"
    return value


class ProjectAgentExtendedTools:
    """扩展工具执行器，所有查询都强制带当前项目条件。"""

    CHARACTER_FIELDS = {
        "name", "age", "gender", "is_organization", "role_type", "personality",
        "background", "appearance", "preferences", "organization_type", "organization_purpose",
        "traits", "avatar_url", "status", "status_changed_chapter",
        "current_state", "state_updated_chapter",
    }
    RELATIONSHIP_FIELDS = {
        "relationship_type_id", "relationship_type_ids", "relationship_type_names",
        "relationship_name", "intimacy_level", "status",
        "description", "started_at", "ended_at",
    }
    ORGANIZATION_FIELDS = {"parent_org_id", "level", "power_level", "location", "motto", "color"}
    MEMBER_FIELDS = {"position", "rank", "status", "joined_at", "left_at", "loyalty", "contribution", "notes"}
    # 只取「写库字段」——plant/resolve 的上下文键（chapter_id/chapter_number/
    # is_partial/reason）不在此列，它们由 handler 单独读取（issue #223 review）。
    FORESHADOW_FIELDS = set(_FORESHADOW_WRITE_FIELD_SCHEMAS)
    CAREER_FIELDS = {
        "name", "type", "description", "category", "stages", "max_stage",
        "requirements", "special_abilities", "worldview_rules", "attribute_bonuses",
    }

    def __init__(self, project: Project, db: AsyncSession):
        self.project = project
        self.db = db

    async def read(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handler = getattr(self, f"_{name}", None)
        if handler is None or name not in READ_TOOL_NAMES:
            raise ValueError(f"未注册的扩展读取工具：{name}")
        return await handler(arguments)

    async def preview(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in WRITE_TOOL_NAMES:
            raise ValueError(f"未注册的扩展写入工具：{name}")
        arguments, _ = merge_flat_data_fields(
            arguments, FLAT_DATA_FIELDS.get(name, _NO_FLAT_DATA_FIELDS)
        )
        action = str(arguments.get("action") or "")
        if not action:
            raise ValueError("缺少 action")
        before, after, label = await self._prepare(name, action, arguments)
        if before == after:
            raise ValueError("没有检测到需要修改的字段")
        resources = next(spec["resources"] for spec in EXTENDED_TOOL_SPECS if spec["name"] == name)
        keys = list(dict.fromkeys([*before.keys(), *after.keys()]))
        return {
            "entity_type": name.removeprefix("manage_"),
            "entity_id": arguments.get("relationship_id") or arguments.get("organization_id")
            or arguments.get("foreshadow_id") or arguments.get("career_id")
            or arguments.get("character_id") or arguments.get("chapter_id")
            or arguments.get("outline_id"),
            "label": label,
            "changes": {
                key: {
                    "before": _preview_value(before.get(key)),
                    "after": _preview_value(after.get(key)),
                }
                for key in keys if before.get(key) != after.get(key)
            },
            "resources": list(resources),
        }

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in WRITE_TOOL_NAMES:
            raise ValueError(f"未注册的扩展写入工具：{name}")
        arguments, _ = merge_flat_data_fields(
            arguments, FLAT_DATA_FIELDS.get(name, _NO_FLAT_DATA_FIELDS)
        )
        action = str(arguments.get("action") or "")
        # 与 preview() 同源的空修改守卫：计划步骤从不经过 preview()，
        # 若只在这里跳过比较，空字段 update 会返回「已更新…」却零写入（issue #94）。
        before, preview_after, label = await self._prepare(name, action, arguments)
        if before == preview_after:
            raise ValueError("没有检测到需要修改的字段")
        handler = getattr(self, f"_{name}_{action}", None)
        if handler is None:
            raise ValueError(f"工具 {name} 不支持动作 {action}")
        entity_id, after, message = await handler(arguments)
        resources = next(spec["resources"] for spec in EXTENDED_TOOL_SPECS if spec["name"] == name)
        await self.db.flush()
        return {
            "message": message or f"已执行{label}",
            "entity_id": entity_id,
            "before": before,
            "after": after,
            "resources": list(resources),
        }

    async def _prepare(
        self,
        name: str,
        action: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        handler = getattr(self, f"_{name}_preview_{action}", None)
        if handler is None:
            raise ValueError(f"工具 {name} 不支持动作 {action}")
        return await handler(arguments)

    async def _list_organizations(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 500)
        query = (
            select(Organization, Character)
            .join(Character, Organization.character_id == Character.id)
            .where(Organization.project_id == self.project.id)
        )
        keyword = str(arguments.get("query") or "").strip()
        if keyword:
            query = query.where(Character.name.ilike(f"%{keyword}%"))
        rows = (await self.db.execute(query.order_by(Character.name).limit(limit))).all()
        return {"total": len(rows), "items": [self._organization_data(org, char) for org, char in rows]}

    async def _get_organization_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        org, char = await self._find_organization(arguments)
        members = (await self.db.execute(
            select(OrganizationMember, Character)
            .join(Character, OrganizationMember.character_id == Character.id)
            .where(OrganizationMember.organization_id == org.id)
            .order_by(OrganizationMember.rank.desc(), Character.name)
        )).all()
        data = self._organization_data(org, char)
        data["members"] = [
            {**_snapshot(member, self.MEMBER_FIELDS | {"id", "character_id"}), "character_name": member_char.name}
            for member, member_char in members
        ]
        return data

    @staticmethod
    def _organization_data(org: Organization, char: Character) -> dict[str, Any]:
        return {
            "id": org.id, "character_id": char.id, "name": char.name,
            "type": char.organization_type, "purpose": char.organization_purpose,
            "parent_org_id": org.parent_org_id, "level": org.level,
            "power_level": org.power_level, "member_count": org.member_count,
            "location": org.location, "motto": org.motto, "color": org.color,
        }

    async def _list_careers(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 500)
        query = select(Career).where(Career.project_id == self.project.id)
        career_type = arguments.get("career_type", "all")
        if career_type in {"main", "sub"}:
            query = query.where(Career.type == career_type)
        rows = (await self.db.execute(query.order_by(Career.type, Career.name).limit(limit))).scalars().all()
        return {"total": len(rows), "items": [self._career_data(row) for row in rows]}

    async def _get_career_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._career_data(await self._find_career(arguments))

    async def _get_character_careers(self, arguments: dict[str, Any]) -> dict[str, Any]:
        character = await self._find_character(arguments)
        rows = (await self.db.execute(
            select(CharacterCareer, Career)
            .join(Career, CharacterCareer.career_id == Career.id)
            .where(CharacterCareer.character_id == character.id)
            .order_by(CharacterCareer.career_type)
        )).all()
        return {
            "character_id": character.id,
            "character_name": character.name,
            "items": [
                {**_snapshot(link, {"id", "career_id", "career_type", "current_stage", "stage_progress", "started_at", "reached_current_stage_at", "notes"}), "career": self._career_data(career)}
                for link, career in rows
            ],
        }

    @staticmethod
    def _career_data(career: Career) -> dict[str, Any]:
        def parse(value: str | None, fallback: Any) -> Any:
            try:
                return json.loads(value) if value else fallback
            except json.JSONDecodeError:
                return fallback
        return {
            **_snapshot(career, {"id", "name", "type", "description", "category", "max_stage", "requirements", "special_abilities", "worldview_rules", "source"}),
            "stages": parse(career.stages, []),
            "attribute_bonuses": parse(career.attribute_bonuses, None),
        }

    async def _get_relationship_types(self, _: dict[str, Any]) -> dict[str, Any]:
        rows = (await self.db.execute(
            select(RelationshipType)
            .where((RelationshipType.project_id == self.project.id) | (RelationshipType.project_id.is_(None)))
            .order_by(RelationshipType.id)
        )).scalars().all()
        return {"items": [_snapshot(row, {"id", "name", "category", "reverse_name", "intimacy_range", "description"}) for row in rows]}

    async def _get_relationship_graph(self, _: dict[str, Any]) -> dict[str, Any]:
        chars = (await self.db.execute(select(Character).where(Character.project_id == self.project.id))).scalars().all()
        relationships = (await self.db.execute(select(CharacterRelationship).where(CharacterRelationship.project_id == self.project.id))).scalars().all()
        links = []
        for row in relationships:
            names = await relationship_display_names(self.db, row)
            links.append({
                "id": row.id,
                "source": row.character_from_id,
                "target": row.character_to_id,
                "relationship": "、".join(names) or row.relationship_name or "未知关系",
                "relationship_names": names,
                "intimacy": row.intimacy_level,
                "status": row.status,
            })
        return {
            "nodes": [{"id": row.id, "name": row.name, "type": "organization" if row.is_organization else "character", "role_type": row.role_type} for row in chars],
            "links": links,
        }

    async def _get_foreshadow_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return (await self._find_foreshadow(arguments)).to_dict()

    async def _get_foreshadow_stats(self, _: dict[str, Any]) -> dict[str, Any]:
        rows = (await self.db.execute(select(Foreshadow).where(Foreshadow.project_id == self.project.id))).scalars().all()
        status_counts = {status: 0 for status in ("pending", "planted", "resolved", "partially_resolved", "abandoned")}
        for row in rows:
            status_counts[row.status] = status_counts.get(row.status, 0) + 1
        current_chapter = max((row.chapter_number for row in (await self.db.execute(select(Chapter).where(Chapter.project_id == self.project.id))).scalars()), default=0)
        return {"total": len(rows), **status_counts, "long_term_count": sum(bool(row.is_long_term) for row in rows), "overdue_count": sum(row.get_urgency_level(current_chapter) == 3 for row in rows)}

    async def _get_foreshadow_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        chapter_number = int(arguments["chapter_number"])
        rows = (await self.db.execute(select(Foreshadow).where(Foreshadow.project_id == self.project.id, Foreshadow.include_in_context.is_(True)))).scalars().all()
        items = []
        for row in rows:
            urgency = row.get_urgency_level(chapter_number)
            if row.plant_chapter_number == chapter_number or urgency > 0 or (row.target_resolve_chapter_number and row.target_resolve_chapter_number == chapter_number):
                items.append({**row.to_dict(), "calculated_urgency": urgency})
        return {"chapter_number": chapter_number, "items": items, "context_text": "\n".join(row["title"] + "：" + row["content"] for row in items)}

    async def _check_project_consistency(self, _: dict[str, Any]) -> dict[str, Any]:
        issues: list[dict[str, Any]] = []
        chapters = (await self.db.execute(select(Chapter).where(Chapter.project_id == self.project.id))).scalars().all()
        outlines = (await self.db.execute(select(Outline).where(Outline.project_id == self.project.id))).scalars().all()
        if self.project.outline_mode == "one-to-one":
            outline_by_order = {row.order_index: row for row in outlines}
            for chapter in chapters:
                outline = outline_by_order.get(chapter.chapter_number)
                if not outline:
                    issues.append({"type": "missing_outline", "chapter_id": chapter.id, "chapter_number": chapter.chapter_number})
                elif outline.title != chapter.title or outline.content != chapter.summary:
                    issues.append({"type": "outline_chapter_mismatch", "chapter_id": chapter.id, "outline_id": outline.id, "chapter_number": chapter.chapter_number, "chapter_title": chapter.title, "outline_title": outline.title})
        calculated_words = sum(row.word_count or 0 for row in chapters)
        if calculated_words != (self.project.current_words or 0):
            issues.append({"type": "project_word_count_mismatch", "stored": self.project.current_words or 0, "calculated": calculated_words})
        return {"consistent": not issues, "issue_count": len(issues), "issues": issues}

    async def _find_character(self, arguments: dict[str, Any]) -> Character:
        return await find_character(self.db, self.project.id, arguments)

    async def _find_organization(self, arguments: dict[str, Any]) -> tuple[Organization, Character]:
        return await find_organization(self.db, self.project.id, arguments)

    async def _find_career(self, arguments: dict[str, Any]) -> Career:
        return await find_career(self.db, self.project.id, arguments)

    async def _find_foreshadow(self, arguments: dict[str, Any]) -> Foreshadow:
        return await find_foreshadow(self.db, self.project.id, arguments)

    async def _find_outline(self, outline_id: str | None) -> Outline:
        outline_id = clean_identifier(outline_id)
        if not outline_id:
            raise ValueError("必须提供 outline_id")
        row = (await self.db.execute(select(Outline).where(
            Outline.id == outline_id,
            Outline.project_id == self.project.id,
        ))).scalar_one_or_none()
        if not row:
            raise ValueError("当前项目中未找到大纲")
        return row

    async def _find_chapter(self, arguments: dict[str, Any]) -> Chapter:
        return await find_chapter(self.db, self.project.id, arguments)

    async def _find_relationship(self, relationship_id: str | None) -> CharacterRelationship:
        relationship_id = clean_identifier(relationship_id)
        if not relationship_id:
            raise ValueError("必须提供 relationship_id")
        row = (await self.db.execute(select(CharacterRelationship).where(
            CharacterRelationship.id == relationship_id,
            CharacterRelationship.project_id == self.project.id,
        ))).scalar_one_or_none()
        if not row:
            raise ValueError("当前项目中未找到角色关系")
        return row

    async def _find_member(self, member_id: str | None) -> OrganizationMember:
        member_id = clean_identifier(member_id)
        if not member_id:
            raise ValueError("必须提供 member_id")
        row = (await self.db.execute(
            select(OrganizationMember)
            .join(Organization, OrganizationMember.organization_id == Organization.id)
            .where(OrganizationMember.id == member_id, Organization.project_id == self.project.id)
        )).scalar_one_or_none()
        if not row:
            raise ValueError("当前项目中未找到组织成员")
        return row

    @staticmethod
    def _data(arguments: dict[str, Any]) -> dict[str, Any]:
        data = arguments.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError("data 必须是对象")
        return data

    @staticmethod
    def _fields(data: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
        fields = {key: value for key, value in data.items() if key in allowed}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"包含不支持的字段：{', '.join(sorted(unknown))}")
        return fields

    # --- 大纲管理 ---

    async def _manage_outline_preview_create(self, arguments: dict[str, Any]):
        title = str(arguments.get("title") or "").strip()
        content = str(arguments.get("content") or "").strip()
        order_index = arguments.get("order_index")
        if not title or not content or not isinstance(order_index, int) or order_index < 1:
            raise ValueError("创建大纲需要 title、content 和正整数 order_index")
        exists = (await self.db.execute(select(Outline.id).where(
            Outline.project_id == self.project.id,
            Outline.order_index == order_index,
        ))).scalar_one_or_none()
        if exists:
            raise ValueError(f"第 {order_index} 条大纲已存在")
        metadata = normalize_outline_metadata(arguments)
        after = {"title": title, "content": content, "order_index": order_index, **metadata}
        return {}, after, f"创建第{order_index}条大纲《{title}》"

    async def _manage_outline_create(self, arguments: dict[str, Any]):
        title = str(arguments["title"]).strip()
        content = str(arguments["content"]).strip()
        order_index = int(arguments["order_index"])
        structure = json.dumps(
            {
                "title": title,
                "summary": content,
                "content": content,
                **normalize_outline_metadata(arguments),
            },
            ensure_ascii=False,
        )
        row = Outline(project_id=self.project.id, title=title, content=content, order_index=order_index, structure=structure)
        self.db.add(row)
        await self.db.flush()
        if self.project.outline_mode == "one-to-one":
            self.db.add(Chapter(
                project_id=self.project.id,
                outline_id=row.id,
                chapter_number=order_index,
                title=title,
                summary=content,
                content="",
                word_count=0,
                status="pending",
                sub_index=1,
            ))
        return row.id, _snapshot(row, {"id", "title", "content", "order_index"}), f"已创建第{order_index}条大纲《{title}》"

    async def _manage_outline_preview_delete(self, arguments: dict[str, Any]):
        row = await self._find_outline(arguments.get("outline_id"))
        before = _snapshot(row, {"id", "title", "content", "order_index"})
        chapter_query = select(Chapter).where(Chapter.project_id == self.project.id)
        if self.project.outline_mode == "one-to-one":
            chapter_query = chapter_query.where(Chapter.chapter_number == row.order_index)
        else:
            chapter_query = chapter_query.where(Chapter.outline_id == row.id)
        chapters = (await self.db.execute(chapter_query)).scalars().all()
        before["affected_chapters"] = len(chapters)
        before["affected_words"] = sum(chapter.word_count or 0 for chapter in chapters)
        return before, {}, f"删除第{row.order_index}条大纲《{row.title}》"

    async def _manage_outline_delete(self, arguments: dict[str, Any]):
        row = await self._find_outline(arguments.get("outline_id"))
        entity_id, deleted_order = row.id, row.order_index
        label = f"第{deleted_order}条大纲《{row.title}》"
        chapter_query = select(Chapter).where(Chapter.project_id == self.project.id)
        if self.project.outline_mode == "one-to-one":
            chapter_query = chapter_query.where(Chapter.chapter_number == deleted_order)
        else:
            chapter_query = chapter_query.where(Chapter.outline_id == row.id)
        chapters = (await self.db.execute(chapter_query)).scalars().all()
        deleted_words = sum(chapter.word_count or 0 for chapter in chapters)
        await delete_chapter_children(self.db, [chapter.id for chapter in chapters])
        for chapter in chapters:
            try:
                from app.services.memory_service import memory_service
                await memory_service.delete_chapter_memories(
                    user_id=self.project.user_id,
                    project_id=self.project.id,
                    chapter_id=chapter.id,
                )
            except Exception:
                pass
            await self.db.delete(chapter)
        self.project.current_words = max(0, (self.project.current_words or 0) - deleted_words)
        await self.db.delete(row)
        subsequent_outlines = (await self.db.execute(select(Outline).where(
            Outline.project_id == self.project.id,
            Outline.order_index > deleted_order,
        ))).scalars().all()
        for outline in subsequent_outlines:
            outline.order_index -= 1
        if self.project.outline_mode == "one-to-one":
            subsequent_chapters = (await self.db.execute(select(Chapter).where(
                Chapter.project_id == self.project.id,
                Chapter.chapter_number > deleted_order,
            ))).scalars().all()
            for chapter in subsequent_chapters:
                chapter.chapter_number -= 1
        return entity_id, {}, f"已删除{label}"

    async def _manage_outline_preview_reorder(self, arguments: dict[str, Any]):
        ordered_ids = arguments.get("ordered_ids") or []
        if not isinstance(ordered_ids, list) or not ordered_ids or len(set(ordered_ids)) != len(ordered_ids):
            raise ValueError("ordered_ids 必须是无重复的大纲ID列表")
        rows = (await self.db.execute(select(Outline).where(Outline.project_id == self.project.id))).scalars().all()
        by_id = {row.id: row for row in rows}
        if set(ordered_ids) != set(by_id):
            raise ValueError("ordered_ids 必须完整包含当前项目的全部大纲ID")
        before = {row.id: row.order_index for row in rows}
        after = {outline_id: index for index, outline_id in enumerate(ordered_ids, 1)}
        return before, after, "重新排序全部大纲"

    async def _manage_outline_reorder(self, arguments: dict[str, Any]):
        ordered_ids = list(arguments["ordered_ids"])
        rows = (await self.db.execute(select(Outline).where(Outline.project_id == self.project.id))).scalars().all()
        by_id = {row.id: row for row in rows}
        chapters_by_outline: dict[str, Chapter] = {}
        if self.project.outline_mode == "one-to-one":
            chapters = (await self.db.execute(select(Chapter).where(
                Chapter.project_id == self.project.id
            ))).scalars().all()
            old_order_to_id = {row.order_index: row.id for row in rows}
            chapters_by_outline = {
                chapter.outline_id or old_order_to_id.get(chapter.chapter_number): chapter
                for chapter in chapters
                if chapter.outline_id or old_order_to_id.get(chapter.chapter_number)
            }
        for index, outline_id in enumerate(ordered_ids, 1):
            by_id[outline_id].order_index = index
            chapter = chapters_by_outline.get(outline_id)
            if chapter:
                chapter.chapter_number = index
        return None, {outline_id: index for index, outline_id in enumerate(ordered_ids, 1)}, "已重新排序大纲"

    # --- 角色管理 ---

    async def _manage_character_preview_create(self, arguments: dict[str, Any]):
        data = self._fields(
            normalize_data_aliases("manage_character", self._data(arguments)),
            self.CHARACTER_FIELDS | self.ORGANIZATION_FIELDS,
        )
        self._validate_character_fields(data)
        # 组织不设 personality（issue #210/#214）：agent 创建车道同样剔除，
        # 判定口径与同函数下方的组织字段检查一致（truthy）。
        drop_org_personality_field(data, bool(data.get("is_organization")))
        organization_fields = {key: data[key] for key in data if key in self.ORGANIZATION_FIELDS}
        if organization_fields and not data.get("is_organization"):
            raise ValueError("普通角色不能设置组织专属字段")
        await self._validate_organization_fields(organization_fields)
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("创建角色需要 name")
        return {}, data, f"创建{'组织' if data.get('is_organization') else '角色'}《{name}》"

    async def _manage_character_create(self, arguments: dict[str, Any]):
        data = self._fields(
            normalize_data_aliases("manage_character", self._data(arguments)),
            self.CHARACTER_FIELDS | self.ORGANIZATION_FIELDS,
        )
        self._validate_character_fields(data)
        org_data = {key: data.pop(key) for key in list(data) if key in self.ORGANIZATION_FIELDS}
        await self._validate_organization_fields(org_data)
        data["name"] = str(data.get("name") or "").strip()
        # 组织不设 personality（issue #210/#214）：创建车道同样剔除；放这里是因为
        # is_organization 只能在构造前判定，与 row.is_organization 同源同值。
        drop_org_personality_field(data, bool(data.get("is_organization")))
        row = Character(project_id=self.project.id, **data)
        self.db.add(row)
        await self.db.flush()
        if row.is_organization:
            self.db.add(Organization(project_id=self.project.id, character_id=row.id, **org_data))
        return row.id, _snapshot(row, self.CHARACTER_FIELDS | {"id"}), f"已创建{'组织' if row.is_organization else '角色'}《{row.name}》"

    @staticmethod
    def _validate_character_fields(fields: dict[str, Any]) -> None:
        if "status" in fields and fields["status"] not in {
            "active", "deceased", "missing", "retired", "destroyed"
        }:
            raise ValueError("status 不是支持的角色状态")
        for key in ("status_changed_chapter", "state_updated_chapter"):
            value = fields.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise ValueError(f"{key} 必须是正整数或 null")

    async def _manage_character_preview_delete(self, arguments: dict[str, Any]):
        row = await self._find_character(arguments)
        before = _snapshot(row, self.CHARACTER_FIELDS | {"id"})
        return before, {}, f"删除{'组织' if row.is_organization else '角色'}《{row.name}》"

    async def _manage_character_delete(self, arguments: dict[str, Any]):
        row = await self._find_character(arguments)
        entity_id, label = row.id, f"{'组织' if row.is_organization else '角色'}《{row.name}》"
        await self.db.execute(
            delete(CharacterCareer).where(CharacterCareer.character_id == row.id)
        )
        relationship_ids = (
            await self.db.execute(
                select(CharacterRelationship.id).where(
                    or_(
                        CharacterRelationship.character_from_id == row.id,
                        CharacterRelationship.character_to_id == row.id,
                    )
                )
            )
        ).scalars().all()
        await delete_relationship_links(self.db, relationship_ids)
        if relationship_ids:
            await self.db.execute(
                delete(CharacterRelationship).where(CharacterRelationship.id.in_(relationship_ids))
            )
        # 角色拥有的组织与成员关系；CASCADE 在 SQLite 上不生效
        await delete_character_owned_organizations(self.db, [row.id])
        await self.db.delete(row)
        return entity_id, {}, f"已删除{label}"

    # --- 章节管理 ---

    async def _manage_chapter_preview_create(self, arguments: dict[str, Any]):
        data = self._data(arguments)
        chapter_number = data.get("chapter_number", arguments.get("chapter_number"))
        title = str(data.get("title") or "").strip()
        if not isinstance(chapter_number, int) or chapter_number < 1 or not title:
            raise ValueError("创建章节需要 chapter_number 和 title")
        exists = (await self.db.execute(select(Chapter.id).where(Chapter.project_id == self.project.id, Chapter.chapter_number == chapter_number))).scalar_one_or_none()
        if exists:
            raise ValueError(f"第 {chapter_number} 章已存在")
        allowed = {"chapter_number", "title", "content", "summary", "status", "outline_id", "sub_index", "expansion_plan"}
        after = self._fields({**data, "chapter_number": chapter_number, "title": title}, allowed)
        if after.get("outline_id"):
            await self._find_outline(after["outline_id"])
        return {}, after, f"创建第{chapter_number}章《{title}》"

    async def _manage_chapter_create(self, arguments: dict[str, Any]):
        data = self._data(arguments)
        data["chapter_number"] = data.get("chapter_number", arguments.get("chapter_number"))
        allowed = {"chapter_number", "title", "content", "summary", "status", "outline_id", "sub_index", "expansion_plan"}
        fields = self._fields(data, allowed)
        if fields.get("outline_id"):
            await self._find_outline(fields["outline_id"])
        if isinstance(fields.get("expansion_plan"), (dict, list)):
            fields["expansion_plan"] = json.dumps(fields["expansion_plan"], ensure_ascii=False)
        fields["word_count"] = len(fields.get("content") or "")
        row = Chapter(project_id=self.project.id, **fields)
        self.db.add(row)
        self.project.current_words = (self.project.current_words or 0) + fields["word_count"]
        await self.db.flush()
        return row.id, _snapshot(row, {"id", "chapter_number", "title", "summary", "status", "word_count"}), f"已创建第{row.chapter_number}章《{row.title}》"

    async def _manage_chapter_preview_delete(self, arguments: dict[str, Any]):
        row = await self._find_chapter(arguments)
        before = _snapshot(row, {"id", "chapter_number", "title", "summary", "status", "word_count"})
        return before, {}, f"删除第{row.chapter_number}章《{row.title}》"

    async def _manage_chapter_delete(self, arguments: dict[str, Any]):
        row = await self._find_chapter(arguments)
        entity_id, label = row.id, f"第{row.chapter_number}章《{row.title}》"
        self.project.current_words = max(0, (self.project.current_words or 0) - (row.word_count or 0))
        try:
            from app.services.memory_service import memory_service
            await memory_service.delete_chapter_memories(
                user_id=self.project.user_id,
                project_id=self.project.id,
                chapter_id=row.id,
            )
        except Exception:
            pass
        await delete_chapter_children(self.db, [row.id])
        await self.db.delete(row)
        return entity_id, {}, f"已删除{label}"

    async def _manage_chapter_preview_update_content(self, arguments: dict[str, Any]):
        row = await self._find_chapter(arguments)
        data = self._data(arguments)
        unknown = set(data) - {"content", "status"}
        if unknown:
            raise ValueError(f"包含不支持的字段：{', '.join(sorted(unknown))}")
        if "content" not in data or not isinstance(data["content"], str):
            raise ValueError("update_content 需要 data.content")
        if data.get("status", row.status) not in {"draft", "pending", "writing", "completed"}:
            raise ValueError("status 不是支持的章节状态")
        before = {"content": row.content or "", "word_count": row.word_count or 0, "status": row.status}
        after = {"content": data["content"], "word_count": len(data["content"]), "status": data.get("status", row.status)}
        return before, after, f"更新第{row.chapter_number}章《{row.title}》正文"

    async def _manage_chapter_update_content(self, arguments: dict[str, Any]):
        row = await self._find_chapter(arguments)
        data = self._data(arguments)
        old_count = row.word_count or 0
        row.content = data["content"]
        row.word_count = len(row.content or "")
        if "status" in data:
            row.status = data["status"]
        self.project.current_words = max(0, (self.project.current_words or 0) - old_count + row.word_count)
        return row.id, {"word_count": row.word_count, "status": row.status}, f"已更新第{row.chapter_number}章《{row.title}》正文"

    async def _manage_chapter_preview_update_plan(self, arguments: dict[str, Any]):
        row = await self._find_chapter(arguments)
        data = self._data(arguments)
        plan = data.get("expansion_plan", data)
        stored_plan = to_storage_plan(plan) if isinstance(plan, dict) else plan
        # 摘要与写入端同源：plot_summary / data.summary 都落到章节摘要列
        summary = self._plan_summary(plan, data) or row.summary
        before = {"summary": row.summary, "expansion_plan": self._parse_json(row.expansion_plan, {})}
        after = {"summary": summary, "expansion_plan": stored_plan}
        return before, after, f"更新第{row.chapter_number}章《{row.title}》规划"

    async def _manage_chapter_update_plan(self, arguments: dict[str, Any]):
        row = await self._find_chapter(arguments)
        data = self._data(arguments)
        plan = data.get("expansion_plan", data)
        # 摘要以章节摘要列为唯一事实源：plot_summary / data.summary 都写进该列
        summary = self._plan_summary(plan, data)
        if summary:
            row.summary = summary
        # 写入前统一规划键名（plot_summary 不再落进 expansion_plan）
        stored_plan = to_storage_plan(plan) if isinstance(plan, dict) else plan
        row.expansion_plan = json.dumps(stored_plan, ensure_ascii=False)
        return row.id, {"summary": row.summary, "expansion_plan": stored_plan}, f"已更新第{row.chapter_number}章《{row.title}》规划"

    @staticmethod
    def _plan_summary(plan: Any, data: dict[str, Any]) -> str:
        """取规划摘要文本：expansion_plan.plot_summary 优先，其次 data.summary。"""
        if isinstance(plan, dict):
            text = str(plan.get("plot_summary") or "").strip()
            if text:
                return text
        return str(data.get("summary") or "").strip()

    # --- 关系管理 ---

    async def _manage_relationship_preview_create(self, arguments: dict[str, Any]):
        data = self._fields(self._data(arguments), self.RELATIONSHIP_FIELDS | {"character_from_id", "character_to_id"})
        await self._validate_relationship_characters(data)
        self._validate_relationship_fields(data)
        return {}, data, "创建角色关系"

    async def _manage_relationship_create(self, arguments: dict[str, Any]):
        data = self._fields(self._data(arguments), self.RELATIONSHIP_FIELDS | {"character_from_id", "character_to_id"})
        await self._validate_relationship_characters(data)
        self._validate_relationship_fields(data)
        type_ids = data.pop("relationship_type_ids", None) or []
        type_names = data.pop("relationship_type_names", None) or []
        row = CharacterRelationship(project_id=self.project.id, source="manual", **data)
        self.db.add(row)
        await self.db.flush()
        if type_names:
            type_ids.extend(await resolve_relationship_type_ids(self.db, self.project.id, type_names, source="manual"))
        if type_ids or row.relationship_type_id:
            if row.relationship_type_id and row.relationship_type_id not in type_ids:
                type_ids.insert(0, row.relationship_type_id)
            await sync_relationship_links(self.db, row, type_ids)
        return row.id, _snapshot(row, self.RELATIONSHIP_FIELDS | {"id", "character_from_id", "character_to_id"}), "已创建角色关系"

    async def _manage_relationship_preview_update(self, arguments: dict[str, Any]):
        row = await self._find_relationship(arguments.get("relationship_id"))
        fields = self._fields(self._data(arguments), self.RELATIONSHIP_FIELDS)
        self._validate_relationship_fields(fields)
        return _snapshot(row, set(fields)), fields, f"更新关系 {row.id[:8]}"

    async def _manage_relationship_update(self, arguments: dict[str, Any]):
        row = await self._find_relationship(arguments.get("relationship_id"))
        fields = self._fields(self._data(arguments), self.RELATIONSHIP_FIELDS)
        self._validate_relationship_fields(fields)
        type_ids = fields.pop("relationship_type_ids", None)
        type_names = fields.pop("relationship_type_names", None)
        for key, value in fields.items(): setattr(row, key, value)
        if type_ids is not None or type_names is not None:
            merged_ids = list(type_ids or [])
            if type_names:
                merged_ids.extend(await resolve_relationship_type_ids(self.db, self.project.id, type_names, source="manual"))
            await sync_relationship_links(self.db, row, merged_ids)
        return row.id, _snapshot(row, set(fields)), "已更新角色关系"

    async def _manage_relationship_preview_delete(self, arguments: dict[str, Any]):
        row = await self._find_relationship(arguments.get("relationship_id"))
        before = _snapshot(row, self.RELATIONSHIP_FIELDS | {"id", "character_from_id", "character_to_id"})
        return before, {}, f"删除关系 {row.id[:8]}"

    async def _manage_relationship_delete(self, arguments: dict[str, Any]):
        row = await self._find_relationship(arguments.get("relationship_id"))
        entity_id = row.id
        await delete_relationship_links(self.db, [row.id])
        await self.db.delete(row)
        return entity_id, {}, "已删除角色关系"

    async def _validate_relationship_characters(self, data: dict[str, Any]) -> None:
        from_id, to_id = data.get("character_from_id"), data.get("character_to_id")
        if not from_id or not to_id or from_id == to_id:
            raise ValueError("关系双方必须是两个不同的角色ID")
        count = (await self.db.execute(select(func.count(Character.id)).where(Character.project_id == self.project.id, Character.id.in_([from_id, to_id])))).scalar_one()
        if count != 2:
            raise ValueError("关系双方必须属于当前项目")

    @staticmethod
    def _validate_relationship_fields(data: dict[str, Any]) -> None:
        intimacy = data.get("intimacy_level")
        if intimacy is not None and (
            isinstance(intimacy, bool)
            or not isinstance(intimacy, int)
            or not -100 <= intimacy <= 100
        ):
            raise ValueError("intimacy_level 必须是 -100 到 100 的整数")
        if "status" in data and data["status"] not in {"active", "broken", "past", "complicated"}:
            raise ValueError("status 不是支持的关系状态")

    # --- 组织管理 ---

    async def _manage_organization_preview_create(self, arguments: dict[str, Any]):
        data = self._data(arguments)
        character = await self._find_character({"character_id": data.get("character_id")})
        if not character.is_organization:
            raise ValueError("关联角色不是组织记录")
        exists = (await self.db.execute(select(Organization.id).where(Organization.character_id == character.id))).scalar_one_or_none()
        if exists:
            raise ValueError("该组织已存在结构化详情")
        fields = self._fields({key: value for key, value in data.items() if key != "character_id"}, self.ORGANIZATION_FIELDS)
        await self._validate_organization_fields(fields)
        return {}, {"character_id": character.id, **fields}, f"创建组织详情《{character.name}》"

    async def _manage_organization_create(self, arguments: dict[str, Any]):
        data = self._data(arguments)
        character = await self._find_character({"character_id": data.get("character_id")})
        fields = self._fields({key: value for key, value in data.items() if key != "character_id"}, self.ORGANIZATION_FIELDS)
        await self._validate_organization_fields(fields)
        row = Organization(project_id=self.project.id, character_id=character.id, **fields)
        self.db.add(row)
        await self.db.flush()
        return row.id, _snapshot(row, self.ORGANIZATION_FIELDS | {"id", "character_id"}), f"已创建组织详情《{character.name}》"

    async def _manage_organization_preview_update(self, arguments: dict[str, Any]):
        row, char = await self._find_organization(arguments)
        fields = self._fields(self._data(arguments), self.ORGANIZATION_FIELDS)
        await self._validate_organization_fields(fields, current_id=row.id)
        return _snapshot(row, set(fields)), fields, f"更新组织《{char.name}》"

    async def _manage_organization_update(self, arguments: dict[str, Any]):
        row, char = await self._find_organization(arguments)
        fields = self._fields(self._data(arguments), self.ORGANIZATION_FIELDS)
        await self._validate_organization_fields(fields, current_id=row.id)
        for key, value in fields.items(): setattr(row, key, value)
        return row.id, _snapshot(row, set(fields)), f"已更新组织《{char.name}》"

    async def _validate_organization_fields(
        self,
        fields: dict[str, Any],
        current_id: str | None = None,
    ) -> None:
        parent_id = fields.get("parent_org_id")
        if parent_id:
            if parent_id == current_id:
                raise ValueError("组织不能将自己设为父组织")
            parent = (await self.db.execute(select(Organization.id).where(
                Organization.id == parent_id,
                Organization.project_id == self.project.id,
            ))).scalar_one_or_none()
            if not parent:
                raise ValueError("父组织必须属于当前项目")
        power = fields.get("power_level")
        if power is not None and (
            isinstance(power, bool)
            or not isinstance(power, int)
            or not 0 <= power <= 100
        ):
            raise ValueError("power_level 必须是 0 到 100 的整数")

    async def _manage_organization_preview_delete(self, arguments: dict[str, Any]):
        row, char = await self._find_organization(arguments)
        before = self._organization_data(row, char)
        return before, {}, f"删除组织详情《{char.name}》"

    async def _manage_organization_delete(self, arguments: dict[str, Any]):
        row, char = await self._find_organization(arguments)
        entity_id, name = row.id, char.name
        # 先清理成员并断开子组织的 parent_org_id（CASCADE/SET NULL 在 SQLite 上不生效）
        await delete_organization_children(self.db, [row.id])
        await self.db.delete(row)
        return entity_id, {}, f"已删除组织详情《{name}》"

    async def _manage_organization_preview_add_member(self, arguments: dict[str, Any]):
        org, org_char = await self._find_organization(arguments)
        data = self._data(arguments)
        if "members" in data:
            resolved = await self._resolve_add_member_batch(org, arguments, data)
            members = [
                {"character_id": character.id, "character_name": character.name, **fields}
                for character, fields in resolved
            ]
            return {}, {"members": members, "count": len(members)}, (
                f"向组织《{org_char.name}》添加成员 {len(members)} 人"
            )
        character = await self._find_character(self._member_character_selector(arguments, data))
        exists = (await self.db.execute(select(OrganizationMember.id).where(OrganizationMember.organization_id == org.id, OrganizationMember.character_id == character.id))).scalar_one_or_none()
        if exists:
            raise ValueError("该角色已经是组织成员")
        fields = self._member_fields(data)
        self._validate_member_fields(fields)
        return {}, {"character_id": character.id, "character_name": character.name, **fields}, f"向组织《{org_char.name}》添加成员《{character.name}》"

    async def _manage_organization_add_member(self, arguments: dict[str, Any]):
        org, org_char = await self._find_organization(arguments)
        data = self._data(arguments)
        if "members" in data:
            # 全量解析 + 校验都在这行之内完成，之后才开始写行：任何一条失败都不写。
            resolved = await self._resolve_add_member_batch(org, arguments, data)
            members = []
            for character, fields in resolved:
                self.db.add(OrganizationMember(
                    organization_id=org.id, character_id=character.id,
                    source="manual", **fields,
                ))
                members.append({
                    "character_id": character.id, "character_name": character.name, **fields,
                })
            org.member_count = (org.member_count or 0) + len(members)
            await self.db.flush()
            # 批量没有「唯一新增行」可当标识：用组织 ID。它与 preview 的 entity_id
            # 同源（extended.preview 从 arguments.organization_id 取值），执行期
            # 也没有跨步引用这里 entity_id 的消费方（runner 只把它转成字符串回填）。
            return org.id, {"members": members, "count": len(members)}, (
                f"已向组织《{org_char.name}》添加成员 {len(members)} 人"
            )
        character = await self._find_character(self._member_character_selector(arguments, data))
        fields = self._member_fields(data)
        self._validate_member_fields(fields)
        row = OrganizationMember(organization_id=org.id, character_id=character.id, source="manual", **fields)
        self.db.add(row)
        org.member_count = (org.member_count or 0) + 1
        await self.db.flush()
        return row.id, _snapshot(row, self.MEMBER_FIELDS | {"id", "character_id"}), f"已向组织《{org_char.name}》添加成员《{character.name}》"

    async def _resolve_add_member_batch(
        self,
        org: Organization,
        arguments: dict[str, Any],
        data: dict[str, Any],
    ) -> list[tuple[Character, dict[str, Any]]]:
        """批量 add_member：解析并校验 data.members 的每一项（preview/execute 共用）。

        只解析不写库：调用方拿到完整列表后才开始写行，因此「全部成功或一条都不写」
        由调用顺序保证（registry.execute 先跑 preview，正常路径执行期不会再失败）。
        """
        raw_members = data.get("members")
        if not isinstance(raw_members, list) or not raw_members:
            raise ValueError(
                "data.members 必须是非空数组，每项形如 "
                "{\"character_id\": \"<角色ID>\", \"position\": \"<职位>\"}"
            )
        single_selectors = [
            f"data.{key}" for key in ("character_id", "character_name")
            if str(data.get(key) or "").strip()
        ] + [
            key for key in ("character_id", "character_name", "member_id")
            if str(arguments.get(key) or "").strip()
        ]
        if single_selectors:
            raise ValueError(
                "add_member 的批量形状（data.members 数组）与单条角色选择器"
                f"（{', '.join(single_selectors)}）不能同时出现：二选一，"
                "批量请把角色全部写进 data.members，单条请只留一个角色选择器"
            )
        extra_keys = sorted(key for key in data if key != "members")
        if extra_keys:
            # 批量形状的 data 只有 members 一个键（字段都在元素内）；其余键静默忽略
            # 等于悄悄丢掉用户/模型的意图，宁可响亮失败（与 _fields 同判）。
            raise ValueError(
                f"批量 add_member 的 data 只支持 members，不支持：{', '.join(extra_keys)}"
            )
        resolved: list[tuple[Character, dict[str, Any]]] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_members, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"data.members 第 {index} 项必须是对象")
            selector = self._batch_member_selector(item, index)
            try:
                character = await self._find_character(selector)
            except ValueError as exc:
                raise ValueError(f"data.members 第 {index} 项：{exc}") from exc
            if character.id in seen:
                raise ValueError(
                    f"data.members 第 {index} 项与前面重复：同一角色不能在一次批量中添加两次"
                )
            seen.add(character.id)
            exists = (await self.db.execute(select(OrganizationMember.id).where(
                OrganizationMember.organization_id == org.id,
                OrganizationMember.character_id == character.id,
            ))).scalar_one_or_none()
            if exists:
                raise ValueError(f"data.members 第 {index} 项：该角色已经是组织成员")
            try:
                fields = self._member_fields(item)
            except ValueError as exc:
                raise ValueError(f"data.members 第 {index} 项：{exc}") from exc
            self._validate_member_fields(fields)
            resolved.append((character, fields))
        return resolved

    @staticmethod
    def _batch_member_selector(item: dict[str, Any], index: int) -> dict[str, Any]:
        """批量元素内只认 character_id / character_name（不回退 member_id 等键）。"""
        for key in ("character_id", "character_name"):
            value = clean_identifier(item.get(key))
            if value:
                return {key: value}
        raise ValueError(
            f"data.members 第 {index} 项缺少角色选择器：请给 character_id（角色 ID）"
            "或 character_name（角色名）"
        )

    @staticmethod
    def _member_character_selector(arguments: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """add_member 的角色选择器：按序回退，兼容真实失败形状（issue #160）。

        模型把「要加入的角色 ID」写进顶层 member_id、data 整个缺失；member_id 在
        add_member 上没有「成员关系 ID」语义（那是 update_member/remove_member 的键），
        因此作为最后回退不会产生歧义。
        """
        for key, source in (
            ("character_id", data),
            ("character_name", data),
            ("character_id", arguments),
            ("character_name", arguments),
            ("member_id", arguments),
        ):
            value = clean_identifier(source.get(key))
            if value:
                return {"character_id": value} if key == "member_id" else {key: value}
        raise ValueError(
            "添加组织成员需要 data.character_id（角色 ID），也可用顶层 character_id / character_name"
        )

    def _member_fields(self, data: dict[str, Any]) -> dict[str, Any]:
        """preview/execute 共用的成员字段集合，避免两处漂移。

        position 必填：静默补「成员」会把角色的真实职能（庄主/大弟子/宫主等）抹平。
        """
        # character_id/character_name 是角色选择器，不进 _fields（MEMBER_FIELDS 之外的键
        # 会被 _fields 当非法字段拒绝）。
        fields = self._fields(
            {key: value for key, value in data.items() if key not in {"character_id", "character_name"}},
            self.MEMBER_FIELDS,
        )
        if not str(fields.get("position") or "").strip():
            raise ValueError(
                "添加组织成员需要 data.position（职位，如「庄主」「大弟子」「宫主」），不能留空"
            )
        return fields

    async def _manage_organization_preview_update_member(self, arguments: dict[str, Any]):
        row = await self._find_member(arguments.get("member_id"))
        fields = self._fields(self._data(arguments), self.MEMBER_FIELDS)
        self._validate_member_fields(fields)
        return _snapshot(row, set(fields)), fields, f"更新组织成员 {row.id[:8]}"

    async def _manage_organization_update_member(self, arguments: dict[str, Any]):
        row = await self._find_member(arguments.get("member_id"))
        fields = self._fields(self._data(arguments), self.MEMBER_FIELDS)
        self._validate_member_fields(fields)
        for key, value in fields.items(): setattr(row, key, value)
        return row.id, _snapshot(row, set(fields)), "已更新组织成员"

    @staticmethod
    def _validate_member_fields(fields: dict[str, Any]) -> None:
        for key in ("loyalty", "contribution"):
            value = fields.get(key)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value <= 100
            ):
                raise ValueError(f"{key} 必须是 0 到 100 的整数")
        if "status" in fields and fields["status"] not in {"active", "retired", "expelled", "deceased"}:
            raise ValueError("status 不是支持的成员状态")

    async def _manage_organization_preview_remove_member(self, arguments: dict[str, Any]):
        row = await self._find_member(arguments.get("member_id"))
        before = _snapshot(row, self.MEMBER_FIELDS | {"id", "organization_id", "character_id"})
        return before, {}, f"移除组织成员 {row.id[:8]}"

    async def _manage_organization_remove_member(self, arguments: dict[str, Any]):
        row = await self._find_member(arguments.get("member_id"))
        org = (await self.db.execute(select(Organization).where(Organization.id == row.organization_id))).scalar_one()
        entity_id = row.id
        org.member_count = max(0, (org.member_count or 0) - 1)
        await self.db.delete(row)
        return entity_id, {}, "已移除组织成员"

    # --- 伏笔管理 ---

    async def _manage_foreshadow_preview_create(self, arguments: dict[str, Any]):
        fields = self._fields(
            normalize_data_aliases("manage_foreshadow", self._data(arguments)),
            self.FORESHADOW_FIELDS,
        )
        self._validate_foreshadow_fields(fields)
        if not str(fields.get("title") or "").strip() or not str(fields.get("content") or "").strip():
            raise ValueError("创建伏笔需要 title 和 content")
        return {}, fields, f"创建伏笔《{fields['title']}》"

    async def _manage_foreshadow_create(self, arguments: dict[str, Any]):
        fields = self._fields(
            normalize_data_aliases("manage_foreshadow", self._data(arguments)),
            self.FORESHADOW_FIELDS,
        )
        self._validate_foreshadow_fields(fields)
        row = Foreshadow(project_id=self.project.id, source_type="manual", **fields)
        self.db.add(row)
        await self.db.flush()
        return row.id, row.to_dict(), f"已创建伏笔《{row.title}》"

    async def _manage_foreshadow_preview_update(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        fields = self._fields(
            normalize_data_aliases("manage_foreshadow", self._data(arguments)),
            self.FORESHADOW_FIELDS,
        )
        self._validate_foreshadow_fields(fields)
        return _snapshot(row, set(fields)), fields, f"更新伏笔《{row.title}》"

    async def _manage_foreshadow_update(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        # 别名归一必须在 _fields 之前（issue #223）：提案期已归一的别名若运行期不归
        # 一，计划批准后会在 _fields 的未知字段守卫上失败。
        fields = self._fields(
            normalize_data_aliases("manage_foreshadow", self._data(arguments)),
            self.FORESHADOW_FIELDS,
        )
        self._validate_foreshadow_fields(fields)
        for key, value in fields.items(): setattr(row, key, value)
        return row.id, _snapshot(row, set(fields)), f"已更新伏笔《{row.title}》"

    @staticmethod
    def _validate_foreshadow_fields(fields: dict[str, Any]) -> None:
        if "status" in fields and fields["status"] not in {
            "pending", "planted", "resolved", "partially_resolved", "abandoned"
        }:
            raise ValueError("status 不是支持的伏笔状态")
        importance = fields.get("importance")
        if importance is not None and (
            isinstance(importance, bool)
            or not isinstance(importance, (int, float))
            or not 0 <= importance <= 1
        ):
            raise ValueError("importance 必须在 0 到 1 之间")
        for key in ("strength", "subtlety"):
            value = fields.get(key)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 1 <= value <= 10
            ):
                raise ValueError(f"{key} 必须是 1 到 10 的整数")

    async def _manage_foreshadow_preview_delete(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        return row.to_dict(), {}, f"删除伏笔《{row.title}》"

    async def _manage_foreshadow_delete(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        entity_id, title = row.id, row.title
        reason = str(self._data(arguments).get("reason") or "").strip()
        await self.db.delete(row)
        suffix = f"（原因：{reason}）" if reason else ""
        return entity_id, {}, f"已删除伏笔《{title}》{suffix}"

    async def _manage_foreshadow_preview_plant(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        data = self._data(arguments)
        chapter = await self._find_chapter({"chapter_id": data.get("chapter_id"), "chapter_number": data.get("chapter_number")})
        before = _snapshot(row, {"status", "plant_chapter_id", "plant_chapter_number", "hint_text"})
        after = {"status": "planted", "plant_chapter_id": chapter.id, "plant_chapter_number": chapter.chapter_number, "hint_text": data.get("hint_text", row.hint_text)}
        return before, after, f"在第{chapter.chapter_number}章埋入伏笔《{row.title}》"

    async def _manage_foreshadow_plant(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        data = self._data(arguments)
        chapter = await self._find_chapter({"chapter_id": data.get("chapter_id"), "chapter_number": data.get("chapter_number")})
        row.status, row.plant_chapter_id, row.plant_chapter_number = "planted", chapter.id, chapter.chapter_number
        row.hint_text, row.planted_at = data.get("hint_text", row.hint_text), datetime.now()
        return row.id, _snapshot(row, {"status", "plant_chapter_id", "plant_chapter_number", "hint_text"}), f"已在第{chapter.chapter_number}章埋入伏笔《{row.title}》"

    async def _manage_foreshadow_preview_resolve(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        data = self._data(arguments)
        chapter = await self._find_chapter({"chapter_id": data.get("chapter_id"), "chapter_number": data.get("chapter_number")})
        status = "partially_resolved" if data.get("is_partial") else "resolved"
        before = _snapshot(row, {"status", "actual_resolve_chapter_id", "actual_resolve_chapter_number", "resolution_text"})
        after = {"status": status, "actual_resolve_chapter_id": chapter.id, "actual_resolve_chapter_number": chapter.chapter_number, "resolution_text": data.get("resolution_text", row.resolution_text)}
        return before, after, f"在第{chapter.chapter_number}章回收伏笔《{row.title}》"

    async def _manage_foreshadow_resolve(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        data = self._data(arguments)
        chapter = await self._find_chapter({"chapter_id": data.get("chapter_id"), "chapter_number": data.get("chapter_number")})
        row.status = "partially_resolved" if data.get("is_partial") else "resolved"
        row.actual_resolve_chapter_id, row.actual_resolve_chapter_number = chapter.id, chapter.chapter_number
        row.resolution_text, row.resolved_at = data.get("resolution_text", row.resolution_text), datetime.now()
        return row.id, _snapshot(row, {"status", "actual_resolve_chapter_id", "actual_resolve_chapter_number", "resolution_text"}), f"已在第{chapter.chapter_number}章回收伏笔《{row.title}》"

    async def _manage_foreshadow_preview_abandon(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        before = _snapshot(row, {"status", "resolution_notes"})
        after = {"status": "abandoned", "resolution_notes": self._data(arguments).get("reason", row.resolution_notes)}
        return before, after, f"废弃伏笔《{row.title}》"

    async def _manage_foreshadow_abandon(self, arguments: dict[str, Any]):
        row = await self._find_foreshadow(arguments)
        row.status = "abandoned"
        row.resolution_notes = self._data(arguments).get("reason", row.resolution_notes)
        return row.id, _snapshot(row, {"status", "resolution_notes"}), f"已废弃伏笔《{row.title}》"

    # --- 职业管理 ---

    def _career_fields(self, data: dict[str, Any]) -> dict[str, Any]:
        fields = self._fields(data, self.CAREER_FIELDS)
        if "type" in fields and fields["type"] not in {"main", "sub"}:
            raise ValueError("职业 type 必须是 main 或 sub")
        if "stages" in fields:
            if not isinstance(fields["stages"], list) or not fields["stages"]:
                raise ValueError("stages 必须是非空列表")
            fields["stages"] = json.dumps(fields["stages"], ensure_ascii=False)
        if "attribute_bonuses" in fields:
            fields["attribute_bonuses"] = json.dumps(fields["attribute_bonuses"], ensure_ascii=False) if fields["attribute_bonuses"] is not None else None
        return fields

    async def _manage_career_preview_create(self, arguments: dict[str, Any]):
        raw = self._data(arguments)
        fields = self._career_fields(raw)
        if not str(fields.get("name") or "").strip() or fields.get("type") not in {"main", "sub"} or "stages" not in fields:
            raise ValueError("创建职业需要 name、type 和 stages")
        display = dict(raw)
        return {}, display, f"创建职业《{fields['name']}》"

    async def _manage_career_create(self, arguments: dict[str, Any]):
        fields = self._career_fields(self._data(arguments))
        row = Career(project_id=self.project.id, source="manual", **fields)
        self.db.add(row)
        await self.db.flush()
        return row.id, self._career_data(row), f"已创建职业《{row.name}》"

    async def _manage_career_preview_update(self, arguments: dict[str, Any]):
        row = await self._find_career(arguments)
        raw = self._data(arguments)
        fields = self._career_fields(raw)
        before = {key: self._parse_json(getattr(row, key), None) if key in {"stages", "attribute_bonuses"} else _value(getattr(row, key)) for key in fields}
        return before, raw, f"更新职业《{row.name}》"

    async def _manage_career_update(self, arguments: dict[str, Any]):
        row = await self._find_career(arguments)
        fields = self._career_fields(self._data(arguments))
        for key, value in fields.items(): setattr(row, key, value)
        return row.id, self._career_data(row), f"已更新职业《{row.name}》"

    async def _manage_career_preview_delete(self, arguments: dict[str, Any]):
        row = await self._find_career(arguments)
        usage_count = (await self.db.execute(select(func.count(CharacterCareer.id)).where(CharacterCareer.career_id == row.id))).scalar_one()
        if usage_count:
            raise ValueError(f"该职业仍被 {usage_count} 个角色使用，请先移除职业关联")
        return self._career_data(row), {}, f"删除职业《{row.name}》"

    async def _manage_career_delete(self, arguments: dict[str, Any]):
        row = await self._find_career(arguments)
        entity_id, name = row.id, row.name
        await self.db.delete(row)
        return entity_id, {}, f"已删除职业《{name}》"

    async def _prepare_character_career(self, arguments: dict[str, Any], expected_type: str | None = None) -> tuple[Character, Career, dict[str, Any]]:
        character = await self._find_character(arguments)
        career = await self._find_career(arguments)
        data = self._data(arguments)
        if expected_type and career.type != expected_type:
            raise ValueError(f"该职业不是 {expected_type} 类型")
        stage = int(data.get("current_stage", 1))
        if stage < 1 or stage > career.max_stage:
            raise ValueError(f"职业阶段必须在 1 到 {career.max_stage} 之间")
        progress = data.get("stage_progress", 0)
        if isinstance(progress, bool) or not isinstance(progress, int) or not 0 <= progress <= 100:
            raise ValueError("stage_progress 必须是 0 到 100 的整数")
        return character, career, data

    async def _manage_career_preview_set_main(self, arguments: dict[str, Any]):
        character, career, data = await self._prepare_character_career(arguments, "main")
        current = (await self.db.execute(select(CharacterCareer, Career).join(Career, CharacterCareer.career_id == Career.id).where(CharacterCareer.character_id == character.id, CharacterCareer.career_type == "main"))).one_or_none()
        before = {"career_id": current[0].career_id, "career_name": current[1].name, "current_stage": current[0].current_stage} if current else {}
        after = {"career_id": career.id, "career_name": career.name, "current_stage": int(data.get("current_stage", 1)), "started_at": data.get("started_at")}
        return before, after, f"设置角色《{character.name}》主职业为《{career.name}》"

    async def _manage_career_set_main(self, arguments: dict[str, Any]):
        character, career, data = await self._prepare_character_career(arguments, "main")
        current = (await self.db.execute(select(CharacterCareer).where(CharacterCareer.character_id == character.id, CharacterCareer.career_type == "main"))).scalar_one_or_none()
        if current:
            await self.db.delete(current)
            await self.db.flush()
        row = CharacterCareer(character_id=character.id, career_id=career.id, career_type="main", current_stage=int(data.get("current_stage", 1)), stage_progress=int(data.get("stage_progress", 0)), started_at=data.get("started_at"), reached_current_stage_at=data.get("started_at"), notes=data.get("notes"))
        self.db.add(row)
        character.main_career_id, character.main_career_stage = career.id, row.current_stage
        await self.db.flush()
        return row.id, {"character_id": character.id, "career_id": career.id, "current_stage": row.current_stage}, f"已设置角色《{character.name}》主职业为《{career.name}》"

    async def _manage_career_preview_add_sub(self, arguments: dict[str, Any]):
        character, career, data = await self._prepare_character_career(arguments, "sub")
        exists = (await self.db.execute(select(CharacterCareer.id).where(CharacterCareer.character_id == character.id, CharacterCareer.career_id == career.id))).scalar_one_or_none()
        if exists:
            raise ValueError("角色已经拥有该副职业")
        after = {"career_id": career.id, "career_name": career.name, "current_stage": int(data.get("current_stage", 1))}
        return {}, after, f"为角色《{character.name}》添加副职业《{career.name}》"

    async def _manage_career_add_sub(self, arguments: dict[str, Any]):
        character, career, data = await self._prepare_character_career(arguments, "sub")
        row = CharacterCareer(character_id=character.id, career_id=career.id, career_type="sub", current_stage=int(data.get("current_stage", 1)), stage_progress=int(data.get("stage_progress", 0)), started_at=data.get("started_at"), reached_current_stage_at=data.get("started_at"), notes=data.get("notes"))
        self.db.add(row)
        await self.db.flush()
        await self._sync_character_sub_careers(character)
        return row.id, {"character_id": character.id, "career_id": career.id, "current_stage": row.current_stage}, f"已为角色《{character.name}》添加副职业《{career.name}》"

    async def _find_character_career(self, arguments: dict[str, Any]) -> tuple[CharacterCareer, Character, Career]:
        character, career, _ = await self._prepare_character_career(arguments)
        row = (await self.db.execute(select(CharacterCareer).where(CharacterCareer.character_id == character.id, CharacterCareer.career_id == career.id))).scalar_one_or_none()
        if not row:
            raise ValueError("角色职业关联不存在")
        return row, character, career

    async def _manage_career_preview_update_stage(self, arguments: dict[str, Any]):
        row, character, career = await self._find_character_career(arguments)
        data = self._data(arguments)
        stage = int(data.get("current_stage", row.current_stage))
        if stage < 1 or stage > career.max_stage:
            raise ValueError(f"职业阶段必须在 1 到 {career.max_stage} 之间")
        before = _snapshot(row, {"current_stage", "stage_progress", "reached_current_stage_at", "notes"})
        after = {"current_stage": stage, "stage_progress": int(data.get("stage_progress", row.stage_progress or 0)), "reached_current_stage_at": data.get("reached_current_stage_at", row.reached_current_stage_at), "notes": data.get("notes", row.notes)}
        return before, after, f"更新角色《{character.name}》的职业《{career.name}》阶段"

    async def _manage_career_update_stage(self, arguments: dict[str, Any]):
        row, character, career = await self._find_character_career(arguments)
        data = self._data(arguments)
        row.current_stage = int(data.get("current_stage", row.current_stage))
        row.stage_progress = int(data.get("stage_progress", row.stage_progress or 0))
        row.reached_current_stage_at = data.get("reached_current_stage_at", row.reached_current_stage_at)
        row.notes = data.get("notes", row.notes)
        if row.career_type == "main":
            character.main_career_stage = row.current_stage
        else:
            await self._sync_character_sub_careers(character)
        return row.id, _snapshot(row, {"current_stage", "stage_progress", "reached_current_stage_at", "notes"}), f"已更新角色《{character.name}》的职业《{career.name}》阶段"

    async def _manage_career_preview_remove_sub(self, arguments: dict[str, Any]):
        row, character, career = await self._find_character_career(arguments)
        if row.career_type != "sub":
            raise ValueError("主职业不能移除，只能更换")
        return _snapshot(row, {"career_id", "current_stage", "stage_progress"}), {}, f"移除角色《{character.name}》副职业《{career.name}》"

    async def _manage_career_remove_sub(self, arguments: dict[str, Any]):
        row, character, career = await self._find_character_career(arguments)
        entity_id = row.id
        await self.db.delete(row)
        await self.db.flush()
        await self._sync_character_sub_careers(character)
        return entity_id, {}, f"已移除角色《{character.name}》副职业《{career.name}》"

    async def _sync_character_sub_careers(self, character: Character) -> None:
        rows = (await self.db.execute(select(CharacterCareer).where(CharacterCareer.character_id == character.id, CharacterCareer.career_type == "sub"))).scalars().all()
        character.sub_careers = json.dumps([{"career_id": row.career_id, "stage": row.current_stage} for row in rows], ensure_ascii=False)

    @staticmethod
    def _parse_json(value: str | None, fallback: Any) -> Any:
        try:
            return json.loads(value) if value else fallback
        except (json.JSONDecodeError, TypeError):
            return fallback


# 扁平参数归一化白名单（issue #94）：只并入各 handler 真正从 data 读取的字段，
# 与 handler 的 *_FIELDS 集合同源引用；顶层 selector（career_id/character_id 等）
# 不并入，manage_outline/update_outline 等本就以顶层参数为主的工具无需登记。
_NO_FLAT_DATA_FIELDS: frozenset[str] = frozenset()
FLAT_DATA_FIELDS: dict[str, frozenset[str]] = {
    "manage_character": frozenset(
        ProjectAgentExtendedTools.CHARACTER_FIELDS
        | ProjectAgentExtendedTools.ORGANIZATION_FIELDS
    ),
    "manage_chapter": frozenset({
        "chapter_number", "title", "content", "summary", "status",
        "outline_id", "sub_index", "expansion_plan",
    }),
    "manage_relationship": frozenset(
        ProjectAgentExtendedTools.RELATIONSHIP_FIELDS
        | {"character_from_id", "character_to_id"}
    ),
    "manage_organization": frozenset(
        ProjectAgentExtendedTools.ORGANIZATION_FIELDS
        | ProjectAgentExtendedTools.MEMBER_FIELDS
        | {"character_id", "character_name"}
    ),
    "manage_foreshadow": frozenset(
        ProjectAgentExtendedTools.FORESHADOW_FIELDS
        | {"chapter_id", "chapter_number", "is_partial", "reason"}
    ),
    "manage_career": frozenset(
        ProjectAgentExtendedTools.CAREER_FIELDS
        | {"current_stage", "stage_progress", "started_at",
           "reached_current_stage_at", "notes"}
    ),
}

# 严格动作的 data 字段集合（issue #112/#160）：这些动作在运行期走 _fields(data, *_FIELDS)，
# 集合外的键会报错；提案期必须同判，否则用户批准的计划会在执行中途失败。
# 集合与 handler 传入 _fields 的常量同源引用；未登记的工具/动作视为宽松（fail-open）。
STRICT_DATA_FIELDS: dict[str, dict[str, frozenset[str]]] = {
    "manage_character": {
        "create": frozenset(
            ProjectAgentExtendedTools.CHARACTER_FIELDS
            | ProjectAgentExtendedTools.ORGANIZATION_FIELDS
        ),
    },
    "manage_relationship": {
        "create": frozenset(
            ProjectAgentExtendedTools.RELATIONSHIP_FIELDS
            | {"character_from_id", "character_to_id"}
        ),
        "update": frozenset(ProjectAgentExtendedTools.RELATIONSHIP_FIELDS),
    },
    "manage_foreshadow": {
        "create": frozenset(ProjectAgentExtendedTools.FORESHADOW_FIELDS),
        "update": frozenset(ProjectAgentExtendedTools.FORESHADOW_FIELDS),
    },
    # create 的 handler 先按 character_id 找既有组织角色，data 再整体过 _fields，
    # 集合外的键（如 name）一律运行期报错（issue #160）。
    "manage_organization": {
        "create": frozenset(ProjectAgentExtendedTools.ORGANIZATION_FIELDS | {"character_id"}),
        "update": frozenset(ProjectAgentExtendedTools.ORGANIZATION_FIELDS),
        "add_member": frozenset(
            ProjectAgentExtendedTools.MEMBER_FIELDS
            | {"character_id", "character_name", "members"}
        ),
        "update_member": frozenset(ProjectAgentExtendedTools.MEMBER_FIELDS),
    },
    "manage_career": {
        "create": frozenset(ProjectAgentExtendedTools.CAREER_FIELDS),
        "update": frozenset(ProjectAgentExtendedTools.CAREER_FIELDS),
    },
}

# data 键别名（issue #160）：模型对「组织角色」一贯写 type/purpose（只读工具
# get_organization_detail 也这么输出），而写库字段是 organization_type/organization_purpose。
# 按工具登记，避免误伤 manage_career 的 type（main/sub 是合法字段）。
DATA_KEY_ALIASES: dict[str, dict[str, str]] = {
    "manage_character": {"type": "organization_type", "purpose": "organization_purpose"},
    # 伏笔章节号的语义别名（issue #223）：模型按语义写 plant_chapter / target_chapter，
    # 规范字段是 plant_chapter_number / target_resolve_chapter_number。
    # 不登记 resolve_chapter：它既可能指计划回收章节也可能指实际回收章节，
    # 归一到任一字段都会让另一语义悄悄写错。
    "manage_foreshadow": {
        "plant_chapter": "plant_chapter_number",
        "target_chapter": "target_resolve_chapter_number",
    },
}


def normalize_data_aliases(tool: str, data: dict[str, Any]) -> dict[str, Any]:
    """返回应用别名后的 data 副本；不改调用方对象，同名字段以规范键为准。"""
    aliases = DATA_KEY_ALIASES.get(tool)
    if not aliases or not isinstance(data, dict):
        return data
    normalized = dict(data)
    for alias, canonical in aliases.items():
        if alias in normalized:
            value = normalized.pop(alias)
            normalized.setdefault(canonical, value)
    return normalized
