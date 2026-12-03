"""项目智能体内部工具注册表与执行器。"""
from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any, Awaitable, Callable

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chapter import Chapter
from app.models.character import Character
from app.models.foreshadow import Foreshadow
from app.models.outline import Outline
from app.models.project import Project
from app.models.relationship import CharacterRelationship, Organization
from app.services.agent_plan_schema import (
    PLAN_TOOL_PARAMETERS,
    PROPOSE_PLAN_TOOL_DESCRIPTION,
    PROPOSE_PLAN_TOOL_NAME,
)
from app.services.relationship_service import relationship_display_names
from app.services.profile_facts import drop_org_personality_field
from app.services.project_agent_extended_tools import (
    EXTENDED_TOOL_SPECS,
    OUTLINE_METADATA_FIELDS,
    OUTLINE_METADATA_PROPERTIES,
    READ_TOOL_NAMES,
    WRITE_TOOL_NAMES,
    ProjectAgentExtendedTools,
    normalize_outline_metadata,
)
from app.services.project_agent_operational_tools import (
    OPERATIONAL_READ_TOOL_NAMES,
    OPERATIONAL_TOOL_SPECS,
    OPERATIONAL_WRITE_TOOL_NAMES,
    ProjectAgentOperationalTools,
)
from app.services.project_agent_selectors import (
    clean_identifier,
    find_chapter,
    find_character,
    find_outline,
    normalize_tool_arguments,
)


ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ProjectAgentTool:
    name: str
    description: str
    parameters: dict[str, Any]
    risk_level: int = 0
    resources: tuple[str, ...] = ()
    # PR-1：同一工具内不同 action 的风险不同（start_project_task 的分析/新增 vs 覆盖/重写）。
    # 只影响运行期判定，不进 as_model_tool()，因此不会改变发给模型的工具 schema。
    action_risk: dict[str, int] = field(default_factory=dict)

    @property
    def requires_confirmation(self) -> bool:
        return self.risk_level >= 2

    def as_model_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def action_risk_level(tool: ProjectAgentTool, arguments: dict[str, Any]) -> int:
    """action 级 risk：命中 action_risk 用之，否则回退工具级 risk_level。"""
    action = arguments.get("action")
    if tool.action_risk and isinstance(action, str):
        mapped = tool.action_risk.get(action)
        if mapped is not None:
            return int(mapped)
    return tool.risk_level


def _object_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _selector_schema(properties: dict[str, Any], *selectors: str) -> dict[str, Any]:
    schema = _object_schema(properties)
    schema["anyOf"] = [{"required": [selector]} for selector in selectors]
    return schema


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def normalize_tool_preview(
    preview: dict[str, Any] | None,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """移除旧预览中由未提供可选参数的 null 产生的伪修改。"""
    if not preview or not isinstance(preview.get("changes"), dict):
        return preview
    null_fields = {key for key, value in arguments.items() if value is None}
    if not null_fields:
        return preview
    changes = {
        key: value
        for key, value in preview["changes"].items()
        if key not in null_fields
    }
    return {**preview, "changes": changes}


class ProjectAgentToolRegistry:
    """工具执行上下文被固定绑定到当前用户已验证的项目。"""

    PROJECT_FIELDS = {
        "title", "description", "theme", "genre", "target_words", "status",
        "world_time_period", "world_location", "world_atmosphere", "world_rules",
        "chapter_count", "narrative_perspective", "character_count",
    }
    OUTLINE_FIELDS = {"title", "content"}
    # 大纲结构化元数据走 outline.structure（JSON 合并），不映射到 Outline 模型属性。
    OUTLINE_STRUCTURE_FIELDS = set(OUTLINE_METADATA_FIELDS)
    CHARACTER_FIELDS = {
        "name", "age", "gender", "role_type", "personality", "background",
        "appearance", "preferences", "status", "traits", "organization_type",
        "organization_purpose", "avatar_url", "status_changed_chapter",
        "current_state", "state_updated_chapter",
    }
    CHAPTER_FIELDS = {"title", "summary", "status"}
    COMPACT_FORESHADOW_FIELDS = (
        "id", "title", "status", "plant_chapter_number",
        "target_resolve_chapter_number", "actual_resolve_chapter_number",
    )

    def __init__(self, project: Project, db: AsyncSession):
        self.project = project
        self.db = db
        self.extended = ProjectAgentExtendedTools(project, db)
        self.operational = ProjectAgentOperationalTools(project, db)
        self._tools = {tool.name: tool for tool in self._build_tools()}

    def _build_tools(self) -> list[ProjectAgentTool]:
        text = {"type": ["string", "null"]}
        integer = {"type": ["integer", "null"]}
        required_text = {"type": "string", "minLength": 1, "pattern": r".*\S.*"}
        identifier = {"type": "string", "minLength": 1, "pattern": r".*\S.*"}
        tools = [
            ProjectAgentTool(
                "get_project_overview",
                "获取当前项目基本信息、世界设定和数据数量。",
                _object_schema({}),
            ),
            ProjectAgentTool(
                "list_outlines",
                "查询当前项目的大纲列表，可按标题或正文关键词筛选。可按 offset 分页，limit 上限 100；"
                "响应含 total（项目内匹配大纲总数）/returned/offset。"
                "大纲多时用 compact=true 配合 offset 分页逐页读：compact 的 items 是数组，"
                "字段顺序为 [id, order_index, title]，不含 content（正文用 get_outline_detail 取）；"
                "非 compact 仍返回完整条目。",
                _object_schema({
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                    "compact": {"type": "boolean"},
                }),
            ),
            ProjectAgentTool(
                "get_outline_detail",
                "按大纲ID或序号获取当前项目的一条完整大纲。",
                _selector_schema({
                    "outline_id": identifier,
                    "order_index": {"type": "integer", "minimum": 1},
                }, "outline_id", "order_index"),
            ),
            ProjectAgentTool(
                "list_characters",
                "查询当前项目的角色或组织，可按名称筛选。",
                _object_schema({
                    "query": {"type": "string"},
                    "entity_type": {"type": "string", "enum": ["all", "character", "organization"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                }),
            ),
            ProjectAgentTool(
                "get_character_detail",
                "按角色ID或名称获取当前项目的角色/组织详情。",
                _selector_schema({
                    "character_id": identifier,
                    "name": {"type": "string"},
                }, "character_id", "name"),
            ),
            ProjectAgentTool(
                "list_chapters",
                "查询当前项目章节列表和摘要，不返回完整正文。可按 offset 分页，limit 上限 100；"
                "响应含 total（项目内匹配章节总数）/returned/offset。",
                _object_schema({
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                }),
            ),
            ProjectAgentTool(
                "get_chapter_detail",
                "按章节ID或章节号获取章节详情，可返回完整正文。",
                _selector_schema({
                    "chapter_id": identifier,
                    "chapter_number": {"type": "integer", "minimum": 1},
                    "include_content": {"type": "boolean"},
                }, "chapter_id", "chapter_number"),
            ),
            ProjectAgentTool(
                "list_relationships",
                "查询当前项目的角色关系。",
                _object_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
            ),
            ProjectAgentTool(
                "list_foreshadows",
                "查询当前项目伏笔，可按状态筛选；limit 上限 500，默认 50，offset 默认 0。"
                "台账大（数百条）时用 compact=true 配合 offset 分页逐页读：compact 的 items 是数组，"
                "字段顺序为 [id, title, status, 埋入章节号, 计划回收章节号, 实际回收章节号]，尾部 null 省略；"
                "响应含 total/returned/offset。非 compact 仍返回完整条目。"
                "overdue=true 只返回已超期条目（status=planted 且目标回收章早于当前章节），"
                "可与 status/offset/compact 同时使用。",
                _object_schema({
                    "status": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    "offset": {"type": "integer", "minimum": 0},
                    "compact": {"type": "boolean"},
                    "overdue": {"type": "boolean"},
                }),
            ),
            ProjectAgentTool(
                "update_project",
                "修改当前项目的基本信息或世界设定。调用后必须等待用户确认。",
                _object_schema({
                    "title": required_text, "description": text, "theme": text, "genre": text,
                    "target_words": integer,
                    "status": {"type": "string", "enum": ["planning", "writing", "revising", "completed"]},
                    "world_time_period": text,
                    "world_location": text, "world_atmosphere": text, "world_rules": text,
                    "chapter_count": integer, "narrative_perspective": text,
                    "character_count": integer,
                }),
                risk_level=2,
                resources=("projects",),
            ),
            ProjectAgentTool(
                "update_outline",
                "按ID或序号修改当前项目的大纲标题、内容和结构化元数据。"
                "结构化元数据（scenes/characters/key_points/key_events/emotion/goal）是顶层扁平字段，"
                "只覆盖传入的键，未传的键保持不变；不是必填。调用后必须等待用户确认。",
                _selector_schema({
                    "outline_id": identifier,
                    "order_index": {"type": "integer", "minimum": 1},
                    "title": required_text,
                    "content": text,
                    **OUTLINE_METADATA_PROPERTIES,
                }, "outline_id", "order_index"),
                risk_level=2,
                resources=("outlines", "chapters"),
            ),
            ProjectAgentTool(
                "update_character",
                "按ID或名称修改当前项目角色信息。调用后必须等待用户确认。",
                _selector_schema({
                    "character_id": identifier, "character_name": {"type": "string", "pattern": r".*\S.*"},
                    "name": required_text, "age": text, "gender": text, "role_type": text,
                    "personality": text, "background": text, "appearance": text,
                    "preferences": text,
                    "organization_type": text, "organization_purpose": text,
                    "avatar_url": text, "status_changed_chapter": integer,
                    "current_state": text, "state_updated_chapter": integer,
                    "status": {"type": "string", "enum": ["active", "deceased", "missing", "retired", "destroyed"]},
                    "traits": text,
                }, "character_id", "character_name"),
                risk_level=2,
                resources=("characters",),
            ),
            ProjectAgentTool(
                "update_chapter",
                "按ID或章节号修改章节标题、摘要或状态，不修改正文；只传需要修改的字段，"
                "未修改的字段必须省略，清空摘要请显式传空字符串；一对一模式会同步对应大纲。"
                "调用后必须等待用户确认。",
                _selector_schema({
                    "chapter_id": identifier,
                    "chapter_number": {"type": "integer", "minimum": 1},
                    "title": required_text, "summary": text,
                    "status": {"type": "string", "enum": ["draft", "pending", "writing", "completed"]},
                }, "chapter_id", "chapter_number"),
                risk_level=2,
                resources=("chapters", "outlines"),
            ),
        ]
        tools.extend(ProjectAgentTool(**spec) for spec in EXTENDED_TOOL_SPECS)
        tools.extend(ProjectAgentTool(**spec) for spec in OPERATIONAL_TOOL_SPECS)
        # PR-2a：终止型规划工具放在最后，避免打乱既有工具顺序断言。
        # risk_level 取默认 0 ⇒ requires_confirmation 为 False ⇒ 它进不了
        # project_agent_service 的确认分支，也不会被批准模式自动执行；
        # 它由 project_agent_service 里**按工具名的前置特判分支**接管（只落计划、永不执行）。
        tools.append(
            ProjectAgentTool(
                PROPOSE_PLAN_TOOL_NAME,
                PROPOSE_PLAN_TOOL_DESCRIPTION,
                PLAN_TOOL_PARAMETERS,
            ),
        )
        return tools

    def definitions(self) -> list[dict[str, Any]]:
        return [tool.as_model_tool() for tool in self._tools.values()]

    def get(self, name: str) -> ProjectAgentTool:
        tool = self._tools.get(name)
        if tool is None:
            raise ValueError(f"未注册的项目工具：{name}")
        return tool

    async def preview(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # 安全网：propose_plan 是终止型规划工具，永远不该被预览。
        # 不加这条，它会落到下面的「只读工具不需要修改预览」，而那句话的含义
        # 随 risk 路由调整而漂移 ⇒ 绕过会变得无声无息。
        if name == PROPOSE_PLAN_TOOL_NAME:
            raise ValueError(
                f"{PROPOSE_PLAN_TOOL_NAME} 是终止型规划工具，不得通过 registry 预览或执行"
            )
        arguments = normalize_tool_arguments(arguments)
        tool = self.get(name)
        if not tool.requires_confirmation:
            raise ValueError("只读工具不需要修改预览")
        if name in WRITE_TOOL_NAMES:
            return await self.extended.preview(name, arguments)
        if name in OPERATIONAL_WRITE_TOOL_NAMES:
            return await self.operational.preview(name, arguments)
        entity, fields, label = await self._resolve_update(name, arguments)
        changes = {
            field: {"before": _json_value(getattr(entity, field)), "after": _json_value(value)}
            for field, value in fields.items()
            if getattr(entity, field) != value
        }
        if isinstance(entity, Outline):
            changes.update(self._outline_metadata_changes(entity, arguments))
        if not changes:
            raise ValueError("没有检测到需要修改的字段")
        return {
            "entity_type": entity.__class__.__name__.lower(),
            "entity_id": entity.id,
            "label": label,
            "changes": changes,
            "resources": list(tool.resources),
        }

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # 安全网（与 preview() 同源）：路由靠名字集合，risk_level=0 的 propose_plan
        # 既不在 WRITE_TOOL_NAMES 也不在 OPERATIONAL_WRITE_TOOL_NAMES，会一路掉到
        # 只读兜底并抛「工具尚未实现」——与真实原因（终止型工具不得执行）无关的文案。
        # 没有这条，日后任何一次名单/风险路由调整都可能把这条路径变成静默执行。
        if name == PROPOSE_PLAN_TOOL_NAME:
            raise ValueError(
                f"{PROPOSE_PLAN_TOOL_NAME} 是终止型规划工具，不得通过 registry 预览或执行"
            )
        arguments = normalize_tool_arguments(arguments)
        tool = self.get(name)
        # 扩展/运维写入工具按"名单"分派而不是按 requires_confirmation 分派：
        # PR-1 后 start_project_task 的低风险 action 免确认，但它仍是运维写入工具，
        # 若仍用 requires_confirmation 守卫，它会掉出写入分派、落到只读兜底并抛
        # "工具尚未实现"（名单外的写入工具则掉进 _resolve_update 抛"不支持的写入工具"）。
        # requires_confirmation 只保留"是否需要用户批准"这一语义。
        if name in WRITE_TOOL_NAMES:
            return await self.extended.execute(name, arguments)
        if name in OPERATIONAL_WRITE_TOOL_NAMES:
            return await self.operational.execute(name, arguments)
        if tool.requires_confirmation:
            entity, fields, label = await self._resolve_update(name, arguments)
            metadata: dict[str, Any] = {}
            structure_before: dict[str, Any] = {}
            if isinstance(entity, Outline):
                metadata = normalize_outline_metadata(arguments)
                structure_before = self._outline_structure(entity)
            before = {field: _json_value(getattr(entity, field)) for field in fields}
            before.update({field: structure_before.get(field) for field in metadata})
            for field, value in fields.items():
                setattr(entity, field, value)

            if isinstance(entity, Outline):
                if metadata:
                    structure = dict(structure_before)
                    structure.update(metadata)
                    entity.structure = json.dumps(structure, ensure_ascii=False)
                self._sync_outline_structure(entity)
                if self.project.outline_mode == "one-to-one":
                    chapter_result = await self.db.execute(
                        select(Chapter).where(
                            Chapter.project_id == self.project.id,
                            Chapter.chapter_number == entity.order_index,
                        )
                    )
                    chapter = chapter_result.scalar_one_or_none()
                    if chapter:
                        if "title" in fields:
                            chapter.title = entity.title
                        if "content" in fields:
                            chapter.summary = entity.content

            if isinstance(entity, Chapter) and self.project.outline_mode == "one-to-one":
                outline = await self._find_outline_for_one_to_one_chapter(entity)
                if outline:
                    if "title" in fields:
                        outline.title = entity.title
                    if "summary" in fields:
                        outline.content = entity.summary or ""
                    if "title" in fields or "summary" in fields:
                        self._sync_outline_structure(outline)

            await self.db.flush()
            after = {field: _json_value(getattr(entity, field)) for field in fields}
            after.update({field: metadata[field] for field in metadata})
            return {
                "message": f"已更新{self._entity_label(entity)}",
                "entity_id": entity.id,
                "before": before,
                "after": after,
                "resources": list(tool.resources),
            }

        if name in READ_TOOL_NAMES:
            return await self.extended.read(name, arguments)
        if name in OPERATIONAL_READ_TOOL_NAMES:
            return await self.operational.read(name, arguments)
        handler: ToolHandler = getattr(self, f"_{name}", None)
        if handler is None:
            raise ValueError(f"工具尚未实现：{name}")
        return await handler(arguments)

    async def _resolve_update(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> tuple[Any, dict[str, Any], str]:
        if name == "update_project":
            fields = self._pick_fields(arguments, self.PROJECT_FIELDS)
            self._validate_update_fields(name, fields)
            return self.project, fields, self._entity_label(self.project)
        if name == "update_outline":
            entity = await self._find_outline(arguments)
            # 结构字段不进模型属性（Outline 没有这些列），只挑普通字段；
            # 结构字段由 preview/execute 合并进 outline.structure。
            fields = {
                key: value for key, value in arguments.items()
                if key in self.OUTLINE_FIELDS and value is not None
            }
            has_structure = any(
                arguments.get(field) is not None
                for field in self.OUTLINE_STRUCTURE_FIELDS
            )
            if not fields and not has_structure:
                raise ValueError("缺少可修改字段")
            self._validate_update_fields(name, fields)
            return entity, fields, self._entity_label(entity)
        if name == "update_character":
            entity = await self._find_character(arguments)
            fields = self._pick_fields(arguments, self.CHARACTER_FIELDS)
            # 组织不设 personality（issue #210/#214）：agent 是主动指定车道，
            # 在字段准备阶段就剔除，不进入修改预览与落库。
            drop_org_personality_field(fields, bool(getattr(entity, "is_organization", False)))
            if not fields:
                # 只给了被剔除的 personality：与 _pick_fields 的空字段同口径，
                # 不能让 execute 返回「已更新」却不写入任何字段（issue #94）。
                raise ValueError("缺少可修改字段")
            self._validate_update_fields(name, fields)
            return entity, fields, self._entity_label(entity)
        if name == "update_chapter":
            entity = await self._find_chapter(arguments)
            fields = self._pick_fields(arguments, self.CHAPTER_FIELDS)
            self._validate_update_fields(name, fields)
            return entity, fields, self._entity_label(entity)
        raise ValueError(f"不支持的写入工具：{name}")

    @staticmethod
    def _entity_label(entity: Any) -> str:
        if isinstance(entity, Project):
            return f"项目《{entity.title}》"
        if isinstance(entity, Outline):
            return f"大纲《{entity.title}》"
        if isinstance(entity, Character):
            return f"角色《{entity.name}》"
        if isinstance(entity, Chapter):
            return f"第{entity.chapter_number}章《{entity.title}》"
        return entity.__class__.__name__

    @staticmethod
    def _pick_fields(arguments: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
        # 部分模型会为未使用的可选参数补 null。null 表示“未提供”，不能被
        # 当成清空操作，否则只改标题时会误删摘要等现有字段。文本清空使用
        # 显式空字符串，仍会保留在 fields 中并进入修改预览。
        fields = {
            key: value
            for key, value in arguments.items()
            if key in allowed and value is not None
        }
        if not fields:
            raise ValueError("缺少可修改字段")
        return fields

    @staticmethod
    def _validate_update_fields(name: str, fields: dict[str, Any]) -> None:
        required_text_fields = {
            "update_project": {"title": 200},
            "update_outline": {"title": 200},
            "update_character": {"name": 100},
            "update_chapter": {"title": 200},
        }[name]
        for field, max_length in required_text_fields.items():
            if field not in fields:
                continue
            value = fields[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} 不能为空")
            if len(value) > max_length:
                raise ValueError(f"{field} 不能超过 {max_length} 个字符")

        status_values = {
            "update_project": {"planning", "writing", "revising", "completed"},
            "update_character": {"active", "deceased", "missing", "retired", "destroyed"},
            "update_chapter": {"draft", "pending", "writing", "completed"},
        }
        if "status" in fields and name in status_values and fields["status"] not in status_values[name]:
            raise ValueError("status 不是支持的状态值")

        if name == "update_project":
            for field in ("target_words", "chapter_count", "character_count"):
                value = fields.get(field)
                if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                    raise ValueError(f"{field} 必须是非负整数")
        if name == "update_character":
            for field in ("status_changed_chapter", "state_updated_chapter"):
                value = fields.get(field)
                if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                    raise ValueError(f"{field} 必须是正整数或 null")

    async def _find_outline(self, arguments: dict[str, Any]) -> Outline:
        return await find_outline(self.db, self.project.id, arguments)

    async def _find_character(self, arguments: dict[str, Any]) -> Character:
        return await find_character(self.db, self.project.id, arguments)

    async def _find_chapter(self, arguments: dict[str, Any]) -> Chapter:
        return await find_chapter(self.db, self.project.id, arguments)

    async def _find_outline_for_one_to_one_chapter(
        self,
        chapter: Chapter,
    ) -> Outline | None:
        if chapter.outline_id:
            result = await self.db.execute(
                select(Outline).where(
                    Outline.id == chapter.outline_id,
                    Outline.project_id == self.project.id,
                )
            )
            outline = result.scalar_one_or_none()
            if outline:
                return outline
        result = await self.db.execute(
            select(Outline).where(
                Outline.project_id == self.project.id,
                Outline.order_index == chapter.chapter_number,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _outline_structure(outline: Outline) -> dict[str, Any]:
        try:
            structure = json.loads(outline.structure) if outline.structure else {}
        except json.JSONDecodeError:
            structure = {}
        return structure if isinstance(structure, dict) else {}

    @classmethod
    def _outline_metadata_changes(
        cls,
        outline: Outline,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """结构字段逐键对比（不显示整段 structure JSON）。"""
        metadata = normalize_outline_metadata(arguments)
        current = cls._outline_structure(outline)
        return {
            field: {"before": current.get(field), "after": value}
            for field, value in metadata.items()
            if current.get(field) != value
        }

    @staticmethod
    def _sync_outline_structure(outline: Outline) -> None:
        try:
            structure = json.loads(outline.structure) if outline.structure else {}
        except json.JSONDecodeError:
            structure = {}
        if not isinstance(structure, dict):
            structure = {}
        structure["title"] = outline.title
        structure["summary"] = outline.content
        structure["content"] = outline.content
        outline.structure = json.dumps(structure, ensure_ascii=False)

    async def _get_project_overview(self, _: dict[str, Any]) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for key, model in (
            ("outlines", Outline), ("characters", Character), ("chapters", Chapter),
            ("organizations", Organization), ("relationships", CharacterRelationship),
            ("foreshadows", Foreshadow),
        ):
            result = await self.db.execute(select(model.id).where(model.project_id == self.project.id))
            counts[key] = len(result.scalars().all())
        return {
            "project": {
                "id": self.project.id, "title": self.project.title,
                "description": self.project.description, "theme": self.project.theme,
                "genre": self.project.genre, "status": self.project.status,
                "outline_mode": self.project.outline_mode,
                "target_words": self.project.target_words,
                "current_words": self.project.current_words,
                "world_time_period": self.project.world_time_period,
                "world_location": self.project.world_location,
                "world_atmosphere": self.project.world_atmosphere,
                "world_rules": self.project.world_rules,
            },
            "counts": counts,
        }

    async def _list_outlines(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 100)
        offset = max(int(arguments.get("offset", 0) or 0), 0)
        compact = arguments.get("compact") is True
        conditions = [Outline.project_id == self.project.id]
        keyword = str(arguments.get("query") or "").strip()
        if keyword:
            pattern = f"%{keyword}%"
            conditions.append(or_(Outline.title.ilike(pattern), Outline.content.ilike(pattern)))
        # total 是过滤后的全量（不是本页条数），否则分页调用方的「还有多少」全是错的。
        total = (await self.db.execute(
            select(func.count(Outline.id)).where(*conditions)
        )).scalar_one()
        rows = (await self.db.execute(
            select(Outline).where(*conditions)
            .order_by(Outline.order_index)
            .limit(limit).offset(offset)
        )).scalars().all()
        if compact:
            items: list[Any] = [[row.id, row.order_index, row.title] for row in rows]
        else:
            items = [
                {"id": row.id, "order_index": row.order_index, "title": row.title, "content": row.content}
                for row in rows
            ]
        return {"total": total, "returned": len(rows), "offset": offset, "items": items}

    async def _get_outline_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        row = await self._find_outline(arguments)
        return {"id": row.id, "order_index": row.order_index, "title": row.title,
                "content": row.content, "structure": row.structure}

    async def _list_characters(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 100)
        query = select(Character).where(Character.project_id == self.project.id)
        keyword = str(arguments.get("query") or "").strip()
        if keyword:
            query = query.where(Character.name.ilike(f"%{keyword}%"))
        entity_type = arguments.get("entity_type", "all")
        if entity_type == "character":
            query = query.where(Character.is_organization.is_(False))
        elif entity_type == "organization":
            query = query.where(Character.is_organization.is_(True))
        rows = (await self.db.execute(query.order_by(Character.created_at).limit(limit))).scalars().all()
        return {"total": len(rows), "items": [self._character_data(row, compact=True) for row in rows]}

    async def _get_character_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        lookup = dict(arguments)
        if lookup.get("name") and not lookup.get("character_name"):
            lookup["character_name"] = lookup["name"]
        return self._character_data(await self._find_character(lookup), compact=False)

    @staticmethod
    def _character_data(row: Character, compact: bool) -> dict[str, Any]:
        data = {"id": row.id, "name": row.name, "is_organization": row.is_organization,
                "role_type": row.role_type, "status": row.status, "personality": row.personality}
        if not compact:
            data.update({"age": row.age, "gender": row.gender, "background": row.background,
                         "appearance": row.appearance,
                         "preferences": None if row.is_organization else row.preferences,
                         "traits": row.traits,
                         "current_state": row.current_state})
        return data

    async def _list_chapters(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 100)
        offset = max(int(arguments.get("offset", 0) or 0), 0)
        conditions = [Chapter.project_id == self.project.id]
        keyword = str(arguments.get("query") or "").strip()
        if keyword:
            pattern = f"%{keyword}%"
            conditions.append(or_(Chapter.title.ilike(pattern), Chapter.summary.ilike(pattern)))
        # total 是过滤后的全量（不是本页条数），否则分页调用方的「还有多少」全是错的。
        total = (await self.db.execute(
            select(func.count(Chapter.id)).where(*conditions)
        )).scalar_one()
        rows = (await self.db.execute(
            select(Chapter).where(*conditions)
            .order_by(Chapter.chapter_number)
            .limit(limit).offset(offset)
        )).scalars().all()
        return {"total": total, "returned": len(rows), "offset": offset, "items": [
            {"id": row.id, "chapter_number": row.chapter_number, "title": row.title,
             "summary": row.summary, "status": row.status, "word_count": row.word_count}
            for row in rows
        ]}

    async def _get_chapter_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        row = await self._find_chapter(arguments)
        data = {"id": row.id, "chapter_number": row.chapter_number, "title": row.title,
                "summary": row.summary, "status": row.status, "word_count": row.word_count}
        if arguments.get("include_content", True):
            content = row.content or ""
            data["content"] = content[:50000]
            data["content_truncated"] = len(content) > 50000
        return data

    async def _list_relationships(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 100)
        rows = (await self.db.execute(
            select(CharacterRelationship)
            .where(CharacterRelationship.project_id == self.project.id)
            .order_by(CharacterRelationship.created_at)
            .limit(limit)
        )).scalars().all()
        char_rows = (await self.db.execute(
            select(Character).where(Character.project_id == self.project.id)
        )).scalars().all()
        names = {row.id: row.name for row in char_rows}
        return {"total": len(rows), "items": [
            {"id": row.id, "from": names.get(row.character_from_id),
             "to": names.get(row.character_to_id), "relationship_name": row.relationship_name,
             "relationship_type_names": await relationship_display_names(self.db, row),
             "intimacy_level": row.intimacy_level, "status": row.status,
             "description": row.description}
            for row in rows
        ]}

    async def _list_foreshadows(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(max(int(arguments.get("limit", 50)), 1), 500)
        offset = max(int(arguments.get("offset", 0) or 0), 0)
        compact = arguments.get("compact") is True
        overdue_only = arguments.get("overdue") is True
        conditions = [Foreshadow.project_id == self.project.id]
        if arguments.get("status"):
            conditions.append(Foreshadow.status == arguments["status"])
        if overdue_only:
            # 超期判据只走模型方法：get_urgency_level 还含未到期/已回收等分支，
            # 在 SQL 里复刻一份比较逻辑必然与 get_foreshadow_stats 漂移。
            # 台账规模数百条，全量取回后过滤可接受。
            rows = (await self.db.execute(
                select(Foreshadow).where(*conditions)
                .order_by(Foreshadow.created_at, Foreshadow.id)
            )).scalars().all()
            current_chapter = (await self.db.execute(
                select(func.max(Chapter.chapter_number))
                .where(Chapter.project_id == self.project.id)
            )).scalar() or 0
            rows = [row for row in rows if row.get_urgency_level(current_chapter) == 3]
            total = len(rows)
            rows = rows[offset:offset + limit]
        else:
            total = (await self.db.execute(
                select(func.count(Foreshadow.id)).where(*conditions)
            )).scalar_one()
            # created_at 在批量导入下会撞值，加主键做稳定排序，offset 分页才可能不重不漏。
            rows = (await self.db.execute(
                select(Foreshadow).where(*conditions)
                .order_by(Foreshadow.created_at, Foreshadow.id)
                .limit(limit).offset(offset)
            )).scalars().all()
        if not compact:
            # 非 compact 保持旧输出形状（键与条目字段不变），老调用方逐字节兼容。
            return {"total": total, "items": [
                {"id": row.id, "title": row.title, "content": row.content,
                 "status": row.status, "importance": row.importance,
                 "target_resolve_chapter_number": row.target_resolve_chapter_number}
                for row in rows
            ]}
        return {
            "total": total,
            "returned": len(rows),
            "offset": offset,
            "items": [self._compact_foreshadow(row) for row in rows],
        }

    @staticmethod
    def _compact_foreshadow(row: Foreshadow) -> list[Any]:
        """紧凑条目：只留可操作字段，尾部 null 省略（超长台账要能过工具结果上限）。"""
        values = [getattr(row, field) for field in ProjectAgentToolRegistry.COMPACT_FORESHADOW_FIELDS]
        while values and values[-1] is None:
            values.pop()
        return values
