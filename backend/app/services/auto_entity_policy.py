"""大纲/向导"自动创建缺失角色与组织"的开关策略（叶子模块）。

抽成独立模块的原因：`api.outlines` 与 `api.wizard_stream` 都在模块级 import
`memory_service`（会加载 ONNX embedding 模型），任何直接 import 它们的测试都无法
进入 CI 精选子集；策略放在这里才能被 CI 覆盖。
"""
from __future__ import annotations

from typing import Any, Mapping

FIELD_NAME = "auto_create_missing_entities"

# 默认关闭：大纲里出现未建档角色/组织时只提示候选名，除非调用方显式 opt-in
DEFAULT_AUTO_CREATE_MISSING_ENTITIES = False


def auto_create_missing_entities_enabled(data: Mapping[str, Any] | None) -> bool:
    """读取请求体开关：缺省 / None / False 一律关闭。"""
    if not data:
        return DEFAULT_AUTO_CREATE_MISSING_ENTITIES
    return bool(data.get(FIELD_NAME, DEFAULT_AUTO_CREATE_MISSING_ENTITIES))
