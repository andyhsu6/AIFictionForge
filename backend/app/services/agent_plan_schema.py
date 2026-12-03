"""`propose_plan` 的 schema、白名单与产出校验（架构计划 §1「规划阶段」）。

纯函数层：不认识 registry、不碰数据库。规划期**不执行任何步骤**，
所以这里只做结构校验 + 工具白名单过滤；目标实体是否存在留给执行期 preview
（registry.execute 无条件先调 preview_handler，见 project_agent_operational_tools.py）。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.project_agent_extended_tools import (
    FLAT_DATA_FIELDS as EXTENDED_FLAT_DATA_FIELDS,
    STRICT_DATA_FIELDS as EXTENDED_STRICT_DATA_FIELDS,
    normalize_data_aliases,
)
from app.services.project_agent_operational_tools import (
    FLAT_DATA_FIELDS as OPERATIONAL_FLAT_DATA_FIELDS,
    validate_task_request_data,
)
from app.services.project_agent_selectors import merge_flat_data_fields
from app.services.task_resources import AGENT_TASK_ACTION_TYPES

PROPOSE_PLAN_TOOL_NAME = "propose_plan"
MAX_PLAN_STEPS = 40

PROPOSE_PLAN_TOOL_DESCRIPTION = (
    "提交一份多步执行计划并结束本轮回答。这是终止型规划工具：调用它不会执行任何步骤，"
    "计划会在用户批准后由后台执行器逐步运行。只能调用一次，且必须在你已经用只读工具"
    "查清必要信息之后才调用。每一步只能是本回合可用工具白名单内的工具。"
    "跨步引用只允许执行期可解析的既有标识（chapter_number、outline.order_index、批次内序号），"
    "禁止引用前序步骤返回体里才会出现的新 ID。"
    "tool 为 start_project_task 的步骤必须给出 action，且 action 只能是以下值之一："
    f"{', '.join(sorted(AGENT_TASK_ACTION_TYPES))}。"
    "写入类步骤要调用 manage_* 工具（manage_outline/manage_character/manage_chapter/"
    "manage_relationship/manage_organization/manage_foreshadow/manage_career/manage_writing_style），"
    "在 arguments 里给出 action。其中三个工具的「改」走单独的 update_* 工具，"
    "计划步骤要直接写那个工具，不要给 manage_* 猜一个 update 动作："
    "manage_outline 的 action 只有 create/delete/reorder，字段是顶层参数"
    "（outline_id/title/content/order_index/ordered_ids）；create 还可以带上结构化元数据"
    "（scenes/characters/key_points/key_events/emotion/goal），它们不是必填，"
    "同样必须放顶层、不要包进 data。改大纲内容或元数据用 update_outline；"
    "manage_character 的 action 只有 create/delete，改已有角色字段"
    "（personality/background/appearance/preferences/current_state 等）用 update_character，"
    "它的参数是顶层扁平字段、不要包 data，用 character_id 或 character_name 定位；"
    "manage_chapter 的 action 只有 create/delete/update_content/update_plan，"
    "update_plan 的 plot_summary 会写入章节摘要列（等同 data.summary），"
    "不会留在 expansion_plan 里；改章节标题/摘要/状态用 update_chapter。"
    "除这三个以外的 manage_* 工具，"
    "字段一律放在 arguments.data 对象内，不要把 data 字段摊在顶层。"
    "新建角色/组织实体用 manage_character：组织实体需设 is_organization=true，"
    "可同时给组织字段（落库时会一并建组织详情）。"
    "manage_organization 的 create 只给「已存在的组织角色」补详情，必须带 "
    "data.character_id；它不能新建实体。"
    "manage_organization 的 add_member 可单条（data.character_id + data.position）"
    "或批量（data.members 数组，每项必须给 position）；同一家组织的多名成员应一步"
    "批量提交，不要拆成多步。若已从 note 或只读工具结果里识别出该角色的职能"
    "（庄主/大弟子/宫主等），必须写进 position，不能只写在 note 里；"
    "member_id 只用于 update_member/remove_member。"
    "start_project_task 的 arguments.data 必须满足对应任务的请求模型，"
    "例如 partial_regenerate_chapter 需要 selected_text/start_position/"
    "end_position/user_instructions。"
    '示例：{"id":"s1","tool":"manage_foreshadow","arguments":{"action":"update",'
    '"foreshadow_id":"<伏笔ID>","data":{"content":"新的伏笔内容"}}}。'
    '新建条目示例：{"id":"s1","tool":"manage_foreshadow","arguments":{"action":"create",'
    '"data":{"title":"<伏笔标题>","content":"<伏笔内容>"}}}。'
    '启动任务示例：{"id":"s1","tool":"start_project_task","arguments":'
    '{"action":"generate_outlines","data":{"mode":"continue"}}}；'
    '展开单条大纲示例：{"id":"s2","tool":"start_project_task","arguments":'
    '{"action":"expand_outline","outline_id":"<大纲ID>","data":{"auto_create_chapters":true}}}。'
    "每一步必须是 {id, tool, arguments} 三个平级字段组成的对象："
    "id 与 tool 是必填字符串，工具参数只能放在 arguments 内（需要时再嵌一层 data），"
    "不要把工具参数、action 或 data 提到 step 顶层，也不要省略 id 或 tool。"
    "同一批要新建的条目必须在 create 步骤一次写全所有字段（包括后续才会用到的"
    "target_resolve_chapter_number 等）；不要先 create 再 update 同一批条目 —— "
    "计划内不能引用前序步骤新产生的 ID，update 只用于修改**已存在的**条目，"
    "且必须在 arguments 顶层给出 foreshadow_id 或 title 定位。"
    "note 只向用户说明这一步做什么，不会落库；"
    "所有要写进数据库的字段必须放在 arguments.data 内，create 步骤缺少必填字段会在提案期被拒。"
    "退役重复/孤儿/失效的台账条目同样用 manage_foreshadow 写成步骤："
    "优先 action=\"abandon\"（保留痕迹，原因放 data.reason），"
    "确需彻底移除才用 action=\"delete\"；foreshadow_id 必须是条目自身的 ID。"
)

# 架构计划 §1：这两个工具要求模型自己给出 JSON 正文（SYSTEM_PROMPT 规则 8 禁止臆造），
# 放进计划等于让模型编数据 ⇒ 从 schema 排除。
EXCLUDED_PLAN_TOOLS = frozenset({"import_outlines_json", "import_characters_json"})

# 需要 action 才能定位落库任务表的工具（PR-2b 用 AGENT_TASK_ACTION_TYPES 反查 task_type）。
ACTION_BEARING_TOOLS = frozenset({"start_project_task"})

# action 的枚举与 validate_plan 同源（AGENT_TASK_ACTION_TYPES）：新增 action 只改
# task_resources.py，模型看到的 schema 与服务端校验器不可能各自漂移。
_STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "minLength": 1, "pattern": r".*\S.*"},
        "tool": {
            "type": "string",
            "minLength": 1,
            "pattern": r".*\S.*",
            "description": "步骤要使用的工具名，必须是本回合工具白名单内的工具。",
        },
        "action": {
            "type": "string",
            "enum": sorted(AGENT_TASK_ACTION_TYPES),
            "description": (
                "步骤动作：仅当 tool 为 start_project_task 时必须提供，"
                "且只能取枚举值之一；其他工具的步骤请省略本字段。"
            ),
        },
        "arguments": {"type": "object"},
        "note": {"type": ["string", "null"]},
    },
    "required": ["id", "tool"],
    "additionalProperties": False,
}

PLAN_TOOL_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "objective": {"type": "string", "minLength": 1, "pattern": r".*\S.*"},
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_PLAN_STEPS,
            "items": _STEP_SCHEMA,
        },
    },
    "required": ["objective", "steps"],
    "additionalProperties": False,
}


class PlanValidationError(ValueError):
    """产出不是合法计划。消息面向模型可读，会作为服务端纠正消息回喂。"""


# 只有「把 tool_choice 真的写进请求 payload」的 provider 才进这个白名单。
# 逐个客户端实测（2026-09-13 对码）：
#   openai_client._build_payload: payload["tool_choice"] = tool_choice  ⇒ 进 payload
#   anthropic_client.chat_completion: required ⇒ kwargs["tool_choice"] = {"type": "any"}
#   gemini_client: 收下 tool_choice 形参，构造 payload 时**从不使用** ⇒ 静默空转
# （normalize_provider 把 mumu/commandcode 等渠道别名归一到 "openai"，所以
#   AIService.api_provider 实际只有 openai / anthropic / gemini 三种取值。）
# Gemini 故意排除：它靠 ① 收窄工具 + ③ 产出校验有界重试兜住强制产出（架构计划 §1 定案）。
REQUIRED_TOOL_CHOICE_PROVIDERS: frozenset[str] = frozenset({"openai", "anthropic"})


def provider_supports_required_tool_choice(api_provider: str | None) -> bool:
    """未知/未列 provider 一律 False（fail-closed），由 ①+③ 兜住强制产出。"""
    if not isinstance(api_provider, str):
        return False
    return api_provider.strip().lower() in REQUIRED_TOOL_CHOICE_PROVIDERS


def plannable_tool_names(definitions: list[dict[str, Any]]) -> set[str]:
    """从本轮 available_tools（模型工具定义）挑出可进计划的工具名。"""
    names: set[str] = set()
    for item in definitions or []:
        name = (item.get("function") or {}).get("name")
        if isinstance(name, str) and name:
            names.add(name)
    names.discard(PROPOSE_PLAN_TOOL_NAME)
    return names - set(EXCLUDED_PLAN_TOOLS)


def tool_parameter_schemas(definitions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """模型工具定义 -> {工具名: parameters}，步骤参数校验直接复用注册表 schema。"""
    schemas: dict[str, dict[str, Any]] = {}
    for item in definitions or []:
        function = item.get("function") if isinstance(item, dict) else None
        name = (function or {}).get("name")
        parameters = (function or {}).get("parameters")
        if isinstance(name, str) and name and isinstance(parameters, dict):
            schemas[name] = parameters
    return schemas


_PLAN_FLAT_DATA_FIELDS: dict[str, frozenset[str]] = {
    **EXTENDED_FLAT_DATA_FIELDS,
    **OPERATIONAL_FLAT_DATA_FIELDS,
}
_NO_FLAT_DATA_FIELDS: frozenset[str] = frozenset()

_PLAN_STRICT_DATA_FIELDS: dict[str, dict[str, frozenset[str]]] = dict(
    EXTENDED_STRICT_DATA_FIELDS
)

# data 内运行期必填的字段（issue #160）：命中即提案期拒绝，附可读的错误提示。
# 值是 {字段名: 提示}；未登记的工具/动作保持 fail-open。
_PLAN_REQUIRED_DATA_FIELDS: dict[str, dict[str, dict[str, str]]] = {
    "manage_character": {
        "create": {
            "name": (
                "创建角色需要 data.name；组织实体请同时设置 data.is_organization=true 并给出 data.name"
            ),
        },
    },
    "manage_organization": {
        "create": {
            "character_id": (
                "创建组织需要 data.character_id（指向已存在的组织角色）；"
                "新建组织请改用 manage_character 并设置 is_organization=true"
            ),
        },
    },
    "manage_career": {
        "create": {
            field: "创建职业需要 data.name、data.type（main 或 sub）和 data.stages（非空阶段列表）"
            for field in ("name", "type", "stages")
        },
    },
    "manage_foreshadow": {
        "create": {
            field: (
                "创建伏笔需要 data.title 和 data.content；"
                "只写在 note 里不够，note 不会落库"
            )
            for field in ("title", "content")
        },
    },
    "manage_chapter": {
        "create": {
            "title": (
                "创建章节需要 data.title；章节号放 data.chapter_number 或顶层 chapter_number"
            ),
        },
        "update_content": {
            "content": "update_content 需要 data.content",
        },
    },
}

#: 需要定位既有伏笔的动作：运行期 `find_foreshadow` 只读**顶层** foreshadow_id/title。
_FORESHADOW_LOCATE_ACTIONS = frozenset({"update", "delete", "plant", "resolve", "abandon"})
_FORESHADOW_LOCATE_FIELDS = ("foreshadow_id", "title")

# 严格集合的「可用字段」提示上限：错误会进过程面板，不能无界堆字段名。
_AVAILABLE_FIELDS_LIMIT = 24

# 顶层参数必填（不经 data）。与 `_PLAN_REQUIRED_DATA_FIELDS` 分开维护：
# `manage_outline.create` 运行期直接读 arguments["title"]/["content"]/["order_index"]，
# 把这类检查塞进 data 那套会让「字段放错位置」的步骤漏过提案期、到执行期才炸。
_PLAN_REQUIRED_ARG_FIELDS: dict[str, dict[str, dict[str, str]]] = {
    "manage_outline": {
        "create": {
            field: (
                "创建大纲需要顶层 title、content 和正整数 order_index；"
                "这三个字段放在 arguments 顶层，不要包进 data"
            )
            for field in ("title", "content", "order_index")
        },
    },
}

# 批量 add_member 每一项的合法键：与运行期 _member_fields 的 _fields(..., MEMBER_FIELDS)
# 同源（严格集合去掉批量的 members 键），避免提案期放过执行期必败的元素字段。
_ADD_MEMBER_ITEM_FIELDS = frozenset(
    EXTENDED_STRICT_DATA_FIELDS["manage_organization"]["add_member"] - {"members"}
)


def _available_fields_hint(allowed: frozenset[str]) -> str:
    names = sorted(allowed)
    shown = names[:_AVAILABLE_FIELDS_LIMIT]
    text = ", ".join(shown)
    if len(names) > len(shown):
        text = f"{text}, …"
    return f"；可用字段：{text}"


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _branch_error(branches: list[Any], path: str) -> str:
    required = [
        sub["required"][0]
        for sub in branches
        if isinstance(sub, dict)
        and set(sub) == {"required"}
        and isinstance(sub.get("required"), list)
        and len(sub["required"]) == 1
    ]
    label = path or "参数"
    if len(required) == len(branches):
        return f"{label} 必须提供 {', '.join(required)} 之一"
    return f"{label} 不满足 anyOf 条件"


def _scalar_error(value: Any, schema: dict[str, Any], label: str) -> str | None:
    if isinstance(value, str):
        if isinstance(schema.get("minLength"), int) and len(value) < schema["minLength"]:
            return f"{label} 长度不能少于 {schema['minLength']}"
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            return f"{label} 长度不能超过 {schema['maxLength']}"
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    return f"{label} 不满足格式要求"
            except re.error:
                return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and value < minimum:
            return f"{label} 不能小于 {minimum}"
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and value > maximum:
            return f"{label} 不能大于 {maximum}"
    return None


def _object_error(value: dict[str, Any], schema: dict[str, Any], path: str) -> str | None:
    properties = schema.get("properties")
    declared = properties if isinstance(properties, dict) else {}
    # 嵌套 data 的 required 是 action 作用域（RELATIONSHIP_DATA 的必填只在 create 成立），
    # 只校验顶层 required，避免把合法的 update/delete 步骤误判为不可执行。
    if not path:
        for field in schema.get("required") or []:
            if isinstance(field, str) and field not in value:
                return f"缺少必填字段 {field}"
    if schema.get("additionalProperties") is False:
        unknown = [key for key in value if key not in declared]
        if unknown:
            return f"不支持的字段 {f'{path}.{unknown[0]}' if path else unknown[0]}"
    for key, sub in declared.items():
        if key in value:
            problem = _schema_error(value[key], sub, f"{path}.{key}" if path else key)
            if problem:
                return problem
    return None


def _array_error(value: list[Any], schema: dict[str, Any], path: str) -> str | None:
    label = path or "参数"
    if isinstance(schema.get("minItems"), int) and len(value) < schema["minItems"]:
        return f"{label} 至少需要 {schema['minItems']} 项"
    if isinstance(schema.get("maxItems"), int) and len(value) > schema["maxItems"]:
        return f"{label} 最多允许 {schema['maxItems']} 项"
    items = schema.get("items")
    if isinstance(items, dict):
        for index, item in enumerate(value):
            problem = _schema_error(item, items, f"{path}[{index}]" if path else f"[{index}]")
            if problem:
                return problem
    return None


def _schema_error(value: Any, schema: Any, path: str = "") -> str | None:
    """返回第一个可读参数错误；schema 不支持的关键字一律跳过（fail-open）。"""
    if not isinstance(schema, dict):
        return None
    label = path or "参数"
    expected = schema.get("type")
    if isinstance(expected, str):
        if not _matches_json_type(value, expected):
            return f"{label} 类型必须是 {expected}，实际为 {_json_type_name(value)}"
    elif isinstance(expected, list) and expected:
        if not any(isinstance(item, str) and _matches_json_type(value, item)
                   for item in expected):
            allowed = "/".join(str(item) for item in expected)
            return f"{label} 类型必须是 {allowed}，实际为 {_json_type_name(value)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{label} 必须是 {', '.join(map(str, schema['enum']))} 之一"
    if "const" in schema and value != schema["const"]:
        return f"{label} 必须等于 {schema['const']!r}"
    problem = _scalar_error(value, schema, label)
    if problem:
        return problem
    if isinstance(value, dict):
        problem = _object_error(value, schema, path)
        if problem:
            return problem
    if isinstance(value, list):
        problem = _array_error(value, schema, path)
        if problem:
            return problem
    for sub in schema.get("allOf") or []:
        problem = _schema_error(value, sub, path)
        if problem:
            return problem
    branches = schema.get("anyOf")
    if isinstance(branches, list) and branches:
        if not any(_schema_error(value, branch, path) is None for branch in branches):
            return _branch_error(branches, path)
    alternatives = schema.get("oneOf")
    if isinstance(alternatives, list) and alternatives:
        if not any(_schema_error(value, branch, path) is None for branch in alternatives):
            return _branch_error(alternatives, path)
    condition = schema.get("if")
    if isinstance(condition, dict):
        branch = schema.get("then") if _schema_error(value, condition, path) is None else schema.get("else")
        if isinstance(branch, dict):
            problem = _schema_error(value, branch, path)
            if problem:
                return problem
    return None


def _add_member_batch_error(
    step_id: str,
    tool: str,
    effective: dict[str, Any],
    payload: dict[str, Any],
) -> str | None:
    """批量 add_member（data.members）的提案期校验，逐项给出可操作消息。

    与运行期 ``_resolve_add_member_batch`` 同序：先判形状与互斥，再逐项判选择器/
    position/字段白名单。命中即返回（第一个坏项就是模型要改的那一项）。
    """
    prefix = f"步骤 {step_id} 的 {tool} 参数无效："
    conflicts = [
        f"data.{key}" for key in ("character_id", "character_name")
        if str(payload.get(key) or "").strip()
    ] + [
        key for key in ("character_id", "character_name", "member_id")
        if str(effective.get(key) or "").strip()
    ]
    if conflicts:
        return (
            f"{prefix}data.members（批量）与单条角色选择器（{', '.join(conflicts)}）"
            "不能同时出现，二选一：批量请把角色全部写进 data.members，"
            "单条请只留一个角色选择器"
        )
    raw_members = payload.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        return (
            f'{prefix}data.members 必须是非空数组，每项形如 '
            '{"character_id": "<角色ID>", "position": "<职位>"}'
        )
    for index, item in enumerate(raw_members, start=1):
        if not isinstance(item, dict):
            return f"{prefix}data.members 第 {index} 项必须是对象"
        if not any(str(item.get(key) or "").strip()
                   for key in ("character_id", "character_name")):
            return (
                f"{prefix}data.members 第 {index} 项缺少角色选择器："
                "请给 character_id（角色 ID）或 character_name（角色名）"
            )
        if not str(item.get("position") or "").strip():
            return (
                f"{prefix}data.members 第 {index} 项必须给 position（职位，如「庄主」"
                "「大弟子」「宫主」）；已识别出的角色职能请写入 position，不要只写在 note"
            )
        unknown_item = sorted(key for key in item if key not in _ADD_MEMBER_ITEM_FIELDS)
        if unknown_item:
            fields = ", ".join(f"第 {index} 项的 data.{key}" for key in unknown_item)
            return (
                f"{prefix}不支持的字段 {fields}"
                f"{_available_fields_hint(_ADD_MEMBER_ITEM_FIELDS)}"
            )
    return None


def _step_arguments_error(
    step_id: str,
    tool: str,
    raw_arguments: dict[str, Any],
    schema: dict[str, Any],
    action: str,
) -> str | None:
    effective = dict(raw_arguments)
    if action and "action" not in effective:
        effective["action"] = action
    effective, moved = merge_flat_data_fields(
        effective, _PLAN_FLAT_DATA_FIELDS.get(tool, _NO_FLAT_DATA_FIELDS)
    )
    properties = schema.get("properties")
    declared = set(properties) if isinstance(properties, dict) else set()
    # 顶层必填用原始入参判断：运行期读的就是顶层，字段被塞进 data 也算错位置。
    # 放在未知字段检查之前，提示才指向真正的问题（"缺顶层 title"而不是"不支持的字段 data"）。
    required_args = _PLAN_REQUIRED_ARG_FIELDS.get(tool, {}).get(
        str(effective.get("action") or "")
    )
    if required_args:
        for field, hint in required_args.items():
            if not raw_arguments.get(field):
                return f"步骤 {step_id} 的 {tool} 参数无效：{hint}"

    # 定位类动作：运行期只读顶层 foreshadow_id/title，缺了必然执行期失败。
    # 同时点明「不要 create 完再 update」——计划内无法引用前序步骤新产生的 ID。
    if tool == "manage_foreshadow" and str(
        effective.get("action") or action or ""
    ) in _FORESHADOW_LOCATE_ACTIONS:
        if not any(
            str(raw_arguments.get(field) or "").strip()
            for field in _FORESHADOW_LOCATE_FIELDS
        ):
            return (
                f"步骤 {step_id} 的 {tool} 参数无效：{action} 需要顶层 foreshadow_id 或 title "
                "定位目标。若目标是本计划中刚创建的条目，请把字段并入那一步 create，"
                "不要拆成 create + update —— 计划内不能引用前序步骤新产生的 ID。"
            )

    unknown = sorted(set(effective) - declared - moved)
    if unknown:
        return f"步骤 {step_id} 的 {tool} 参数无效：不支持的字段 {', '.join(unknown)}"

    data = effective.get("data")
    # 别名归一（issue #160）：模型对组织角色写 type/purpose，运行期会归一成
    # organization_type/organization_purpose；提案期对副本同判，避免误拒。
    normalized_data = (
        normalize_data_aliases(tool, data) if isinstance(data, dict) else data
    )
    # 必填 data 字段先判：缺 character_id 时给的是「该改用哪个工具」，比「不支持的
    # 字段 data.name」更能让模型一次改对（issue #160 的真实失败形状两者同时成立）。
    required_data = _PLAN_REQUIRED_DATA_FIELDS.get(tool, {}).get(
        str(effective.get("action") or "")
    )
    if required_data and isinstance(normalized_data, dict):
        for field, hint in required_data.items():
            if not normalized_data.get(field):
                return f"步骤 {step_id} 的 {tool} 参数无效：{hint}"
    if tool == "manage_writing_style" and str(effective.get("action") or "") == "create":
        # preset_id 是 name/prompt_content 的替代来源（运行期从预设回填），
        # 所以不能把这两个字段写进通用必填表，否则引用预设的合法步骤会被误拒。
        payload = normalized_data if isinstance(normalized_data, dict) else {}
        if not str(payload.get("preset_id") or "").strip():
            missing = [
                field
                for field in ("name", "prompt_content")
                if not str(payload.get(field) or "").strip()
            ]
            if missing:
                return (
                    f"步骤 {step_id} 的 {tool} 参数无效：创建写作风格需要 data.name 和 "
                    "data.prompt_content，或用 data.preset_id 引用预设"
                )
    if tool == "manage_organization" and str(effective.get("action") or "") == "add_member":
        # 角色选择器有顶层回退（真实失败形状：顶层 member_id 装角色 ID、data 整块缺失），
        # 无法塞进 _PLAN_REQUIRED_DATA_FIELDS 的「data 内单字段」模型，单独判（issue #160）。
        payload = normalized_data if isinstance(normalized_data, dict) else {}
        if "members" in payload:
            # 批量形状（一个组织的多名成员一步挂靠）：与单条选择器互斥，逐项校验。
            # 不早退：形状通过后仍要走下面的 strict_data/schema 校验（顺带拦住
            # 与 members 并列的多余 data 键）。
            batch_problem = _add_member_batch_error(step_id, tool, effective, payload)
            if batch_problem:
                return batch_problem
        else:
            selectors = (
                payload.get("character_id"), payload.get("character_name"),
                effective.get("character_id"), effective.get("character_name"),
                effective.get("member_id"),
            )
            if not any(str(value or "").strip() for value in selectors):
                return (
                    f"步骤 {step_id} 的 {tool} 参数无效：新增组织成员需要 data.character_id"
                    "（角色 ID），也可用顶层 character_id / character_name"
                )
            if not str(payload.get("position") or "").strip():
                return (
                    f"步骤 {step_id} 的 {tool} 参数无效：新增组织成员必须给 data.position（职位），"
                    "如「庄主」「大弟子」「宫主」；已识别出的角色职能请写入 data.position，不要只写在 note"
                )
    strict_data = _PLAN_STRICT_DATA_FIELDS.get(tool, {}).get(
        str(effective.get("action") or "")
    )
    if strict_data is not None and isinstance(normalized_data, dict):
        unknown_data = sorted(key for key in normalized_data if key not in strict_data)
        if unknown_data:
            fields = ", ".join(f"data.{key}" for key in unknown_data)
            return (
                f"步骤 {step_id} 的 {tool} 参数无效：不支持的字段 {fields}"
                f"{_available_fields_hint(strict_data)}"
            )
    canonical = {key: value for key, value in effective.items() if key in declared}
    problem = _schema_error(canonical, schema)
    if problem:
        return f"步骤 {step_id} 的 {tool} 参数无效：{problem}"
    if tool == "start_project_task":
        detail = validate_task_request_data(action, data if isinstance(data, dict) else {})
        if detail:
            # helper 的 "任务参数无效：" 前缀是给运行期 preview 用的；提案期已带
            # "参数无效"，去掉前缀避免同一句话里出现两次"参数无效"。
            detail = detail.removeprefix("任务参数无效：")
            return f"步骤 {step_id} 的 {tool} 参数无效：{detail}"
    return None


def _clean_text(value: Any, *, field: str, required: bool, hint: str = "") -> str:
    if value is None:
        if required:
            suffix = f"；{hint}" if hint else ""
            raise PlanValidationError(f"步骤缺少 {field}{suffix}")
        return ""
    if not isinstance(value, str):
        raise PlanValidationError(f"{field} 必须是字符串")
    text = value.strip()
    if not text and required:
        suffix = f"；{hint}" if hint else ""
        raise PlanValidationError(f"步骤缺少 {field}{suffix}")
    return text


def validate_plan(
    arguments: Any,
    *,
    allowed_tools: set[str],
    tool_schemas: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """校验并归一化 `{objective, steps:[{id, tool, action, arguments, note}]}`。

    ``tool_schemas``（见 ``tool_parameter_schemas``）非空时，步骤 arguments 会先按
    工具的扁平字段白名单归一化（issue #94），再对照该工具声明的 parameters 校验；
    raw arguments 原样透传（runner 的 raw/validated 配对依赖这一点）。
    """
    if not isinstance(arguments, dict):
        raise PlanValidationError("计划必须是一个 JSON 对象")
    objective = _clean_text(arguments.get("objective"), field="objective", required=True)
    schemas = tool_schemas if isinstance(tool_schemas, dict) else {}

    raw_steps = arguments.get("steps")
    if isinstance(raw_steps, str):
        # issue #223：模型把数组写成了 JSON 字符串。只回「必须是非空数组」时重试轮
        # 拿不到可操作信息，实测模型会原样复制上一轮的畸形序列化（6091→6092 字符）。
        raise PlanValidationError(
            "steps 必须是 JSON 数组本身，不能是数组的字符串形式："
            '请直接给 [{"id":"s1","tool":"...","arguments":{...}}]，不要再序列化一次'
        )
    if not isinstance(raw_steps, list) or not raw_steps:
        raise PlanValidationError("steps 必须是非空数组")
    if len(raw_steps) > MAX_PLAN_STEPS:
        raise PlanValidationError(f"steps 数量 {len(raw_steps)} 超过上限 {MAX_PLAN_STEPS}")

    seen: set[str] = set()
    steps: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            raise PlanValidationError(f"第 {index} 步必须是 JSON 对象")
        step_id = _clean_text(
            raw.get("id"),
            field=f"第 {index} 步的 id",
            required=True,
            hint=(
                '每一步必须是 {"id":"s1","tool":"<工具名>","arguments":{...}} 这样的对象：'
                "id 与 tool 必须与 arguments 平级，工具参数不要提到 step 顶层"
            ),
        )
        if step_id in seen:
            raise PlanValidationError(f"步骤 id 重复：{step_id}")
        seen.add(step_id)

        tool = _clean_text(
            raw.get("tool"),
            field=f"步骤 {step_id} 的 tool",
            required=True,
            hint=(
                '每一步必须是 {"id":"s1","tool":"<工具名>","arguments":{...}} 这样的对象：'
                "tool 是必填的工具名，不要省略"
            ),
        )
        if tool in EXCLUDED_PLAN_TOOLS:
            raise PlanValidationError(f"工具 {tool} 不允许出现在计划中：它需要模型自备 JSON 正文")
        if tool not in allowed_tools:
            raise PlanValidationError(
                f"步骤 {step_id} 引用了本回合未启用的工具：{tool}。"
                f"可用工具：{', '.join(sorted(allowed_tools)) or '（无）'}"
            )

        raw_arguments = raw.get("arguments")
        if raw_arguments is None:
            raw_arguments = {}
        if not isinstance(raw_arguments, dict):
            raise PlanValidationError(f"步骤 {step_id} 的 arguments 必须是 JSON 对象")

        action = _clean_text(raw.get("action"), field=f"步骤 {step_id} 的 action", required=False)
        if tool in ACTION_BEARING_TOOLS:
            if not action:
                raise PlanValidationError(f"步骤 {step_id} 的 {tool} 必须给出 action")
            if action not in AGENT_TASK_ACTION_TYPES:
                raise PlanValidationError(
                    f"步骤 {step_id} 使用了未知 action：{action}。"
                    f"允许：{', '.join(sorted(AGENT_TASK_ACTION_TYPES))}"
                )

        schema = schemas.get(tool)
        if isinstance(schema, dict):
            problem = _step_arguments_error(step_id, tool, raw_arguments, schema, action)
            if problem:
                raise PlanValidationError(problem)

        steps.append({
            "id": step_id,
            "tool": tool,
            "action": action or None,
            "arguments": raw_arguments,
            "note": _clean_text(raw.get("note"), field="note", required=False),
        })

    return {"objective": objective, "steps": steps}
