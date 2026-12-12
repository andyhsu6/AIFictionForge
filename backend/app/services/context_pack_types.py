"""项目上下文分块类型（叶子模块）。

刻意放在独立模块、且不 import 任何 app 内其它模块：
`chapter_context_service`（要导出 to_context_pack）与 `project_context_pack`
（要用 extract_world_hard_limits）互相需要对方，若把 dataclass 放在任一侧都会形成
顶层循环 import。
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Optional


@dataclass(frozen=True)
class ContextBlock:
    """一个可独立计量的上下文分块（Phase 4 Prompt Inspector 的数据形状）。"""

    key: str
    label: str
    content: str
    source: str = ""

    @property
    def char_count(self) -> int:
        return len(self.content)


@dataclass
class ProjectContextPack:
    """统一项目上下文快照：世界观 / 角色 / 大纲 / 前文 / 记忆 / 伏笔 / 外部参考。"""

    world_summary: str = ""
    world_hard_limits: Optional[str] = None
    characters_summary: str = ""
    outline_context: str = ""
    previous_context: str = ""
    memories: str = ""
    foreshadows: str = ""
    reference_knowledge: str = ""

    _LABELS = {
        "world_summary": ("world", "世界观"),
        "world_hard_limits": ("world_hard_limits", "硬红线"),
        "characters_summary": ("characters", "角色与组织"),
        "outline_context": ("outline", "大纲"),
        "previous_context": ("previous_context", "前文衔接"),
        "memories": ("memories", "相关记忆"),
        "foreshadows": ("foreshadows", "伏笔"),
        "reference_knowledge": ("reference_knowledge", "外部参考资料"),
    }

    def blocks(self) -> list:
        """只对非空内容产出块；空字符串与 None 一律跳过（不留空区块）。"""
        result = []
        for field in fields(self):
            content = getattr(self, field.name)
            if not isinstance(content, str):
                continue
            if not content.strip():
                continue
            key, label = self._LABELS[field.name]
            result.append(
                ContextBlock(
                    key=key,
                    label=label,
                    content=content,
                    source=field.name,
                )
            )
        return result

    def total_chars(self) -> int:
        return sum(block.char_count for block in self.blocks())
