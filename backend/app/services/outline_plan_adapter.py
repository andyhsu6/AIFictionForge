"""大纲/章节规划统一读取适配层（纯函数，无数据库依赖）。

两种历史数据结构在这里收敛为同一份 **canonical plan**（键名取 1-N 侧）：

- `outline.structure`（1-1 模式）：scenes / characters / key_points / emotion / goal / summary
- `chapter.expansion_plan`（1-N 模式）：key_events / character_focus / emotional_tone /
  narrative_goal / conflict_type / estimated_words / scenes

规则：

- `plot_summary` 的唯一事实源是 `Chapter.summary` 列；旧数据若在 `expansion_plan` 里
  自带 `plot_summary`，只在 summary 为空时兜底，避免陈旧副本盖掉新摘要。
- `key_points` / `key_events` 互为输入别名，canonical 只保留 `key_events`。
- `characters` / `character_focus` 统一成名称字符串列表；组织名单独放进可选的
  `organization_focus`（为空时不出现该键）。
- 占位值（`未设定` / `未知` / `无` 等）一律视为空。
"""

from __future__ import annotations

import json
from typing import Any, Optional

from app.services.outline_metadata_service import normalize_characters

PLACEHOLDER_VALUES = {"", "未设定", "未知", "待定", "无", "none", "n/a"}

#: 适配层认识的全部键（含输入别名），写入侧据此区分「未识别的旧键」。
PLAN_KEYS = frozenset({
    "plot_summary",
    "key_events",
    "key_points",
    "character_focus",
    "organization_focus",
    "emotional_tone",
    "narrative_goal",
    "conflict_type",
    "estimated_words",
    "scenes",
    "stop_boundary",
})

DEFAULT_LABELS = {
    "plot_summary": "【章节概要】",
    "key_events": "【关键事件】",
    "character_focus": "【角色焦点】",
    "scenes": "【场景设定】",
    "emotional_tone": "【情感基调】",
    "narrative_goal": "【叙事目标】",
    "conflict_type": "【冲突类型】",
    "stop_boundary": "【收束边界】",
}


# ==================== 基础归一 ====================


def _text(value: Any) -> str:
    """占位值归一为空字符串，其余去首尾空白。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in PLACEHOLDER_VALUES else text


def _text_list(value: Any) -> list[str]:
    """列表项压缩为字符串列表；字典取 name/content/title/event 之一。"""
    if not value:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    result: list[str] = []
    for item in items:
        if isinstance(item, dict):
            candidate = (
                item.get("name")
                or item.get("content")
                or item.get("title")
                or item.get("event")
            )
        else:
            candidate = item
        text = _text(candidate)
        if text:
            result.append(text)
    return result


def _to_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _split_characters(
    value: Any,
    *,
    infer_type_from_string: bool = False,
) -> tuple[list[str], list[str]]:
    """拆分并去重角色/组织名称；复用 outline_metadata_service.normalize_characters 统一规则。"""
    entries = normalize_characters(
        value,
        infer_type_from_string=infer_type_from_string,
        allow_scalar=True,
        fallback_name_keys=("content", "title"),
    )
    characters: list[str] = []
    organizations: list[str] = []
    for entry in entries:
        if entry["type"] == "organization":
            organizations.append(entry["name"])
        else:
            characters.append(entry["name"])
    return characters, organizations


def _normalize_scenes(value: Any) -> list:
    """scenes 原样规整：字符串保留字符串，对象保留对象，占位字符串丢弃。"""
    if not value:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    scenes: list = []
    for item in items:
        if isinstance(item, dict):
            scenes.append(dict(item))
        else:
            text = _text(item)
            if text:
                scenes.append(text)
    return scenes


def _finalize(
    *,
    plot_summary: Any = "",
    key_events: Any = None,
    character_focus: Any = None,
    organization_focus: Any = None,
    emotional_tone: Any = "",
    narrative_goal: Any = "",
    conflict_type: Any = "",
    estimated_words: Any = 0,
    scenes: Any = None,
    stop_boundary: Any = "",
) -> dict:
    plan = {
        "plot_summary": _text(plot_summary),
        "key_events": _text_list(key_events),
        "character_focus": _text_list(character_focus),
        "emotional_tone": _text(emotional_tone),
        "narrative_goal": _text(narrative_goal),
        "conflict_type": _text(conflict_type),
        "estimated_words": _to_int(estimated_words),
        "scenes": _normalize_scenes(scenes),
    }
    organizations = _text_list(organization_focus)
    if organizations:
        plan["organization_focus"] = organizations
    boundary = _text(stop_boundary)
    if boundary:
        plan["stop_boundary"] = boundary
    return plan


def _parse_plan(raw: Any) -> Optional[dict]:
    """把 JSON 字符串 / dict 解析成 dict；失败或非对象返回 None。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


# ==================== 两个来源 ====================


def from_structure(
    structure: Optional[dict],
    *,
    summary: str = "",
    target_word_count: int = 0,
) -> dict:
    """把 1-1 的 `outline.structure` 转成 canonical plan。"""
    data = structure if isinstance(structure, dict) else {}
    # 1-1 structure.characters 历史含纯字符串条目，与 outlines/metadata_service 一致按组织关键词推断
    characters, organizations = _split_characters(
        data.get("characters"), infer_type_from_string=True
    )
    return _finalize(
        # 章节摘要优先；structure 自带的 summary 仅作兜底
        plot_summary=_text(summary) or data.get("summary"),
        # key_points 是 canonical 键，占位值不算；缺失时才回退 key_events
        key_events=_text_list(data.get("key_points")) or data.get("key_events"),
        character_focus=characters,
        organization_focus=organizations,
        emotional_tone=data.get("emotion") or data.get("emotional_tone"),
        narrative_goal=data.get("goal") or data.get("narrative_goal"),
        conflict_type=data.get("conflict_type"),
        estimated_words=target_word_count,
        scenes=data.get("scenes"),
        stop_boundary=data.get("stop_boundary"),
    )


def from_expansion_plan(plan: Optional[dict], *, summary: str = "") -> dict:
    """把 1-N 的 `chapter.expansion_plan` 归一成 canonical plan。

    `plot_summary` 以 `summary`（Chapter.summary）为准；旧数据自带的
    `plot_summary` 只在 summary 为空时兜底。
    """
    data = plan if isinstance(plan, dict) else {}
    characters, organizations = _split_characters(
        data.get("character_focus"), infer_type_from_string=False
    )
    if not organizations:
        org_entries = normalize_characters(
            data.get("organization_focus"),
            infer_type_from_string=False,
            allow_scalar=True,
            fallback_name_keys=("content", "title", "event"),
        )
        organizations = [entry["name"] for entry in org_entries]
    return _finalize(
        plot_summary=_text(summary) or data.get("plot_summary"),
        key_events=_text_list(data.get("key_events")) or data.get("key_points"),
        character_focus=characters,
        organization_focus=organizations,
        emotional_tone=data.get("emotional_tone"),
        narrative_goal=data.get("narrative_goal"),
        conflict_type=data.get("conflict_type"),
        estimated_words=data.get("estimated_words"),
        scenes=data.get("scenes"),
        stop_boundary=data.get("stop_boundary"),
    )


def to_storage_plan(
    plan: Optional[dict],
    *,
    summary: str = "",
    keep_unknown: bool = True,
    default_estimated_words: int = 3000,
) -> dict:
    """写入侧归一：canonical 键名 + 保留未识别的旧键，且不落 `plot_summary`。

    `plot_summary` 的唯一来源是 `Chapter.summary` 列，写进 expansion_plan 会形成
    第二份可陈旧的副本（摘要更新后旧值仍被优先读到），因此这里剔除。

    `estimated_words` 缺失/非正数时写成 `default_estimated_words`：写入侧契约要求
    正数（请求模型 `ge=500`），而 0 是「未知」的读取态，不该落库。

    `keep_unknown=False` 用于整份重写的场景（如剧情展开生成），只保留 canonical 键。
    """
    data = plan if isinstance(plan, dict) else {}
    stored = from_expansion_plan(data, summary=summary)
    stored.pop("plot_summary", None)
    if stored.get("estimated_words", 0) <= 0:
        stored["estimated_words"] = default_estimated_words
    if keep_unknown:
        for key, value in data.items():
            if key not in PLAN_KEYS:
                stored[key] = value
    return stored


#: 旧稿摘要污染的最小长度：`Chapter.summary` 的合法规划概要通常远短于百字，
#: 只有「正文前 300 字逐字副本」这种形态才值得怀疑。
DRAFT_SUMMARY_MIN_CHARS = 100


def is_summary_from_draft_content(summary: Optional[str], content: Optional[str]) -> bool:
    """`summary` 是否是正文开头的逐字前缀副本（历史生成落库留下的旧稿污染）。

    旧版三条生成路径会用正文前 300 字覆写 `Chapter.summary`；这份副本描述的是
    「正文怎么开头」，不是「本章规划是什么」，一旦进入 `plot_summary` 就会以
    `<outline priority="P0">【章节概要】` 的身份劫持本章大纲。
    """
    normalized_summary = " ".join((summary or "").split())
    normalized_content = " ".join((content or "").split())
    if len(normalized_summary) < DRAFT_SUMMARY_MIN_CHARS or not normalized_content:
        return False
    return normalized_content.startswith(normalized_summary)


def resolve_plan(chapter: Any, outline: Any = None, target_word_count: int = 0) -> dict:
    """唯一读取入口：有 expansion_plan 用 plan，否则用 outline.structure。

    入口处统一过滤旧稿摘要污染：只要 `Chapter.summary` 与当前正文开头逐字一致，
    就视为「没有规划概要」，让 `expansion_plan` / `outline` 的规划重新生效。
    存量库不必先清洗——重生成已写章节时不会再被旧稿劫持（issue #334）。
    """
    summary = _text(getattr(chapter, "summary", None))
    if is_summary_from_draft_content(summary, getattr(chapter, "content", None)):
        summary = ""
    plan = _parse_plan(getattr(chapter, "expansion_plan", None))
    if plan is not None:
        return from_expansion_plan(plan, summary=summary)

    structure = _parse_plan(getattr(outline, "structure", None))
    fallback_summary = summary or _text(getattr(outline, "content", None))
    return from_structure(
        structure,
        summary=fallback_summary,
        target_word_count=target_word_count,
    )


# ==================== 渲染 ====================


_STRUCTURED_SCENE_KEYS = frozenset({
    "location_time",
    "cast_and_stance",
    "scene_goal",
    "beats",
    "guardrails",
    "exit_state",
})


def _format_scene(scene: Any) -> str:
    if isinstance(scene, dict):
        if any(key in scene for key in _STRUCTURED_SCENE_KEYS):
            parts: list[str] = []
            location_time = _text(scene.get("location_time")) or _text(scene.get("location"))
            if location_time:
                parts.append(location_time)
            cast = _text_list(scene.get("cast_and_stance")) or _text_list(scene.get("characters"))
            if cast:
                parts.append(f"出场与立场：{'、'.join(cast)}")
            goal = _text(scene.get("scene_goal")) or _text(scene.get("purpose"))
            if goal:
                parts.append(f"目标：{goal}")
            beats = _text_list(scene.get("beats"))
            if beats:
                parts.append(f"节拍：{' → '.join(beats)}")
            guardrails = _text_list(scene.get("guardrails"))
            if guardrails:
                parts.append(f"边界：{'；'.join(guardrails)}")
            exit_state = _text(scene.get("exit_state"))
            if exit_state:
                parts.append(f"收束状态：{exit_state}")
            return "；".join(parts)

        location = _text(scene.get("location"))
        characters = _text_list(scene.get("characters"))
        purpose = _text(scene.get("purpose"))
        head = location
        if characters:
            joined = "、".join(characters)
            head = f"{head}（{joined}）" if head else f"角色：{joined}"
        if purpose:
            return f"{head}：{purpose}" if head else purpose
        return head
    return _text(scene)


def render_plan_text(plan: dict, labels: Optional[dict] = None) -> str:
    """把 canonical plan 渲染成提示词文本；空字段跳过，顺序稳定。"""
    data = plan if isinstance(plan, dict) else {}
    titles = {**DEFAULT_LABELS, **(labels or {})}

    blocks: list[str] = []

    def add(key: str, body: str) -> None:
        if body:
            blocks.append(f"{titles[key]}\n{body}")

    add("plot_summary", _text(data.get("plot_summary")))
    add("key_events", "\n".join(f"- {item}" for item in _text_list(data.get("key_events"))))
    add("character_focus", "\n".join(f"- {item}" for item in _text_list(data.get("character_focus"))))
    scene_lines = [_format_scene(item) for item in _normalize_scenes(data.get("scenes"))]
    add("scenes", "\n".join(f"- {line}" for line in scene_lines if line))
    add("emotional_tone", _text(data.get("emotional_tone")))
    add("narrative_goal", _text(data.get("narrative_goal")))
    add("conflict_type", _text(data.get("conflict_type")))
    add("stop_boundary", _text(data.get("stop_boundary")))
    return "\n\n".join(blocks)
