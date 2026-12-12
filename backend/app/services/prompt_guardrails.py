"""跨模板共享的提示词护栏段（单一真源）。

背景：章节生成、章节重写、局部改写/续写、大纲生成与大纲展开原本各自复制了
同一批约束（称谓辈分、反原句照抄、反数值化、反震惊体、输出卫生、衔接边界），
一处修改另一处不跟，久而久之口径互相矛盾。这里把它们收敛为常量，由各模板
以「追加尾段」的方式引用（追加而非内联，避免把 rewrite-only 语义塞进生成模板）。

注意：这些常量会被拼进 `PromptService` 的 `.format()` 模板，**文本里不能出现
未转义的花括号**，否则渲染时会被当作占位符。
"""
from __future__ import annotations

PROSE_STYLE_AND_RULE_GUARDRAILS = """<guardrails priority="P1">
【文风与规则护栏】
✅ 角色对话与叙述语气、称谓须贴合其年龄、阅历、身份地位与师门/血缘/官职辈分
✅ 世界观设定、力量边界与外部参考资料须内化为动作、体感与环境细节，而非说明书式转述
❌ 原句照抄世界规则、设定参数或参考资料条目，或非剧情必需地反复报年龄、成数、比例、境界
❌ 使用震惊体/透视眼直接报修为，或连续堆叠"淡淡道""冷冷道"等高频机械对话标签
❌ 无依据地降智、脸谱化抹黑配角，或让角色违背既有立场与关系设定
</guardrails>"""

PROSE_OUTPUT_HYGIENE_GUARDRAILS = """<output_hygiene priority="P1">
【输出卫生】
❌ 不输出章节标题、序号或任何元信息（含"第X章"标题行）
❌ 不使用"总之""综上所述"等 AI 常见总结语
❌ 不在结尾处使用开放式反问或"欲知后事如何"式收尾
❌ 不添加作者注释、创作说明或免责声明
</output_hygiene>"""

CONTINUITY_GUARDRAILS = """<continuity priority="P0">
【衔接与边界硬规则】
✅ 本章第一段必须紧接上一章结尾的时间、地点、人物状态与动作继续推进
✅ 检查本章开篇是否与"衔接锚点"内容重复，并确保本章已推进到大纲规划的新事件
❌ 重复上一章已发生的事件（含环境描写与心理活动）
❌ 时间倒流、场景倒带，或重演上一章已完成的仪式、已结束的对话
❌ 提前抢写下一章大纲中的情节
❌ 开篇使用"接上回""书接上文"等说书式过渡
</continuity>"""

PLANNING_GUARDRAILS = """<planning_guardrails priority="P1">
【设定一致性护栏】
✅ 大纲与展开内容必须与既有世界观规则、角色设定、已发生情节保持一致
✅ 角色/组织只在确有必要时出场，出场须承担当前阶段的具体叙事功能
❌ 原句照抄世界规则、设定参数或参考资料条目充当情节
❌ 机械堆砌数值化设定（年龄、成数、比例、境界、亲密度等）代替可验证的事件
❌ 为凑篇幅而注水，或在情节未完时生硬截断
</planning_guardrails>"""

REWRITE_NATURALIZATION_GUARDRAILS = """<naturalize priority="P0">
【自然文学化改写】
✅ 自然文学化改写：修复问题时须转化为自然克制的文学描写与动作细节
❌ 严禁为规避问题而粗暴删光正常场景、环境或人物细节
</naturalize>"""


def compose_guardrails(*sections: str) -> str:
    """按给定顺序拼接护栏段：过滤空白段，以双换行分隔。"""
    cleaned = [section.strip() for section in sections if section and section.strip()]
    return "\n\n".join(cleaned)
