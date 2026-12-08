"""可选 L2 轻量剧情契约核对服务（ChapterContractL2）。

作为 L1 确定性门禁的补充，仅检查三类高危剧情跑偏（大纲要点遗漏、
时间倒流/重复或提前抢写、角色称谓/身份 OOC 或世界观硬红线越界），
并把结果规范化为 ``PatchTarget`` 合并进门禁报告。

运行期约束：
1. 全题材零硬编码：不按题材分支、不内置题材关键词；
2. 单向分层：绝不导入 ``app.api.*``；
3. 异常安全降级：任何异常只记录异常类名并降级返回 ``[]``，绝不打印章节正文。
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional, Sequence

from app.logger import get_logger
from app.services.ai_service import is_thinking_model
from app.services.chapter_verify_gate import PatchTarget, SOURCE_PRIORITY
from app.services.repetition_detector import split_paragraphs_with_offsets

__all__ = [
    "build_contract_l2_prompt",
    "parse_contract_l2_response",
    "merge_l2_targets_into_gate_report",
    "run_contract_check_l2",
]

logger = get_logger(__name__)

CONTRACT_L2_DEFAULT_TIMEOUT_SECONDS: float = 45.0
CONTRACT_L2_REASONING_EFFORT: str = "low"

_DEFAULT_FIX_HINT = (
    "按本章大纲契约与角色/世界设定局部改写该段落，保持前后剧情自然衔接"
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", flags=re.IGNORECASE)


def build_contract_l2_prompt(
    *,
    chapter_outline: str,
    world_hard_limits: str,
    characters_info: str = "",
    previous_ending: str = "",
    numbered_paragraphs: str,
    language: str = "zh",
) -> str:
    """构建 L2 轻量剧情契约核对 Prompt。"""
    is_en = str(language or "zh").strip().lower().startswith("en")

    if is_en:
        context_blocks: list[str] = []
        for label, value in (
            ("Chapter Outline", chapter_outline),
            ("World Hard Limits", world_hard_limits),
            ("Character States", characters_info),
            ("Previous Chapter Ending", previous_ending),
        ):
            if isinstance(value, str) and value.strip():
                context_blocks.append(f"## {label}\n{value.strip()}")

        context_text = "\n\n".join(context_blocks)
        body = numbered_paragraphs.strip() if isinstance(numbered_paragraphs, str) else ""
        parts = [
            "You are a strict chapter plot-contract checker.",
            "Inspect the numbered paragraphs against the contract context ONLY for these three high-severity deviations:",
            "1. Clear omission of core chapter outline beats or objectives;",
            "2. Clear timeline reversal, repeating events already completed in the previous chapter, or jumping ahead into the next chapter;",
            "3. Clear character title/identity OOC or violation of world hard limits.",
            "Do NOT report prose style preferences or minor wording issues.",
            'Output STRICT JSON only in the format: {"issues": [{"paragraph_index": 0, "severity": "high", "reason": "...", "fix_hint": "..."}]}.',
            'If there are no conclusive high-severity issues, return {"issues": []}. Do not output Markdown or explanations.',
        ]
        if context_text:
            parts.append(context_text)
        parts.append(f"## Numbered Chapter Paragraphs\n{body}")
        return "\n\n".join(parts)

    context_blocks = []
    for label, value in (
        ("本章大纲", chapter_outline),
        ("世界观硬红线", world_hard_limits),
        ("登场角色状态", characters_info),
        ("上一章结尾衔接", previous_ending),
    ):
        if isinstance(value, str) and value.strip():
            context_blocks.append(f"## {label}\n{value.strip()}")

    context_text = "\n\n".join(context_blocks)
    body = numbered_paragraphs.strip() if isinstance(numbered_paragraphs, str) else ""
    parts = [
        "你是一位严谨的章节剧情契约核对员。",
        "请对照以下设定与大纲，仅核查带编号正文中是否存在以下三类确凿的高危跑偏：",
        "1. 本章大纲核心要点或关键目标明显遗漏；",
        "2. 明显时间倒流、重演上一章已发生事件，或提前抢写下一章内容；",
        "3. 明显的人物称谓/身份 OOC，或违背世界观硬红线。",
        "不要挑剔文风偏好、修辞或轻微措辞差异。",
        '仅输出严格 JSON，格式为：{"issues": [{"paragraph_index": 0, "severity": "high", "reason": "...", "fix_hint": "..."}]}。',
        '若无确凿高危问题，请返回 {"issues": []}。禁止输出任何 Markdown 代码块或额外解释文字。',
    ]
    if context_text:
        parts.append(context_text)
    parts.append(f"## 带编号章节正文\n{body}")
    return "\n\n".join(parts)


def _try_parse_json(text: str) -> Any:
    """尝试从纯文本、fenced 代码块或混排文本中解析 JSON 对象或数组。"""
    stripped = text.strip()
    if not stripped:
        return None

    try:
        return json.loads(stripped)
    except Exception:
        pass

    for block in _FENCED_JSON_RE.findall(text):
        candidate = block.strip()
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except Exception:
            continue

    decoder = json.JSONDecoder()
    fallback_dict_list: Optional[list[Any]] = None
    fallback_empty_list: Optional[list[Any]] = None
    idx = 0
    text_len = len(text)
    while idx < text_len:
        ch = text[idx]
        if ch not in "{[":
            idx += 1
            continue
        try:
            parsed, end = decoder.raw_decode(text, idx)
        except Exception:
            idx += 1
            continue
        if isinstance(parsed, dict) and any(
            isinstance(parsed.get(key), list) for key in ("issues", "patch_targets")
        ):
            return parsed
        if isinstance(parsed, list):
            if parsed and all(isinstance(item, dict) for item in parsed):
                if fallback_dict_list is None:
                    fallback_dict_list = parsed
            elif not parsed and fallback_empty_list is None:
                fallback_empty_list = parsed
        idx = max(idx + 1, end)

    if fallback_dict_list is not None:
        return fallback_dict_list
    if fallback_empty_list is not None:
        return fallback_empty_list
    return None


def _extract_candidate_items(parsed: Any) -> list[Any]:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in ("issues", "patch_targets"):
            value = parsed.get(key)
            if isinstance(value, list):
                return value
    return []


def parse_contract_l2_response(
    raw: str,
    *,
    max_paragraph_index: int,
) -> list[PatchTarget]:
    """容错解析 L2 核对输出，过滤非高危/越界/残缺条目，绝不抛异常。"""
    try:
        if not isinstance(raw, str) or not raw.strip():
            return []
        if (
            not isinstance(max_paragraph_index, int)
            or isinstance(max_paragraph_index, bool)
            or max_paragraph_index < 0
        ):
            return []

        parsed = _try_parse_json(raw)
        if parsed is None:
            return []

        candidates = _extract_candidate_items(parsed)
        targets: list[PatchTarget] = []
        for item in candidates:
            if not isinstance(item, dict):
                continue

            severity = item.get("severity")
            if not isinstance(severity, str) or severity.strip().lower() != "high":
                continue

            idx = item.get("paragraph_index")
            if (
                not isinstance(idx, int)
                or isinstance(idx, bool)
                or idx < 0
                or idx > max_paragraph_index
            ):
                continue

            reason = item.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                continue

            raw_fix_hint = item.get("fix_hint")
            fix_hint = (
                raw_fix_hint.strip()
                if isinstance(raw_fix_hint, str) and raw_fix_hint.strip()
                else _DEFAULT_FIX_HINT
            )

            raw_matched = item.get("matched_text")
            matched_text = raw_matched if isinstance(raw_matched, str) else ""

            targets.append(
                PatchTarget(
                    paragraph_index=idx,
                    source="contract_l2",
                    severity="high",
                    reason=reason.strip(),
                    fix_hint=fix_hint,
                    matched_text=matched_text,
                )
            )
        return targets
    except Exception:
        return []


def _normalize_target_dict(item: Any) -> Optional[dict[str, Any]]:
    if isinstance(item, PatchTarget):
        return item.to_dict()
    if hasattr(item, "to_dict") and callable(item.to_dict):
        converted = item.to_dict()
        if isinstance(converted, dict):
            return dict(converted)
    if isinstance(item, dict):
        copied = dict(item)
        if isinstance(copied.get("source_chapters"), list):
            copied["source_chapters"] = list(copied["source_chapters"])
        return copied
    return None


def merge_l2_targets_into_gate_report(
    gate_report: dict[str, Any],
    l2_targets: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """将 L2 命中无副作用地合并进 L1 门禁报告。"""
    merged = dict(gate_report)

    existing_targets: list[dict[str, Any]] = []
    for item in gate_report.get("patch_targets") or []:
        normalized = _normalize_target_dict(item)
        if normalized is not None:
            existing_targets.append(normalized)

    normalized_l2: list[dict[str, Any]] = []
    for item in l2_targets or []:
        normalized = _normalize_target_dict(item)
        if normalized is not None:
            normalized_l2.append(normalized)

    combined = existing_targets + normalized_l2
    combined.sort(
        key=lambda t: (
            SOURCE_PRIORITY.get(str(t.get("source", "")), len(SOURCE_PRIORITY)),
            int(t.get("paragraph_index", 0) or 0),
            str(t.get("matched_text", "")),
        )
    )

    merged["level"] = "L1+L2"
    merged["contract_l2_hit_count"] = len(normalized_l2)
    merged["patch_targets"] = combined
    if normalized_l2:
        merged["passed"] = False

    return merged


async def run_contract_check_l2(
    *,
    ai_service: Any,
    content: str,
    chapter_outline: str = "",
    world_hard_limits: str = "",
    characters_info: str = "",
    previous_ending: str = "",
    language: str = "zh",
    model: Optional[str] = None,
    max_tokens: int = 512,
    reasoning_effort: Optional[str] = CONTRACT_L2_REASONING_EFFORT,
    timeout_seconds: Optional[float] = CONTRACT_L2_DEFAULT_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """执行可选 L2 轻量剧情契约核对，异常或超时安全降级为空列表。"""
    if ai_service is None or not isinstance(content, str) or not content.strip():
        return []

    try:
        paragraphs = split_paragraphs_with_offsets(content)
        if not paragraphs:
            return []

        max_paragraph_index = paragraphs[-1][0]
        numbered_paragraphs = "\n".join(
            f"[{idx}] {text}" for idx, _start, _end, text in paragraphs
        )
        prompt = build_contract_l2_prompt(
            chapter_outline=chapter_outline,
            world_hard_limits=world_hard_limits,
            characters_info=characters_info,
            previous_ending=previous_ending,
            numbered_paragraphs=numbered_paragraphs,
            language=language,
        )

        effective_model = model or getattr(ai_service, "default_model", None)
        base_url = getattr(ai_service, "base_url", None)
        effective_max_tokens: Optional[int] = (
            None if is_thinking_model(effective_model, base_url) else max_tokens
        )

        async def _invoke_l2() -> str:
            if callable(getattr(ai_service, "generate_text_stream", None)):
                chunks: list[str] = []
                stream = ai_service.generate_text_stream(
                    prompt=prompt,
                    model=model,
                    max_tokens=effective_max_tokens,
                    auto_mcp=False,
                    reasoning_effort=reasoning_effort,
                    response_format={"type": "json_object"},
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
                max_tokens=effective_max_tokens,
                auto_mcp=False,
            )
            return response.get("content", "") if isinstance(response, dict) else ""

        if timeout_seconds is not None and timeout_seconds > 0:
            raw = await asyncio.wait_for(_invoke_l2(), timeout=timeout_seconds)
        else:
            raw = await _invoke_l2()

        targets = parse_contract_l2_response(
            raw,
            max_paragraph_index=max_paragraph_index,
        )
        return [target.to_dict() for target in targets]
    except TimeoutError:
        logger.warning("章节契约核对 L2 超时降级（%.1fs）", float(timeout_seconds or 0.0))
        return []
    except Exception as exc:
        logger.warning("章节契约核对 L2 降级：%s", type(exc).__name__)
        return []
