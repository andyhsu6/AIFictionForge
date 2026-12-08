"""章节局部外科自愈（ChapterSurgicalPatcher）。

基于门禁引擎输出的段落级 ``patch_targets``，仅抽取命中的最小相邻段落块，
剥离语感锚点后复用局部重写模板定向修复，并在整轮完成后复验 L1 门禁；
任何异常、长度失真或指标退化均整轮回退初稿，绝不劣化已生成正文。
"""
from __future__ import annotations

import asyncio
import copy
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.logger import get_logger
from app.services.ai_service import is_thinking_model
from app.services.chapter_verify_gate import SOURCE_PRIORITY, run_chapter_verify_gate_l1
from app.services.partial_rewrite_helpers import (
    _clean_partial_generated_text,
    build_partial_rewrite_prompt,
    strip_anchor_block,
)
from app.services.prompt_service import PromptService
from app.services.repetition_detector import split_paragraphs_with_offsets

__all__ = [
    "PatchBlock",
    "select_patch_blocks",
    "apply_patch_blocks",
    "run_surgical_self_heal",
]

logger = get_logger(__name__)

SELF_HEAL_BLOCK_TIMEOUT_SECONDS: float = 45.0
SELF_HEAL_TOTAL_TIMEOUT_SECONDS: float = 90.0
SELF_HEAL_REASONING_EFFORT: str = "low"

_SEVERITY_RANK: dict[str, int] = {
    "high": 3,
    "medium": 2,
    "low": 1,
}


@dataclass
class PatchBlock:
    """一次局部自愈的最小连续段落修补块。"""

    start_para: int
    end_para: int
    start_offset: int
    end_offset: int
    selected_text: str
    context_before: str
    context_after: str
    targets: list[dict[str, Any]]


def _normalize_target(target: Any) -> Optional[dict[str, Any]]:
    if isinstance(target, dict):
        return dict(target)
    if hasattr(target, "to_dict") and callable(target.to_dict):
        converted = target.to_dict()
        if isinstance(converted, dict):
            return dict(converted)
    if hasattr(target, "paragraph_index"):
        return {
            "paragraph_index": getattr(target, "paragraph_index", None),
            "source": getattr(target, "source", ""),
            "severity": getattr(target, "severity", ""),
            "reason": getattr(target, "reason", ""),
            "fix_hint": getattr(target, "fix_hint", ""),
            "matched_text": getattr(target, "matched_text", ""),
            "source_chapters": list(getattr(target, "source_chapters", []) or []),
        }
    return None


def select_patch_blocks(
    content: str,
    patch_targets: Sequence[dict[str, Any]],
    *,
    max_blocks: int = 3,
    max_merged_span: int = 2,
    min_severity: str = "high",
) -> list[PatchBlock]:
    """从门禁定位项中筛选并合并待修补段落块。"""
    if not content or not patch_targets or max_blocks <= 0:
        return []

    paragraphs = split_paragraphs_with_offsets(content)
    if not paragraphs:
        return []

    min_rank = _SEVERITY_RANK.get(str(min_severity).lower(), _SEVERITY_RANK["high"])
    effective_span = max(1, int(max_merged_span))
    total_paras = len(paragraphs)

    grouped_by_para: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for raw_target in patch_targets:
        target = _normalize_target(raw_target)
        if not target:
            continue
        severity = str(target.get("severity", "")).lower()
        if _SEVERITY_RANK.get(severity, 0) < min_rank:
            continue
        para_idx = target.get("paragraph_index")
        if isinstance(para_idx, bool) or not isinstance(para_idx, int):
            continue
        if para_idx < 0 or para_idx >= total_paras:
            continue
        grouped_by_para[para_idx].append(target)

    if not grouped_by_para:
        return []

    sorted_para_indices = sorted(grouped_by_para.keys())

    # 升序合并相邻段落，跨度不超过 max_merged_span
    merged_groups: list[tuple[int, int, list[dict[str, Any]]]] = []
    cur_start = sorted_para_indices[0]
    cur_end = sorted_para_indices[0]
    cur_targets = list(grouped_by_para[cur_start])

    for para_idx in sorted_para_indices[1:]:
        if para_idx == cur_end + 1 and (para_idx - cur_start + 1) <= effective_span:
            cur_end = para_idx
            cur_targets.extend(grouped_by_para[para_idx])
        else:
            merged_groups.append((cur_start, cur_end, cur_targets))
            cur_start = para_idx
            cur_end = para_idx
            cur_targets = list(grouped_by_para[para_idx])
    merged_groups.append((cur_start, cur_end, cur_targets))

    def _group_priority(group: tuple[int, int, list[dict[str, Any]]]) -> tuple[int, int]:
        start_p, _, targets = group
        min_prio = min(
            SOURCE_PRIORITY.get(str(t.get("source", "")), len(SOURCE_PRIORITY))
            for t in targets
        )
        return (min_prio, start_p)

    selected_groups = sorted(merged_groups, key=_group_priority)[:max_blocks]
    selected_groups.sort(key=lambda g: g[0])

    blocks: list[PatchBlock] = []
    for start_p, end_p, targets in selected_groups:
        start_offset = paragraphs[start_p][1]
        end_offset = paragraphs[end_p][2]
        context_before = paragraphs[start_p - 1][3] if start_p > 0 else ""
        context_after = paragraphs[end_p + 1][3] if end_p + 1 < total_paras else ""
        blocks.append(
            PatchBlock(
                start_para=start_p,
                end_para=end_p,
                start_offset=start_offset,
                end_offset=end_offset,
                selected_text=content[start_offset:end_offset],
                context_before=context_before,
                context_after=context_after,
                targets=targets,
            )
        )
    return blocks


def apply_patch_blocks(
    original_text: str,
    replacements: Sequence[tuple[PatchBlock, str]],
) -> str:
    """按字节/字符偏移逆序原地替换修补块，保持其余段落与换行结构无损。"""
    if not replacements:
        return original_text
    result = original_text
    for block, new_text in sorted(
        replacements,
        key=lambda item: item[0].start_offset,
        reverse=True,
    ):
        result = result[: block.start_offset] + new_text + result[block.end_offset :]
    return result


def _build_block_instructions(targets: Sequence[dict[str, Any]]) -> str:
    """仅注入当前块命中项的 reason 与 fix_hint（绝不引入全量词表）。"""
    lines: list[str] = []
    for idx, target in enumerate(targets, 1):
        reason = str(target.get("reason") or "").strip()
        fix_hint = str(target.get("fix_hint") or "").strip()
        if reason and fix_hint:
            lines.append(f"{idx}. 问题：{reason}；修改方向：{fix_hint}")
        elif reason:
            lines.append(f"{idx}. 问题：{reason}")
        elif fix_hint:
            lines.append(f"{idx}. 修改方向：{fix_hint}")
    issue_text = "\n".join(lines) if lines else "1. 问题：当前段落存在表达瑕疵；修改方向：保持自然通顺。"
    return (
        "请精准修复以下问题：\n"
        f"{issue_text}\n"
        "约束：只修复上述问题，不改动剧情走向与大致篇幅，仅输出改写后正文。"
    )


def _make_self_heal_summary(
    *,
    attempted: bool,
    patched_blocks: int,
    patched_paragraphs: list[int],
    rolled_back: bool,
    rollback_reason: Optional[str],
    before_high_hits: int,
    after_high_hits: int,
    l2_reverified: Optional[bool],
) -> dict[str, Any]:
    return {
        "attempted": attempted,
        "patched_blocks": patched_blocks,
        "patched_paragraphs": patched_paragraphs,
        "rolled_back": rolled_back,
        "rollback_reason": rollback_reason,
        "before_high_hits": before_high_hits,
        "after_high_hits": after_high_hits,
        "l2_reverified": l2_reverified,
    }


def _count_l2_high_targets(patch_targets: Sequence[Any]) -> int:
    count = 0
    for item in patch_targets or ():
        target = _normalize_target(item)
        if (
            target
            and target.get("source") == "contract_l2"
            and str(target.get("severity", "")).lower() == "high"
        ):
            count += 1
    return count


async def run_surgical_self_heal(
    db: AsyncSession,
    *,
    ai_service: Any,
    user_id: str,
    project: Any,
    chapter: Any,
    content: str,
    gate_report: dict[str, Any],
    style_content: Optional[str] = None,
    content_language: str = "zh",
    model: Optional[str] = None,
    max_blocks: int = 3,
    reasoning_effort: Optional[str] = SELF_HEAL_REASONING_EFFORT,
    block_timeout_seconds: Optional[float] = SELF_HEAL_BLOCK_TIMEOUT_SECONDS,
    total_timeout_seconds: Optional[float] = SELF_HEAL_TOTAL_TIMEOUT_SECONDS,
) -> tuple[str, dict[str, Any]]:
    """对门禁命中的高危段落执行至多一轮外科手术式局部自愈。"""
    initial_copy = copy.deepcopy(gate_report) if isinstance(gate_report, dict) else {}

    before_hard_script = int(initial_copy.get("hard_hit_count", 0) or 0) + int(
        initial_copy.get("script_hit_count", 0) or 0
    )
    before_l1_high = before_hard_script + int(
        initial_copy.get("repetition_hit_count", 0) or 0
    )
    raw_targets = initial_copy.get("patch_targets") or []
    if initial_copy.get("contract_l2_hit_count") is not None:
        before_l2 = int(initial_copy.get("contract_l2_hit_count") or 0)
    else:
        before_l2 = _count_l2_high_targets(raw_targets)
    before_high_hits = before_l1_high + before_l2

    if (
        not gate_report
        or not initial_copy.get("available", True)
        or initial_copy.get("passed")
        or ai_service is None
    ):
        initial_copy["self_heal"] = _make_self_heal_summary(
            attempted=False,
            patched_blocks=0,
            patched_paragraphs=[],
            rolled_back=False,
            rollback_reason=None,
            before_high_hits=before_high_hits,
            after_high_hits=before_high_hits,
            l2_reverified=None,
        )
        return content, initial_copy

    blocks = select_patch_blocks(content, raw_targets, max_blocks=max_blocks)
    if not blocks:
        initial_copy["self_heal"] = _make_self_heal_summary(
            attempted=False,
            patched_blocks=0,
            patched_paragraphs=[],
            rolled_back=False,
            rollback_reason=None,
            before_high_hits=before_high_hits,
            after_high_hits=before_high_hits,
            l2_reverified=None,
        )
        return content, initial_copy

    has_l2_target = any(
        t.get("source") == "contract_l2" for block in blocks for t in block.targets
    )
    l2_reverified: Optional[bool] = False if has_l2_target else None
    sanitized_style = strip_anchor_block(style_content) or None
    world_rules = getattr(project, "world_rules", None)

    effective_model = model or getattr(ai_service, "default_model", None)
    base_url = getattr(ai_service, "base_url", None)
    thinking = is_thinking_model(effective_model, base_url)

    def _rollback(reason: str) -> tuple[str, dict[str, Any]]:
        rolled_report = copy.deepcopy(initial_copy)
        rolled_report["self_heal"] = _make_self_heal_summary(
            attempted=True,
            patched_blocks=0,
            patched_paragraphs=[],
            rolled_back=True,
            rollback_reason=reason,
            before_high_hits=before_high_hits,
            after_high_hits=before_high_hits,
            l2_reverified=l2_reverified,
        )
        return content, rolled_report

    replacements: list[tuple[PatchBlock, str]] = []
    deadline: Optional[float] = (
        time.monotonic() + total_timeout_seconds
        if total_timeout_seconds is not None and total_timeout_seconds > 0
        else None
    )
    for block in blocks:
        instructions = _build_block_instructions(block.targets)
        orig_len = len(block.selected_text)
        prompt = build_partial_rewrite_prompt(
            template=PromptService.PARTIAL_REGENERATE,
            context_before=block.context_before,
            selected_text=block.selected_text,
            context_after=block.context_after,
            user_instructions=instructions,
            length_requirement=f"保持与原文相近的篇幅（约 {orig_len} 字）",
            style_content=sanitized_style,
            world_rules=world_rules,
            content_language=content_language,
        )
        max_tokens = None if thinking else max(512, orig_len * 3)

        remaining: Optional[float] = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "局部自愈整轮总耗时超限（%.1fs，整轮回退初稿）",
                    float(total_timeout_seconds or 0.0),
                )
                return _rollback("llm_timeout")

        timeout_candidates: list[float] = []
        if block_timeout_seconds is not None and block_timeout_seconds > 0:
            timeout_candidates.append(float(block_timeout_seconds))
        if remaining is not None:
            timeout_candidates.append(float(remaining))
        effective_timeout: Optional[float] = (
            min(timeout_candidates) if timeout_candidates else None
        )

        async def _invoke_block() -> str:
            if callable(getattr(ai_service, "generate_text_stream", None)):
                chunks: list[str] = []
                stream = ai_service.generate_text_stream(
                    prompt=prompt,
                    model=model,
                    max_tokens=max_tokens,
                    auto_mcp=False,
                    reasoning_effort=reasoning_effort,
                )
                try:
                    async for chunk in stream:
                        if isinstance(chunk, str):
                            chunks.append(chunk)
                finally:
                    close = getattr(stream, "aclose", None)
                    if callable(close):
                        try:
                            await close()
                        except Exception:  # noqa: BLE001 - 不让关流异常覆盖超时或主异常
                            pass
                return "".join(chunks)
            response = await ai_service.generate_text(
                prompt=prompt,
                model=model,
                max_tokens=max_tokens,
                auto_mcp=False,
            )
            return response.get("content", "") if isinstance(response, dict) else ""

        try:
            if effective_timeout is not None and effective_timeout > 0:
                raw_text = await asyncio.wait_for(
                    _invoke_block(), timeout=effective_timeout
                )
            else:
                raw_text = await _invoke_block()
        except TimeoutError:
            logger.warning(
                "局部自愈单块超时（%.1fs，整轮回退初稿）",
                float(effective_timeout or 0.0),
            )
            return _rollback("llm_timeout")
        except Exception as exc:
            logger.warning("局部自愈调用模型异常（整轮回退初稿）：%s", type(exc).__name__)
            return _rollback(f"llm_error:{type(exc).__name__}")
        cleaned = _clean_partial_generated_text(raw_text) if isinstance(raw_text, str) else ""
        if not cleaned:
            logger.warning("局部自愈输出为空（整轮回退初稿）")
            return _rollback("empty_output")
        if len(cleaned) < orig_len * 0.4:
            logger.warning(
                "局部自愈输出过短（%d/%d，整轮回退初稿）",
                len(cleaned),
                orig_len,
            )
            return _rollback("length_too_short")
        if len(cleaned) > orig_len * 2.0:
            logger.warning(
                "局部自愈输出过长（%d/%d，整轮回退初稿）",
                len(cleaned),
                orig_len,
            )
            return _rollback("length_too_long")

        replacements.append((block, cleaned))

    patched_content = apply_patch_blocks(content, replacements)

    try:
        recheck = await run_chapter_verify_gate_l1(
            db,
            user_id=user_id,
            project=project,
            chapter=chapter,
            content=patched_content,
            style_content=style_content,
        )
    except Exception as exc:
        logger.warning("局部自愈复验异常（整轮回退初稿）：%s", type(exc).__name__)
        return _rollback("reverify_unavailable")

    if not isinstance(recheck, dict) or not recheck.get("available", True):
        logger.warning("局部自愈复验不可用（整轮回退初稿）")
        return _rollback("reverify_unavailable")

    after_hard_script = int(recheck.get("hard_hit_count", 0) or 0) + int(
        recheck.get("script_hit_count", 0) or 0
    )
    after_l1_high = after_hard_script + int(
        recheck.get("repetition_hit_count", 0) or 0
    )
    if after_hard_script > before_hard_script or after_l1_high > before_l1_high:
        logger.warning(
            "局部自愈复验指标退化（before=%d/%d, after=%d/%d，整轮回退初稿）",
            before_hard_script,
            before_l1_high,
            after_hard_script,
            after_l1_high,
        )
        return _rollback("reverify_regression")

    patched_para_set = {
        para_idx for block in blocks for para_idx in range(block.start_para, block.end_para + 1)
    }
    patched_paragraphs = sorted(patched_para_set)
    updated_recheck = copy.deepcopy(recheck)

    unpatched_l2: list[dict[str, Any]] = []
    for item in raw_targets:
        target = _normalize_target(item)
        if (
            target
            and target.get("source") == "contract_l2"
            and str(target.get("severity", "")).lower() == "high"
            and target.get("paragraph_index") not in patched_para_set
        ):
            unpatched_l2.append(target)

    has_l2_context = (
        initial_copy.get("level") == "L1+L2"
        or "contract_l2_hit_count" in initial_copy
        or before_l2 > 0
    )
    if has_l2_context:
        updated_recheck["level"] = "L1+L2"
        updated_recheck["contract_l2_hit_count"] = len(unpatched_l2)
        if unpatched_l2:
            combined_targets = list(updated_recheck.get("patch_targets") or []) + unpatched_l2
            combined_targets.sort(
                key=lambda t: (
                    SOURCE_PRIORITY.get(str(t.get("source", "")), len(SOURCE_PRIORITY)),
                    int(t.get("paragraph_index", 0) or 0),
                    str(t.get("matched_text", "")),
                )
            )
            updated_recheck["patch_targets"] = combined_targets
            updated_recheck["passed"] = False

    updated_recheck["self_heal"] = _make_self_heal_summary(
        attempted=True,
        patched_blocks=len(blocks),
        patched_paragraphs=patched_paragraphs,
        rolled_back=False,
        rollback_reason=None,
        before_high_hits=before_high_hits,
        after_high_hits=after_l1_high + len(unpatched_l2),
        l2_reverified=l2_reverified,
    )
    return patched_content, updated_recheck
