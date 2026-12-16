"""局部重写与尾块装配纯函数模块（供 API 与自愈服务共用）。"""
import re
from typing import Optional

from app.logger import get_logger
from app.services.chapter_context_service import extract_world_hard_limits
from app.services.chapter_generation_guard import length_guidance_range
from app.services.prompt_service import PromptService
from app.services.style_anchors import ANCHOR_HEADER
from app.services.style_profile import (
    extract_rendered_do_items,
    extract_rendered_ending_habits,
    extract_rendered_impression,
    extract_rendered_metrics,
    extract_rendered_rare_markers,
    extract_rendered_signature_words,
    render_style_tail_block,
    style_content_language,
)

__all__ = [
    "STYLE_CORE_RULES_HEADER",
    "strip_anchor_block",
    "extract_style_core_rules",
    "_extract_anchor_block",
    "_length_floor_note",
    "_append_style_tail",
    "_append_hard_limits_tail",
    "_append_partial_tail_blocks",
    "build_partial_rewrite_prompt",
    "CONTINUE_PREFIXES_TO_REMOVE",
    "_clean_partial_generated_text",
]

logger = get_logger(__name__)

STYLE_CORE_RULES_HEADER = "【核心文风】"

_KNOWN_STYLE_SECTION_AFTER_ANCHOR_RE = re.compile(
    r"(?:^|\n)[ \t]*【(?:核心文风|文笔画像|写作规格|写作禁区|世界规则硬红线|硬红线|篇幅引导|风格要求|叙事风格|语言风格|节奏控制|禁止事项)"
)


def strip_anchor_block(text: Optional[str]) -> str:
    """从风格文本中剥离语感锚点段（仅保留风格规则本体），避免在 System Prompt 中重复注入。"""
    body = text or ""
    index = body.find(ANCHOR_HEADER)
    if index < 0:
        return body.strip()
    return body[:index].strip()


def extract_style_core_rules(
    style_content: Optional[str],
    *,
    max_chars: int = 150,
) -> str:
    """从无结构化画像的自由文本风格中确定性提取 `【核心文风】` 节（超限截断并告警）。"""
    body = strip_anchor_block(style_content)
    if not body:
        return ""
    index = body.find(STYLE_CORE_RULES_HEADER)
    if index < 0:
        return ""
    after = body[index + len(STYLE_CORE_RULES_HEADER):]
    next_section = after.find("\n【")
    section = (after[:next_section] if next_section >= 0 else after).strip()
    if not section:
        return ""
    if max_chars > 0 and len(section) > max_chars:
        logger.warning(
            f"⚠️ 【核心文风】内容长度 {len(section)} 字超过上限 {max_chars} 字，已确定性截断"
        )
        return section[:max_chars].rstrip()
    return section


def _extract_anchor_block(text: str) -> str:
    """从风格内容里取出「原文语感锚点」段（没有则空串）。

    匹配的是 `style_anchors.ANCHOR_HEADER`（标题的唯一来源，全串匹配）。定位不到却
    见到"语感锚点"字样时留 warning：那说明渲染头被改过而这里没同步，锚点会静默消失。
    """
    body = text or ""
    index = body.find(ANCHOR_HEADER)
    if index < 0:
        if "语感锚点" in body:
            logger.warning(
                "⚠️ 风格内容里出现「语感锚点」但无法按渲染头定位，原文样本未注入"
                "（检查 style_anchors.ANCHOR_HEADER 是否被改过而这里没同步）"
            )
        return ""
    block = body[index:].strip()
    if _KNOWN_STYLE_SECTION_AFTER_ANCHOR_RE.search(block[len(ANCHOR_HEADER):]):
        logger.warning(
            "⚠️ 原文锚点段之后还有其它【…】小节，已被一并当作样本复制进尾块"
            "（锚点应为 style_content 的最后一块）"
        )
    return block


def _length_floor_note(target_chars: Optional[int], language: str) -> str:
    """生成「篇幅引导」近因尾注（target ± 15%，不做硬限）；无目标字数时返回空串。

    这段文本贴在 User Prompt 最末尾（最强近因位置），必须与
    ``chapter_generation_guard.length_guidance_range`` 同源：模板里即使残留旧口径，
    模型最后读到的仍是这里的区间。
    """
    guidance = length_guidance_range(target_chars)
    if not guidance:
        return ""
    low, high = guidance
    target = int(target_chars)
    if (language or "").lower().startswith("en"):
        return (
            f"\n\n【Length guidance】Target about {target} characters for this chapter "
            f"(acceptable range {low}–{high}). Close the chapter naturally once it is met: "
            "do not pad with filler, do not cut off a scene mid-way, and do not write this "
            "chapter's ending into the next chapter's plot. Start writing now."
        )
    return (
        f"\n\n【篇幅引导】本章目标约 {target} 字，可接受区间约 {low}–{high} 字"
        f"（明显低于 {low} 视为偏短，高于 {high} 视为偏长）。"
        "达标即可自然收束：不要为凑字数注水，也不要在情节未完成时草草收尾，"
        "更不要抢写下一章大纲中的情节。现在开始创作本章正文。"
    )


def _append_style_tail(
    prompt: str,
    style_content: Optional[str],
    target_chars: Optional[int] = None,
) -> str:
    """把实测「写作规格」+ 语感锚点贴在用户提示词末尾（近因位置）。"""
    text = style_content or ""
    metrics = extract_rendered_metrics(text)
    language = style_content_language(text)
    impression = extract_rendered_impression(text)
    rare_markers = extract_rendered_rare_markers(text)
    signature_words = extract_rendered_signature_words(text)
    do_items = extract_rendered_do_items(text)
    ending_habits = extract_rendered_ending_habits(text)
    block = render_style_tail_block(
        metrics,
        language=language,
        impression=impression,
        rare_markers=rare_markers,
        signature_words=signature_words,
        do_items=do_items,
        ending_habits=ending_habits,
    )
    if not block and ("文笔画像" in text or "style profile" in text.lower()):
        # 有画像却取不到指标 = 渲染措辞与正则脱节，尾块会静默消失（回到被上下文稀释的
        # 原始缺陷）。这里必须留痕，不能静默退化。
        logger.warning("⚠️ 画像量化指标解析失败，写作规格尾块未注入（检查渲染措辞与正则是否一致）")

    if not block:
        core_rules = extract_style_core_rules(text)
        if core_rules:
            block = f"【核心文风（近因提醒）】\n{core_rules}"

    anchor = _extract_anchor_block(text)
    if anchor and anchor not in block:
        sample_hint = "以下为本书原文语感样本：只模仿句法与叙述节奏，禁止复述、改写或引用其中内容。"
        block = f"{block}\n\n{sample_hint}\n{anchor}" if block else f"{sample_hint}\n{anchor}"
    floor_note = _length_floor_note(target_chars, language)
    if floor_note:
        # 篇幅软提倡对"有没有画像"都成立：它参考的是篇幅，不是文风。
        block = f"{block}{floor_note}" if block else floor_note.strip()
    return f"{prompt}\n{block}" if block else prompt


def _append_hard_limits_tail(prompt: str, hard_limits: Optional[str]) -> str:
    """把从 world_rules【硬红线】提取的硬边界追加在风格尾块之前（P0 近因位置）。"""
    text = (hard_limits or "").strip()
    if not text:
        return prompt
    return (
        prompt
        + "\n\n<hard_limits priority=\"P0\">\n"
        + "【世界规则硬红线 - 严禁突破】\n"
        + "（以下硬红线属幕后隐性护栏：严禁突破，亦严禁原句照抄进正文或机械报数字/报境界）\n"
        + text
        + "\n</hard_limits>"
    )


def _append_partial_tail_blocks(
    prompt: str,
    *,
    world_rules: Optional[str] = None,
    style_content: Optional[str] = None,
) -> str:
    """统一装配局部重写 / 续写路径的近因尾块（hard_limits → 无篇幅下限的 style_tail）。"""
    prompt = _append_hard_limits_tail(prompt, extract_world_hard_limits(world_rules))
    prompt = _append_style_tail(prompt, style_content)
    return prompt


def build_partial_rewrite_prompt(
    *,
    template: str,
    context_before: str,
    selected_text: str,
    context_after: str,
    user_instructions: str,
    length_requirement: str,
    style_content: Optional[str] = None,
    world_rules: Optional[str] = None,
    content_language: Optional[str] = None,
    project_overlays_block: str = "",
) -> str:
    """构建局部重写完整 Prompt（纯函数，供 HTTP 局部重写与后续自动定向修复共用）。"""
    prompt = PromptService.format_prompt(
        template,
        context_before=context_before if context_before else "（这是章节开头）",
        original_word_count=len(selected_text),
        selected_text=selected_text,
        context_after=context_after if context_after else "（这是章节结尾）",
        user_instructions=user_instructions,
        length_requirement=length_requirement,
        style_content=style_content if style_content else "保持与原文一致的叙事风格",
        content_language=content_language,
        project_overlays_block=project_overlays_block,
    )
    return _append_partial_tail_blocks(
        prompt,
        world_rules=world_rules,
        style_content=style_content,
    )


CONTINUE_PREFIXES_TO_REMOVE = [
    "重写后：", "重写后:", "改写后：", "改写后:",
    "以下是重写后的内容：", "以下是重写后的内容:",
    "重写内容：", "重写内容:"
]


def _clean_partial_generated_text(text: str) -> str:
    """清理生成输出：strip → 常见AI前缀 → 首尾引号（rewrite/continue 共用）。"""
    text = text.strip()
    for prefix in CONTINUE_PREFIXES_TO_REMOVE:
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if (text.startswith('"') and text.endswith('"')) or \
       (text.startswith("'") and text.endswith("'")):
        text = text[1:-1]
    if (text.startswith('「') and text.endswith('」')) or \
       (text.startswith('『') and text.endswith('』')):
        text = text[1:-1]
    return text
