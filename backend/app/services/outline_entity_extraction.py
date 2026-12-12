"""从大纲 structure 中抽取实体名（角色/组织）的共享解析器。

`AUTO_CHARACTER_*` 与 `AUTO_ORGANIZATION_*` 两条链路各自复制过一份等价解析逻辑，
口径容易漂移；同时只读检测（默认关闭自动建实体时只提示候选名）也需要同一份解析。
"""
from __future__ import annotations

from typing import Iterable


def collect_outline_entity_names(
    outline_data_list: Iterable,
    *,
    entity_type: str,
) -> tuple[set, dict]:
    """返回 (名称集合, {名称: [出现上下文, ...]})。

    兼容两种格式：
    - 新格式：``{"name": "...", "type": "character"|"organization"}``；
    - 旧格式：纯字符串（仅 entity_type == "character" 时收录）。
    """
    names: set = set()
    context: dict = {}

    for outline_item in outline_data_list or ():
        if not isinstance(outline_item, dict):
            continue
        entries = outline_item.get("characters", [])
        if not isinstance(entries, list):
            continue
        summary = outline_item.get("summary", "") or outline_item.get("content", "")
        title = outline_item.get("title", "")

        for entry in entries:
            if isinstance(entry, dict):
                if entry.get("type", "character") != entity_type:
                    continue
                name = (entry.get("name") or "").strip()
            elif isinstance(entry, str) and entity_type == "character":
                name = entry.strip()
            else:
                continue

            if not name:
                continue
            names.add(name)
            context.setdefault(name, []).append(f"《{title}》: {summary[:200]}")

    return names, context
