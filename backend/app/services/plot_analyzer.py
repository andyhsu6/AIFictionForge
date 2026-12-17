"""剧情分析服务 - 自动分析章节的钩子、伏笔、冲突等元素"""
from typing import Dict, Any, List, Optional, Callable, Awaitable
from sqlalchemy.ext.asyncio import AsyncSession
from app.services.ai_service import AIService
from app.services.ai_clients.base_client import format_exception_chain
from app.services.json_helper import loads_json
from app.services.prompt_service import prompt_service, PromptService
from app.services.prompt_overlay_service import load_project_overlays_block
from app.services.constraint_checker import scan_chapter_with_cfl, _extract_snippet
from cfl.scanner import CompiledScanner
from app.logger import get_logger, safe_preview
import json
import re
import asyncio
import httpx

logger = get_logger(__name__)

# 重试回调类型定义
OnRetryCallback = Callable[[int, int, int, str], Awaitable[None]]
# 参数: (当前重试次数, 最大重试次数, 等待时间秒数, 错误原因)

# 单次 LLM 调用可承载的正文字符上限；超过则按自然段无损分段
PLOT_ANALYSIS_SINGLE_PASS_MAX_CHARS = 60_000


def split_plot_analysis_chunks(
    content: str,
    max_chars: int = PLOT_ANALYSIS_SINGLE_PASS_MAX_CHARS,
) -> List[str]:
    """把超长正文切成无损分段：优先自然段，其次换行，最后按上限硬切。

    不变量：任意非空 ``content`` 均满足
    ``all(1 <= len(chunk) <= max_chars)`` 且 ``"".join(chunks) == content``。
    """
    if max_chars < 1:
        raise ValueError("max_chars 必须为正整数")
    if not content or len(content) <= max_chars:
        return [content]

    chunks: List[str] = []
    start = 0
    length = len(content)
    while start < length:
        if length - start <= max_chars:
            chunks.append(content[start:])
            break

        end = start + max_chars
        # 前 1/4 窗口内不允许切分，避免把超短标题单独切成一次 LLM 调用
        min_cut = start + max(1, max_chars // 4)
        paragraph = content.rfind("\n\n", min_cut, end - 1)
        if paragraph != -1:
            cut = paragraph + 2
        else:
            line = content.rfind("\n", min_cut, end)
            cut = line + 1 if line != -1 else end

        chunks.append(content[start:cut])
        start = cut
    return chunks


def format_plot_analysis_segment(chunk: str, index: int, total: int) -> str:
    """分段头格式（实发 Prompt 与透视台必须逐字节同源）。"""
    if total <= 1:
        return chunk
    return f"[本章超长，当前为第 {index}/{total} 段]\n{chunk}"


def _merge_number(value: Any) -> Optional[float]:
    """把数值收敛为 float（排除 bool）；非数值返回 None。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _merge_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _dedupe_strings(values: List[str]) -> List[str]:
    ordered: List[str] = []
    seen = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _merge_join(values: List[str], separator: str) -> str:
    return separator.join(_dedupe_strings(values))


def _merge_list_text(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        items: List[str] = []
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    items.append(text)
            elif item is not None:
                items.append(str(item))
        return items
    text = _merge_text(value)
    return [text] if text else []


def _weighted_average(pairs: List[tuple], ndigits: int) -> float:
    total = 0.0
    weight_sum = 0
    for value, weight in pairs:
        numeric = _merge_number(value)
        if numeric is None:
            continue
        chunk_weight = (
            weight
            if isinstance(weight, int) and not isinstance(weight, bool) and weight > 0
            else 0
        )
        if chunk_weight <= 0:
            continue
        total += numeric * chunk_weight
        weight_sum += chunk_weight
    if weight_sum <= 0:
        return 0.0
    return round(total / weight_sum, ndigits)


def _dedupe_dicts(
    items: List[Dict[str, Any]],
    key_fn: Callable[[Dict[str, Any]], tuple],
) -> List[Dict[str, Any]]:
    ordered: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        key = key_fn(item)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(item)
    return ordered


VALID_PACING_VALUES: frozenset[str] = frozenset({"slow", "moderate", "fast", "varied"})

VARIED_KEYWORDS = (
    "起伏", "张弛", "多变", "快慢", "交替", "先慢后快", "先快后慢",
    "先缓后快", "先快后缓", "先紧后松", "先松后紧", "波澜", "时快时慢",
)
FAST_KEYWORDS = ("快", "紧凑", "急促", "明快", "迅捷")
SLOW_KEYWORDS = ("慢", "舒缓", "拖沓", "缓慢", "偏慢", "沉缓", "缓")
MODERATE_KEYWORDS = ("中", "适中", "平稳", "均衡", "中等", "流畅")


def normalize_pacing(value: Any) -> str:
    """将模型输出的节奏自由文本归一化为 slow/moderate/fast/varied 枚举。"""
    if not isinstance(value, str):
        return "moderate"
    text = value.strip()
    if not text:
        return "moderate"

    lowered = text.lower()
    if lowered in VALID_PACING_VALUES:
        return lowered
    if lowered == "medium":
        return "moderate"

    has_fast = any(keyword in text for keyword in FAST_KEYWORDS)
    has_slow = any(keyword in text for keyword in SLOW_KEYWORDS)

    # 波动/多变类优先于单一快慢
    if any(keyword in text for keyword in VARIED_KEYWORDS) or (has_fast and has_slow):
        return "varied"
    if has_fast:
        return "fast"
    if has_slow:
        return "slow"
    if any(keyword in text for keyword in MODERATE_KEYWORDS):
        return "moderate"
    return "moderate"


def _merge_chunk_analyses(
    results: List[Dict[str, Any]],
    chunk_lengths: List[int],
) -> Dict[str, Any]:
    """把逐段分析结果按真实下游字段契约确定性地归并为单章结果。"""
    entries: List[tuple] = []
    for index, result in enumerate(results):
        if not isinstance(result, dict):
            continue
        weight = chunk_lengths[index] if index < len(chunk_lengths) else 0
        entries.append((result, weight))

    merged: Dict[str, Any] = {}

    def weighted_section(section: str, key: str, ndigits: int) -> Optional[float]:
        pairs = []
        for result, weight in entries:
            value = result.get(section)
            if isinstance(value, dict):
                pairs.append((value.get(key), weight))
        if not any(_merge_number(value) is not None for value, _ in pairs):
            return None
        return _weighted_average(pairs, ndigits)

    def weighted_top(key: str, ndigits: int) -> Optional[float]:
        pairs = [(result.get(key), weight) for result, weight in entries]
        if not any(_merge_number(value) is not None for value, _ in pairs):
            return None
        return _weighted_average(pairs, ndigits)

    # ---- scores：按段长加权平均，justification 按序去重拼接 ----
    scores: Dict[str, Any] = {}
    for key in ("overall", "pacing", "engagement", "coherence"):
        value = weighted_section("scores", key, 1)
        if value is not None:
            scores[key] = value
    justifications = []
    for result, _ in entries:
        section = result.get("scores")
        if isinstance(section, dict):
            justifications.append(_merge_text(section.get("score_justification")))
    justification = _merge_join(justifications, "；")
    if justification:
        scores["score_justification"] = justification
    merged["scores"] = scores

    # ---- 对话/描写比例 ----
    for key in ("dialogue_ratio", "description_ratio"):
        value = weighted_top(key, 2)
        merged[key] = value if value is not None else 0.0

    # ---- conflict：最大等级、并集、末段有效推进度 ----
    conflicts = [
        result.get("conflict")
        for result, _ in entries
        if isinstance(result.get("conflict"), dict)
    ]
    levels = [
        level
        for level in (_merge_number(section.get("level")) for section in conflicts)
        if level is not None
    ]
    conflict_types: List[str] = []
    conflict_parties: List[str] = []
    conflict_descriptions: List[str] = []
    resolution_progress = 0.0
    for section in conflicts:
        conflict_types.extend(_merge_list_text(section.get("types")))
        conflict_parties.extend(_merge_list_text(section.get("parties")))
        conflict_descriptions.append(_merge_text(section.get("description")))
        progress = _merge_number(section.get("resolution_progress"))
        if progress is not None:
            resolution_progress = progress
    merged["conflict"] = {
        "types": _dedupe_strings(conflict_types),
        "parties": _dedupe_strings(conflict_parties),
        "level": max(levels) if levels else 0,
        "description": _merge_join(conflict_descriptions, "；"),
        "resolution_progress": resolution_progress,
    }

    # ---- emotional_arc：主情绪取强度最高段（并列取后段），曲线用箭头拼接 ----
    arcs = [
        result.get("emotional_arc")
        for result, _ in entries
        if isinstance(result.get("emotional_arc"), dict)
    ]
    primary_emotion = ""
    best_intensity: Optional[float] = None
    for arc in arcs:
        intensity = _merge_number(arc.get("intensity"))
        emotion = _merge_text(arc.get("primary_emotion"))
        if intensity is None or not emotion:
            continue
        if best_intensity is None or intensity >= best_intensity:
            best_intensity = intensity
            primary_emotion = emotion
    if not primary_emotion:
        for arc in reversed(arcs):
            emotion = _merge_text(arc.get("primary_emotion"))
            if emotion:
                primary_emotion = emotion
                break
    intensity_value = weighted_section("emotional_arc", "intensity", 0)
    secondary_emotions: List[str] = []
    for arc in arcs:
        secondary_emotions.extend(_merge_list_text(arc.get("secondary_emotions")))
    merged["emotional_arc"] = {
        "primary_emotion": primary_emotion,
        "intensity": int(intensity_value) if intensity_value is not None else 0,
        "curve": _merge_join(
            [_merge_text(arc.get("curve")) for arc in arcs], "→"
        ),
        "secondary_emotions": _dedupe_strings(secondary_emotions),
    }

    # ---- plot_stage / pacing 取末段非空值 ----
    def last_text(key: str, default: str) -> str:
        value = ""
        for result, _ in entries:
            text = _merge_text(result.get(key))
            if text:
                value = text
        return value or default

    merged["plot_stage"] = last_text("plot_stage", "发展")
    merged["pacing"] = normalize_pacing(last_text("pacing", "moderate"))

    # ---- 列表类：各自显式键去重（scenes 无 content 字段） ----
    def collect_dicts(key: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for result, _ in entries:
            value = result.get(key)
            if isinstance(value, list):
                items.extend(item for item in value if isinstance(item, dict))
        return items

    merged["hooks"] = _dedupe_dicts(
        collect_dicts("hooks"),
        lambda item: (
            str(item.get("type") or ""),
            str(item.get("keyword") or item.get("content") or "")[:30],
        ),
    )
    merged["plot_points"] = _dedupe_dicts(
        collect_dicts("plot_points"),
        lambda item: (
            str(item.get("type") or ""),
            str(item.get("keyword") or item.get("content") or "")[:30],
        ),
    )
    scenes: List[Dict[str, Any]] = []
    seen_scenes = set()
    for scene in collect_dicts("scenes"):
        key = (
            str(scene.get("location") or ""),
            str(scene.get("atmosphere") or ""),
        )
        if not key[0] and not key[1]:
            continue
        if key in seen_scenes:
            continue
        seen_scenes.add(key)
        scenes.append(scene)
    merged["scenes"] = scenes

    suggestions: List[str] = []
    seen_suggestions = set()
    for result, _ in entries:
        value = result.get("suggestions")
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if not text or text in seen_suggestions:
                continue
            seen_suggestions.add(text)
            suggestions.append(text)
    merged["suggestions"] = suggestions

    # ---- character_states：首段 state_before、末段 state_after、deceased 锁定 ----
    character_order: List[str] = []
    character_buckets: Dict[str, Dict[str, Any]] = {}
    for result, _ in entries:
        states = result.get("character_states")
        if not isinstance(states, list):
            continue
        for state in states:
            if not isinstance(state, dict):
                continue
            name = _merge_text(state.get("character_name"))
            if not name:
                continue
            bucket = character_buckets.get(name)
            if bucket is None:
                bucket = {
                    "state_before": "",
                    "state_after": "",
                    "survival_status": None,
                    "psychological_change": [],
                    "key_event": [],
                    "relationship_changes": {},
                    "organization_changes": [],
                    "organization_keys": set(),
                }
                character_buckets[name] = bucket
                character_order.append(name)

            before = _merge_text(state.get("state_before"))
            if before and not bucket["state_before"]:
                bucket["state_before"] = before
            after = _merge_text(state.get("state_after"))
            if after:
                bucket["state_after"] = after

            survival = _merge_text(state.get("survival_status"))
            if bucket["survival_status"] != "deceased" and survival:
                bucket["survival_status"] = survival

            for field in ("psychological_change", "key_event"):
                text = _merge_text(state.get(field))
                if text:
                    bucket[field].append(text)

            relationships = state.get("relationship_changes")
            if isinstance(relationships, dict):
                for target, change in relationships.items():
                    target_name = _merge_text(target)
                    if not target_name:
                        continue
                    if target_name not in bucket["relationship_changes"]:
                        bucket["relationship_changes"][target_name] = change
                        continue
                    previous = bucket["relationship_changes"][target_name]
                    if isinstance(previous, dict) or isinstance(change, dict):
                        bucket["relationship_changes"][target_name] = change
                    elif isinstance(previous, str) and isinstance(change, str):
                        previous_text = previous.strip()
                        change_text = change.strip()
                        if not change_text:
                            continue
                        if previous_text and previous_text != change_text:
                            bucket["relationship_changes"][target_name] = (
                                f"{previous_text}；{change_text}"
                            )
                        elif not previous_text:
                            bucket["relationship_changes"][target_name] = change_text
                    elif change:
                        bucket["relationship_changes"][target_name] = change

            org_changes = state.get("organization_changes")
            if isinstance(org_changes, list):
                for change in org_changes:
                    if not isinstance(change, dict):
                        continue
                    key = (
                        _merge_text(change.get("organization_name")),
                        _merge_text(change.get("change_type")),
                        _merge_text(change.get("new_position")),
                    )
                    if key in bucket["organization_keys"]:
                        continue
                    bucket["organization_keys"].add(key)
                    bucket["organization_changes"].append(change)

    character_states: List[Dict[str, Any]] = []
    for name in character_order:
        bucket = character_buckets[name]
        character_states.append(
            {
                "character_name": name,
                "survival_status": bucket["survival_status"],
                "state_before": bucket["state_before"],
                "state_after": bucket["state_after"],
                "psychological_change": _merge_join(
                    bucket["psychological_change"], "；"
                ),
                "key_event": _merge_join(bucket["key_event"], "；"),
                "relationship_changes": bucket["relationship_changes"],
                "organization_changes": bucket["organization_changes"],
            }
        )
    merged["character_states"] = character_states

    # ---- organization_states：is_destroyed 或运算、power_change 累加 clamp ----
    organization_order: List[str] = []
    organization_buckets: Dict[str, Dict[str, Any]] = {}
    for result, _ in entries:
        states = result.get("organization_states")
        if not isinstance(states, list):
            continue
        for state in states:
            if not isinstance(state, dict):
                continue
            name = _merge_text(state.get("organization_name"))
            if not name:
                continue
            bucket = organization_buckets.get(name)
            if bucket is None:
                bucket = {
                    "is_destroyed": False,
                    "power_change": 0,
                    "new_location": "",
                    "new_purpose": "",
                    "status_description": "",
                    "key_event": [],
                }
                organization_buckets[name] = bucket
                organization_order.append(name)

            if state.get("is_destroyed"):
                bucket["is_destroyed"] = True
            power = _merge_number(state.get("power_change"))
            if power is not None:
                bucket["power_change"] += int(power)
            for field in ("new_location", "new_purpose", "status_description"):
                text = _merge_text(state.get(field))
                if text:
                    bucket[field] = text
            event = _merge_text(state.get("key_event"))
            if event:
                bucket["key_event"].append(event)

    organization_states: List[Dict[str, Any]] = []
    for name in organization_order:
        bucket = organization_buckets[name]
        organization_states.append(
            {
                "organization_name": name,
                "power_change": max(-100, min(100, int(bucket["power_change"]))),
                "new_location": bucket["new_location"] or None,
                "new_purpose": bucket["new_purpose"] or None,
                "status_description": bucket["status_description"],
                "key_event": _merge_join(bucket["key_event"], "；"),
                "is_destroyed": bool(bucket["is_destroyed"]),
            }
        )
    merged["organization_states"] = organization_states

    # ---- foreshadows：同键保留优先级/强度更高者（resolved > partially_resolved > planted）----
    foreshadows: List[Dict[str, Any]] = []
    foreshadow_positions: Dict[tuple, int] = {}
    foreshadow_scores: Dict[tuple, tuple] = {}
    for result, _ in entries:
        value = result.get("foreshadows")
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict):
                continue
            fs_type = str(item.get("type") or "")
            raw_ref = str(item.get("reference_foreshadow_id") or "").strip()
            ref_id = "" if raw_ref.lower() in ("", "null", "none") else raw_ref
            if fs_type in ("resolved", "partially_resolved") and ref_id:
                key = ("ref", ref_id)
            else:
                key = (
                    fs_type,
                    str(item.get("title") or item.get("content") or "")[:30],
                )
            strength = _merge_number(item.get("strength")) or 0.0
            priority = (
                2 if fs_type == "resolved"
                else (1 if fs_type == "partially_resolved" else 0)
            )
            score = (priority, strength)
            position = foreshadow_positions.get(key)
            if position is None:
                foreshadow_positions[key] = len(foreshadows)
                foreshadow_scores[key] = score
                foreshadows.append(item)
                continue
            if score > foreshadow_scores[key]:
                foreshadow_scores[key] = score
                foreshadows[position] = item
    merged["foreshadows"] = foreshadows

    # ---- editorial_issues：去重后按严重度稳定排序，最多 8 条 ----
    issues: List[Dict[str, Any]] = []
    seen_issues = set()
    for result, _ in entries:
        value = result.get("editorial_issues")
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict):
                continue
            key = (
                _merge_text(item.get("category")),
                _merge_text(item.get("severity")),
                _merge_text(item.get("excerpt"))[:20],
                _merge_text(item.get("reason"))[:20],
            )
            if key in seen_issues:
                continue
            seen_issues.add(key)
            issues.append(item)
    severity_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    issues.sort(
        key=lambda item: severity_rank.get(
            _merge_text(item.get("severity")).lower(), 4
        )
    )
    merged["editorial_issues"] = issues[:8]

    # ---- style_warnings 由全文单次静态扫描填充；summary 全部缺失时不注入空键 ----
    merged["style_warnings"] = []
    summary = _merge_join(
        [_merge_text(result.get("summary")) for result, _ in entries], "；"
    )
    if summary:
        merged["summary"] = summary

    return merged


class PlotAnalyzer:
    """剧情分析器 - 使用AI分析章节内容"""
    
    def __init__(self, ai_service: AIService):
        """
        初始化剧情分析器
        
        Args:
            ai_service: AI服务实例
        """
        self.ai_service = ai_service
        logger.info("✅ PlotAnalyzer初始化成功")
    
    async def analyze_chapter(
        self,
        chapter_number: int,
        title: str,
        content: str,
        word_count: int,
        user_id: str = None,
        db: AsyncSession = None,
        max_retries: int = 3,
        existing_foreshadows: Optional[List[Dict[str, Any]]] = None,
        on_retry: Optional[OnRetryCallback] = None,
        characters_info: str = "",
        world_context: str = "",
        previous_context: str = "",
        genre: str = "",
        script_mode: str = "zh-Hans",
        static_scanner: Optional[CompiledScanner] = None,
        project_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        分析单章内容（带重试机制）
        
        Args:
            chapter_number: 章节号
            title: 章节标题
            content: 章节内容
            word_count: 字数
            user_id: 用户ID（用于获取自定义提示词）
            db: 数据库会话（用于查询自定义提示词）
            max_retries: 最大重试次数，默认3次
            existing_foreshadows: 已埋入的伏笔列表（用于回收匹配）
            on_retry: 重试时的回调函数，参数为 (当前重试次数, 最大重试次数, 等待秒数, 错误原因)
            characters_info: 项目角色信息文本（用于角色名称匹配）
            world_context: 世界观与力量边界上下文（用于越界核查）
            previous_context: 前文剧情脉络摘要（用于一致性核查）
            genre: 项目题材（用于本地静态校验规则匹配）
            script_mode: 简繁纯度校验模式（zh-Hans / zh-Hant / off）
            static_scanner: 可复用的本地 cfl 扫描器（未提供时按题材即时编译）
        
        Returns:
            分析结果字典,失败返回None
        """
        logger.info(f"🔍 开始分析第{chapter_number}章: {title}")
        
        chunks = split_plot_analysis_chunks(content)

        # 获取自定义提示词模板
        try:
            if user_id and db:
                template = await PromptService.get_template("PLOT_ANALYSIS", user_id, db)
            else:
                # 降级到系统默认模板
                template = PromptService.PLOT_ANALYSIS
        except Exception as e:
            logger.warning(f"⚠️ 获取提示词模板失败，使用默认模板: {str(e)}")
            template = PromptService.PLOT_ANALYSIS

        # 格式化已有伏笔列表
        foreshadows_text = self._format_existing_foreshadows(existing_foreshadows)

        overlays_block = ""
        if project_id and db is not None:
            overlays_block = await load_project_overlays_block(
                db, project_id, "plot_analysis"
            )

        self.last_error: Optional[str] = None
        segment_results: List[Dict[str, Any]] = []
        for index, chunk in enumerate(chunks, start=1):
            segment_content = format_plot_analysis_segment(chunk, index, len(chunks))
            # 格式化提示词（规则块插在 <output> 之前，避免干扰 JSON 契约）
            prompt = PromptService.format_prompt(
                template,
                chapter_number=chapter_number,
                title=title,
                word_count=word_count,
                content=segment_content,
                existing_foreshadows=foreshadows_text,
                characters_info=characters_info if characters_info else "（暂无角色信息）",
                world_context=world_context if world_context else "（暂无世界观设定）",
                previous_context=previous_context if previous_context else "（暂无前文摘要）",
                project_overlays_block=overlays_block,
                overlays_before_marker="<output",
            )
            logger.debug(
                f"章节分析提示词完成: chapter_number={chapter_number}, "
                f"segment={index}/{len(chunks)}, prompt_length={len(prompt)}"
            )
            segment_result = await self._analyze_single_segment(
                chapter_number=chapter_number,
                prompt=prompt,
                segment_chars=len(segment_content),
                max_retries=max_retries,
                on_retry=on_retry,
            )
            if segment_result is None:
                # fail-fast：任何一段失败都不落库残缺前段，保留 self.last_error
                return None
            segment_results.append(segment_result)

        if len(chunks) == 1:
            analysis_result = segment_results[0]
        else:
            analysis_result = _merge_chunk_analyses(
                segment_results, [len(chunk) for chunk in chunks]
            )

        # 本地 cfl 词库零 token 合流：仅扫描完整正文 content（绝不使用分段文本）
        try:
            self._merge_static_scan(
                analysis_result,
                chapter_number=chapter_number,
                title=title,
                content=content,
                genre=genre,
                script_mode=script_mode,
                static_scanner=static_scanner,
            )
        except Exception as merge_error:
            logger.warning(f"⚠️ 本地静态校验合流失败（忽略，不影响分析结果）: {merge_error}")
        self._finalize_editorial_audit(analysis_result)
        logger.info(f"✅ 第{chapter_number}章分析完成")
        logger.info(f"  - 钩子: {len(analysis_result.get('hooks', []))}个")
        logger.info(f"  - 伏笔: {len(analysis_result.get('foreshadows', []))}个")
        logger.info(f"  - 情节点: {len(analysis_result.get('plot_points', []))}个")
        logger.info(f"  - 整体评分: {analysis_result.get('scores', {}).get('overall', 'N/A')}")
        return analysis_result

    async def _analyze_single_segment(
        self,
        *,
        chapter_number: int,
        prompt: str,
        segment_chars: int,
        max_retries: int,
        on_retry: Optional[OnRetryCallback],
    ) -> Optional[Dict[str, Any]]:
        """对单个分段执行流式调用与重试；成功返回解析结果（不含静态扫描）。"""
        last_error = None
        for attempt in range(1, max_retries + 1):
            accumulated_text = ""
            try:
                # 调用AI进行分析
                logger.info(f"  📡 调用AI分析(本段长度: {segment_chars}字, 尝试 {attempt}/{max_retries})...")

                try:
                    async for chunk in self.ai_service.generate_text_stream(
                        prompt=prompt,
                        temperature=0.3,  # 降低温度以获得更稳定的JSON输出
                        reasoning_effort="low",
                        response_format={"type": "json_object"},
                    ):
                        accumulated_text += chunk
                except asyncio.CancelledError:
                    raise
                except GeneratorExit:
                    # 流式响应被中断
                    logger.warning(f"⚠️ 流式响应被中断(GeneratorExit)，已累积 {len(accumulated_text)} 字符")
                    # 如果已经累积了足够内容，继续尝试解析
                    if len(accumulated_text) < 100:
                        raise Exception("流式响应中断，内容不足")
                except Exception as stream_error:
                    logger.error(
                        f"❌ 流式生成出错: {str(stream_error) or type(stream_error).__name__}"
                        f"; exception_chain={format_exception_chain(stream_error)}"
                        f"; 已累积={len(accumulated_text)}字"
                    )
                    raise
                
                # 检查响应是否为空
                if not accumulated_text or len(accumulated_text.strip()) < 10:
                    logger.warning(f"⚠️ AI响应为空或过短(长度: {len(accumulated_text)}), 尝试 {attempt}/{max_retries}")
                    last_error = "AI响应为空或过短"
                    self.last_error = last_error
                    if attempt < max_retries:
                        wait_time = min(2 ** attempt, 10)
                        logger.info(f"  ⏳ 等待 {wait_time} 秒后重试...")
                        # 调用重试回调，通知调用方正在重试
                        if on_retry:
                            try:
                                await on_retry(attempt, max_retries, wait_time, last_error)
                            except Exception as callback_error:
                                logger.warning(f"⚠️ 重试回调执行失败: {callback_error}")
                        await asyncio.sleep(wait_time)
                        continue
                    else:
                        logger.error(f"❌ 第{chapter_number}章分析失败: AI响应为空，已达最大重试次数")
                        return None
                
                # 提取内容
                response_text = accumulated_text
                logger.debug(f"  收到AI响应，长度: {len(response_text)} 字符")
                
                # 解析JSON结果
                analysis_result = self._parse_analysis_response(response_text)
                
                if analysis_result:
                    # 分段内不做静态扫描：全文仅在 analyze_chapter 合流后扫描一次
                    logger.info(f"  ✅ 第{chapter_number}章分段分析完成 (尝试 {attempt}/{max_retries})")
                    return analysis_result
                else:
                    # JSON解析失败，重试
                    logger.warning(f"⚠️ JSON解析失败, 尝试 {attempt}/{max_retries}")
                    last_error = "JSON解析失败"
                    self.last_error = last_error
                    if attempt < max_retries:
                        wait_time = min(2 ** attempt, 10)
                        logger.info(f"  ⏳ 等待 {wait_time} 秒后重试...")
                        # 调用重试回调，通知调用方正在重试
                        if on_retry:
                            try:
                                await on_retry(attempt, max_retries, wait_time, last_error)
                            except Exception as callback_error:
                                logger.warning(f"⚠️ 重试回调执行失败: {callback_error}")
                        await asyncio.sleep(wait_time)
                        continue
                    else:
                        logger.error(f"❌ 第{chapter_number}章分析失败: JSON解析错误，已达最大重试次数")
                        return None
                    
            except asyncio.CancelledError:
                raise
            except Exception as e:
                chain = format_exception_chain(e)
                last_error = str(e) or type(e).__name__
                self.last_error = (
                    last_error
                    if chain in (last_error, type(e).__name__)
                    else f"{last_error}（异常链: {chain}）"
                )
                logger.error(
                    f"❌ 章节分析异常(尝试 {attempt}/{max_retries}): {last_error}"
                    f"; exception_chain={chain}"
                    f"; 已累积={len(accumulated_text)}字"
                )
                
                if attempt < max_retries:
                    wait_time = (
                        min(5 * attempt, 15)
                        if isinstance(e, httpx.TransportError)
                        else min(2 ** attempt, 10)
                    )
                    logger.info(f"  ⏳ 等待 {wait_time} 秒后重试...")
                    # 调用重试回调，通知调用方正在重试
                    if on_retry:
                        try:
                            await on_retry(attempt, max_retries, wait_time, last_error)
                        except Exception as callback_error:
                            logger.warning(f"⚠️ 重试回调执行失败: {callback_error}")
                    await asyncio.sleep(wait_time)
                    continue
                else:
                    logger.error(f"❌ 第{chapter_number}章分析失败: {last_error}，已达最大重试次数")
                    return None
        
        # 不应该到达这里，但作为安全措施
        logger.error(f"❌ 第{chapter_number}章分析失败: {last_error}")
        return None
    
    def _format_existing_foreshadows(self, foreshadows: Optional[List[Dict[str, Any]]]) -> str:
        """
        格式化已有伏笔列表，用于注入到分析提示词中
        
        核心策略（重构版）：
        - 分层展示所有已埋入伏笔，让AI能识别"自然回收"
        - 第1层：本章必须回收的伏笔（最详细）
        - 第2层：超期伏笔（较详细）
        - 第3层：其他已埋入伏笔（精简信息，供AI判断是否自然回收了）
        
        Args:
            foreshadows: 伏笔列表，每个包含 id, title, content, plant_chapter_number, resolve_status 等
        
        Returns:
            格式化的文本
        """
        if not foreshadows:
            return "（暂无已埋入的伏笔）"
        
        # 分类伏笔
        must_resolve = [fs for fs in foreshadows if fs.get('resolve_status') == 'must_resolve_now']
        overdue = [fs for fs in foreshadows if fs.get('resolve_status') == 'overdue']
        others = [fs for fs in foreshadows if fs.get('resolve_status') not in ('must_resolve_now', 'overdue')]
        
        lines = []
        
        def _partial_tag(fs: Dict[str, Any]) -> str:
            return "（已部分推进，尚未彻底回收）" if fs.get("status") == "partially_resolved" else ""

        def _progress_line(fs: Dict[str, Any]) -> str:
            resolution_text = fs.get("resolution_text")
            if not resolution_text:
                return ""
            progress = " ".join(str(resolution_text).splitlines()).strip()
            if not progress:
                return ""
            return f"已有进展：{progress[:60]}{'...' if len(progress) > 60 else ''}"

        # === 第1层：本章必须回收的伏笔（最详细）===
        if must_resolve:
            lines.append("=" * 40)
            lines.append("【🎯 本章必须回收的伏笔】")
            lines.append("=" * 40)
            for i, fs in enumerate(must_resolve, 1):
                fs_id = fs.get('id', 'unknown')
                fs_title = fs.get('title', '未命名伏笔')
                fs_content = fs.get('content', '')[:200]
                plant_chapter = fs.get('plant_chapter_number', '?')
                hint_text = fs.get('hint_text', '')
                
                lines.append(f"{i}. 【ID: {fs_id}】{fs_title}{_partial_tag(fs)}")
                lines.append(f"   埋入章节：第{plant_chapter}章")
                lines.append(f"   伏笔内容：{fs_content}{'...' if len(fs.get('content', '')) > 200 else ''}")
                if hint_text:
                    lines.append(f"   埋入暗示：{hint_text[:100]}")
                progress_line = _progress_line(fs)
                if progress_line:
                    lines.append(f"   {progress_line}")
                lines.append(f"   ⚠️ 推进或回收时 reference_foreshadow_id 填写: {fs_id}")
                lines.append("")
        
        # === 第2层：超期伏笔 ===
        if overdue:
            lines.append("【⚠️ 超期未回收伏笔 - 如章节内容回收了请标记】")
            for fs in overdue[:5]:
                fs_id = fs.get('id', 'unknown')
                fs_title = fs.get('title', '')
                plant_chapter = fs.get('plant_chapter_number', '?')
                lines.append(
                    f"- 【ID: {fs_id}】{fs_title}{_partial_tag(fs)}（第{plant_chapter}章埋入）"
                )
                progress_line = _progress_line(fs)
                if progress_line:
                    lines.append(f"  {progress_line}")
            lines.append("")
        
        # === 第3层：其他已埋入伏笔（精简）===
        if others:
            lines.append("【📋 其他已埋入伏笔 - 如章节内容自然回收了请标记】")
            for fs in others[:10]:
                fs_id = fs.get('id', 'unknown')
                fs_title = fs.get('title', '')
                plant_chapter = fs.get('plant_chapter_number', '?')
                lines.append(
                    f"- 【ID: {fs_id}】{fs_title}{_partial_tag(fs)}（第{plant_chapter}章埋入）"
                )
                progress_line = _progress_line(fs)
                if progress_line:
                    lines.append(f"  {progress_line}")
            if len(others) > 10:
                lines.append(f"  ... 还有{len(others) - 10}个伏笔未列出")
            lines.append("")
        
        # 操作指引
        lines.append("提示：如果章节内容回收或推进了上述任一伏笔，请在 foreshadows 数组中添加对应记录，")
        lines.append("并在 reference_foreshadow_id 填写对应ID：")
        lines.append("局部推进但核心悬念尚未闭环选 type='partially_resolved'；核心悬念彻底闭环选 type='resolved'。")
        
        return "\n".join(lines)
    
    def _parse_analysis_response(self, response: str) -> Optional[Dict[str, Any]]:
        """
        解析AI返回的分析结果（使用统一的JSON清洗方法）
        
        Args:
            response: AI返回的文本
        
        Returns:
            解析后的字典,失败返回None
        """
        try:
            # 使用统一的JSON清洗方法
            cleaned = self.ai_service._clean_json_response(response)
            
            # 尝试解析JSON
            result = loads_json(cleaned)
            
            # 验证必要字段
            required_fields = ['hooks', 'plot_points', 'scores']
            for field in required_fields:
                if field not in result:
                    logger.warning(f"⚠️ 分析结果缺少字段: {field}")
                    result[field] = [] if field != 'scores' else {}

            # ---- 规范化 editorial_issues（硬审问题）----
            raw_issues = result.get("editorial_issues")
            if not isinstance(raw_issues, list):
                raw_issues = []
            severity_map = {
                "critical": "critical", "严重": "critical",
                "high": "high", "高": "high",
                "medium": "medium", "中": "medium",
                "low": "low", "低": "low",
            }
            normalized_issues: List[Dict[str, Any]] = []
            for item in raw_issues:
                if not isinstance(item, dict):
                    continue
                reason = self._as_text(item.get("reason"))
                fix_direction = self._as_text(item.get("fix_direction"))
                excerpt = self._as_text(item.get("excerpt"))
                # 至少 reason / fix_direction / excerpt 之一非空，否则视为无效项
                if not (reason or fix_direction or excerpt):
                    continue
                severity = severity_map.get(self._as_text(item.get("severity")).lower(), "medium")
                normalized_issues.append({
                    "category": self._as_text(item.get("category")) or "硬审问题",
                    "severity": severity,
                    "excerpt": excerpt,
                    "reason": reason,
                    "fix_direction": fix_direction,
                    "source": self._as_text(item.get("source")) or "llm",
                })
                if len(normalized_issues) >= 8:
                    break
            result["editorial_issues"] = normalized_issues

            # ---- 规范化 suggestions（保证纯字符串数组）----
            raw_suggestions = result.get("suggestions")
            if not isinstance(raw_suggestions, list):
                raw_suggestions = []
            normalized_suggestions: List[str] = []
            seen_suggestions = set()
            for item in raw_suggestions:
                candidate = ""
                if isinstance(item, str):
                    candidate = item.strip()
                elif isinstance(item, dict):
                    for key in ("suggestion", "content", "text"):
                        value = item.get(key)
                        if isinstance(value, str) and value.strip():
                            candidate = value.strip()
                            break
                if not candidate or candidate in seen_suggestions:
                    continue
                seen_suggestions.add(candidate)
                normalized_suggestions.append(candidate)
            result["suggestions"] = normalized_suggestions

            # ---- 规范化 style_warnings（仅为观察通道，不参与硬审）----
            if not isinstance(result.get("style_warnings"), list):
                result["style_warnings"] = []

            result["pacing"] = normalize_pacing(result.get("pacing"))

            # 收尾：去重同步 high/critical 进 suggestions，并做确定性分数上限校准（幂等）
            self._finalize_editorial_audit(result)

            logger.info("✅ 成功解析分析结果")
            return result
            
        except json.JSONDecodeError as e:
            logger.error(f"❌ JSON解析失败: {str(e)}")
            logger.error(f"  原始响应预览: {safe_preview(response, 200)}")
            return None
        except Exception as e:
            logger.error(f"❌ 解析异常: {str(e)}")
            return None
    
    @staticmethod
    def _as_text(value: Any) -> str:
        """把任意值安全收敛为去除首尾空白的字符串（非字符串返回空串）。"""
        if isinstance(value, str):
            return value.strip()
        return ""

    def _merge_static_scan(
        self,
        analysis_result: Dict[str, Any],
        *,
        chapter_number: int,
        title: str,
        content: str,
        genre: str = "",
        script_mode: str = "zh-Hans",
        static_scanner: Optional[CompiledScanner] = None,
    ) -> None:
        """把本地 cfl 词库扫描结果零 token 合流进分析结果（三通道）。

        红线：
        - 扫描目标必须是**完整章节正文** `content`，绝不使用截断后的分析文本；
        - `style_warnings` 只写观察通道，绝不写入 `editorial_issues` / `suggestions`，
          也不触发分数上限校准。
        """
        if not isinstance(analysis_result, dict):
            return

        report = scan_chapter_with_cfl(
            content or "",
            label=f"第{chapter_number}章 {title}",
            genre=genre or "",
            script_mode=script_mode,
            scanner=static_scanner,
        )

        issues = analysis_result.get("editorial_issues")
        if not isinstance(issues, list):
            issues = []
            analysis_result["editorial_issues"] = issues
        body = content or ""

        # ---- 通道 1：硬禁词与战力尺度膨胀（report.hits）----
        hard_groups: Dict[tuple, List[Any]] = {}
        hard_order: List[tuple] = []
        for hit in report.hits or []:
            hit_category = hit.category or ""
            issue_category = (
                "战力尺度越界"
                if ("尺度" in hit_category or "scale" in hit_category.lower())
                else "跨题材禁词"
            )
            key = (hit.term, issue_category)
            if key not in hard_groups:
                hard_groups[key] = []
                hard_order.append(key)
            hard_groups[key].append(hit)

        for key in hard_order:
            term, issue_category = key
            group = hard_groups[key]
            first_hit = group[0]
            group_notes = [
                h.note.strip()
                for h in group
                if isinstance(getattr(h, "note", ""), str) and h.note.strip()
            ]
            issues.append({
                "category": issue_category,
                "severity": "high",
                "source": "static_checker",
                "term": term,
                "count": len(group),
                "excerpt": _extract_snippet(body, first_hit.start, first_hit.end, 20),
                "reason": f"正文出现「{term}」（{len(group)}处），不符合当前题材世界观规则",
                "fix_direction": (
                    f"建议替换为本题材表达（参考：{group_notes[0]}）"
                    if group_notes
                    else "建议替换为符合本题材世界观的自然表达"
                ),
            })

        # ---- 通道 2：简繁混写（report.script_hits）----
        if script_mode != "off" and report.script_hits:
            script_counts: Dict[tuple, int] = {}
            script_order: List[tuple] = []
            script_first: Dict[tuple, Any] = {}
            for sh in report.script_hits:
                key = (sh.char, sh.suggested)
                if key not in script_counts:
                    script_counts[key] = 0
                    script_order.append(key)
                    script_first[key] = sh
                script_counts[key] += 1

            first_sh = script_first[script_order[0]]
            pair_items = [
                f"「{char}」→「{suggested}」({script_counts[(char, suggested)]}处)"
                for char, suggested in script_order[:8]
            ]
            reason_text = (
                f"正文存在简繁混写（{script_mode} 模式共检出 {len(report.script_hits)} 处）："
                f"{'、'.join(pair_items)}"
            )
            if len(script_order) > 8:
                reason_text += f"等共{len(report.script_hits)}处"

            issues.append({
                "category": "简繁混写",
                "severity": "high",
                "source": "static_checker",
                "excerpt": first_sh.context
                or _extract_snippet(body, first_sh.index, first_sh.index + 1, 16),
                "reason": reason_text,
                "fix_direction": (
                    "请将混用字统一修正为目标字形（"
                    + "；".join(f"{char}→{suggested}" for char, suggested in script_order)
                    + "）"
                ),
            })

        # ---- 通道 3：风格预警与观察模式词库（report.warnings）----
        style_warnings = analysis_result.get("style_warnings")
        if not isinstance(style_warnings, list):
            style_warnings = []
            analysis_result["style_warnings"] = style_warnings

        warn_groups: Dict[tuple, List[Any]] = {}
        warn_order: List[tuple] = []
        for warning in report.warnings or []:
            key = (warning.term, warning.category or "风格预警")
            if key not in warn_groups:
                warn_groups[key] = []
                warn_order.append(key)
            warn_groups[key].append(warning)

        for key in warn_order:
            term, category = key
            group = warn_groups[key]
            first_warning = group[0]
            note = ""
            for item in group:
                if isinstance(getattr(item, "note", ""), str) and item.note.strip():
                    note = item.note.strip()
                    break
            style_warnings.append({
                "term": term,
                "category": category,
                "count": len(group),
                "channel": getattr(first_warning, "channel", ""),
                "note": note,
                "excerpt": _extract_snippet(
                    body, first_warning.start, first_warning.end, 16
                ),
            })

    def _finalize_editorial_audit(self, result: Dict[str, Any]) -> None:
        """硬审问题去重同步进 suggestions，并做确定性分数上限校准（必须幂等）。

        - high / critical 硬审问题若尚未被某条建议覆盖，则补一条规范化建议；
        - 存在 critical/high 时仅向下压 `coherence` / `overall` 上限，绝不抬高分数；
        - `style_warnings` 不参与本方法任何逻辑。
        """
        if not isinstance(result, dict):
            return

        issues = result.get("editorial_issues")
        if not isinstance(issues, list):
            issues = []
        suggestions = result.get("suggestions")
        if not isinstance(suggestions, list):
            suggestions = []
        suggestions = [s for s in suggestions if isinstance(s, str)]

        for issue in issues:
            if not isinstance(issue, dict):
                continue
            severity = self._as_text(issue.get("severity")).lower()
            if severity not in ("high", "critical"):
                continue

            category = self._as_text(issue.get("category")) or "硬审问题"
            source = self._as_text(issue.get("source"))
            term = self._as_text(issue.get("term"))
            reason = self._as_text(issue.get("reason"))
            excerpt = self._as_text(issue.get("excerpt"))
            fix_direction = self._as_text(issue.get("fix_direction"))

            if source == "static_checker" and category == "简繁混写":
                text = f"【简繁混写】{reason}；{fix_direction}"
            elif source == "static_checker" and term:
                raw_count = issue.get("count")
                count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 1
                text = f"【{category}】正文出现「{term}」({count}处)，{fix_direction}"
            else:
                if not (reason or fix_direction or excerpt):
                    continue
                base = reason
                if excerpt and excerpt not in base:
                    base += f"（片段：「{excerpt}」）"
                if fix_direction:
                    base += f"；{fix_direction}"
                text = f"【{category}】{base}"

            # 去重覆盖判断：任意一条命中即视为已覆盖
            covered = text in suggestions
            if not covered and term:
                covered = any(f"「{term}」" in s for s in suggestions)
            if not covered and category == "简繁混写":
                covered = any("简繁混写" in s for s in suggestions)
            if not covered and source != "static_checker":
                needle = excerpt if len(excerpt) >= 4 else reason[:12]
                if needle:
                    covered = any(category in s and needle in s for s in suggestions)
                if not covered and reason:
                    covered = any(reason in s for s in suggestions)

            if not covered:
                suggestions.append(text)

        result["suggestions"] = suggestions

        # ---- 确定性分数上限校准（仅向下压限）----
        scores = result.get("scores")
        if not isinstance(scores, dict):
            return

        severities = {
            self._as_text(item.get("severity")).lower()
            for item in issues
            if isinstance(item, dict)
        }

        def _cap(key: str, ceiling: float) -> None:
            current = scores.get(key)
            if isinstance(current, bool) or current is None:
                return
            try:
                numeric = float(current)
            except (TypeError, ValueError):
                return
            scores[key] = round(min(numeric, ceiling), 1)

        if "critical" in severities:
            _cap("coherence", 5.5)
            _cap("overall", 6.0)
        elif "high" in severities:
            _cap("coherence", 6.8)
            _cap("overall", 7.2)

    def extract_memories_from_analysis(
        self,
        analysis: Dict[str, Any],
        chapter_id: str,
        chapter_number: int,
        chapter_content: str = "",
        chapter_title: str = ""
    ) -> List[Dict[str, Any]]:
        """
        从分析结果中提取记忆片段
        
        Args:
            analysis: 分析结果
            chapter_id: 章节ID
            chapter_number: 章节号
            chapter_content: 章节完整内容(用于计算位置)
            chapter_title: 章节标题
        
        Returns:
            记忆片段列表
        """
        memories = []
        
        try:
            # 【新增】0. 提取章节摘要作为记忆（用于语义检索相关章节）
            chapter_summary = ""
            
            # 尝试从分析结果获取摘要
            if analysis.get('summary'):
                chapter_summary = analysis.get('summary')
            # 或者从情节点组合生成摘要
            elif analysis.get('plot_points'):
                plot_summaries = [p.get('content', '') for p in analysis.get('plot_points', [])[:3]]
                chapter_summary = "；".join(plot_summaries)
            # 或者使用内容前300字
            elif chapter_content:
                chapter_summary = chapter_content[:300] + ("..." if len(chapter_content) > 300 else "")
            
            # 如果有摘要，添加到记忆中
            if chapter_summary:
                memories.append({
                    'type': 'chapter_summary',
                    'content': chapter_summary,
                    'title': f"第{chapter_number}章《{chapter_title}》摘要",
                    'metadata': {
                        'chapter_id': chapter_id,
                        'chapter_number': chapter_number,
                        'importance_score': 0.6,  # 中等重要性
                        'tags': ['摘要', '章节概览', chapter_title],
                        'is_foreshadow': 0,
                        'text_position': 0,
                        'text_length': len(chapter_summary)
                    }
                })
                logger.info(f"  ✅ 添加章节摘要记忆: {len(chapter_summary)}字")
            
            # 1. 提取钩子作为记忆
            for i, hook in enumerate(analysis.get('hooks', [])):
                if hook.get('strength', 0) >= 6:  # 只保存强度>=6的钩子
                    keyword = hook.get('keyword', '')
                    position, length = self._find_text_position(chapter_content, keyword)
                    
                    logger.info(f"  钩子位置: keyword='{keyword[:30]}...', pos={position}, len={length}")
                    
                    memories.append({
                        'type': 'hook',
                        'content': f"[{hook.get('type', '未知')}钩子] {hook.get('content', '')}",
                        'title': f"{hook.get('type', '钩子')} - {hook.get('position', '')}",
                        'metadata': {
                            'chapter_id': chapter_id,
                            'chapter_number': chapter_number,
                            'importance_score': min(hook.get('strength', 5) / 10, 1.0),
                            'tags': [hook.get('type', '钩子'), hook.get('position', '')],
                            'is_foreshadow': 0,
                            'keyword': keyword,
                            'text_position': position,
                            'text_length': length,
                            'strength': hook.get('strength', 5),
                            'position_desc': hook.get('position', '')
                        }
                    })
            
            # 2. 提取伏笔作为记忆
            for i, foreshadow in enumerate(analysis.get('foreshadows', [])):
                fs_type = foreshadow.get('type', 'planted')
                fs_title = str(foreshadow.get('title') or '').strip()
                if fs_type == 'planted':
                    prefix = "埋下伏笔"
                    is_foreshadow = 1
                elif fs_type == 'partially_resolved':
                    prefix = "推进伏笔"
                    is_foreshadow = 1
                else:
                    prefix = "回收伏笔"
                    is_foreshadow = 2
                keyword = foreshadow.get('keyword', '')
                position, length = self._find_text_position(chapter_content, keyword)
                
                logger.info(f"  伏笔位置: keyword='{keyword[:30]}...', pos={position}, len={length}")
                
                memories.append({
                    'type': 'foreshadow',
                    'content': foreshadow.get('content', ''),
                    'title': f"{prefix}：{fs_title}"[:200] if fs_title else prefix,
                    'metadata': {
                        'chapter_id': chapter_id,
                        'chapter_number': chapter_number,
                        'importance_score': min(foreshadow.get('strength', 5) / 10, 1.0),
                        'tags': ['伏笔', fs_type],
                        'is_foreshadow': is_foreshadow,
                        'reference_chapter': foreshadow.get('reference_chapter'),
                        'keyword': keyword,
                        'text_position': position,
                        'text_length': length,
                        'foreshadow_type': fs_type,
                        'strength': foreshadow.get('strength', 5)
                    }
                })
            
            # 3. 提取关键情节点
            for i, plot_point in enumerate(analysis.get('plot_points', [])):
                if plot_point.get('importance', 0) >= 0.6:  # 只保存重要性>=0.6的情节点
                    keyword = plot_point.get('keyword', '')
                    position, length = self._find_text_position(chapter_content, keyword)
                    
                    logger.info(f"  情节点位置: keyword='{keyword[:30]}...', pos={position}, len={length}")
                    
                    memories.append({
                        'type': 'plot_point',
                        'content': f"{plot_point.get('content', '')}。影响: {plot_point.get('impact', '')}",
                        'title': f"情节点 - {plot_point.get('type', '未知')}",
                        'metadata': {
                            'chapter_id': chapter_id,
                            'chapter_number': chapter_number,
                            'importance_score': plot_point.get('importance', 0.5),
                            'tags': ['情节点', plot_point.get('type', '未知')],
                            'is_foreshadow': 0,
                            'keyword': keyword,
                            'text_position': position,
                            'text_length': length
                        }
                    })
            
            # 4. 提取角色状态变化
            for i, char_state in enumerate(analysis.get('character_states', [])):
                char_name = char_state.get('character_name', '未知角色')
                memories.append({
                    'type': 'character_event',
                    'content': f"{char_name}的状态变化: {char_state.get('state_before', '')} → {char_state.get('state_after', '')}。{char_state.get('psychological_change', '')}",
                    'title': f"{char_name}的变化",
                    'metadata': {
                        'chapter_id': chapter_id,
                        'chapter_number': chapter_number,
                        'importance_score': 0.7,
                        'tags': ['角色', char_name, '状态变化'],
                        'related_characters': [char_name],
                        'is_foreshadow': 0
                    }
                })
            
            # 5. 如果有重要冲突,也记录下来
            conflict = analysis.get('conflict', {})
            
            if conflict and conflict.get('level', 0) >= 7:
                # 确保 parties 和 types 都是字符串列表
                parties = conflict.get('parties', [])
                if parties and isinstance(parties, list):
                    parties = [str(p) for p in parties]
                
                types = conflict.get('types', [])
                if types and isinstance(types, list):
                    types = [str(t) for t in types]
                
                memories.append({
                    'type': 'plot_point',
                    'content': f"重要冲突: {conflict.get('description', '')}。冲突各方: {', '.join(parties)}",
                    'title': f"冲突 - 强度{conflict.get('level', 0)}",
                    'metadata': {
                        'chapter_id': chapter_id,
                        'chapter_number': chapter_number,
                        'importance_score': min(conflict.get('level', 5) / 10, 1.0),
                        'tags': ['冲突'] + types,
                        'is_foreshadow': 0
                    }
                })
            
            logger.info(f"📝 从分析中提取了{len(memories)}条记忆")
            return memories
            
        except Exception as e:
            logger.error(f"❌ 提取记忆失败: {str(e)}")
            return []
    
    def _find_text_position(self, full_text: str, keyword: str) -> tuple[int, int]:
        """
        在全文中查找关键词位置
        
        Args:
            full_text: 完整文本
            keyword: 关键词
        
        Returns:
            (起始位置, 长度) 如果未找到返回(-1, 0)
        """
        if not keyword or not full_text:
            return (-1, 0)
        
        try:
            # 1. 精确匹配
            pos = full_text.find(keyword)
            if pos != -1:
                return (pos, len(keyword))
            
            # 2. 去除标点符号后匹配
            import re
            clean_keyword = re.sub(r'[，。！？、；：""''（）《》【】]', '', keyword)
            clean_text = re.sub(r'[，。！？、；：""''（）《》【】]', '', full_text)
            pos = clean_text.find(clean_keyword)
            
            if pos != -1:
                # 反向映射到原文位置（简化处理）
                return (pos, len(clean_keyword))
            
            # 3. 模糊匹配：查找关键词的前半部分
            if len(keyword) > 10:
                partial = keyword[:min(15, len(keyword))]
                pos = full_text.find(partial)
                if pos != -1:
                    return (pos, len(partial))
            
            # 4. 未找到
            logger.debug(f"未找到关键词位置: {keyword[:30]}...")
            return (-1, 0)
            
        except Exception as e:
            logger.error(f"查找位置失败: {str(e)}")
            return (-1, 0)
    
    def generate_analysis_summary(self, analysis: Dict[str, Any]) -> str:
        """
        生成分析摘要文本
        
        Args:
            analysis: 分析结果
        
        Returns:
            格式化的摘要文本
        """
        try:
            lines = ["=== 章节分析报告 ===\n"]
            
            # 整体评分
            scores = analysis.get('scores', {})
            lines.append(f"【整体评分】")
            lines.append(f"  整体质量: {scores.get('overall', 'N/A')}/10")
            lines.append(f"  节奏把控: {scores.get('pacing', 'N/A')}/10")
            lines.append(f"  吸引力: {scores.get('engagement', 'N/A')}/10")
            lines.append(f"  连贯性: {scores.get('coherence', 'N/A')}/10\n")
            
            # 剧情阶段
            lines.append(f"【剧情阶段】{analysis.get('plot_stage', '未知')}\n")
            
            # 钩子统计
            hooks = analysis.get('hooks', [])
            if hooks:
                lines.append(f"【钩子分析】共{len(hooks)}个")
                for hook in hooks[:3]:  # 只显示前3个
                    lines.append(f"  • [{hook.get('type')}] {hook.get('content', '')[:50]}... (强度:{hook.get('strength', 0)})")
                lines.append("")
            
            # 伏笔统计
            foreshadows = analysis.get('foreshadows', [])
            if foreshadows:
                planted = sum(1 for f in foreshadows if f.get('type') == 'planted')
                partially_resolved = sum(
                    1 for f in foreshadows
                    if isinstance(f, dict) and f.get('type') == 'partially_resolved'
                )
                resolved = sum(1 for f in foreshadows if f.get('type') == 'resolved')
                if partially_resolved > 0:
                    lines.append(f"【伏笔分析】埋下{planted}个, 推进{partially_resolved}个, 回收{resolved}个\n")
                else:
                    lines.append(f"【伏笔分析】埋下{planted}个, 回收{resolved}个\n")
            
            # 冲突分析
            conflict = analysis.get('conflict', {})
            if conflict:
                lines.append(f"【冲突分析】")
                lines.append(f"  类型: {', '.join(conflict.get('types', []))}")
                lines.append(f"  强度: {conflict.get('level', 0)}/10")
                lines.append(f"  进度: {int(conflict.get('resolution_progress', 0) * 100)}%\n")
            
            # 硬审问题
            editorial_issues = analysis.get('editorial_issues', [])
            if editorial_issues:
                lines.append(f"【硬审问题】共{len(editorial_issues)}项")
                for issue in editorial_issues:
                    severity = issue.get('severity', 'medium')
                    category = issue.get('category', '硬审问题')
                    tag = f"[{severity}/{category}]"
                    if issue.get('source') == 'static_checker':
                        tag += "[静态校验]"
                    lines.append(f"  {tag} {issue.get('reason', '')}")
                    if issue.get('fix_direction'):
                        lines.append(f"    修改方向：{issue['fix_direction']}")
                lines.append("")

            # 改进建议
            suggestions = analysis.get('suggestions', [])
            if suggestions:
                lines.append(f"【改进建议】")
                for i, sug in enumerate(suggestions, 1):
                    lines.append(f"  {i}. {sug}")

            # 风格预警（观察通道，仅供改写参考）
            style_warnings = analysis.get('style_warnings', [])
            if style_warnings:
                lines.append("")
                lines.append(f"【风格预警（仅供改写参考，严禁机械删除）】共{len(style_warnings)}项")
                for warning in style_warnings:
                    lines.append(
                        f"  [{warning.get('category', '风格预警')}] "
                        f"「{warning.get('term', '')}」({warning.get('count', 1)}处)"
                    )
                    if warning.get('note'):
                        lines.append(f"    {warning['note']}")

            return "\n".join(lines)
            
        except Exception as e:
            logger.error(f"❌ 生成摘要失败: {str(e)}")
            return "分析摘要生成失败"
