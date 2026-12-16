"""拆书导入服务：任务管理、预览构建与落库执行"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional, Sequence

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.common import verify_project_access
from app.config import settings as app_settings
from app.database import get_engine
from app.logger import get_logger
from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError, DYNAMIC_DETAIL_CODE
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.foreshadow import Foreshadow
from app.models.outline import Outline
from app.models.project import Project
from app.models.project_default_style import ProjectDefaultStyle
from app.models.relationship import CharacterRelationship, Organization, OrganizationMember, RelationshipType
from app.models.settings import Settings
from app.models.writing_style import WritingStyle
from app.services.cascade_cleanup import delete_organization_children, delete_project_children
from app.schemas.book_import import (
    BookImportApplyRequest,
    BookImportApplyResponse,
    BookImportChapter,
    BookImportExtractMode,
    BookImportFailedStep,
    BookImportOutline,
    BookImportPreviewResponse,
    BookImportTaskCreateResponse,
    BookImportTaskStatusResponse,
    BookImportWarning,
    ProjectSuggestion,
)
from app.services.ai_service import (
    AIService,
    create_user_ai_service,
)
from app.services.import_validators import (
    WORLD_EXTRACTION_NOT_MENTIONED,
    looks_like_profile_narration,
    sanitize_characters_batch,
    sanitize_relationships,
    sanitize_world_building_extraction,
    validate_world_building,
)
from app.services.prompt_service import PromptService
from app.services.world_facts import (
    build_world_facts,
    load_world_facts,
    looks_like_world_plot_log,
    merge_world_facts,
    render_world_facts,
)
from app.services.profile_facts import (
    PROFILE_FACTS_PROMPT_ENABLED,
    resolve_profile_fields,
    strip_org_personality,
)
from app.services.profile_prompt_rules import PROSE_TRAIT_HINT
from app.services.style_profile import (
    PROFILE_EDITED_STYLE_TYPE,
    PROFILE_STYLE_TYPE,
    SAMPLE_MIN_CHARS,
    analyze_corpus_fingerprint,
    build_corpus_sample,
    build_multi_scene_batches,
    reconcile_advice_with_metrics,
    build_style_sample,
    local_stats_fallback,
    profile_preset_id,
    render_style_profile,
    StyleSample,
    validate_batch_observation,
    validate_style_profile,
)
from app.services.style_anchors import (
    build_tail_anchor_ranges,
    create_project_style_anchors,
)
from app.services.style_consistency import compute_chapter_metric_distribution
from app.services.language_resolver import resolve_user_generation_language
from app.services.txt_parser_service import txt_parser_service
from app.services.chapter_heading_detector import (
    detect_duplicate_paragraphs,
    strip_chapter_heading_prefix,
)
from app.services.relationship_service import (
    is_probably_proper_noun_type,
    is_symmetric_relationship_type,
    normalize_relationship_type_name,
    normalize_relationship_type_set,
    relationship_display_names_batch,
    resolve_relationship_type_ids,
    sync_relationship_links,
    MAX_IMPORTED_CHARACTERS_PER_IMPORT,
    MAX_PROJECT_TYPES_PER_IMPORT,
)

logger = get_logger(__name__)

# 第一人称叙事下映射为主角的代词/自称（不含"我们"——复数代词不能等价于主角）
FIRST_PERSON_ALIAS_TOKENS = ("我", "咱", "俺", "叙述者")

# 名称中的括号说明（如"我（男主角）"）——判定别名时整体剥掉，只比对核心名
_ALIAS_PAREN_RE = re.compile(r"[（(].*?[)）]")

# issue #168：注入生成提示词的原文窗口（每章字符数）。命中内容审核时降级到另一档，
# 且只缩小原文子集/窗口，不改 count / batch 语义。
# issue #173：1800 只能覆盖长章节的开头，后半程登场的人物/组织被整段漏掉，
# 故默认窗口提到 3000；降级档仍为 900，降级阶梯（3000 → 900 → 章节二分）不变。
_DEFAULT_EXCERPT_CHARS = 3000
_DEGRADED_EXCERPT_CHARS = 900

# issue #173：必填档案字段的生成后完整性阈值。低于该字符数视为「过薄」，
# 触发同一批最多一次补全调用；仍不达标则记入出参统计（不阻塞落库）。
_PROFILE_REQUIRED_FIELDS = ("personality", "background", "appearance", "current_state")
# 组织不参与 current_state 追踪（该列语义是角色当前心理/处境），只查三项。
_ORG_PROFILE_REQUIRED_FIELDS = ("background", "appearance")  # issue #210：组织不设 personality
_MIN_PROFILE_FIELD_CHARS = 20
# 占位表述：字段长度可能过阈值但内容不含该实体的具体信息
_PROFILE_PLACEHOLDER_SNIPPETS = ("同上", "见前文", "见上文", "参见前文", "同前")

# issue #190：档案改为「原子事实 + 原文引用」（prompt_service.CHARACTERS_BATCH_GENERATION_FACTS）。
# 开关与解析规则集中在 profile_facts；PROFILE_FACTS_PROMPT=0 回退旧提示词，
# 回退路径与改动前完全一致（facts 解析在 legacy 格式下返回空 dict，不介入）。
_PROFILE_FACTS_PROMPT_ENABLED = PROFILE_FACTS_PROMPT_ENABLED
_PROFILE_FACTS_TEMPLATE_KEY = "CHARACTERS_BATCH_GENERATION_FACTS"
_PROFILE_FACTS_LEGACY_TEMPLATE_KEY = "CHARACTERS_BATCH_GENERATION"


def _resolve_import_llm_concurrency() -> int:
    """拆书导入并发 LLM Map 的最大并发数（默认 2，钳制 1..3，非法值回退 2）。"""
    raw = os.environ.get("BOOK_IMPORT_LLM_MAX_CONCURRENCY")
    if raw is None or not str(raw).strip():
        return 2
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 2
    return max(1, min(3, value))


def _extract_api_error_meta(exc: Exception) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """仅从显式业务 ApiError 提取 i18n error_code / error_params。

    防止 SQLAlchemy IntegrityError.code（如 "gkpj"）等第三方异常的 .code 属性
    被误当成前端 errors.json 的错误码，导致前端丢弃真实 detail 而显示「未知错误」。
    """
    if isinstance(exc, ApiError):
        return exc.code, (exc.params or None)
    return None, None


def _format_step_error_message(exc: Exception) -> str:
    """生成适合前端展示的单行诊断信息，剥离 SQLAlchemy 多行 SQL 与帮助链接噪声。"""
    if isinstance(exc, ApiError):
        return exc.detail or str(exc)
    orig = getattr(exc, "orig", None)
    if orig is not None and str(orig).strip():
        first_line = str(orig).splitlines()[0].strip()
        return f"{type(exc).__name__}: {first_line}"[:300]
    raw = str(exc).strip()
    if not raw:
        return type(exc).__name__
    return raw.splitlines()[0].strip()[:300]


def _ensure_json_list(data: Any, field_name: str) -> None:
    """顶层 JSON 类型校验：仅校验最外层必须是数组，单条字段由项级清洗处理。"""
    if not isinstance(data, list):
        raise ValueError(f"字段 {field_name} 必须是数组（JSON array），实际为 {type(data).__name__}")


@dataclass(frozen=True)
class _ProjectSnapshot:
    """供并发协程零 ORM 共享使用的项目不可变快照。"""
    id: str
    title: str
    genre: str
    theme: str
    narrative_perspective: str


def _first_person_core(name: str) -> str:
    """剥掉括号说明后取核心名（'我（男主角）'→'我'）；用于别名判定。"""
    return _ALIAS_PAREN_RE.sub("", str(name or "")).strip()


def _is_first_person_alias_name(name: str) -> bool:
    """名称（含括号变体）是否命中第一人称别名 token（'我'/'我（男主角）'→True）。"""
    core = _first_person_core(name)
    return core in FIRST_PERSON_ALIAS_TOKENS

# 实体名称来源约束（拆书导入）：
# 角色/组织名必须出现在喂给模型的原文中；编造名不落库为 source=imported，
# 而是标记为 "AI 补充"（source 字段区分，不加新字段、不改 schema）。
# 复用 Character.source 既有枚举空间外的值（现有值：system/manual/ai/imported，
# 均无 "ai_augmented" 冲突；String(20) 容纳无压力）。
SOURCE_AI_AUGMENTED = "ai_augmented"

# 常见称谓后缀：归一化名称时迭代剥离（"林三公子"→"林三"，"三爷"→"三"）。
# 注意只做名称归一化，不做词干还原——剥离后仍空（纯称谓）不视为命中。
NAME_TITLE_SUFFIXES = (
    "公子", "小姐", "少爷", "姑娘", "大人", "夫人", "先生", "娘娘", "老爷",
    "老太爷", "老太太", "师傅", "师父", "掌门", "长老", "宗主", "家主", "庄主",
    "王爷", "皇子", "公主", "殿下", "阁下", "娘子", "丞相", "将军",
    "尚书", "员外", "掌柜", "道长", "法师", "大夫", "郎中", "师太",
    "师兄", "师姐", "师弟", "师妹", "大哥", "大姐",
    "爷", "叔", "婶", "伯", "姨", "哥", "姐", "兄", "弟",
)

# 归一化时剥离的标点/空白（半角+全角），全部移除（含字符串内部）
_NAME_STRIP_CHARS = " \t\r\n，。、；：？！…—·《》「」『』【】（）()\"'\"'"
_NAME_STRIP_TABLE = str.maketrans("", "", _NAME_STRIP_CHARS)


def _normalize_name_for_source_match(name: str) -> str:
    """归一化名称用于原文匹配：移除全部标点/空白，迭代剥离常见称谓后缀。"""
    text = str(name or "").translate(_NAME_STRIP_TABLE)
    changed = True
    while changed:
        changed = False
        for suffix in NAME_TITLE_SUFFIXES:
            if text.endswith(suffix):
                text = text[: -len(suffix)]
                changed = True
                break
    return text


def _name_appears_in_source(name: str, source_text: str) -> bool:
    """名称是否出现在原文中（归一化后精确匹配或子串匹配）。

    - 归一化：剥离标点/空白 + 迭代剥离常见称谓后缀（"林三公子"→"林三"）；
    - (b) 归一化后的名称是归一化后原文的子串即命中（"三爷" ⊂ "林三爷"）；
    - 仅当精确与子串都不中才返回 False；剥离后为空（纯称谓）不视为命中。
    """
    if not name:
        return False
    normalized = _normalize_name_for_source_match(name)
    if not normalized:
        return False
    if not source_text:
        return False
    normalized_source = _normalize_name_for_source_match(source_text)
    if not normalized_source:
        return False
    return normalized in normalized_source


# 主角色生成路径中无信息量的代词/泛称（不带任何姓名信息，仅指代某人）。
# 命中则跳过创建（如 AI 把"他"/"男人"当作角色名输出）；角色性描述名
# （"杂货店老板"/"房东"/"张教练"等）携带身份信息，不在拦截之列。
_GENERIC_PERSON_NAMES = frozenset({
    "他", "她", "它", "他们", "她们", "它们",
    "男人", "女人", "男子", "女子", "男孩", "女孩",
    "小家伙", "小孩", "孩子", "小孩儿", "孩子他爸", "孩子他妈",
    "陌生人", "路人", "某人", "小伙", "姑娘", "中年男子", "中年女人",
    "老人家", "老人", "年轻人",
    # 亲属与称谓：关系抽取的自动补角色路径会把"母亲""师父"当成名字建行，
    # 它们只是称谓、不指向具体人物，建成角色只会污染角色表（issue #182）。
    "母亲", "父亲", "妈妈", "爸爸", "娘", "爹", "母亲大人", "父亲大人",
    "妻子", "丈夫", "老婆", "老公", "夫人", "相公",
    "儿子", "女儿", "孩子他娘",
    "哥哥", "姐姐", "弟弟", "妹妹", "兄弟", "姐妹",
    "师父", "师娘", "师叔", "师伯", "师兄", "师姐", "师弟", "师妹", "徒弟", "弟子",
    "叔叔", "阿姨", "舅舅", "舅母", "姑姑", "姑父", "爷爷", "奶奶", "外公", "外婆",
})

# 关系抽取防裂变：无名泛称/临时伪装称谓精确集合与正则（保守匹配，不误伤 2-4 字正常中文人名）
_GENERIC_EPITHET_EXACT = frozenset({
    "黑衣人", "白衣人", "灰衣人", "蓝衣人", "红衣人", "紫衣人", "青衣人", "黄衣人",
    "蒙面人", "神秘人", "黑衣客", "神秘客", "来人", "那人", "此人", "来者",
    "黑影", "人影", "身影", "无名氏", "路人甲", "路人乙", "某甲", "某乙",
    "店小二", "小二", "掌柜", "老掌柜", "老板", "老板娘", "伙计",
    "侍卫", "护卫", "家丁", "丫鬟", "婆子", "差役", "衙役", "捕快", "官差",
    "老者", "老头", "老头儿", "老汉", "老妪", "老妇", "老妇人",
    "中年汉子", "中年大汉", "壮汉", "大汉", "汉子", "刀客", "剑客", "刺客", "杀手",
    "书生", "道士", "和尚", "尼姑", "车夫", "船夫", "渔夫", "樵夫", "猎户", "摊贩", "小贩",
})

_GENERIC_EPITHET_RE = re.compile(
    r"^(?:"
    r"(?:[黑白色灰蓝红紫青绿黄锦布粗麻]衣|蒙面|神秘|领头|为首|独眼|矮胖|瘦高|枯瘦|虬髯|白发|银发|光头|持刀|持剑|带头|那名|一名|几个|数名|两名|三名)"
    r"(?:人|客|者|老者|老人|男子|女子|男人|女人|汉子|大汉|壮汉|少年|少女|青年|书生|道士|和尚|刺客|杀手|侍卫|护卫|差役|捕快|身影|黑影)"
    r"|(?:路人|杂兵|甲|乙|丙|丁|炮灰|龙套)[甲乙丙丁戊己庚辛0-9一二三四五六七八九十]*"
    r"|第[一二三四五六七八九十0-9]+[号名个位](?:人|杀手|刺客|护卫|侍卫)?"
    r")$"
)


def _is_generic_epithet(name: str) -> bool:
    """判断名称是否为无名泛称/临时伪装代称，防止关系抽取将其建为独立角色。"""
    cleaned = str(name or "").strip()
    if not cleaned:
        return True
    if cleaned in _GENERIC_PERSON_NAMES or cleaned in _GENERIC_EPITHET_EXACT:
        return True
    return bool(_GENERIC_EPITHET_RE.match(cleaned))


def _slice_chapter_head_tail(content: str, max_chars: int) -> str:
    """按 60% 开头 + 40% 结尾截取长章节，避免单章后半段内容被硬截断丢弃。"""
    text = content or ""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    sep = "\n……（中段略）……\n"
    if max_chars <= len(sep) + 10:
        return text[:max_chars]
    avail = max_chars - len(sep)
    head_len = int(avail * 0.6)
    tail_len = avail - head_len
    if tail_len <= 0:
        return text[:head_len]
    return text[:head_len] + sep + text[-tail_len:]


def _merge_chapter_relationship_note(existing: Optional[str], chapter_number: Any, description: str) -> str:
    """幂等合并关系描述中的 `[第N章] ...` 行：同章号覆盖替换，不重复追加。"""
    prefix = f"[第{chapter_number}章]"
    desc_text = str(description or "").strip()
    note = f"{prefix} {desc_text}".strip()
    lines = [line for line in (existing or "").splitlines() if line.strip()]
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip().startswith(prefix):
            if not replaced:
                new_lines.append(note)
                replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        new_lines.append(note)
    return "\n".join(new_lines).strip()


def _format_known_characters(chars: Sequence[Character]) -> str:
    """格式化已知角色/组织名单（规范名（别名：...））供关系抽取提示词对齐。"""
    if not chars:
        return "（暂无）"
    parts: list[str] = []
    for c in chars:
        aliases = _parse_character_aliases(getattr(c, "aliases", None))
        if aliases:
            parts.append(f"{c.name}（别名：{'、'.join(aliases)}）")
        else:
            parts.append(c.name)
    return "、".join(parts) if parts else "（暂无）"


# 自动补角色的存在度门禁（issue #184）：名字需要在至少这么多章的正文里出现。
# 只出现 1-2 章的角色是"两句领盒饭"的散角，建行会占满
# MAX_IMPORTED_CHARACTERS_PER_IMPORT 名额，并让档案同步/成员统计为它们反复花预算。
_MIN_CHAPTERS_FOR_AUTO_CHARACTER = 3


def _parse_character_aliases(aliases: Any) -> list[str]:
    """解析 Character.aliases（JSON 数组字符串，可能为 None/坏值）为字符串列表。

    兼容并行改造前后两种形态：None → []; 已是 list → 原样；字符串 → JSON 解析，
    解析失败或非数组 → []（不抛异常，避免坏数据中断导入）。
    """
    if aliases is None:
        return []
    if isinstance(aliases, list):
        return [str(a).strip() for a in aliases if isinstance(a, str) and a.strip()]
    if isinstance(aliases, str):
        try:
            parsed = json.loads(aliases)
        except (ValueError, TypeError):
            return []
        if isinstance(parsed, list):
            return [str(a).strip() for a in parsed if isinstance(a, str) and a.strip()]
        return []
    return []


def _build_alias_to_char_map(chars: Sequence[Character]) -> dict[str, Character]:
    """把角色列表构建为 别名→角色 精确匹配映射（供关系抽取名称解析）。

    - 键为别名原文（大小写敏感、精确匹配，非子串）；
    - 跳过长度 < 2 的别名（"姐"/"爸"等单字称谓易误撞，宁可不映射也不误并）；
    - 同名别名冲突时首个角色胜出（保持确定性）。
    """
    alias_to_char: dict[str, Character] = {}
    for c in chars:
        for alias in _parse_character_aliases(getattr(c, "aliases", None)):
            if len(alias) < 2:
                continue
            if alias not in alias_to_char:
                alias_to_char[alias] = c
    return alias_to_char


def _resolve_character_by_name_or_alias(
    name: str, *, char_by_name: dict[str, Character], alias_to_char: dict[str, Character]
) -> Optional[Character]:
    """按名称解析角色：先精确命中 name，再精确命中 aliases；未命中返回 None。"""
    if not name:
        return None
    return char_by_name.get(name) or alias_to_char.get(name)


def _is_content_filtered(exc: BaseException) -> bool:
    """上游内容审核拦截判定（issue #168）。

    `call_with_json_retry` 在 HTTP 200 + finish_reason="content_filter" 且 0 字正文时
    抛 ApiError(code="ai.content_filtered")。只有这一类异常允许触发拆批降级；
    其他异常必须继续向上抛，不得被降级逻辑吞掉。
    """
    return getattr(exc, "code", None) == "ai.content_filtered"


def _is_output_truncated(exc: BaseException) -> bool:
    """输出因 token 预算耗尽被截断（`ai.output_truncated`）。

    与内容审核同理：同预算重试必然再次截断，补全调用不得重试（issue #172/#173）。
    """
    return getattr(exc, "code", None) == "ai.output_truncated"


# 导入后档案刷新的后台任务强引用集合（避免被 GC 提前回收）
_profile_sync_tasks: set["asyncio.Task"] = set()


def _apply_rendered_profile(
    item: dict, rendered: dict[str, str], facts: list[dict], is_organization: bool
) -> bool:
    """把校验后的档案写回实体 dict，返回是否写入了渲染文本。

    组织分支（issue #210）无条件覆盖 ``profile_facts``：一列全是 personality 事实时
    校验后为空列表，若沿用「非空才赋值」的写法，模型原始条目会作为溯源落库。
    """
    if is_organization:
        facts = strip_org_personality(item, facts)
        item["profile_facts"] = facts or None
    elif facts:
        item["profile_facts"] = facts
    if rendered:
        item.update(rendered)
        return True
    return False


def _profile_snapshot_json(**values: Any) -> Optional[str]:
    """把刚由 AI 写入的档案字段序列化为「AI 快照」（只收非空字段）。

    快照是「这些值是 AI 写的」的凭证：档案同步服务据此区分用户手改与 AI 值，
    没有快照的字段一律按历史值保护（issue #174/#175）。
    注意：这里**不推进** `*_profile_synced_through_chapter`，水位由同步服务维护，
    导入时保持 0，首轮同步仍会补看全书。
    """
    snapshot = {
        field: value.strip()
        for field, value in values.items()
        if isinstance(value, str) and value.strip()
    }
    if not snapshot:
        return None
    return json.dumps(snapshot, ensure_ascii=False)


_WORLD_FIELD_LABELS = (
    ("world_time_period", "时间背景"),
    ("world_location", "地理位置"),
    ("world_atmosphere", "氛围基调"),
    ("world_rules", "世界规则"),
)


def _load_world_snapshot(raw: Optional[str]) -> dict[str, str]:
    """读取 AI 写入快照；容忍旧数据/脏数据，只接受 dict。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_extracted_world_values(world_data: dict[str, Any]) -> dict[str, str]:
    """把抽取结果映射为 world_* 字段值：丢弃空值与「原文未提及」占位。

    占位不是设定：它不能被写库、不能进 AI 快照、也不能算"抽到了字段"，
    否则四字段全未提及会被当成成功写回（issue #242）。
    """
    mapped = {
        "world_time_period": world_data.get("time_period"),
        "world_location": world_data.get("location"),
        "world_atmosphere": world_data.get("atmosphere"),
        "world_rules": world_data.get("rules"),
    }
    cleaned: dict[str, str] = {}
    for field, raw in mapped.items():
        value = str(raw or "").strip()
        if not value or value == WORLD_EXTRACTION_NOT_MENTIONED:
            continue
        if looks_like_world_plot_log(value):
            logger.info("拆书导入：跳过疑似剧情流水账的世界设定字段 field=%s", field)
            continue
        cleaned[field] = value
    return cleaned


def _render_existing_world(project: Any) -> str:
    """append 导入时把现有世界设定喂给模型；已存在的字段不会被覆盖。"""
    lines = []
    for field, label in _WORLD_FIELD_LABELS:
        value = (getattr(project, field, None) or "").strip()
        if value:
            lines.append(f"- {label}：{value}")
    if not lines:
        return ""
    return "【现有世界设定】（已存在的字段必须保留，不要改写）\n" + "\n".join(lines) + "\n"


def _schedule_profile_sync(user_id: str, project_id: str) -> None:
    """导入成功落库后异步刷新角色/组织档案与世界设定（issue #174/#175）。

    fire-and-forget：失败只记 warning，绝不影响导入终态。
    抽成模块级钩子便于测试 monkeypatch（测试不应真的跑同步任务）。
    """
    from app.services.character_profile_sync_service import character_profile_sync_service

    async def _run() -> None:
        try:
            await character_profile_sync_service.sync_standalone(
                user_id=user_id, project_id=project_id
            )
        except Exception as exc:  # noqa: BLE001 - 兜底，导入终态不受影响
            logger.warning(f"拆书导入：刷新角色档案失败（已忽略）: {exc}")

    try:
        task = asyncio.create_task(_run())
    except RuntimeError as exc:  # 没有运行中的事件循环（同步脚本/测试）
        logger.warning(f"拆书导入：无法调度档案刷新: {exc}")
        return
    _profile_sync_tasks.add(task)
    task.add_done_callback(_profile_sync_tasks.discard)


def _profile_field_is_thin(value: Any) -> bool:
    """档案字段是否为空、过短或只写了占位（issue #173）。"""
    text = str(value or "").strip()
    if len(text) < _MIN_PROFILE_FIELD_CHARS:
        return True
    return any(snippet in text for snippet in _PROFILE_PLACEHOLDER_SNIPPETS)


def _missing_profile_fields(item: dict[str, Any]) -> list[str]:
    """返回该实体缺失/过薄的必填档案字段名（组织只查三项）。"""
    fields = (
        _ORG_PROFILE_REQUIRED_FIELDS if item.get("is_organization") else _PROFILE_REQUIRED_FIELDS
    )
    return [field for field in fields if _profile_field_is_thin(item.get(field))]


def _validate_membership_repair_batch(data: Any) -> None:
    """成员关系补全批次：数组，每项含非空 character_name / organization_name。"""
    if not isinstance(data, list):
        raise ValueError("成员关系补全结果必须是数组（JSON array）")
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"成员关系补全[{idx}] 必须是对象")
        for key in ("character_name", "organization_name"):
            if not str(item.get(key) or "").strip():
                raise ValueError(f"成员关系补全[{idx}].{key} 必须是非空字符串")


def _validate_profile_repair_batch(data: Any) -> None:
    """档案补全批次：数组，每项含非空 name。"""
    if not isinstance(data, list):
        raise ValueError("档案补全结果必须是数组（JSON array）")
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"档案补全[{idx}] 必须是对象")
        if not str(item.get("name") or "").strip():
            raise ValueError(f"档案补全[{idx}].name 必须是非空字符串")


def _append_skipped_chapter(skipped: list[dict[str, Any]], chapter_number: Any, scope: str) -> None:
    """记录一条因内容审核被跳过的章节（scope: characters / relationships）。"""
    try:
        number = int(chapter_number)
    except (TypeError, ValueError):
        return
    skipped.append({"chapter_number": number, "reason": "content_filter", "scope": scope})


def _finalize_skipped_chapters(skipped: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """去重（chapter_number+scope）并按 chapter_number 排序，供响应/统计上报。"""
    if not skipped:
        return []
    unique: dict[tuple[int, str], dict[str, Any]] = {}
    for entry in skipped:
        if not isinstance(entry, dict):
            continue
        key = (entry.get("chapter_number"), entry.get("scope"))
        unique.setdefault(key, entry)
    return sorted(unique.values(), key=lambda e: (e.get("chapter_number") or 0, e.get("scope") or ""))


def _metric_override_note(key: str, model_value: Any, measured_value: Any) -> Optional[str]:
    """返回偏差 >30% 的指标对比串（``key 模型值->实测值``）；不满足时返回 None。

    只做数值比较与格式化，调用方写日志时不会带入原文（issue #279）。
    """
    if not isinstance(model_value, (int, float)) or isinstance(model_value, bool):
        return None
    model = float(model_value)
    measured = float(measured_value)
    if measured == 0:
        # 实测为 0 时相对偏差无定义：模型给出非零值按 100% 计入
        deviation = 0.0 if model == 0 else float("inf")
    else:
        deviation = abs(model - measured) / abs(measured)
    if deviation <= 0.3:
        return None
    return f"{key} {model_value}->{measured_value}"


@dataclass
class _StepFailure:
    """记录某个生成步骤的失败信息"""
    step_name: str          # 步骤标识: world_building / characters
    step_label: str         # 步骤中文名
    error_message: str      # 错误详情
    retry_count: int = 0    # 已重试次数
    # i18n 双通道（issue #33）：上游诊断（AI/网络）无码，error 原文照旧；自家
    # ApiError（如模型守卫）带码，前端据此本地化 error。
    error_code: Optional[str] = None
    error_params: Optional[dict] = None


def _serialize_failed_steps(steps: list[_StepFailure]) -> Optional[str]:
    """把失败待重试步骤序列化为项目列 JSON；空列表返回 None。"""
    if not steps:
        return None
    payload = [
        {
            "step_name": step.step_name,
            "step_label": step.step_label,
            "error_message": step.error_message,
            "retry_count": step.retry_count,
            "error_code": step.error_code,
            "error_params": step.error_params,
        }
        for step in steps
    ]
    return json.dumps(payload, ensure_ascii=False)


def _deserialize_failed_steps(raw: Optional[str]) -> list[_StepFailure]:
    """把项目列 JSON 反序列化为失败步骤；非法/空返回空列表。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    steps: list[_StepFailure] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        step_name = str(item.get("step_name") or "").strip()
        if not step_name:
            continue
        step_label = item.get("step_label") or step_name
        error_message = item.get("error_message")
        if error_message is None:
            error_message = item.get("error") or ""
        try:
            retry_count = int(item.get("retry_count") or 0)
        except (TypeError, ValueError):
            retry_count = 0
        error_params = item.get("error_params")
        steps.append(
            _StepFailure(
                step_name=step_name,
                step_label=str(step_label),
                error_message=str(error_message),
                retry_count=retry_count,
                error_code=item.get("error_code"),
                error_params=error_params if isinstance(error_params, dict) else None,
            )
        )
    return steps


@dataclass
class _BookImportTask:
    task_id: str
    user_id: str
    filename: str
    project_id: Optional[str]
    create_new_project: bool
    import_mode: str
    extract_mode: BookImportExtractMode = "tail"
    tail_chapter_count: int = 10
    # i18n plan todo 17：任务创建时的 per-generation content_language 覆盖
    # （None/"auto" 表示跟随用户偏好链；由 language_resolver 统一解析）
    content_language: Optional[str] = None
    status: str = "pending"
    progress: int = 0
    message: Optional[str] = "任务已创建"
    error: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
    preview: Optional[BookImportPreviewResponse] = None
    cancelled: bool = False
    # 导入后生成的 project_id，用于重试时定位项目
    imported_project_id: Optional[str] = None
    # 步骤级失败记录
    failed_steps: list[_StepFailure] = field(default_factory=list)
    # i18n 双通道：任务状态最近一次结构化码/参数（_set_task_state 写入；
    # None 表示纯旧通道，状态响应形状与旧版完全一致）
    status_code: Optional[str] = None
    status_params: Optional[dict] = None
    # i18n 双通道：任务 error 文本最近一次结构化码/参数（issue #33）。有码时前端
    # 本地化 error；无码（上游诊断原文）时前端回退原始 error 文本。
    error_code: Optional[str] = None
    error_params: Optional[dict] = None
    # 已成功落库标记：活动任务查询据此过滤，避免把已应用的导入当成可恢复任务
    applied: bool = False
    # issue #254：进入文笔画像步骤前项目是否原本没有默认风格（覆盖导入判定用；
    # _ensure_project_default_style 会先插入首预设，因此必须提前记录）。
    default_style_was_missing: bool = True
    # issue #168：因上游内容审核被跳过的章节（任务态响应透出，刷新后不丢）
    skipped_chapters: list[dict[str, Any]] = field(default_factory=list)
    # 解析阶段自动折叠的无正文空章头数量
    skipped_empty_headings: int = 0
    # 反向大纲降级回退规则大纲的批次数
    degraded_outline_batches: int = 0


_CN_DIGIT_MAP: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT_MAP: dict[str, int] = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_LEADING_CN_CHAPTER_RE = re.compile(
    r"^第\s*([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*[章节回卷集部篇]"
)
_LEADING_EN_CHAPTER_RE = re.compile(r"^(?:chapter|chap\.)\s*(\d+)", re.IGNORECASE)
_LEADING_ARABIC_PREFIX_RE = re.compile(r"^(\d{1,4})(?!\d|\.\d)")


def _parse_cn_chapter_int(token: str) -> Optional[int]:
    """将常见中文章节序号（如 十六、一百零五、一〇一）解析为正整数，无法解析时返回 None。"""
    if not token:
        return None
    if token.isdigit():
        value = int(token)
        return value if value > 0 else None
    if all(ch in _CN_DIGIT_MAP for ch in token):
        value = int("".join(str(_CN_DIGIT_MAP[ch]) for ch in token))
        return value if value > 0 else None
    total = 0
    section = 0
    number = 0
    for ch in token:
        if ch in _CN_DIGIT_MAP:
            number = _CN_DIGIT_MAP[ch]
        elif ch in _CN_UNIT_MAP:
            unit = _CN_UNIT_MAP[ch]
            if unit == 10000:
                section = (section + number) * unit
                total += section
                section = 0
                number = 0
            else:
                if number == 0 and unit == 10 and section == 0 and total == 0:
                    number = 1
                section += number * unit
                number = 0
        else:
            return None
    result = total + section + number
    return result if result > 0 else None


def _extract_leading_chapter_number(raw_title: Optional[str]) -> Optional[int]:
    """从章头标题中提取前导章号（支持阿拉伯数字与中文数字）。"""
    cleaned = re.sub(r"^#{1,6}\s*", "", (raw_title or "").strip())
    if not cleaned:
        return None
    m = _LEADING_CN_CHAPTER_RE.match(cleaned)
    if m:
        return _parse_cn_chapter_int(m.group(1))
    m = _LEADING_EN_CHAPTER_RE.match(cleaned)
    if m:
        val = int(m.group(1))
        return val if val > 0 else None
    m = _LEADING_ARABIC_PREFIX_RE.match(cleaned)
    if m:
        val = int(m.group(1))
        return val if val > 0 else None
    return None


def _should_strip_bare_number_prefix(
    raw_title: str,
    *,
    idx: int,
    orig_idx: Optional[int] = None,
    prev_raw_title: Optional[str] = None,
    next_raw_title: Optional[str] = None,
) -> bool:
    """判断裸数字前缀是否与章节序号一致，仅一致时允许剥离（避免误伤 1984 等标题）。"""
    cleaned = re.sub(r"^#{1,6}\s*", "", (raw_title or "").strip())
    m = _LEADING_ARABIC_PREFIX_RE.match(cleaned)
    if not m:
        return False
    num = int(m.group(1))
    if num <= 0:
        return False
    if num == idx:
        return True
    if orig_idx is not None and num == orig_idx:
        return True
    prev_num = _extract_leading_chapter_number(prev_raw_title)
    if prev_num is not None and prev_num == num - 1:
        return True
    next_num = _extract_leading_chapter_number(next_raw_title)
    if next_num is not None and next_num == num + 1:
        return True
    return False


class BookImportService:
    """拆书导入服务（首版：内存任务 + 规则解析）"""

    def __init__(self) -> None:
        self._tasks: dict[str, _BookImportTask] = {}
        self._tasks_lock = asyncio.Lock()

    @asynccontextmanager
    async def _open_step_session(self, user_id: str) -> AsyncIterator[AsyncSession]:
        """步骤级独立短生命周期会话（autoflush=False 防只读查询触发脏写锁）。"""
        engine = await get_engine(user_id)
        session_factory = async_sessionmaker(
            engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        async with session_factory() as session:
            yield session

    @asynccontextmanager
    async def _step_write_guard(self, user_id: str, *, use_lock: bool) -> AsyncIterator[None]:
        """写临界区护栏：生产模式复用全局 db_write_lock，单测注入 db 时直通。"""
        if use_lock:
            async with db_write_lock(user_id):
                yield
        else:
            yield

    async def _load_step_project(self, db: AsyncSession, project_id: str) -> Project:
        result = await db.execute(
            select(Project)
            .where(Project.id == project_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one()

    async def _persist_project_failed_steps(
        self,
        *,
        user_id: str,
        project_id: str,
        failed_steps: list[_StepFailure],
    ) -> None:
        """生产模式：写锁内独立短会话把失败待重试步骤持久化回项目列。"""
        async with self._step_write_guard(user_id, use_lock=True):
            async with self._open_step_session(user_id) as persist_db:
                persist_project = await self._load_step_project(persist_db, project_id)
                persist_project.import_failed_steps_json = _serialize_failed_steps(failed_steps)
                await persist_db.commit()

    def _evict_expired_tasks_unlocked(self, ttl_seconds: int = 3600) -> int:
        """同步无锁清理过期内存任务（仅在 _tasks_lock 临界区内调用）。"""
        now = datetime.utcnow()
        expired_ids = [
            task_id
            for task_id, task in self._tasks.items()
            if (
                task.status in {"failed", "cancelled"}
                or (task.applied and not task.failed_steps)
            )
            and (now - task.updated_at).total_seconds() > ttl_seconds
        ]
        for task_id in expired_ids:
            del self._tasks[task_id]
        return len(expired_ids)

    async def create_task(
        self,
        *,
        user_id: str,
        filename: str,
        file_content: bytes,
        project_id: Optional[str],
        create_new_project: bool,
        import_mode: str,
        extract_mode: BookImportExtractMode = "tail",
        tail_chapter_count: int = 10,
        content_language: Optional[str] = None,
    ) -> BookImportTaskCreateResponse:
        normalized_tail_count = max(5, int(tail_chapter_count))
        normalized_extract_mode = extract_mode
        if normalized_tail_count % 5 != 0:
            normalized_tail_count = ((normalized_tail_count + 4) // 5) * 5
        if normalized_tail_count > 50:
            normalized_extract_mode = "full"

        task_id = str(uuid.uuid4())
        task = _BookImportTask(
            task_id=task_id,
            user_id=user_id,
            filename=filename,
            project_id=project_id,
            create_new_project=create_new_project,
            import_mode=import_mode,
            extract_mode=normalized_extract_mode,
            tail_chapter_count=normalized_tail_count,
            content_language=content_language,
        )
        async with self._tasks_lock:
            self._evict_expired_tasks_unlocked()
            self._tasks[task_id] = task

        asyncio.create_task(self._run_pipeline(task_id=task_id, file_content=file_content))
        return BookImportTaskCreateResponse(task_id=task_id, status="pending")

    async def get_task_status(self, *, task_id: str, user_id: str) -> BookImportTaskStatusResponse:
        task = await self._get_task(task_id=task_id, user_id=user_id)
        return self._to_status(task)

    async def get_active_task(self, *, user_id: str) -> Optional[dict]:
        """返回当前用户最近一个「未完成/未应用」的导入任务，供前端在丢失本地
        taskId 后（浏览器重启、超长空闲、重新登录）找回进度。

        只返回定位用的轻量字段，不含 preview（preview 内嵌章节正文）。
        已应用的任务仅在仍有失败步骤时返回——那种情况下用户需要重试入口。
        """
        async with self._tasks_lock:
            self._evict_expired_tasks_unlocked()
            candidates = [
                task
                for task in self._tasks.values()
                if task.user_id == user_id
                and task.status in {"pending", "running", "completed"}
                and (not task.applied or bool(task.failed_steps))
            ]

        if not candidates:
            return None

        task = max(candidates, key=lambda t: t.created_at)
        return {
            "task_id": task.task_id,
            "status": task.status,
            "progress": task.progress,
            "filename": task.filename,
            "applied": task.applied,
            "has_failed_steps": bool(task.failed_steps),
            "created_at": task.created_at.isoformat(),
            "updated_at": task.updated_at.isoformat(),
        }

    async def get_preview(self, *, task_id: str, user_id: str) -> BookImportPreviewResponse:
        task = await self._get_task(task_id=task_id, user_id=user_id)
        if task.status != "completed":
            raise ApiError(code="task.not_completed")
        if not task.preview:
            raise ApiError(code="internal.import_preview_missing")
        return task.preview

    async def cancel_task(self, *, task_id: str, user_id: str) -> dict:
        task = await self._get_task(task_id=task_id, user_id=user_id)
        if task.status in {"completed", "failed", "cancelled"}:
            return {
                "success": True,
                "message": f"任务已是终态：{task.status}",
                "code": "task.already_terminal",
                "params": {"status": task.status},
            }

        task.cancelled = True
        self._set_task_state(task, status="cancelled", progress=task.progress, message="任务已取消", code="task.cancelled")
        return {"success": True, "message": "取消成功", "code": "task.cancel_success", "params": {}}

    async def apply_import(
        self,
        *,
        task_id: str,
        user_id: str,
        payload: BookImportApplyRequest,
        db: Optional[AsyncSession] = None,
    ) -> BookImportApplyResponse:
        response = await self.apply_import_stream(
            task_id=task_id,
            user_id=user_id,
            payload=payload,
            db=db,
            progress_callback=None,
        )
        if (
            payload.import_mode != "append"
            and int(response.statistics.get("generated_world_building") or 0) == 0
        ):
            # 非流式路径没有 failed_steps 通道（SSE 路径会记失败步骤并允许重试），
            # 至少显式告知调用方世界设定没有任何字段写入，避免"成功但空设定"
            # 被当成正常结果（issue #242）。append 模式 0 条属正常（无需补写）。
            response.warnings.append(
                BookImportWarning(
                    code="import.warning.worldExtractionFailed",
                    message="世界观抽取未写入任何字段，可稍后重试",
                    level="warning",
                )
            )
        return response

    # ---- 类型别名：进度回调 ----
    ProgressCallback = Optional[Any]  # Callable[[str, int, str], Awaitable[None]]

    async def apply_import_stream(
        self,
        *,
        task_id: str,
        user_id: str,
        payload: BookImportApplyRequest,
        db: Optional[AsyncSession] = None,
        progress_callback: Any = None,
        ai_service: Optional[AIService] = None,
    ) -> BookImportApplyResponse:
        """
        与 apply_import 相同的落库逻辑，但通过 progress_callback 推送细粒度进度。
        progress_callback(message: str, progress: int, status: str)
        """
        task = await self._get_task(task_id=task_id, user_id=user_id)
        if task.status != "completed":
            raise ApiError(code="task.not_completed", detail="任务未完成，无法导入")

        statistics: Dict[str, Any] = {
            "chapters": 0,
            "outlines": 0,
        }

        warnings = list(task.preview.warnings) if task.preview else []
        chapters_to_import, outlines_to_import, was_trimmed = self._select_chapters_for_import(
            chapters=payload.chapters,
            outlines=payload.outlines,
            extract_mode=task.extract_mode,
            tail_chapter_count=task.tail_chapter_count,
        )
        if was_trimmed:
            warnings.append(
                BookImportWarning(
                    code="import.warning.applyTrimmed",
                    message=f"导入阶段已按解析配置仅保留 {len(chapters_to_import)} 章",
                    level="info",
                    params={"kept": len(chapters_to_import)},
                )
            )

        async def _notify(
            message: str,
            progress: int,
            status: str = "processing",
            code: Optional[str] = None,
            params: Optional[dict] = None,
        ) -> None:
            """i18n 双通道：code 设置时随进度附结构化码，message 文案字节不变。"""
            if progress_callback:
                await progress_callback(message, progress, status, code=code, params=params)

        use_production_sessions = db is None

        @asynccontextmanager
        async def _step_scope():
            if use_production_sessions:
                async with self._open_step_session(user_id) as step_db:
                    yield step_db, True
            else:
                yield db, False

        async def _run_phase_a(phase_db: AsyncSession) -> Project:
            # -- 步骤1: 创建项目 (0-5%)
            await _notify("正在创建项目...", 2, code="import.progress.creatingProject")
            project = await self._prepare_project(
                db=phase_db,
                user_id=user_id,
                task=task,
                suggestion=payload.project_suggestion,
                chapters=chapters_to_import,
                import_mode=payload.import_mode,
            )
            await _notify("项目创建完成", 5, code="import.progress.projectCreated")

            # -- 步骤2: 导入大纲 (5-10%)
            await _notify("正在导入大纲...", 6, code="import.progress.importingOutlines")
            outline_id_map = await self._import_outlines(
                db=phase_db,
                project_id=project.id,
                outlines=outlines_to_import,
                import_mode=payload.import_mode,
            )
            statistics["outlines"] = len(outlines_to_import)
            await _notify(
                f"已导入 {len(outlines_to_import)} 个大纲", 10,
                code="import.progress.outlinesImported",
                params={"outlines": len(outlines_to_import)},
            )

            # -- 步骤3: 导入章节 (10-20%)
            await _notify(
                f"正在导入 {len(chapters_to_import)} 个章节...", 12,
                code="import.progress.importingChapters",
                params={"chapters": len(chapters_to_import)},
            )
            chapter_count, words_delta = await self._import_chapters(
                db=phase_db,
                project_id=project.id,
                chapters=chapters_to_import,
                outline_id_map=outline_id_map,
                import_mode=payload.import_mode,
            )
            statistics["chapters"] = chapter_count

            if payload.import_mode == "overwrite":
                project.current_words = words_delta
            else:
                project.current_words = (project.current_words or 0) + words_delta
            # 状态机护栏：阶段 A 提交前即置为可创作态，阶段 B 崩溃/断连不回滚
            project.wizard_step = 3
            project.wizard_status = "completed"
            project.status = "writing"
            await _notify(
                f"已导入 {chapter_count} 个章节（{words_delta}字）", 20,
                code="import.progress.chaptersImported",
                params={"chapters": chapter_count, "words": words_delta},
            )
            return project

        async def _persist_style_profile(
            style_profile: dict[str, Any],
            style_db: AsyncSession,
            style_project: Project,
            *,
            use_lock: bool,
        ) -> Optional[int]:
            async with self._step_write_guard(user_id, use_lock=use_lock):
                try:
                    # 默认替换判定（issue #254 §5.2）：新建一律替换；overwrite 仅在
                    # "原本无默认 / 当前默认是画像行"时替换，用户手选的风格保留。
                    replace_default = task.create_new_project or task.default_style_was_missing
                    if not replace_default:
                        current_default_id = (
                            await style_db.execute(
                                select(ProjectDefaultStyle.style_id).where(
                                    ProjectDefaultStyle.project_id == style_project.id
                                )
                            )
                        ).scalar_one_or_none()
                        existing_profile_id = (
                            await style_db.execute(
                                select(WritingStyle.id).where(
                                    WritingStyle.user_id == user_id,
                                    WritingStyle.preset_id == profile_preset_id(style_project.id),
                                )
                            )
                        ).scalar_one_or_none()
                        replace_default = current_default_id == existing_profile_id

                    style_id = await self._upsert_project_profile_style(
                        db=style_db,
                        project=style_project,
                        user_id=user_id,
                        prompt_content=style_profile["prompt_content"],
                        description=style_profile["description"],
                        replace_default=replace_default,
                        allow_overwrite_edited=payload.overwrite_style_profile,
                        profile_data=style_profile.get("profile_data"),
                        profile_version=style_profile.get("profile_version"),
                    )
                    if style_id is not None:
                        # 锚点只存定位与哈希，生成时再从章节正文取片段
                        anchor_ranges = (
                            style_profile.get("anchor_ranges")
                            or build_tail_anchor_ranges(chapters_to_import)
                            or style_profile.get("ranges")
                            or []
                        )
                        profile_dialogue_ratio = (
                            (style_profile.get("profile_data") or {}).get("metrics") or {}
                        ).get("dialogue_ratio")
                        await create_project_style_anchors(
                            style_db,
                            project_id=style_project.id,
                            ranges=anchor_ranges,
                            chapter_contents={
                                chapter.chapter_number: chapter.content or ""
                                for chapter in chapters_to_import
                            },
                            profile_dialogue_ratio=profile_dialogue_ratio,
                        )
                    await style_db.commit()
                    return style_id
                except Exception:
                    await style_db.rollback()
                    raise

        style_task: Optional[asyncio.Task] = None
        try:
            # -- 阶段 A：基础落库（独立短写事务，写锁 < 1s）
            if use_production_sessions:
                async with self._open_step_session(user_id) as phase_db:
                    async with self._step_write_guard(user_id, use_lock=True):
                        project = await _run_phase_a(phase_db)
                        await phase_db.commit()
            else:
                async with self._step_write_guard(user_id, use_lock=False):
                    project = await _run_phase_a(db)
                    await db.commit()
            project_id = project.id
            project_character_count = getattr(project, "character_count", None) or 0
            task.imported_project_id = project_id
            task.applied = True

            # 生产模式：阶段 A 提交后立即后台抽取文笔画像（独立短会话，抽完即关）
            if use_production_sessions and (
                task.create_new_project or task.import_mode == "overwrite"
            ):
                async def _extract_style_in_isolated_session() -> dict[str, Any]:
                    async with self._open_step_session(user_id) as style_db:
                        style_project = await self._load_step_project(style_db, project_id)
                        return await self._extract_style_profile(
                            db=style_db,
                            user_id=user_id,
                            project=style_project,
                            chapters=chapters_to_import,
                            ai_service=ai_service,
                            content_language=task.content_language,
                            extract_mode=task.extract_mode,
                        )

                style_task = asyncio.create_task(_extract_style_in_isolated_session())

            # -- 阶段 B：AI 抽取步骤（LLM 锁外、写库短事务）
            failed_steps: list[_StepFailure] = []
            # issue #168：内容审核跳过的章节（characters / relationships 两个 scope 共用）
            skipped: list[dict[str, Any]] = []
            # issue #172/#173：角色/组织档案与成员关系的生成后体检统计（与 skipped 同模式累加）
            profile_stats: dict[str, Any] = {}

            # -- 步骤4: 生成世界观 (20-40%)
            await _notify("🌍 正在生成世界观...", 22, code="import.progress.generatingWorld")
            try:
                async with _step_scope() as (step_db, isolated):
                    step_project = (
                        await self._load_step_project(step_db, project_id)
                        if isolated
                        else project
                    )
                    generated_world = await self._generate_world_building_from_project(
                        db=step_db,
                        user_id=user_id,
                        project=step_project,
                        ai_service=ai_service,
                        progress_callback=progress_callback,
                        progress_range=(22, 40),
                        raise_on_error=True,
                        chapters=chapters_to_import,
                        content_language=task.content_language,
                        extraction_mode=True,
                        merge_existing=(payload.import_mode == "append"),
                        advance_watermark_if_full=(payload.import_mode != "append"),
                        use_write_lock=isolated,
                        commit_writes=True,
                    )
                statistics["generated_world_building"] = generated_world
                await _notify("🌍 世界观生成完成", 40, code="import.progress.worldDone")
            except Exception as exc:
                if not use_production_sessions and db is not None:
                    await db.rollback()
                err_code, err_params = _extract_api_error_meta(exc)
                err_msg = _format_step_error_message(exc)
                logger.warning(f"拆书导入：世界观生成失败（将继续后续步骤）: {exc}")
                failed_steps.append(_StepFailure(
                    step_name="world_building",
                    step_label="世界观生成",
                    error_message=err_msg,
                    error_code=err_code,
                    error_params=err_params,
                ))
                await _notify(
                    f"⚠️ 世界观生成失败：{err_msg[:80]}，将继续后续步骤", 40, "warning",
                    code="import.progress.worldFailed",
                    params={"error": err_msg[:80]},
                )

            # -- 步骤5: 生成角色/组织 (65-92%)
            character_count_target = max(project_character_count, 5)
            await _notify("👥 正在生成角色与组织...", 67, code="import.progress.generatingCharacters")
            try:
                async with _step_scope() as (step_db, isolated):
                    step_project = (
                        await self._load_step_project(step_db, project_id)
                        if isolated
                        else project
                    )
                    generated_entities = await self._generate_characters_and_organizations_from_project(
                        db=step_db,
                        user_id=user_id,
                        project=step_project,
                        count=character_count_target,
                        ai_service=ai_service,
                        progress_callback=progress_callback,
                        progress_range=(67, 92),
                        content_language=task.content_language,
                        skipped_chapters=skipped,
                        profile_stats=profile_stats,
                        use_write_lock=isolated,
                        commit_writes=True,
                    )
                statistics["generated_entities"] = generated_entities
                await _notify(
                    f"👥 角色/组织生成完成（{generated_entities}个）", 92,
                    code="import.progress.charactersDone",
                    params={"entities": generated_entities},
                )
            except Exception as exc:
                if not use_production_sessions and db is not None:
                    await db.rollback()
                err_code, err_params = _extract_api_error_meta(exc)
                err_msg = _format_step_error_message(exc)
                logger.warning(f"拆书导入：角色/组织生成失败: {exc}")
                failed_steps.append(_StepFailure(
                    step_name="characters",
                    step_label="角色与组织生成",
                    error_message=err_msg,
                    error_code=err_code,
                    error_params=err_params,
                ))
                await _notify(
                    f"⚠️ 角色/组织生成失败：{err_msg[:80]}", 92, "warning",
                    code="import.progress.charactersFailed",
                    params={"error": err_msg[:80]},
                )

            # -- 步骤5.5: 原文关系抽取 (92-95%)
            await _notify("🔗 正在从原文抽取人物关系...", 93, code="import.progress.extractingRelationships")
            try:
                async with _step_scope() as (step_db, isolated):
                    step_project = (
                        await self._load_step_project(step_db, project_id)
                        if isolated
                        else project
                    )
                    extracted = await self._extract_relationships_from_chapters(
                        db=step_db,
                        user_id=user_id,
                        project=step_project,
                        chapters=chapters_to_import,
                        ai_service=ai_service,
                        content_language=task.content_language,
                        isolate_batch_sessions=(db is None and ai_service is None),
                        use_write_lock=use_production_sessions,
                        commit_writes=True,
                    )
                statistics["extracted_relationships"] = extracted["extracted_relationships"]
                statistics["created_relationship_types"] = extracted["created_types"]
                statistics["created_imported_characters"] = extracted["created_characters"]
                skipped.extend(extracted.get("skipped_chapters") or [])
                await _notify(
                    f"🔗 原文关系抽取完成（{extracted['extracted_relationships']}条关系）",
                    95,
                    code="import.progress.relationshipsDone",
                    params={"relationships": extracted["extracted_relationships"]},
                )
            except Exception as exc:
                if not use_production_sessions and db is not None:
                    await db.rollback()
                err_code, err_params = _extract_api_error_meta(exc)
                err_msg = _format_step_error_message(exc)
                logger.warning(f"拆书导入：原文关系抽取失败（将继续后续步骤）: {exc}")
                failed_steps.append(_StepFailure(
                    step_name="relationship_extraction",
                    step_label="原文关系抽取",
                    error_message=err_msg,
                    error_code=err_code,
                    error_params=err_params,
                ))
                await _notify(
                    f"⚠️ 原文关系抽取失败：{err_msg[:80]}，将继续后续步骤", 95, "warning",
                    code="import.progress.relationshipsFailed",
                    params={"error": err_msg[:80]},
                )

            # -- 步骤5.6: 文笔画像抽取 (95-97%) issue #254
            # append 不重抽、不改默认；overwrite/新建才抽。失败只记失败步骤，不阻断导入。
            if task.create_new_project or task.import_mode == "overwrite":
                await _notify("🖊️ 正在从原文抽取文笔画像...", 95, code="import.progress.extractingStyleProfile")
                try:
                    if style_task is not None:
                        style_profile = await style_task
                    else:
                        async with _step_scope() as (extract_db, extract_isolated):
                            extract_project = (
                                await self._load_step_project(extract_db, project_id)
                                if extract_isolated
                                else project
                            )
                            style_profile = await self._extract_style_profile(
                                db=extract_db,
                                user_id=user_id,
                                project=extract_project,
                                chapters=chapters_to_import,
                                ai_service=ai_service,
                                content_language=task.content_language,
                                extract_mode=task.extract_mode,
                            )
                    if style_profile.get("skipped"):
                        statistics["style_profile"] = "skipped"
                        await _notify(
                            "🖊️ 原文样本不足，已跳过文笔画像抽取", 97, "warning",
                            code="import.progress.styleProfileSkipped",
                        )
                    else:
                        if style_task is not None:
                            async with self._open_step_session(user_id) as style_db:
                                style_project = await self._load_step_project(style_db, project_id)
                                style_id = await _persist_style_profile(
                                    style_profile, style_db, style_project, use_lock=True
                                )
                        else:
                            async with _step_scope() as (style_db, isolated):
                                style_project = (
                                    await self._load_step_project(style_db, project_id)
                                    if isolated
                                    else project
                                )
                                style_id = await _persist_style_profile(
                                    style_profile, style_db, style_project, use_lock=isolated
                                )
                        if style_id is None:
                            # 用户已手改画像（profile_edited），本次不覆盖
                            statistics["style_profile"] = "skipped"
                            await _notify(
                                "✋ 检测到用户已编辑画像，本次未覆盖", 97, "warning",
                                code="import.progress.styleProfileEditedKept",
                            )
                        else:
                            # 模型失败但本地统计兜底成功：行已写入，标记降级便于诊断
                            statistics["style_profile"] = (
                                "degraded" if style_profile.get("degraded") else "created"
                            )
                            confidence = style_profile.get("confidence")
                            confidence_text = (
                                f"{float(confidence):.2f}"
                                if isinstance(confidence, (int, float))
                                else "-"
                            )
                            await _notify(
                                f"🖊️ 文笔画像抽取完成（置信度 {confidence_text}）", 97,
                                code="import.progress.styleProfileDone",
                                params={"confidence": confidence_text},
                            )
                except Exception as exc:
                    if not use_production_sessions and db is not None:
                        await db.rollback()
                    # 不打印原文：只记录异常类型（日志安全约束）
                    logger.warning(
                        f"拆书导入：文笔画像抽取失败（将继续后续步骤，异常类型 {type(exc).__name__}）"
                    )
                    err_code, err_params = _extract_api_error_meta(exc)
                    err_msg = _format_step_error_message(exc)
                    statistics["style_profile"] = "failed"
                    failed_steps.append(_StepFailure(
                        step_name="style_profile",
                        step_label="文笔画像抽取",
                        error_message=err_msg,
                        error_code=err_code,
                        error_params=err_params,
                    ))
                    await _notify(
                        f"⚠️ 文笔画像抽取失败：{err_msg[:80]}，将继续后续步骤", 97, "warning",
                        code="import.progress.styleProfileFailed",
                        params={"error": err_msg[:80]},
                    )
            else:
                statistics["style_profile"] = "skipped"

            # -- 步骤6: 提交数据库 (97-98%)
            # 各步骤均已通过独立短事务提交，这里仅保留进度码与兼容单测注入会话的收尾提交。
            if not use_production_sessions:
                project.import_failed_steps_json = _serialize_failed_steps(failed_steps)
            await _notify("正在保存到数据库...", 97, code="import.progress.savingDb")
            if not use_production_sessions and db is not None:
                await db.commit()
            await _notify("数据保存完成", 98, code="import.progress.savedDb")

            if use_production_sessions:
                try:
                    await self._persist_project_failed_steps(
                        user_id=user_id,
                        project_id=project_id,
                        failed_steps=failed_steps,
                    )
                except Exception as persist_exc:
                    logger.warning(
                        "拆书导入：失败步骤持久化回项目列失败（不影响导入终态，异常类型 %s）",
                        type(persist_exc).__name__,
                    )

            # issue #174/#175：导入成功后异步刷新档案与世界设定（失败不影响导入终态）
            _schedule_profile_sync(user_id, project_id)

            # 记录失败步骤和项目ID到任务中，供重试使用
            task.imported_project_id = project_id
            task.failed_steps = failed_steps
            task.applied = True
            task.updated_at = datetime.utcnow()

            # issue #168：内容审核跳过章节——统计、响应、任务态三处如实上报
            skipped_report = _finalize_skipped_chapters(skipped)
            statistics["skipped_chapters"] = skipped_report
            statistics["skipped_empty_headings"] = task.skipped_empty_headings
            statistics["degraded_outline_batches"] = task.degraded_outline_batches
            task.skipped_chapters = skipped_report
            # issue #172/#173：生成后体检统计（增量键，statistics 已是 dict[str, Any]）
            if profile_stats:
                statistics["profile_stats"] = profile_stats

            # 如果有步骤失败，通过 SSE 推送失败步骤详情
            if failed_steps:
                failed_info = [
                    {
                        "step_name": f.step_name, "step_label": f.step_label, "error": f.error_message,
                        "error_code": f.error_code, "error_params": f.error_params,
                    }
                    for f in failed_steps
                ]
                await _notify(
                    f"⚠️ 导入完成，但有 {len(failed_steps)} 个生成步骤失败，可点击重试",
                    98,
                    "warning",
                    code="import.progress.doneWithFailures",
                    params={"failed_count": len(failed_steps)},
                )
                # 通过特殊的 progress 消息推送失败步骤列表（跳过章节随同一条消息带出）
                if progress_callback:
                    await progress_callback(
                        json.dumps(
                            {"failed_steps": failed_info, "skipped_chapters": skipped_report},
                            ensure_ascii=False,
                        ),
                        98,
                        "step_failures",
                    )

            return BookImportApplyResponse(
                success=True,
                project_id=project_id,
                statistics=statistics,
                warnings=warnings,
                skipped_chapters=skipped_report,
            )
        except (HTTPException, ApiError):
            if db is not None:
                await db.rollback()
            raise
        except Exception as exc:
            if db is not None:
                await db.rollback()
            logger.error(f"拆书导入落库失败: {exc}", exc_info=True)
            detail = f"导入失败: {exc}"
            raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)
        finally:
            if style_task is not None:
                if not style_task.done():
                    style_task.cancel()
                with contextlib.suppress(BaseException):
                    await style_task
            # 仅在阶段 A 已成功应用后清空预览正文；阶段 A 失败保留预览供重试
            if task.applied:
                task.preview = None

    async def retry_failed_steps_stream(
        self,
        *,
        task_id: str,
        user_id: str,
        steps_to_retry: list[str],
        db: Optional[AsyncSession] = None,
        progress_callback: Any = None,
        ai_service: Optional[AIService] = None,
        allow_overwrite_edited: bool = False,
    ) -> dict:
        """
        仅重试之前导入时失败的AI生成步骤。
        steps_to_retry: 需要重试的步骤名列表, 如 ["world_building", "characters"]
        """
        task = await self._get_task(task_id=task_id, user_id=user_id)
        project_id = task.imported_project_id
        if not project_id:
            raise ApiError(code="task.not_completed", detail="该任务尚未完成导入，无法重试")

        base_failed_steps = list(task.failed_steps)
        self._validate_retry_steps(base_failed_steps, steps_to_retry)

        return await self._retry_failed_steps_core(
            user_id=user_id,
            project_id=project_id,
            steps_to_retry=steps_to_retry,
            base_failed_steps=base_failed_steps,
            base_skipped_chapters=list(task.skipped_chapters),
            content_language=task.content_language,
            extract_mode=task.extract_mode,
            db=db,
            progress_callback=progress_callback,
            ai_service=ai_service,
            allow_overwrite_edited=allow_overwrite_edited,
            task=task,
        )

    @staticmethod
    def _validate_retry_steps(
        base_failed_steps: list[_StepFailure], steps_to_retry: list[str]
    ) -> None:
        failed_step_names = {f.step_name for f in base_failed_steps}
        invalid_steps = [s for s in steps_to_retry if s not in failed_step_names]
        if invalid_steps:
            raise ApiError(
                code="validation.import_retry_steps_invalid",
                detail=f"以下步骤不在失败列表中，无法重试: {', '.join(invalid_steps)}",
                params={"steps": ", ".join(invalid_steps)},
            )

    async def get_project_failed_steps(
        self,
        *,
        project_id: str,
        user_id: str,
        db: Optional[AsyncSession] = None,
    ) -> dict:
        """读取项目持久化的失败待重试步骤（重启后无内存任务也能恢复）。"""
        from app.api.common import verify_project_access

        if db is not None:
            project = await verify_project_access(project_id, user_id, db)
            raw = getattr(project, "import_failed_steps_json", None)
        else:
            async with self._open_step_session(user_id) as read_db:
                project = await verify_project_access(project_id, user_id, read_db)
                raw = getattr(project, "import_failed_steps_json", None)

        steps = _deserialize_failed_steps(raw)
        return {
            "project_id": project_id,
            "failed_steps": [
                BookImportFailedStep(
                    step_name=f.step_name,
                    step_label=f.step_label,
                    error=f.error_message,
                    retry_count=f.retry_count,
                    error_code=f.error_code,
                    error_params=f.error_params,
                )
                for f in steps
            ],
        }

    async def retry_project_failed_steps_stream(
        self,
        *,
        project_id: str,
        user_id: str,
        steps_to_retry: list[str],
        db: Optional[AsyncSession] = None,
        progress_callback: Any = None,
        ai_service: Optional[AIService] = None,
        allow_overwrite_edited: bool = False,
    ) -> dict:
        """项目级重试：重启无内存 task 时按固定语义恢复并重试失败步骤。"""
        from app.api.common import verify_project_access

        if db is not None:
            project = await verify_project_access(project_id, user_id, db)
            base_failed_steps = _deserialize_failed_steps(
                getattr(project, "import_failed_steps_json", None)
            )
        else:
            async with self._open_step_session(user_id) as read_db:
                project = await verify_project_access(project_id, user_id, read_db)
                base_failed_steps = _deserialize_failed_steps(
                    getattr(project, "import_failed_steps_json", None)
                )

        self._validate_retry_steps(base_failed_steps, steps_to_retry)

        result = await self._retry_failed_steps_core(
            user_id=user_id,
            project_id=project_id,
            steps_to_retry=steps_to_retry,
            base_failed_steps=base_failed_steps,
            base_skipped_chapters=[],
            content_language=None,
            extract_mode="full",
            db=db,
            progress_callback=progress_callback,
            ai_service=ai_service,
            allow_overwrite_edited=allow_overwrite_edited,
            task=None,
        )

        remaining = [
            _StepFailure(
                step_name=item["step_name"],
                step_label=item["step_label"],
                error_message=item["error"],
                retry_count=int(item.get("retry_count") or 0),
                error_code=item.get("error_code"),
                error_params=item.get("error_params"),
            )
            for item in (result.get("still_failed") or [])
        ]
        async with self._tasks_lock:
            for task in self._tasks.values():
                if task.user_id == user_id and task.imported_project_id == project_id:
                    task.failed_steps = list(remaining)
                    task.updated_at = datetime.utcnow()
        return result

    async def _retry_failed_steps_core(
        self,
        *,
        user_id: str,
        project_id: str,
        steps_to_retry: list[str],
        base_failed_steps: list[_StepFailure],
        base_skipped_chapters: list[dict[str, Any]],
        content_language: Optional[str],
        extract_mode: BookImportExtractMode,
        db: Optional[AsyncSession] = None,
        progress_callback: Any = None,
        ai_service: Optional[AIService] = None,
        allow_overwrite_edited: bool = False,
        task: Optional[_BookImportTask] = None,
    ) -> dict:
        async def _notify(
            message: str,
            progress: int,
            status: str = "processing",
            code: Optional[str] = None,
            params: Optional[dict] = None,
        ) -> None:
            """i18n 双通道：code 设置时随进度附结构化码，message 文案字节不变。"""
            if progress_callback:
                await progress_callback(message, progress, status, code=code, params=params)

        use_production_sessions = db is None

        @asynccontextmanager
        async def _step_scope():
            if use_production_sessions:
                async with self._open_step_session(user_id) as step_db:
                    yield step_db, True
            else:
                yield db, False

        try:
            from app.api.common import verify_project_access
            if use_production_sessions:
                async with self._open_step_session(user_id) as verify_db:
                    project = await verify_project_access(project_id, user_id, verify_db)
                    retry_character_count_target = max(
                        getattr(project, "character_count", None) or 0, 5
                    )
                    retry_merge_existing_world = any(
                        getattr(project, field, None)
                        for field in (
                            "world_time_period",
                            "world_location",
                            "world_atmosphere",
                            "world_rules",
                        )
                    )
            else:
                project = await verify_project_access(project_id, user_id, db)
                retry_character_count_target = max(
                    getattr(project, "character_count", None) or 0, 5
                )
                retry_merge_existing_world = any(
                    getattr(project, field, None)
                    for field in (
                        "world_time_period",
                        "world_location",
                        "world_atmosphere",
                        "world_rules",
                    )
                )

            retry_results: dict[str, Any] = {}
            still_failed: list[_StepFailure] = []
            retry_skipped: list[dict[str, Any]] = []
            retry_profile_stats: dict[str, Any] = {}
            retried_scopes: set[str] = set()
            total_steps = len(steps_to_retry)

            for step_idx, step_name in enumerate(steps_to_retry):
                step_start_pct = int(5 + (step_idx / total_steps) * 85)
                step_end_pct = int(5 + ((step_idx + 1) / total_steps) * 85)

                # 查找原来的失败记录
                original_failure = next(
                    (f for f in base_failed_steps if f.step_name == step_name), None
                )
                retry_count = (original_failure.retry_count if original_failure else 0) + 1

                if step_name == "world_building":
                    await _notify("🔄 正在重试世界观生成...", step_start_pct, code="import.progress.retryWorld")
                    try:
                        async with _step_scope() as (step_db, isolated):
                            step_project = (
                                await self._load_step_project(step_db, project.id)
                                if isolated
                                else project
                            )
                            chapters_for_retry = [
                                BookImportChapter(
                                    title=c.title,
                                    content=c.content or "",
                                    summary=c.summary,
                                    chapter_number=c.chapter_number,
                                    outline_title=None,
                                )
                                for c in (
                                    await step_db.execute(
                                        select(Chapter)
                                        .where(Chapter.project_id == project.id)
                                        .order_by(Chapter.chapter_number)
                                    )
                                ).scalars().all()
                            ]
                            result = await self._generate_world_building_from_project(
                                db=step_db,
                                user_id=user_id,
                                project=step_project,
                                ai_service=ai_service,
                                progress_callback=progress_callback,
                                progress_range=(step_start_pct, step_end_pct),
                                raise_on_error=True,
                                chapters=chapters_for_retry,
                                content_language=content_language,
                                extraction_mode=True,
                                merge_existing=retry_merge_existing_world,
                                advance_watermark_if_full=True,
                                use_write_lock=isolated,
                                commit_writes=True,
                            )
                        retry_results["generated_world_building"] = result
                        await _notify("✅ 世界观重试成功", step_end_pct, code="import.progress.retryWorldDone")
                    except Exception as exc:
                        if not use_production_sessions and db is not None:
                            await db.rollback()
                        err_code, err_params = _extract_api_error_meta(exc)
                        err_msg = _format_step_error_message(exc)
                        logger.warning(f"世界观重试失败 (第{retry_count}次): {exc}")
                        still_failed.append(_StepFailure(
                            step_name="world_building",
                            step_label="世界观生成",
                            error_message=err_msg,
                            retry_count=retry_count,
                            error_code=err_code,
                            error_params=err_params,
                        ))
                        await _notify(
                            f"⚠️ 世界观重试失败：{err_msg[:80]}", step_end_pct, "warning",
                            code="import.progress.retryWorldFailed",
                            params={"error": err_msg[:80]},
                        )

                elif step_name == "career_system":
                    # Phase 1b 已退役职业体系步骤：旧任务或旧前端可能仍传入该步骤名，
                    # 显式无害跳过且不加入 still_failed，使其随后从 task.failed_steps 中自动清除。
                    logger.info(f"拆书重试：跳过已退役步骤 {step_name}")
                    continue

                elif step_name == "characters":
                    character_count_target = retry_character_count_target
                    await _notify("🔄 正在重试角色与组织生成...", step_start_pct, code="import.progress.retryCharacters")
                    try:
                        async with _step_scope() as (step_db, isolated):
                            step_project = (
                                await self._load_step_project(step_db, project.id)
                                if isolated
                                else project
                            )
                            result = await self._generate_characters_and_organizations_from_project(
                                db=step_db,
                                user_id=user_id,
                                project=step_project,
                                count=character_count_target,
                                ai_service=ai_service,
                                progress_callback=progress_callback,
                                progress_range=(step_start_pct, step_end_pct),
                                content_language=content_language,
                                skipped_chapters=retry_skipped,
                                profile_stats=retry_profile_stats,
                                use_write_lock=isolated,
                                commit_writes=True,
                            )
                        retried_scopes.add("characters")
                        retry_results["generated_entities"] = result
                        await _notify(
                            f"✅ 角色/组织重试成功（{result}个）", step_end_pct,
                            code="import.progress.retryCharactersDone",
                            params={"entities": result},
                        )
                    except Exception as exc:
                        if not use_production_sessions and db is not None:
                            await db.rollback()
                        err_code, err_params = _extract_api_error_meta(exc)
                        err_msg = _format_step_error_message(exc)
                        logger.warning(f"角色/组织重试失败 (第{retry_count}次): {exc}")
                        still_failed.append(_StepFailure(
                            step_name="characters",
                            step_label="角色与组织生成",
                            error_message=err_msg,
                            retry_count=retry_count,
                            error_code=err_code,
                            error_params=err_params,
                        ))
                        await _notify(
                            f"⚠️ 角色/组织重试失败：{err_msg[:80]}", step_end_pct, "warning",
                            code="import.progress.retryCharactersFailed",
                            params={"error": err_msg[:80]},
                        )

                elif step_name == "relationship_extraction":
                    await _notify("🔄 正在重试原文关系抽取...", step_start_pct, code="import.progress.retryRelationships")
                    try:
                        async with _step_scope() as (step_db, isolated):
                            step_project = (
                                await self._load_step_project(step_db, project.id)
                                if isolated
                                else project
                            )
                            chapters_for_retry = [
                                BookImportChapter(
                                    title=c.title,
                                    content=c.content or "",
                                    summary=c.summary,
                                    chapter_number=c.chapter_number,
                                    outline_title=None,
                                )
                                for c in (
                                    await step_db.execute(
                                        select(Chapter)
                                        .where(Chapter.project_id == project.id)
                                        .order_by(Chapter.chapter_number)
                                    )
                                ).scalars().all()
                            ]
                            result = await self._extract_relationships_from_chapters(
                                db=step_db,
                                user_id=user_id,
                                project=step_project,
                                chapters=chapters_for_retry,
                                ai_service=ai_service,
                                content_language=content_language,
                                isolate_batch_sessions=(db is None and ai_service is None),
                                use_write_lock=use_production_sessions,
                                commit_writes=True,
                            )
                        retried_scopes.add("relationships")
                        retry_skipped.extend(result.get("skipped_chapters") or [])
                        retry_results["relationship_extraction"] = result
                        await _notify("✅ 原文关系抽取重试成功", step_end_pct, code="import.progress.retryRelationshipsDone")
                    except Exception as exc:
                        if not use_production_sessions and db is not None:
                            await db.rollback()
                        err_code, err_params = _extract_api_error_meta(exc)
                        err_msg = _format_step_error_message(exc)
                        logger.warning(f"原文关系抽取重试失败 (第{retry_count}次): {exc}")
                        still_failed.append(_StepFailure(
                            step_name="relationship_extraction",
                            step_label="原文关系抽取",
                            error_message=err_msg,
                            retry_count=retry_count,
                            error_code=err_code,
                            error_params=err_params,
                        ))
                        await _notify(
                            f"⚠️ 原文关系抽取重试失败：{err_msg[:80]}", step_end_pct, "warning",
                            code="import.progress.retryRelationshipsFailed",
                            params={"error": err_msg[:80]},
                        )

                # issue #254：文笔画像重试；默认替换与显式覆盖语义同主流程。
                elif step_name == "style_profile":
                    await _notify("🔄 正在重试文笔画像抽取...", step_start_pct, code="import.progress.retryStyleProfile")
                    try:
                        async with _step_scope() as (style_db, isolated):
                            style_project = (
                                await self._load_step_project(style_db, project.id)
                                if isolated
                                else project
                            )
                            chapters_for_retry = [
                                BookImportChapter(
                                    title=c.title,
                                    content=c.content or "",
                                    summary=c.summary,
                                    chapter_number=c.chapter_number,
                                    outline_title=None,
                                )
                                for c in (
                                    await style_db.execute(
                                        select(Chapter)
                                        .where(Chapter.project_id == project.id)
                                        .order_by(Chapter.chapter_number)
                                    )
                                ).scalars().all()
                            ]
                            style_profile = await self._extract_style_profile(
                                db=style_db,
                                user_id=user_id,
                                project=style_project,
                                chapters=chapters_for_retry,
                                ai_service=ai_service,
                                content_language=content_language,
                                extract_mode=extract_mode,
                            )
                            if style_profile.get("skipped"):
                                # 样本不足：不写画像，视为已处理（避免永远挂在失败列表）
                                retry_results["style_profile"] = 0
                                await _notify(
                                    "🖊️ 原文样本不足，已跳过文笔画像抽取", step_end_pct, "warning",
                                    code="import.progress.styleProfileSkipped",
                                )
                            else:
                                async with self._step_write_guard(user_id, use_lock=isolated):
                                    try:
                                        # 重试也按主流程同一判定：新建项目必替换；overwrite 仅在
                                        # 原本无默认或已指向画像行时替换，用户手选的风格保留。
                                        # 重启无 task 语义：仅当无默认或默认指向画像行时替换。
                                        current_default_id = (
                                            await style_db.execute(
                                                select(ProjectDefaultStyle.style_id).where(
                                                    ProjectDefaultStyle.project_id == style_project.id
                                                )
                                            )
                                        ).scalar_one_or_none()
                                        existing_profile_id = (
                                            await style_db.execute(
                                                select(WritingStyle.id).where(
                                                    WritingStyle.user_id == user_id,
                                                    WritingStyle.preset_id == profile_preset_id(style_project.id),
                                                )
                                            )
                                        ).scalar_one_or_none()
                                        if task is not None:
                                            replace_default = (
                                                task.create_new_project
                                                or task.default_style_was_missing
                                                or current_default_id == existing_profile_id
                                            )
                                        else:
                                            replace_default = (
                                                current_default_id is None
                                                or current_default_id == existing_profile_id
                                            )
                                        style_id = await self._upsert_project_profile_style(
                                            db=style_db,
                                            project=style_project,
                                            user_id=user_id,
                                            prompt_content=style_profile["prompt_content"],
                                            description=style_profile["description"],
                                            replace_default=replace_default,
                                            allow_overwrite_edited=allow_overwrite_edited,
                                            profile_data=style_profile.get("profile_data"),
                                            profile_version=style_profile.get("profile_version"),
                                        )
                                        if style_id is not None:
                                            anchor_ranges = (
                                                style_profile.get("anchor_ranges")
                                                or build_tail_anchor_ranges(chapters_for_retry)
                                                or style_profile.get("ranges")
                                                or []
                                            )
                                            profile_dialogue_ratio = (
                                                (style_profile.get("profile_data") or {}).get("metrics") or {}
                                            ).get("dialogue_ratio")
                                            await create_project_style_anchors(
                                                style_db,
                                                project_id=style_project.id,
                                                ranges=anchor_ranges,
                                                chapter_contents={
                                                    chapter.chapter_number: chapter.content or ""
                                                    for chapter in chapters_for_retry
                                                },
                                                profile_dialogue_ratio=profile_dialogue_ratio,
                                            )
                                        await style_db.commit()
                                    except Exception:
                                        await style_db.rollback()
                                        raise
                                retry_results["style_profile"] = 1 if style_id is not None else 0
                                if style_id is None:
                                    # 用户已手改画像：保留用户编辑，视为已处理（不再重复失败）
                                    await _notify(
                                        "✋ 检测到用户已编辑画像，本次未覆盖", step_end_pct, "warning",
                                        code="import.progress.styleProfileEditedKept",
                                    )
                                else:
                                    await _notify("✅ 文笔画像重试成功", step_end_pct, code="import.progress.retryStyleProfileDone")
                    except Exception as exc:
                        if not use_production_sessions and db is not None:
                            await db.rollback()
                        logger.warning(
                            f"文笔画像重试失败 (第{retry_count}次，异常类型 {type(exc).__name__})"
                        )
                        err_code, err_params = _extract_api_error_meta(exc)
                        err_msg = _format_step_error_message(exc)
                        still_failed.append(_StepFailure(
                            step_name="style_profile",
                            step_label="文笔画像抽取",
                            error_message=err_msg,
                            retry_count=retry_count,
                            error_code=err_code,
                            error_params=err_params,
                        ))
                        await _notify(
                            f"⚠️ 文笔画像重试失败：{err_msg[:80]}", step_end_pct, "warning",
                            code="import.progress.retryStyleProfileFailed",
                            params={"error": err_msg[:80]},
                        )

            # 按 scope 合并内容审核跳过记录与档案体检统计
            preserved_skipped = [
                entry
                for entry in base_skipped_chapters
                if isinstance(entry, dict) and entry.get("scope") not in retried_scopes
            ]
            merged_skipped = _finalize_skipped_chapters(preserved_skipped + retry_skipped)
            if retry_profile_stats:
                retry_results["profile_stats"] = retry_profile_stats

            # 更新任务的失败步骤记录：保留未选中的失败项
            retried_step_set = set(steps_to_retry)
            remaining_failed = [
                f for f in base_failed_steps if f.step_name not in retried_step_set
            ] + still_failed

            # 单测注入会话模式：持久化列需在本次提交前写入
            if not use_production_sessions:
                project.import_failed_steps_json = _serialize_failed_steps(remaining_failed)

            # 提交数据库（生产模式各步骤已通过独立短事务提交）
            await _notify("正在保存到数据库...", 93, code="import.progress.savingDb")
            if not use_production_sessions and db is not None:
                await db.commit()
            if retry_results:
                _schedule_profile_sync(user_id, project_id)
            await _notify("数据保存完成", 96, code="import.progress.savedDb")

            if task is not None:
                task.skipped_chapters = merged_skipped
                task.failed_steps = remaining_failed
                task.updated_at = datetime.utcnow()

            # 写回项目持久化列（生产模式锁内短事务，失败不影响已提交的重试结果）
            if use_production_sessions:
                try:
                    await self._persist_project_failed_steps(
                        user_id=user_id,
                        project_id=project_id,
                        failed_steps=remaining_failed,
                    )
                except Exception as persist_exc:
                    logger.warning(
                        "拆书重试：失败步骤持久化回项目列失败（异常类型 %s）",
                        type(persist_exc).__name__,
                    )

            if remaining_failed:
                failed_info = [
                    {
                        "step_name": f.step_name, "step_label": f.step_label, "error": f.error_message,
                        "retry_count": f.retry_count, "error_code": f.error_code, "error_params": f.error_params,
                    }
                    for f in remaining_failed
                ]
                if progress_callback:
                    await progress_callback(
                        json.dumps(
                            {
                                "failed_steps": failed_info,
                                "skipped_chapters": merged_skipped,
                            },
                            ensure_ascii=False,
                        ),
                        98,
                        "step_failures",
                    )

            return {
                "success": True,
                "project_id": project_id,
                "retry_results": retry_results,
                "still_failed": [
                    {
                        "step_name": f.step_name, "step_label": f.step_label, "error": f.error_message,
                        "retry_count": f.retry_count, "error_code": f.error_code, "error_params": f.error_params,
                    }
                    for f in remaining_failed
                ],
            }
        except (HTTPException, ApiError):
            if db is not None:
                await db.rollback()
            raise
        except Exception as exc:
            if db is not None:
                await db.rollback()
            logger.error(f"拆书重试失败: {exc}", exc_info=True)
            detail = f"重试失败: {exc}"
            raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=500, raw=detail)

    async def _run_pipeline(self, *, task_id: str, file_content: bytes) -> None:
        task = self._tasks.get(task_id)
        if not task:
            return

        try:
            # 进度分配：编码识别 5%，文本清洗 10%，章节切分 15%，按配置筛选章节 18%，AI反向生成 20%-95%，完成 100%
            self._set_task_state(task, status="running", progress=5, message="正在识别编码并读取文本...", code="import.task.detectEncoding")
            self._check_cancelled(task)

            text, encoding = txt_parser_service.decode_bytes(file_content)
            cleaned = txt_parser_service.clean_text(text)

            self._set_task_state(
                task, status="running", progress=10,
                message=f"文本清洗完成（编码：{encoding}）",
                code="import.task.textCleaned", params={"encoding": encoding},
            )
            self._check_cancelled(task)

            chapters_data, split_meta = txt_parser_service.split_chapters_with_meta(cleaned)
            task.skipped_empty_headings = int(split_meta.get("skipped_empty_headings") or 0)
            if not chapters_data:
                raise ApiError(code="import.task.noChaptersDetected")

            self._set_task_state(
                task, status="running", progress=15,
                message=f"已识别 {len(chapters_data)} 个章节，正在构建预览结构...",
                code="import.task.chaptersDetected", params={"chapters": len(chapters_data)},
            )
            self._check_cancelled(task)

            self._set_task_state(task, status="running", progress=18, message="正在按解析配置筛选章节并构建预览...", code="import.task.filteringChapters")
            preview = await self._build_preview(
                task=task,
                filename=task.filename,
                task_id=task.task_id,
                chapters_data=chapters_data,
                skipped_empty_headings=task.skipped_empty_headings,
            )

            self._check_cancelled(task)
            task.preview = preview
            self._set_task_state(task, status="completed", progress=100, message="解析完成，可预览并确认导入", code="import.task.parseCompleted")
        except asyncio.CancelledError:
            self._set_task_state(task, status="cancelled", progress=task.progress, message="任务已取消", code="task.cancelled")
        except Exception as exc:
            err_code, err_params = _extract_api_error_meta(exc)
            logger.error(f"拆书任务失败 task_id={task_id}: {exc}", exc_info=True)
            self._set_task_state(
                task,
                status="failed",
                progress=task.progress,
                message="解析失败",
                error=_format_step_error_message(exc),
                code="import.task.parseFailed",
                error_code=err_code,
                error_params=err_params,
            )

    async def _prepare_project(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        task: _BookImportTask,
        suggestion: ProjectSuggestion,
        chapters: list[BookImportChapter],
        import_mode: str,
    ) -> Project:
        # issue #242：不再用关键词规则预填世界设定。规则值既不可信，又会因为没有
        # AI 快照而被世界设定同步当"历史值"永久保护，导致 AI 后续也修不回来。
        # 这里留空，统一交给导入末尾的抽取步骤写入；抽取失败会记为失败步骤。
        if task.create_new_project:
            project = Project(
                user_id=user_id,
                title=suggestion.title,
                description=suggestion.description,
                theme=suggestion.theme,
                genre=suggestion.genre,
                status="planning",
                wizard_status="incomplete",
                wizard_step=1,
                outline_mode="one-to-one",
                current_words=0,
                target_words=max(1000, int(suggestion.target_words or 100000)),
                narrative_perspective=(suggestion.narrative_perspective or "第三人称")[:50],
            )
            db.add(project)
            await db.flush()
            await self._ensure_project_default_style(db=db, project_id=project.id)
            return project

        if not task.project_id:
            raise ApiError(code="validation.import_target_project_missing")

        project = await verify_project_access(task.project_id, user_id, db)

        # issue #254：必须在 _ensure_project_default_style 之前记录原本是否有默认，
        # 否则 ensure 插入首预设后无法区分「用户手选」与「自动兜底」。
        existing_default = (
            await db.execute(
                select(ProjectDefaultStyle.style_id).where(
                    ProjectDefaultStyle.project_id == project.id
                )
            )
        ).scalar_one_or_none()
        task.default_style_was_missing = existing_default is None

        # 覆盖模式清空相关数据
        if import_mode == "overwrite":
            await self._clear_project_data(db=db, project_id=project.id)
            project.title = suggestion.title or project.title
            project.description = suggestion.description
            project.theme = suggestion.theme
            project.genre = suggestion.genre
            project.target_words = max(1000, int(suggestion.target_words or 100000))
            project.narrative_perspective = (suggestion.narrative_perspective or "第三人称")[:50]
            # 覆盖导入：旧世界设定先清空，由导入末尾的抽取步骤按新正文重新写入。
            # 快照必须一起清空，否则残留的旧 AI 快照会把新抽取没覆盖的字段
            # 继续当作"历史 AI 值"保护，旧书设定变成永久值（issue #242）。
            project.world_time_period = None
            project.world_location = None
            project.world_atmosphere = None
            project.world_rules = None
            project.ai_world_profile_snapshot = None
            project.world_facts = None
            project.import_failed_steps_json = None

        await self._ensure_project_default_style(db=db, project_id=project.id)
        return project

    async def _clear_project_data(self, *, db: AsyncSession, project_id: str) -> None:
        # 项目维度子行（章节分析/记忆/任务、关系类型关联）
        # SQLite 外键 CASCADE 不生效，覆盖导入前必须显式清理；
        # 项目在覆盖导入后仍存活，其默认写作风格必须保留（include_default_styles=False）
        await delete_project_children(db, project_id, include_default_styles=False)

        await db.execute(delete(Foreshadow).where(Foreshadow.project_id == project_id))
        await db.execute(delete(Chapter).where(Chapter.project_id == project_id))
        await db.execute(delete(Outline).where(Outline.project_id == project_id))

        # 覆盖导入时统一清理角色相关链路，避免后续自动生成出现脏数据
        char_ids_result = await db.execute(select(Character.id).where(Character.project_id == project_id))
        char_ids = [row[0] for row in char_ids_result.fetchall()]

        await db.execute(delete(CharacterRelationship).where(CharacterRelationship.project_id == project_id))
        # 组织子行：共享助手按 organization_id 删除成员，并把幸存跨项目子组织的
        # parent_org_id 置空（CASCADE / SET NULL 在 SQLite 上都不生效）；
        # organizations 行本身由下一行 delete 删除
        org_ids_result = await db.execute(
            select(Organization.id).where(Organization.project_id == project_id)
        )
        org_ids = [row[0] for row in org_ids_result.fetchall()]
        await delete_organization_children(db, org_ids)
        # 按本项目角色 id 删除其在其它项目组织中的成员关系（镜像 delete_character）
        await db.execute(delete(OrganizationMember).where(OrganizationMember.character_id.in_(char_ids)))
        await db.execute(delete(Organization).where(Organization.project_id == project_id))
        await db.execute(delete(Character).where(Character.project_id == project_id))

    async def _ensure_project_default_style(self, *, db: AsyncSession, project_id: str) -> None:
        """确保项目存在默认写作风格（缺失时自动设置为首个全局预设风格）。"""
        existing_result = await db.execute(
            select(ProjectDefaultStyle.style_id).where(ProjectDefaultStyle.project_id == project_id)
        )
        if existing_result.scalar_one_or_none() is not None:
            return

        preset_result = await db.execute(
            select(WritingStyle.id, WritingStyle.name)
            .where(WritingStyle.user_id.is_(None))
            .order_by(func.coalesce(WritingStyle.order_index, 999999), WritingStyle.id)
            .limit(1)
        )
        preset_row = preset_result.first()
        if not preset_row:
            logger.warning(f"项目 {project_id} 未找到可用全局预设风格，跳过默认风格设置")
            return

        style_id, style_name = preset_row
        db.add(ProjectDefaultStyle(project_id=project_id, style_id=style_id))
        logger.info(f"项目 {project_id} 自动设置默认写作风格: {style_name}(id={style_id})")

    async def _import_outlines(
        self,
        *,
        db: AsyncSession,
        project_id: str,
        outlines: list[BookImportOutline],
        import_mode: str,
    ) -> dict[int | str, str]:
        if not outlines:
            return {}

        existing_max_order = 0
        if import_mode == "append":
            res = await db.execute(select(func.max(Outline.order_index)).where(Outline.project_id == project_id))
            existing_max_order = res.scalar_one() or 0

        outline_map: dict[int | str, str] = {}
        for idx, item in enumerate(outlines, start=1):
            outline_content = item.content
            if not outline_content and item.structure and isinstance(item.structure, dict):
                outline_content = str(item.structure.get("summary") or item.structure.get("content") or "").strip()
            outline_content = outline_content or ""

            outline = Outline(
                project_id=project_id,
                title=item.title,
                content=outline_content,
                structure=json.dumps(item.structure, ensure_ascii=False) if item.structure else None,
                order_index=(existing_max_order + idx),
            )
            db.add(outline)
            await db.flush()
            outline_map[idx] = outline.id
            outline_map.setdefault(item.order_index, outline.id)
            outline_map[item.title] = outline.id

        return outline_map

    async def _import_chapters(
        self,
        *,
        db: AsyncSession,
        project_id: str,
        chapters: list[BookImportChapter],
        outline_id_map: dict[Any, str],
        import_mode: str,
    ) -> tuple[int, int]:
        if not chapters:
            return 0, 0

        chapter_number_offset = 0
        if import_mode == "append":
            res = await db.execute(select(func.max(Chapter.chapter_number)).where(Chapter.project_id == project_id))
            chapter_number_offset = res.scalar_one() or 0

        count = 0
        total_words = 0
        for item in sorted(chapters, key=lambda x: x.chapter_number):
            chapter_number = chapter_number_offset + item.chapter_number
            word_count = len(item.content or "")
            outline_id = outline_id_map.get(item.chapter_number)
            if outline_id is None:
                outline_id = outline_id_map.get(item.outline_title or "")

            chapter = Chapter(
                project_id=project_id,
                title=item.title,
                content=item.content,
                summary=item.summary,
                chapter_number=chapter_number,
                word_count=word_count,
                status="draft",
                outline_id=outline_id,
                sub_index=1,
            )
            db.add(chapter)
            count += 1
            total_words += word_count

        return count, total_words

    def _select_chapters_for_import(
        self,
        *,
        chapters: list[BookImportChapter],
        outlines: list[BookImportOutline],
        extract_mode: BookImportExtractMode,
        tail_chapter_count: int,
    ) -> tuple[list[BookImportChapter], list[BookImportOutline], bool]:
        if not chapters:
            return [], [], False

        sorted_chapters = sorted(chapters, key=lambda x: x.chapter_number)
        normalized_tail_count = max(5, int(tail_chapter_count))
        if normalized_tail_count > 50 or extract_mode == "full":
            selected = sorted_chapters
        else:
            normalized_tail_count = min(normalized_tail_count, len(sorted_chapters))
            selected = sorted_chapters[-normalized_tail_count:]

        was_trimmed = len(sorted_chapters) > len(selected)

        normalized_chapters: list[BookImportChapter] = []
        for idx, item in enumerate(selected, start=1):
            normalized_chapters.append(
                BookImportChapter(
                    title=item.title,
                    content=item.content,
                    summary=item.summary,
                    chapter_number=idx,
                    outline_title=item.outline_title or item.title,
                )
            )

        normalized_outlines: list[BookImportOutline] = []
        sorted_outlines = sorted(outlines, key=lambda x: x.order_index) if outlines else []
        if sorted_outlines:
            if extract_mode == "full":
                selected_outlines = sorted_outlines[:len(normalized_chapters)]
            else:
                selected_outlines = sorted_outlines[-len(normalized_chapters):]
            for idx, item in enumerate(selected_outlines, start=1):
                normalized_outlines.append(
                    BookImportOutline(
                        title=item.title,
                        content=item.content,
                        order_index=idx,
                        structure=item.structure,
                    )
                )

        while len(normalized_outlines) < len(normalized_chapters):
            chapter = normalized_chapters[len(normalized_outlines)]
            normalized_outlines.append(
                BookImportOutline(
                    title=chapter.outline_title or chapter.title,
                    content=chapter.summary,
                    order_index=len(normalized_outlines) + 1,
                    structure=self._build_fallback_outline_structure(chapter),
                )
            )

        for idx in range(min(len(normalized_chapters), len(normalized_outlines))):
            normalized_chapters[idx].outline_title = normalized_outlines[idx].title

        return normalized_chapters, normalized_outlines, was_trimmed

    def _select_raw_chapters_for_preview(
        self,
        *,
        chapters_data: list[dict],
        extract_mode: BookImportExtractMode,
        tail_chapter_count: int,
    ) -> tuple[list[dict], bool]:
        if not chapters_data:
            return [], False

        normalized_tail_count = max(5, int(tail_chapter_count))
        if normalized_tail_count > 50 or extract_mode == "full":
            return chapters_data, False

        normalized_tail_count = min(normalized_tail_count, len(chapters_data))

        selected = chapters_data[-normalized_tail_count:]
        return selected, len(selected) < len(chapters_data)

    def _is_full_book_broadcast(self, extract_mode: BookImportExtractMode, selected_total: int) -> bool:
        """是否按「整本」口径播报进度/告警（与旧 _get_extract_mode_label 的
        「整本」分支条件完全一致：full 模式或选中章数超过 50）。

        i18n：中文标签（整本/末N章）不能作为 locale 模板参数下发（en 用户会看到
        中文值），因此按该布尔值拆分为 *Full/*Tail 两个 code，Tail 变体携带数值
        参数（chapters/kept），由各语言模板自行措辞。
        """
        return extract_mode == "full" or selected_total > 50

    def _strip_chapter_prefix(self, title: str, *, allow_bare_number: bool = False) -> str:
        """移除章节标题前缀，委托共享纯函数；默认不剥裸序号以避免误伤普通数字标题。"""
        return strip_chapter_heading_prefix(
            title, allow_bare_number=allow_bare_number
        )

    async def _build_preview(
        self,
        *,
        task: _BookImportTask,
        filename: str,
        task_id: str,
        chapters_data: list[dict],
        skipped_empty_headings: int = 0,
    ) -> BookImportPreviewResponse:
        suggestion = ProjectSuggestion(
            title=Path(filename).stem[:200] or "拆书导入项目",
            description="由拆书功能自动生成，可在导入前修改",
            theme=None,
            genre=None,
            narrative_perspective="第三人称",
            target_words=100000,
        )

        chapters: list[BookImportChapter] = []
        warnings: list[BookImportWarning] = []

        selected_chapters_raw, was_trimmed = self._select_raw_chapters_for_preview(
            chapters_data=chapters_data,
            extract_mode=task.extract_mode,
            tail_chapter_count=task.tail_chapter_count,
        )
        selected_total = len(selected_chapters_raw)
        is_full_book = self._is_full_book_broadcast(task.extract_mode, selected_total)

        title_counter: Counter[str] = Counter()
        orig_offset = max(0, len(chapters_data) - selected_total)
        for idx, chapter in enumerate(selected_chapters_raw, start=1):
            raw_title = (chapter.get("title") or f"第{idx}章").strip()[:200]
            prev_raw_title = (
                (selected_chapters_raw[idx - 2].get("title") or "").strip()
                if idx > 1
                else None
            )
            next_raw_title = (
                (selected_chapters_raw[idx].get("title") or "").strip()
                if idx < selected_total
                else None
            )
            allow_bare = _should_strip_bare_number_prefix(
                raw_title,
                idx=idx,
                orig_idx=orig_offset + idx,
                prev_raw_title=prev_raw_title,
                next_raw_title=next_raw_title,
            )
            title = self._strip_chapter_prefix(raw_title, allow_bare_number=allow_bare)[:200]
            content = (chapter.get("content") or "").strip()
            summary = self._build_summary(content)

            chapters.append(
                BookImportChapter(
                    title=title,
                    content=content,
                    summary=summary,
                    chapter_number=idx,
                    outline_title=title,
                )
            )

            title_counter[title] += 1
            if len(content) < 300:
                warnings.append(
                    BookImportWarning(
                        code="import.warning.chapterTooShort",
                        message=f"章节「{title}」内容较短，建议检查切分结果",
                        level="warning",
                        params={"title": title},
                    )
                )
            if len(content) > 12000:
                warnings.append(
                    BookImportWarning(
                        code="import.warning.chapterTooLong",
                        message=f"章节「{title}」内容较长，建议确认是否应继续拆分",
                        level="info",
                        params={"title": title},
                    )
                )
            dup_stats = detect_duplicate_paragraphs(content)
            if dup_stats.duplicate_count >= 3 or dup_stats.ratio_pct >= 10:
                warnings.append(
                    BookImportWarning(
                        code="import.warning.chapterDuplicateParagraphs",
                        message=(
                            f"章节「{title}」检测到 {dup_stats.duplicate_count} 处重复段落"
                            f"（约 {dup_stats.ratio_pct}%），建议导入前检查原文"
                        ),
                        level="warning",
                        params={
                            "title": title,
                            "duplicates": dup_stats.duplicate_count,
                            "ratio": dup_stats.ratio_pct,
                        },
                    )
                )

            # 章节构建进度：18% -> 20%（在这个区间内按比例推进）
            chapter_progress = 18 + int(2 * idx / max(1, selected_total))
            if idx % max(1, selected_total // 5) == 0 or idx == selected_total:
                # i18n：按整本/末章口径拆 code（Full 无标签参数；Tail 的章数为数值参数），
                # 各模式 message 原文案与拆分前逐字节一致
                if is_full_book:
                    self._set_task_state(
                        task,
                        status="running",
                        progress=chapter_progress,
                        message=f"已处理整本 {idx}/{selected_total} 个章节结构...",
                        code="import.task.chapterStructuresFull",
                        params={"index": idx, "total": selected_total},
                    )
                else:
                    self._set_task_state(
                        task,
                        status="running",
                        progress=chapter_progress,
                        message=f"已处理末{selected_total}章 {idx}/{selected_total} 个章节结构...",
                        code="import.task.chapterStructuresTail",
                        params={"chapters": selected_total, "index": idx, "total": selected_total},
                    )

        for title, count in title_counter.items():
            if count > 1:
                warnings.append(
                    BookImportWarning(
                        code="import.warning.duplicateTitles",
                        message=f"检测到重复章节标题「{title}」共 {count} 次",
                        level="warning",
                        params={"title": title, "occurrences": count},
                    )
                )

        if was_trimmed:
            # i18n：filteredChapters 仅在 was_trimmed=True 时触发，而 _select_raw_
            # chapters_for_preview 的 trim 前提即 tail 模式且选中数 <= 50，故此处
            # 恒为 Tail 变体（chapters/kept 同为选中章数的数值参数）；Full 变体
            # 仅为 registry/locale 对称而注册，当前无触发点。
            warnings.append(
                BookImportWarning(
                    code="import.warning.filteredChaptersTail",
                    message=f"已按解析配置仅保留末{selected_total}章 {selected_total} 章用于导入（原始识别 {len(chapters_data)} 章）",
                    level="info",
                    params={"kept": selected_total, "detected": len(chapters_data)},
                )
            )

        if skipped_empty_headings > 0:
            warnings.append(
                BookImportWarning(
                    code="import.warning.skippedEmptyHeadings",
                    message=f"已自动忽略 {skipped_empty_headings} 个无正文的空章头",
                    level="info",
                    params={"skipped": skipped_empty_headings},
                )
            )

        # AI 反向生成项目信息：进度 20% -> 95%
        self._set_task_state(
            task,
            status="running",
            progress=20,
            message="正在调用AI反向生成项目信息（标题/简介/主题/类型）...",
            code="import.task.reverseProjectSuggestion",
        )
        suggestion = await self._generate_reverse_project_suggestion(
            user_id=task.user_id,
            suggestion=suggestion,
            chapters=chapters,
            task=task,
        )

        outlines = await self._generate_reverse_outlines(
            user_id=task.user_id,
            suggestion=suggestion,
            chapters=chapters,
            task=task,
            warnings=warnings,
        )

        return BookImportPreviewResponse(
            task_id=task_id,
            project_suggestion=suggestion,
            chapters=chapters,
            outlines=outlines,
            warnings=warnings,
        )

    async def _generate_reverse_project_suggestion(
        self,
        *,
        user_id: str,
        suggestion: ProjectSuggestion,
        chapters: list[BookImportChapter],
        task: Optional[_BookImportTask] = None,
    ) -> ProjectSuggestion:
        """
        基于前3章内容反向生成项目信息：
        小说简介、主题、类型、叙事角度、目标字数（默认10W）。
        进度区间：20% -> 95%
        """
        fallback = self._build_fallback_project_suggestion(
            title=suggestion.title,
            chapters=chapters,
        )

        sampled_chapters = chapters[:3]
        sampled_text = "\n\n".join(
            f"【第{idx + 1}章 {chapter.title}】\n{(chapter.content or '')[:2000]}"
            for idx, chapter in enumerate(sampled_chapters)
        ).strip()

        if not sampled_text:
            if task:
                self._set_task_state(task, status="running", progress=95, message="文本样本不足，使用规则推断项目信息", code="import.task.sampleInsufficientFallback")
            return fallback

        try:
            if task:
                self._set_task_state(task, status="running", progress=25, message="正在初始化AI服务...", code="import.task.initAiService")

            engine = await get_engine(user_id)
            session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with session_factory() as db:
                ai_service = await self._build_user_ai_service(db=db, user_id=user_id)

                if task:
                    self._set_task_state(task, status="running", progress=30, message="正在准备AI提示词...", code="import.task.preparingPrompt")

                template = await PromptService.get_template("BOOK_IMPORT_REVERSE_PROJECT_SUGGESTION", user_id, db)
                # 解析最终生成语言：任务级 per-gen override > 用户偏好 > UI 语言 > zh（todo 17）
                generation_language = await resolve_user_generation_language(
                    db, user_id, getattr(task, "content_language", None)
                )
                prompt = PromptService.format_prompt(
                    template,
                    title=suggestion.title or "拆书导入项目",
                    sampled_text=sampled_text,
                    content_language=generation_language,
                )

                if task:
                    self._set_task_state(task, status="running", progress=35, message="AI正在分析文本内容...", code="import.task.aiAnalyzing")

                # 启动一个模拟进度推进的协程，在AI调用期间持续更新进度
                ai_done = asyncio.Event()

                async def _progress_ticker() -> None:
                    """在AI生成期间，每2秒推进一次进度（35% -> 85%）"""
                    if not task:
                        return
                    current = 35
                    messages = [
                        "AI正在分析文本内容...",
                        "AI正在识别故事主题与类型...",
                        "AI正在推断叙事角度...",
                        "AI正在生成项目简介...",
                        "AI正在整理生成结果...",
                    ]
                    # 与 messages 一一对应的结构化码（i18n 双通道；message 文案不变）
                    message_codes = [
                        "import.task.aiAnalyzing",
                        "import.task.aiDetectingTheme",
                        "import.task.aiInferringPerspective",
                        "import.task.aiGeneratingDescription",
                        "import.task.aiSummarizing",
                    ]
                    msg_idx = 0
                    while not ai_done.is_set() and current < 85:
                        await asyncio.sleep(2)
                        if ai_done.is_set():
                            break
                        current = min(current + 5, 85)
                        tick_idx = min(msg_idx, len(messages) - 1)
                        msg = messages[tick_idx]
                        msg_idx += 1
                        self._set_task_state(
                            task, status="running", progress=current, message=msg,
                            code=message_codes[tick_idx],
                        )

                ticker_task = asyncio.create_task(_progress_ticker())

                try:
                    project_data = await ai_service.call_with_json_retry(
                        prompt=prompt,
                        max_retries=3,
                        expected_type="object",
                        reasoning_effort="low",
                    )
                finally:
                    ai_done.set()
                    await ticker_task

                if task:
                    self._set_task_state(task, status="running", progress=90, message="AI生成完成，正在整理项目信息...", code="import.task.aiProjectDone")

                result = ProjectSuggestion(
                    title=suggestion.title,
                    description=(project_data.get("description") or fallback.description or "").strip(),
                    theme=(project_data.get("theme") or fallback.theme or "").strip() or fallback.theme,
                    genre=(project_data.get("genre") or fallback.genre or "").strip() or fallback.genre,
                    narrative_perspective=self._extract_narrative_perspective(
                        project_data,
                        fallback.narrative_perspective,
                    ),
                    target_words=self._normalize_target_words(
                        project_data.get("target_words"),
                        fallback.target_words,
                    ),
                )

                if task:
                    self._set_task_state(task, status="running", progress=95, message="项目信息生成完毕，准备预览...", code="import.task.projectSuggestionReady")

                return result
        except Exception as exc:
            logger.warning(f"反向生成项目信息失败，回退规则推断: {exc}")
            if task:
                self._set_task_state(task, status="running", progress=95, message="AI生成失败，使用规则推断项目信息", code="import.task.aiProjectFailedFallback")
            return fallback

    async def _generate_reverse_outlines(
        self,
        *,
        user_id: str,
        suggestion: ProjectSuggestion,
        chapters: list[BookImportChapter],
        task: Optional[_BookImportTask] = None,
        warnings: Optional[list[BookImportWarning]] = None,
    ) -> list[BookImportOutline]:
        """
        基于导入章节反向生成对应大纲，严格对齐现有 OUTLINE_CREATE 结构。
        采用单批次5章分批生成，受控并发 Map（默认并发 2，上限 3）。
        """
        if not chapters:
            return []

        fallback_outlines = [
            BookImportOutline(
                title=chapter.title,
                content=(chapter.summary or self._build_summary(chapter.content or "")),
                order_index=chapter.chapter_number,
                structure=self._build_fallback_outline_structure(chapter),
            )
            for chapter in chapters
        ]

        try:
            if task:
                self._set_task_state(task, status="running", progress=95, message="正在反向生成章节大纲（分批5章）...", code="import.task.reverseOutlinesStart")

            # 准备阶段：读取模板与生成语言后立刻关闭短会话（不在并发批次间共享 Session/AIService）
            async with self._open_step_session(user_id) as prep_db:
                generation_language = await resolve_user_generation_language(
                    prep_db, user_id, getattr(task, "content_language", None)
                )
                template = await PromptService.get_template(
                    "BOOK_IMPORT_REVERSE_OUTLINES", user_id, prep_db
                )

            batch_size = 5
            total_batches = (len(chapters) + batch_size - 1) // batch_size
            concurrency = _resolve_import_llm_concurrency()
            semaphore = asyncio.Semaphore(concurrency)

            snapshot = {
                "title": suggestion.title or "拆书导入项目",
                "genre": suggestion.genre or "通用",
                "theme": suggestion.theme or "未设定",
                "narrative_perspective": suggestion.narrative_perspective or "第三人称",
            }

            async def _run_batch(
                batch_idx: int, batch: list[BookImportChapter]
            ) -> tuple[list[dict[str, Any]], int]:
                async with semaphore:
                    if task:
                        self._check_cancelled(task)
                    start_chapter = batch[0].chapter_number
                    end_chapter = batch[-1].chapter_number
                    chapters_text = self._build_reverse_outline_chapters_text(batch)
                    expected_count = len(batch)

                    if task:
                        progress = 95 + int(3 * (batch_idx - 1) / max(1, total_batches))
                        self._set_task_state(
                            task,
                            status="running",
                            progress=max(task.progress, progress),
                            message=f"正在生成大纲批次 {batch_idx}/{total_batches}（第{start_chapter}-{end_chapter}章）...",
                            code="import.task.outlineBatch",
                            params={"batch": batch_idx, "total": total_batches, "start": start_chapter, "end": end_chapter},
                        )

                    prompt = PromptService.format_prompt(
                        template,
                        title=snapshot["title"],
                        genre=snapshot["genre"],
                        theme=snapshot["theme"],
                        narrative_perspective=snapshot["narrative_perspective"],
                        start_chapter=start_chapter,
                        end_chapter=end_chapter,
                        expected_count=expected_count,
                        chapters_text=chapters_text,
                        content_language=generation_language,
                    )

                    async with self._open_step_session(user_id) as batch_db:
                        batch_ai = await self._build_user_ai_service(
                            db=batch_db, user_id=user_id
                        )
                        try:
                            ai_data = await batch_ai.call_with_json_retry(
                                prompt=prompt,
                                max_retries=3,
                                expected_type="array",
                                reasoning_effort="low",
                            )
                            normalized_batch = self._normalize_reverse_outline_batch(ai_data, batch)
                            return normalized_batch, 0
                        except Exception as exc:
                            logger.warning(
                                f"反向大纲批次 {batch_idx}/{total_batches} 生成失败，回退该批规则大纲: {exc}"
                            )
                            fallback_batch = [
                                self._build_fallback_outline_structure(chapter)
                                for chapter in batch
                            ]
                            return fallback_batch, 1

            batch_tasks: list[asyncio.Task] = []
            for batch_idx, start in enumerate(range(0, len(chapters), batch_size), start=1):
                batch = chapters[start: start + batch_size]
                if not batch:
                    continue
                batch_tasks.append(
                    asyncio.create_task(_run_batch(batch_idx, batch))
                )

            all_structures: list[dict[str, Any]] = []
            degraded_batches = 0
            try:
                results = await asyncio.gather(*batch_tasks)
            except BaseException:
                for batch_task in batch_tasks:
                    if not batch_task.done():
                        batch_task.cancel()
                await asyncio.gather(*batch_tasks, return_exceptions=True)
                raise

            for normalized_batch, degraded_flag in results:
                all_structures.extend(normalized_batch)
                degraded_batches += degraded_flag

            if task:
                task.degraded_outline_batches = degraded_batches
            if degraded_batches > 0 and warnings is not None:
                warnings.append(
                    BookImportWarning(
                        code="import.warning.reverseOutlineBatchFallback",
                        message=(
                            f"AI 反向大纲有 {degraded_batches}/{total_batches} 个批次失败，"
                            "已对失败批次自动回退规则大纲"
                        ),
                        level="warning",
                        params={"degraded": degraded_batches, "total": total_batches},
                    )
                )

            if len(all_structures) != len(chapters):
                logger.warning(
                    f"反向大纲数量与章节数量不一致，回退校正: outlines={len(all_structures)}, chapters={len(chapters)}"
                )
                all_structures = [
                    self._build_fallback_outline_structure(chapter)
                    for chapter in chapters
                ]

            outlines = [
                BookImportOutline(
                    title=chapter.title,
                    content=str((structure.get("summary") or structure.get("content") or "")).strip(),
                    order_index=chapter.chapter_number,
                    structure=structure,
                )
                for chapter, structure in zip(chapters, all_structures)
            ]

            if task:
                self._set_task_state(task, status="running", progress=99, message="大纲反向生成完成，正在整理预览...", code="import.task.outlinesReady")

            return outlines
        except Exception as exc:
            logger.warning(f"反向生成章节大纲失败，回退规则大纲: {exc}")
            if task:
                self._set_task_state(task, status="running", progress=99, message="AI大纲生成失败，使用规则大纲", code="import.task.aiOutlinesFailedFallback")
            return fallback_outlines

    def _build_reverse_outline_chapters_text(self, chapters: list[BookImportChapter]) -> str:
        parts: list[str] = []
        for chapter in chapters:
            summary = (chapter.summary or "").strip()
            excerpt = (chapter.content or "").strip()[:2200]
            parts.append(
                f"【第{chapter.chapter_number}章 {chapter.title}】\n"
                f"章节摘要：{summary or '无'}\n"
                f"正文节选：\n{excerpt or '无'}"
            )
        return "\n\n".join(parts)

    def _normalize_reverse_outline_batch(
        self,
        ai_data: Any,
        chapters: list[BookImportChapter],
    ) -> list[dict[str, Any]]:
        ai_items = ai_data if isinstance(ai_data, list) else []
        normalized: list[dict[str, Any]] = []

        for idx, chapter in enumerate(chapters):
            fallback = self._build_fallback_outline_structure(chapter)
            candidate = ai_items[idx] if idx < len(ai_items) and isinstance(ai_items[idx], dict) else {}
            normalized.append(
                self._normalize_single_reverse_outline(
                    candidate,
                    fallback=fallback,
                    chapter_number=chapter.chapter_number,
                    chapter_title=chapter.title,
                )
            )

        return normalized

    def _normalize_single_reverse_outline(
        self,
        raw: dict[str, Any],
        *,
        fallback: dict[str, Any],
        chapter_number: int,
        chapter_title: str,
    ) -> dict[str, Any]:
        summary = str(raw.get("summary") or raw.get("content") or fallback.get("summary") or "").strip()
        if not summary:
            summary = str(fallback.get("summary") or "")

        scenes_raw = raw.get("scenes") if isinstance(raw.get("scenes"), list) else []
        scenes = [str(item).strip() for item in scenes_raw if str(item).strip()][:6]
        if not scenes:
            scenes = list(fallback.get("scenes") or [])

        characters_raw = raw.get("characters") if isinstance(raw.get("characters"), list) else []
        characters: list[dict[str, str]] = []
        for item in characters_raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            role_type = "organization" if str(item.get("type") or "").strip() == "organization" else "character"
            characters.append({"name": name[:80], "type": role_type})
        if not characters:
            characters = list(fallback.get("characters") or [])

        key_points_raw = raw.get("key_points") if isinstance(raw.get("key_points"), list) else []
        key_points = [str(item).strip() for item in key_points_raw if str(item).strip()][:8]
        if not key_points:
            key_points = list(fallback.get("key_points") or [])

        emotion = str(raw.get("emotion") or fallback.get("emotion") or "剧情递进").strip() or "剧情递进"
        goal = str(raw.get("goal") or fallback.get("goal") or "推进主线冲突").strip() or "推进主线冲突"

        return {
            "chapter_number": chapter_number,
            "title": chapter_title,
            "summary": summary[:2000],
            "scenes": scenes,
            "characters": characters,
            "key_points": key_points,
            "emotion": emotion[:200],
            "goal": goal[:300],
        }

    @staticmethod
    def _cap_character_target(count: int) -> int:
        """控制角色/组织单次生成总数上限（#13：过大单次输出易触发网关超时）。"""
        return max(5, min(count, 10))

    @staticmethod
    def _build_chapter_excerpt(chapters: list[Any], per_chapter_chars: int = _DEFAULT_EXCERPT_CHARS) -> str:
        """把章节原文构建为 excerpt 文本（Tier2 拆书喂全文）。

        与关系抽取对齐：每章按首尾比例（60% 开头 + 40% 结尾）截取 per_chapter_chars 字符，
        按章节号正序拼接，空章节跳过。输出格式与 RELATIONSHIP_EXTRACTION 模板一致。
        """
        parts = []
        for c in sorted(chapters, key=lambda x: x.chapter_number):
            content = (c.content or "").strip()
            if not content:
                continue
            parts.append(f"【第{c.chapter_number}章 {c.title}】\n{_slice_chapter_head_tail(content, per_chapter_chars)}")
        return "\n\n".join(parts)

    def _build_import_fulltext(
        self,
        chapters: list[Any],
        *,
        budget_chars: int,
    ) -> str:
        """构建拆书全文本注入（签名不变；委托带元信息版本取文本）。"""
        return self._build_import_fulltext_with_meta(chapters, budget_chars=budget_chars)[0]

    def _build_import_fulltext_with_meta(
        self,
        chapters: list[Any],
        *,
        budget_chars: int,
    ) -> tuple[str, bool]:
        """构建拆书全文本注入并返回 (text, is_untruncated)。

        is_untruncated 仅当 chapters 非空且全量文本长度 <= budget_chars 时为 True。

        构建拆书全文本注入（Tier3 拆分优先，无单章硬截断）。

        与 chapter_context_service._build_full_book_context 语义对齐
        （BookImportChapter 无 expansion_plan，摘要链用 summary / _build_summary）：
        - 预算内 → 全部章节逐字返回（单章超长也不截断）
        - 超预算 → 三级：head 全文 + 尾部加权全文（单章放不下 continue 跳过，
          跳过章进摘要链）+ 中间摘要链（tail 优先，每章一行，零 LLM 调用）

        需求 #55 步骤 4：删除了「未登记模型 ⇒ 当作 32K 保守窗口 ⇒ 整本书退回
        `_build_chapter_excerpt`（每章 1800 字符）」这条降级：它的判据是一个猜测
        （静态登记表未命中就回退成一个假的窗口值），后果是把正文换成截断摘录。
        窗口现在只有一个来源（实发模型实测/显式声明的结论），拿不到即抛错。
        注意：上面那条**超预算**拆分与模型窗口无关，它处理的是「书太大」，
        按 AGENTS.md 拆分优先原则必须在。

        Args:
            chapters: 章节列表（按 chapter_number 排序）
            budget_chars: 字符预算，**必填无默认值**（唯一来源：
                `AIService.resolve_full_book_budget_chars`）

        Returns:
            格式化后的全文本 / head+尾全文+中间摘要链
        """
        if budget_chars <= 0:
            raise ValueError(f"拆书全文注入预算必须为正数，收到 {budget_chars}")
        if not chapters:
            return "", False

        def _render(c: Any) -> str:
            return f"【第{c.chapter_number}章 {c.title}】\n{(c.content or '')}"

        ordered = sorted(chapters, key=lambda c: c.chapter_number)
        full_text = "\n\n".join(_render(c) for c in ordered)
        if len(full_text) <= budget_chars:
            return full_text, True

        # 超预算：head 全文 + 尾部加权全文，其余章节进摘要链
        head = ordered[0]
        full_selected = []
        full_total = 0
        if len(_render(head)) <= budget_chars:
            full_selected.append(head)
            full_total = len(_render(head))

        tail_candidates = ordered[-30:] if len(ordered) > 30 else ordered[1:]
        # 从最新往前尝试加入，单章放不下则跳过继续尝试更早章节（保留更多上下文）
        for c in reversed(tail_candidates):
            part = _render(c)
            if full_total + len(part) > budget_chars:
                continue
            full_selected.append(c)
            full_total += len(part)

        # 未入选全文的章节（含单章超预算的头章、被 continue 跳过的尾部、
        # 以及尾部窗口之外的中间章节）→ 存量摘要链
        selected_nums = {c.chapter_number for c in full_selected}
        chain_chapters = [c for c in ordered if c.chapter_number not in selected_nums]

        def _render_summary_entry(c: Any) -> str:
            summary = (c.summary or self._build_summary(c.content or "") or "").strip()
            if summary:
                return f"第{c.chapter_number}章《{c.title}》：{summary[:180]}"
            return f"第{c.chapter_number}章《{c.title}》"

        chain = None
        if chain_chapters:
            entries = []
            total = 0
            for c in reversed(sorted(chain_chapters, key=lambda cc: cc.chapter_number)):
                line = _render_summary_entry(c)
                if entries and total + len(line) > max(budget_chars - full_total, 0):
                    break
                entries.append(line)
                total += len(line)
            if entries:
                entries.reverse()
                chain = "\n".join(["【中间章节摘要链】"] + entries)

        parts = []
        head_num = head.chapter_number
        if head_num in selected_nums:
            parts.append(_render(head))
        if chain:
            parts.append(chain)
        tail_full = sorted(
            (c for c in full_selected if c.chapter_number != head_num),
            key=lambda c: c.chapter_number,
        )
        parts.extend(_render(c) for c in tail_full)
        return "\n\n".join(parts), False

    @staticmethod
    def _split_character_batches(total: int, batch_size: int = 6) -> list[int]:
        """把总目标数拆成若干小批次，控制单次 JSON 输出规模。"""
        if total <= batch_size:
            return [total]
        batches = []
        remaining = total
        while remaining > 0:
            take = min(batch_size, remaining)
            batches.append(take)
            remaining -= take
        return batches

    def _build_fallback_outline_structure(self, chapter: BookImportChapter) -> dict[str, Any]:
        summary = (chapter.summary or self._build_summary(chapter.content or "") or "").strip()
        if not summary:
            summary = "本章围绕主要人物与核心冲突推进剧情。"

        return {
            "chapter_number": chapter.chapter_number,
            "title": chapter.title,
            "summary": summary[:1200],
            "scenes": [
                "主角在当前处境中做出关键选择",
                "冲突升级并形成新的悬念",
            ],
            "characters": [],
            "key_points": [
                "推进主线冲突",
                "呈现角色动机与关系变化",
            ],
            "emotion": "紧张递进",
            "goal": "承接前章并推动后续剧情发展",
        }

    def _build_fallback_project_suggestion(
        self,
        *,
        title: str,
        chapters: list[BookImportChapter],
    ) -> ProjectSuggestion:
        sampled_chapters = chapters[:3]
        sampled_text = "\n\n".join((chapter.content or "")[:2000] for chapter in sampled_chapters).strip()
        fallback_description_source = "\n".join(
            [chapter.summary or (chapter.content or "")[:600] for chapter in sampled_chapters]
        ).strip()
        fallback_description = (
            self._build_summary(fallback_description_source)
            or "由拆书功能基于前3章自动提炼：该故事围绕核心人物与主要冲突展开，可在导入前继续修改。"
        )

        return ProjectSuggestion(
            title=title,
            description=fallback_description[:500],
            theme=self._detect_theme_from_text(sampled_text),
            genre=self._detect_genre_from_text(sampled_text),
            narrative_perspective=self._detect_narrative_perspective(sampled_text),
            target_words=100000,
        )

    def _detect_theme_from_text(self, text: str) -> str:
        if any(k in text for k in ("复仇", "报仇", "雪恨")):
            return "复仇与救赎"
        if any(k in text for k in ("成长", "蜕变", "逆袭")):
            return "成长与逆袭"
        if any(k in text for k in ("真相", "谜团", "秘密", "调查")):
            return "真相与抉择"
        if any(k in text for k in ("权谋", "争权", "朝堂", "家族")):
            return "权力与人性"
        if any(k in text for k in ("爱情", "喜欢", "恋爱", "婚约")):
            return "爱情与选择"
        return "命运与选择"

    def _detect_genre_from_text(self, text: str) -> str:
        if any(k in text for k in ("修仙", "宗门", "灵气", "飞升", "仙门")):
            return "仙侠"
        if any(k in text for k in ("玄幻", "异界", "魔法", "斗气")):
            return "玄幻"
        if any(k in text for k in ("星际", "机甲", "赛博", "人工智能", "宇宙")):
            return "科幻"
        if any(k in text for k in ("悬疑", "凶案", "推理", "谜案", "诡")):
            return "悬疑"
        if any(k in text for k in ("总裁", "职场", "都市", "豪门")):
            return "都市"
        if any(k in text for k in ("恋爱", "言情", "心动", "告白")):
            return "言情"
        return "通用"

    def _detect_narrative_perspective(self, text: str) -> str:
        snippet = (text or "")[:6000]
        first_person_hits = len(re.findall(r"[我咱俺]\S{0,2}", snippet))
        third_person_hits = len(re.findall(r"[他她它]\S{0,2}", snippet))

        if first_person_hits >= 20 and first_person_hits > third_person_hits * 1.2:
            return "第一人称"
        return "第三人称"

    def _is_clear_first_person(self, text: str) -> bool:
        """第一人称判定需留出更明确的余量，避免临界样本误触发主角别名映射。

        _detect_narrative_perspective 的门槛是 first > third * 1.2，临界文本
        （对话占比高/人称混杂）可能被误判；别名映射会改写关系端点，误触发代价高，
        因此这里要求 first > third * 1.5 才视为明确第一人称。
        """
        snippet = (text or "")[:6000]
        first_person_hits = len(re.findall(r"[我咱俺]\S{0,2}", snippet))
        third_person_hits = len(re.findall(r"[他她它]\S{0,2}", snippet))
        return first_person_hits >= 20 and first_person_hits > third_person_hits * 1.5

    def _extract_narrative_perspective(self, project_data: Dict[str, Any], fallback: str = "第三人称") -> str:
        """从AI返回中兼容提取叙事视角字段，统一映射到项目参数可接受值。"""
        if not isinstance(project_data, dict):
            return self._normalize_narrative_perspective(None, fallback)

        candidates = [
            project_data.get("narrative_perspective"),
            project_data.get("narrativePerspective"),
            project_data.get("perspective"),
            project_data.get("narrative_view"),
            project_data.get("narrative_angle"),
            project_data.get("叙事视角"),
            project_data.get("叙事角度"),
            project_data.get("视角"),
        ]

        for value in candidates:
            normalized = self._normalize_narrative_perspective(value, "")
            if normalized:
                return normalized

        return self._normalize_narrative_perspective(None, fallback)

    def _normalize_narrative_perspective(self, value: Any, fallback: str = "第三人称") -> str:
        raw = str(value or "").strip()
        if not raw:
            return fallback

        if raw in {"第一人称", "第三人称", "全知视角"}:
            return raw

        raw_lower = raw.lower().replace("-", "_").replace(" ", "_")
        if raw_lower in {"first_person", "firstperson", "first_person_perspective", "1st_person", "first"}:
            return "第一人称"
        if raw_lower in {"third_person", "thirdperson", "third_person_perspective", "3rd_person", "third"}:
            return "第三人称"
        if raw_lower in {"omniscient", "god_view", "godview", "all_knowing"}:
            return "全知视角"

        if "第一人称" in raw or raw in {"第一视角", "主角视角", "第一人称（我）", "我视角"}:
            return "第一人称"
        if "第三人称" in raw or raw in {"第三视角", "第三人称（他/她）", "旁观视角"}:
            return "第三人称"
        if "全知" in raw or "上帝视角" in raw:
            return "全知视角"

        return fallback

    def _normalize_target_words(self, value: Any, fallback: int = 100000) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = fallback

        if parsed < 1000:
            return fallback
        if parsed > 3000000:
            return 3000000
        return parsed

    async def _build_user_ai_service(self, *, db: AsyncSession, user_id: str) -> AIService:
        """读取用户AI配置并创建支持MCP的AI服务实例。"""
        settings_result = await db.execute(select(Settings).where(Settings.user_id == user_id))
        user_settings = settings_result.scalar_one_or_none()

        if not user_settings:
            # 仅首次缺 Settings 行的插入进入写锁：锁内绕过身份映射重读确认，插入并立即 commit
            async with db_write_lock(user_id):
                settings_result = await db.execute(
                    select(Settings)
                    .where(Settings.user_id == user_id)
                    .execution_options(populate_existing=True)
                )
                user_settings = settings_result.scalar_one_or_none()
                if not user_settings:
                    default_provider = app_settings.default_ai_provider
                    if default_provider == "anthropic":
                        default_key = app_settings.anthropic_api_key or ""
                        default_base_url = app_settings.anthropic_base_url or ""
                    elif default_provider == "gemini":
                        default_key = app_settings.gemini_api_key or ""
                        default_base_url = app_settings.gemini_base_url or ""
                    else:
                        default_key = app_settings.openai_api_key or ""
                        default_base_url = app_settings.openai_base_url or ""

                    user_settings = Settings(
                        user_id=user_id,
                        api_provider=default_provider,
                        api_key=default_key,
                        api_base_url=default_base_url,
                        # 需求 #55 步骤 2：不替用户填默认模型；未填即 NULL，
                        # AI 调用会报 validation.ai_model_not_configured。
                        temperature=app_settings.default_temperature,
                        max_tokens=app_settings.default_max_tokens,
                    )
                    db.add(user_settings)
                    await db.flush()
                    await db.commit()

        if not user_settings.api_key:
            raise ApiError(code="validation.ai_config_missing", detail="未配置AI Key，无法执行拆书反向生成")

        return create_user_ai_service(
            api_provider=user_settings.api_provider,
            api_key=user_settings.api_key,
            api_base_url=user_settings.api_base_url or "",
            model_name=user_settings.llm_model,
            temperature=user_settings.temperature,
            max_tokens=user_settings.max_tokens,
            user_id=user_id,
            db_session=db,
            system_prompt=user_settings.system_prompt,
        )

    async def _generate_world_building_from_project(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project: Project,
        ai_service: Optional[AIService] = None,
        progress_callback: Any = None,
        progress_range: tuple[int, int] = (0, 100),
        raise_on_error: bool = False,
        chapters: Optional[list] = None,
        model_name: Optional[str] = None,
        content_language: Optional[str] = None,
        extraction_mode: bool = False,
        merge_existing: bool = False,
        advance_watermark_if_full: bool = False,
        use_write_lock: bool = False,
        commit_writes: bool = False,
    ) -> int:
        """根据反向生成的项目基础信息，优先生成并写入世界观。

        拆书导入时传入 chapters，通过 _build_import_fulltext 注入原文摘录，
        让世界观基于真实正文生成（预算来自实发模型实测/声明的上下文窗口）。

        extraction_mode=True 时改用 WORLD_BUILDING_EXTRACTION 模板：只归纳原文、
        每个字段附章节号+逐字引文（validator 回查原文），不再走创作式提示词。
        merge_existing=True 时（append 导入/失败重试）已有字段优先，只补空字段，
        避免覆盖用户手改或更早章节建立的设定（issue #242/#243）。
        """

        async def _notify(
            msg: str,
            sub: float,
            code: Optional[str] = None,
            params: Optional[dict] = None,
        ) -> None:
            """i18n 双通道：code 设置时随进度附结构化码，message 文案字节不变。"""
            if progress_callback:
                p = progress_range[0] + int((progress_range[1] - progress_range[0]) * sub)
                await progress_callback(msg, p, code=code, params=params)

        try:
            await _notify("🌍 正在初始化AI服务...", 0.1, code="import.progress.worldInitAi")
            ai_service = ai_service or await self._build_user_ai_service(db=db, user_id=user_id)

            await _notify("🌍 正在准备世界观提示词...", 0.2, code="import.progress.worldPreparingPrompt")
            template_key = "WORLD_BUILDING_EXTRACTION" if extraction_mode else "WORLD_BUILDING"
            template = await PromptService.get_template(template_key, user_id, db)
            full_book_context = ""
            is_untruncated = False
            if chapters:
                if not model_name:
                    model_name = getattr(ai_service, "default_model", None)
                full_book_context, is_untruncated = self._build_import_fulltext_with_meta(
                    chapters,
                    budget_chars=await ai_service.resolve_full_book_budget_chars(model_name),
                )
            existing_world = (
                _render_existing_world(project) if (extraction_mode and merge_existing) else ""
            )
            # 解析最终生成语言：任务级 per-gen override > 用户偏好 > UI 语言 > zh（todo 17）
            generation_language = await resolve_user_generation_language(db, user_id, content_language)
            prompt = PromptService.format_prompt(
                template,
                title=project.title or "拆书导入项目",
                genre=project.genre or "通用",
                theme=project.theme or "未设定",
                description=project.description or "暂无简介",
                full_book_context=full_book_context,
                existing_world=existing_world,
                content_language=generation_language,
            )

            await _notify("🌍 AI正在生成世界观...", 0.3, code="import.progress.worldAiGenerating")
            call_kwargs: dict[str, Any] = {}
            validator: Any = validate_world_building
            max_retries = 3
            if extraction_mode:
                def _validate_extraction_shape(data: Any) -> None:
                    if not isinstance(data, dict):
                        raise ValueError("字段 world_data 必须是对象（JSON object）")

                validator = _validate_extraction_shape
                # 抽取要稳定复述原文：低温度 + 低思考预算；字段与引文采用条级清洗而非整批一票否决。
                call_kwargs = {
                    "temperature": 0.2,
                    "reasoning_effort": "low",
                    "validator_max_retries": 0,
                }
                max_retries = 2
            world_data = await ai_service.call_with_json_retry(
                prompt=prompt,
                max_retries=max_retries,
                expected_type="object",
                validator=validator,
                **call_kwargs,
            )
            if not isinstance(world_data, dict):
                return 0
            if extraction_mode:
                sanitize_stats = sanitize_world_building_extraction(world_data, chapters or [])
                if (
                    sanitize_stats["quotes_dropped"]
                    or sanitize_stats["degraded_fields"]
                    or sanitize_stats["chapter_remapped"]
                ):
                    logger.info(
                        "拆书导入：世界观条级引文清洗完成 kept=%s degraded=%s quotes_kept=%d quotes_dropped=%d remapped=%d",
                        sanitize_stats["kept_fields"],
                        sanitize_stats["degraded_fields"],
                        sanitize_stats["quotes_kept"],
                        sanitize_stats["quotes_dropped"],
                        sanitize_stats["chapter_remapped"],
                    )
                if not sanitize_stats["kept_fields"] and sanitize_stats["degraded_fields"]:
                    raise ValueError("世界观抽取的所有候选字段均未通过原文引文校验，请重试")

            await _notify("🌍 正在解析世界观数据...", 0.8, code="import.progress.worldParsing")
            values = _clean_extracted_world_values(world_data)

            def _apply_world_values(target_project: Any) -> int:
                updated_local = 0
                if extraction_mode:
                    # append/重试：已有值优先，只补空字段；只把 AI 真正写入的字段登记快照。
                    ai_written: dict[str, str] = {}
                    snapshot = _load_world_snapshot(target_project.ai_world_profile_snapshot)
                    for field, value in values.items():
                        if not value:
                            continue
                        current = (getattr(target_project, field, None) or "").strip()
                        if merge_existing and current:
                            continue
                        setattr(target_project, field, value)
                        ai_written[field] = value
                        updated_local = 1
                    if ai_written:
                        snapshot.update(ai_written)
                        target_project.ai_world_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)
                        # issue #242 P1：事实按 (field, text) 合并（同事实追加证据）
                        merged_facts = merge_world_facts(
                            load_world_facts(target_project.world_facts),
                            build_world_facts(world_data, ai_written),
                        )
                        target_project.world_facts = json.dumps(merged_facts, ensure_ascii=False)
                        # issue #251：导入 facts 已归一化为原子 claim，可按 merge 后的 facts
                        # 重新渲染 AI 写过的字段；用户手改（当前值 != 快照值）保持不动。
                        if merge_existing:
                            for field, text in render_world_facts(merged_facts).items():
                                current = (getattr(target_project, field, None) or "").strip()
                                if current and current != (snapshot.get(field) or ""):
                                    continue
                                setattr(target_project, field, text)
                                snapshot[field] = text
                            target_project.ai_world_profile_snapshot = json.dumps(snapshot, ensure_ascii=False)
                    # 新建/覆盖导入：一条有效设定都没抽到属于失败，交给上层记失败步骤并重试；
                    # append/重试允许 0 条（已有设定无需补写）。
                    if updated_local == 0 and not merge_existing:
                        raise ValueError("世界观抽取未产生任何有效字段（全部为原文未提及或空值）")
                else:
                    for field, value in values.items():
                        if value:
                            setattr(target_project, field, value)
                            updated_local = 1
                    # issue #175：把刚生成的世界设定登记为「AI 写入」，后续同步才允许演进。
                    # 注：创作式（非拆书抽取）路径不产 world_facts——它没有原文证据；
                    # issue #242 的 facts 范围只覆盖拆书抽取路径，这里不是遗漏。
                    world_snapshot = _profile_snapshot_json(**values)
                    if world_snapshot:
                        target_project.ai_world_profile_snapshot = world_snapshot
                return updated_local

            def _advance_world_watermark(target_project: Any, updated_local: int) -> None:
                if not (
                    extraction_mode
                    and advance_watermark_if_full
                    and is_untruncated
                    and updated_local > 0
                    and chapters
                ):
                    return
                target_project.world_profile_synced_through_chapter = max(
                    getattr(target_project, "world_profile_synced_through_chapter", 0) or 0,
                    max(c.chapter_number for c in chapters),
                )

            if db is None:
                updated = _apply_world_values(project)
                _advance_world_watermark(project, updated)
            else:
                async with self._step_write_guard(user_id, use_lock=use_write_lock):
                    try:
                        target_project = project
                        if use_write_lock:
                            result = await db.execute(
                                select(Project)
                                .where(Project.id == project.id)
                                .execution_options(populate_existing=True)
                            )
                            target_project = result.scalar_one()
                        updated = _apply_world_values(target_project)
                        _advance_world_watermark(target_project, updated)
                        if use_write_lock or commit_writes:
                            await db.commit()
                    except Exception:
                        if use_write_lock or commit_writes:
                            await db.rollback()
                        raise

            await _notify("🌍 世界观写入完成", 1.0, code="import.progress.worldWritten")
            return updated
        except Exception as exc:
            logger.warning(f"拆书导入阶段生成世界观失败，沿用现有世界观: {exc}")
            if raise_on_error:
                raise
            return 0

    async def _generate_characters_and_organizations_from_project(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project: Project,
        count: int,
        ai_service: Optional[AIService] = None,
        progress_callback: Any = None,
        progress_range: tuple[int, int] = (0, 100),
        content_language: Optional[str] = None,
        skipped_chapters: Optional[list[dict[str, Any]]] = None,
        profile_stats: Optional[dict[str, Any]] = None,
        use_write_lock: bool = False,
        commit_writes: bool = False,
    ) -> int:
        """根据世界观生成角色/组织，并补全组织成员关系。

        issue #168：原文摘录触发上游内容审核时按 3000/章 → 900/章 → 章节二分
        阶梯降级；单章仍被拦则跳过并写入 `skipped_chapters`（出参，由调用方上报）。
        issue #172/#173：生成后做一次体检（成员关系可解析率、必填档案字段厚度），
        不合格时各最多发起一次补全调用；结果写入 `profile_stats`（出参，与
        `skipped_chapters` 同模式，由调用方累加，不改 HTTP 响应 schema）。
        """

        async def _notify(
            msg: str,
            sub: float,
            code: Optional[str] = None,
            params: Optional[dict] = None,
        ) -> None:
            """i18n 双通道：code 设置时随进度附结构化码，message 文案字节不变。"""
            if progress_callback:
                p = progress_range[0] + int((progress_range[1] - progress_range[0]) * sub)
                await progress_callback(msg, p, code=code, params=params)

        def _to_int(value: Any, default: int) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        await _notify("👥 正在初始化AI服务...", 0.05, code="import.progress.charactersInitAi")
        ai_service = ai_service or await self._build_user_ai_service(db=db, user_id=user_id)

        # 控制数量区间，避免过多生成（上限 10，#13 防单次输出过大）
        target_count = self._cap_character_target(count)

        await _notify("👥 正在准备角色生成提示词...", 0.15, code="import.progress.charactersPreparingPrompt")
        # issue #190：默认用「原子事实 + 原文引用」版提示词；设 PROFILE_FACTS_PROMPT=0 回退旧模板。
        # 用户自定义模板只覆盖旧 key，facts 版取系统默认（facts 格式的 schema 不能被打散）。
        template_key = (
            _PROFILE_FACTS_TEMPLATE_KEY
            if _PROFILE_FACTS_PROMPT_ENABLED
            else _PROFILE_FACTS_LEGACY_TEMPLATE_KEY
        )
        template = await PromptService.get_template(template_key, user_id, db)
        # 解析最终生成语言：任务级 per-gen override > 用户偏好 > UI 语言 > zh（todo 17）
        generation_language = await resolve_user_generation_language(db, user_id, content_language)

        # Tier2 拆书喂全文：把已入库章节原文 excerpt 注入角色生成，
        # 让 AI 基于真实剧情生成角色（而非仅世界观摘要）
        chapters_result = await db.execute(
            select(Chapter)
            .where(Chapter.project_id == project.id)
            .order_by(Chapter.chapter_number)
        )
        db_chapters = chapters_result.scalars().all()

        # 覆盖范围按真实导入区间声明（issue #172）：写死「前期剧情」会让模型只挑
        # 开头几章的人物，中后段登场的角色与组织被整段遗漏。
        if db_chapters:
            chapter_span = (
                f"第 {db_chapters[0].chapter_number} 到 {db_chapters[-1].chapter_number} 章"
            )
        else:
            chapter_span = "已导入的全部章节"

        requirements = (
            f"请生成能够支撑已导入全文（{chapter_span}）的关键角色与组织，"
            "角色和组织都要与世界观一致。"
            "如果包含组织，数量不超过2个。"
            "每个非组织角色都必须返回 organization_memberships 数组："
            "有从属关系时逐条给出，organization_name 必须严格取自本次返回的组织名称"
            "（不得用简称、别名或未在本次结果中出现的组织名）；"
            "没有任何从属关系时返回空数组 []，不要省略该字段。"
            "请为每个实体单独撰写档案字段：personality（只有角色写性格；组织不要输出该字段）、"
            "background（背景经历）、appearance（外貌或外在表现）、"
            f"current_state（在{chapter_span}时的处境与心理状态），"
            "每个字段都要针对该实体具体描写，禁止输出「同上」「见前文」这类占位表述。"
        )

        # 名称来源约束：角色/组织名必须出现在喂给模型的原文中。
        # 用 _build_import_fulltext 构建与模型所见一致的原文（预算内全文 /
        # head+tail 全文 + 中间摘要链），摘要链压缩的中间章节名称不命中 →
        # 标记 AI 补充而非删除。无章节（向导/重试等旧调用方）→ 跳过约束。
        source_text = ""
        if db_chapters:
            source_text = self._build_import_fulltext(
                db_chapters,
                budget_chars=await ai_service.resolve_full_book_budget_chars(
                    getattr(ai_service, "default_model", None)
                ),
            )
        # 明确第一人称文本：别名核心名（"我"/"我（男主角）"）不得创建为真实角色
        is_first_person = bool(db_chapters) and self._is_clear_first_person(
            "".join((c.content or "") for c in db_chapters)
        )

        def _build_requirements(requirements_chapters: list[Any], per_chapter_chars: int) -> str:
            """按给定章节子集/单章字数重建 requirements（默认路径 = 3000/章全量）。"""
            text = requirements
            excerpt = self._build_chapter_excerpt(
                requirements_chapters, per_chapter_chars=per_chapter_chars
            )
            if excerpt:
                text += (
                    "\n\n【章节原文摘录】以下为已导入章节的正文摘录，"
                    "请基于其中真实出现的人物、组织与剧情生成角色，"
                    "避免编造与正文不符的内容。\n"
                    + excerpt
                )
            return text

        async def _run_character_round(requirements_text: str) -> tuple[list[Any], bool]:
            """跑一轮（该 requirements 下的全部角色批次）。

            Returns:
                (实体列表, 是否至少有一个批次被内容审核拦截)。非审核类异常照旧上抛；
                被拦批次的结果作废，其余批次结果保留。
            """
            round_entities: list[Any] = []
            blocked = False
            batches = self._split_character_batches(target_count)
            total_batches = len(batches)
            for batch_idx, batch_count in enumerate(batches):
                batch_prompt = PromptService.format_prompt(
                    template,
                    count=batch_count,
                    time_period=project.world_time_period or "未设定",
                    location=project.world_location or "未设定",
                    atmosphere=project.world_atmosphere or "未设定",
                    rules=project.world_rules or "未设定",
                    theme=project.theme or "未设定",
                    genre=project.genre or "未设定",
                    requirements=requirements_text,
                    content_language=generation_language,
                )
                if total_batches > 1:
                    # 非首批时，提示词补充已生成实体，避免重复生成
                    known_names = "、".join(e.get("name", "") for e in round_entities if isinstance(e, dict))
                    if known_names:
                        batch_prompt += f"\n\n【已生成实体】请避免与以下名称重复：{known_names}"

                await _notify(
                    f"👥 AI正在生成角色与组织（第 {batch_idx + 1}/{total_batches} 批）...",
                    0.25 + 0.4 * (batch_idx / max(total_batches, 1)),
                    code="import.progress.charactersBatch",
                    params={"batch": batch_idx + 1, "total": total_batches},
                )
                try:
                    batch_data = await ai_service.call_with_json_retry(
                        prompt=batch_prompt,
                        max_retries=3,
                        expected_type="array",
                        validator=lambda data: _ensure_json_list(data, "characters_data"),
                        reasoning_effort="low",
                    )
                except Exception as exc:
                    if not _is_content_filtered(exc):
                        raise
                    logger.warning("拆书导入：角色/组织生成批次触发内容审核，将降级重试")
                    blocked = True
                    continue
                raw_items = [batch_data] if isinstance(batch_data, dict) else (batch_data if isinstance(batch_data, list) else [])
                cleaned_items = sanitize_characters_batch(raw_items)
                if len(cleaned_items) < len(raw_items):
                    logger.info(
                        "拆书导入：角色/组织批次项级清洗丢弃 %d/%d 条畸形记录",
                        len(raw_items) - len(cleaned_items),
                        len(raw_items),
                    )
                round_entities.extend(cleaned_items)
            return round_entities, blocked

        skipped: list[dict[str, Any]] = (
            skipped_chapters if skipped_chapters is not None else []
        )

        async def _generate_by_chapter_subsets(subset: list[Any]) -> list[Any]:
            """按章二分降级：子集用 900 字/章重建摘录；单章仍被拦 → 跳过并记入 skipped。"""
            round_entities, round_blocked = await _run_character_round(
                _build_requirements(subset, _DEGRADED_EXCERPT_CHARS)
            )
            if not round_blocked:
                return round_entities
            if len(subset) <= 1:
                if subset:
                    logger.warning(
                        "拆书导入：第 %s 章原文触发内容审核，跳过该章角色生成",
                        getattr(subset[0], "chapter_number", "?"),
                    )
                    _append_skipped_chapter(
                        skipped, getattr(subset[0], "chapter_number", None), "characters"
                    )
                return round_entities
            mid = len(subset) // 2
            left = await _generate_by_chapter_subsets(subset[:mid])
            right = await _generate_by_chapter_subsets(subset[mid:])
            return left + right

        # 降级阶梯（issue #168）：3000/章 → 900/章 → 二分章节子集（900/章）→ 跳过单章
        generated_entities: list[Any]
        if db_chapters:
            generated_entities, content_filtered = await _run_character_round(
                _build_requirements(db_chapters, _DEFAULT_EXCERPT_CHARS)
            )
            if content_filtered:
                logger.warning("拆书导入：角色生成命中内容审核，降至 %s 字/章重试", _DEGRADED_EXCERPT_CHARS)
                generated_entities, content_filtered = await _run_character_round(
                    _build_requirements(db_chapters, _DEGRADED_EXCERPT_CHARS)
                )
            if content_filtered:
                logger.warning("拆书导入：%s 字/章仍被拦截，按章二分降级", _DEGRADED_EXCERPT_CHARS)
                mid = len(db_chapters) // 2
                left_entities = (
                    await _generate_by_chapter_subsets(db_chapters[:mid]) if mid else []
                )
                right_entities = await _generate_by_chapter_subsets(db_chapters[mid:])
                generated_entities = left_entities + right_entities
        else:
            generated_entities, _ = await _run_character_round(_build_requirements([], _DEFAULT_EXCERPT_CHARS))

        # 多子集降级时同一实体可能在多轮里被产出：写库前按 name 去重（保留首次出现）。
        # 写库 pass 的 existing_names 也会累积已创建名，这里显式去重让 created 计数与
        # 提示词/日志口径一致。
        deduped_entities: list[Any] = []
        seen_entity_names: set[str] = set()
        for entity in generated_entities:
            if isinstance(entity, dict):
                entity_name = (entity.get("name") or "").strip()
                if entity_name:
                    if entity_name in seen_entity_names:
                        continue
                    seen_entity_names.add(entity_name)
            deduped_entities.append(entity)
        generated_entities = deduped_entities

        await _notify("👥 正在解析角色数据...", 0.7, code="import.progress.charactersParsing")

        # 预加载角色/组织，便于去重和兼容 append 场景的名称引用
        existing_chars_result = await db.execute(select(Character).where(Character.project_id == project.id))
        existing_chars = existing_chars_result.scalars().all()
        existing_names = {c.name for c in existing_chars}
        character_name_to_obj: dict[str, Character] = {c.name: c for c in existing_chars}

        existing_orgs_result = await db.execute(
            select(Organization, Character.name)
            .join(Character, Organization.character_id == Character.id)
            .where(Organization.project_id == project.id)
        )
        organization_name_to_obj: dict[str, Organization] = {
            row[1]: row[0] for row in existing_orgs_result.all() if row[1]
        }

        existing_member_result = await db.execute(
            select(OrganizationMember.organization_id, OrganizationMember.character_id)
            .join(Organization, OrganizationMember.organization_id == Organization.id)
            .where(Organization.project_id == project.id)
        )
        member_pairs = {(row[0], row[1]) for row in existing_member_result.all()}

        existing_rel_result = await db.execute(
            select(CharacterRelationship)
            .where(CharacterRelationship.project_id == project.id)
        )
        existing_rels = existing_rel_result.scalars().all()
        relationship_pairs = {
            (rel.character_from_id, rel.character_to_id) for rel in existing_rels
        }
        rel_by_pair: dict[frozenset[str], list[CharacterRelationship]] = {}
        for existing_rel in existing_rels:
            rel_by_pair.setdefault(
                frozenset({existing_rel.character_from_id, existing_rel.character_to_id}), []
            ).append(existing_rel)
        raw_rel_types_by_id = await relationship_display_names_batch(db, existing_rels)
        rel_types_by_id: dict[str, list[str]] = {}
        for existing_rel in existing_rels:
            names = raw_rel_types_by_id.get(existing_rel.id) or []
            if not names and existing_rel.relationship_name:
                names = [n.strip() for n in existing_rel.relationship_name.split("、") if n.strip()]
            rel_types_by_id[existing_rel.id] = normalize_relationship_type_set(names)

        rel_type_result = await db.execute(select(RelationshipType))
        relationship_type_map: dict[str, int] = {
            rel_type.name: rel_type.id
            for rel_type in rel_type_result.scalars().all()
            if rel_type.name
        }

        # ---- issue #172/#173：生成后体检 + 有界修复（每类最多一次 AI 调用）----
        # 出参统计与 skipped_chapters 同模式：由调用方提供容器并累加，不改 HTTP schema。
        stats: dict[str, Any] = profile_stats if profile_stats is not None else {}

        # issue #190 P4：档案落库前先走「原子事实 → 校验 → 渲染」。
        # facts 格式才有返回值；旧格式（用户自定义模板/回退开关）返回空 dict，
        # 实体上的三段文本原样保留，后续仍走旧门禁，行为与改动前一致。
        profile_facts_stats: dict[str, int] = {}
        if _PROFILE_FACTS_PROMPT_ENABLED and db_chapters:
            facts_chapters_by_number = {
                chapter.chapter_number: (chapter.content or "") for chapter in db_chapters
            }
            rendered_entities = 0
            for item in generated_entities:
                if not isinstance(item, dict):
                    continue
                is_org = bool(item.get("is_organization"))
                rendered, item_stats, facts = resolve_profile_fields(
                    item,
                    facts_chapters_by_number,
                    kind="organization" if is_org else "character",
                )
                for key, value in item_stats.items():
                    profile_facts_stats[key] = profile_facts_stats.get(key, 0) + value
                if _apply_rendered_profile(item, rendered, facts, is_org):
                    rendered_entities += 1
            profile_facts_stats["entities_rendered"] = rendered_entities
            stats["profile_facts"] = profile_facts_stats
            logger.info(
                "拆书导入：档案事实校验完成（实体 %s，事实 %s→%s，渲染 %s 个实体，引文未命中 %s）",
                profile_facts_stats.get("payloads_facts", 0),
                profile_facts_stats.get("facts_in", 0),
                profile_facts_stats.get("facts_accepted", 0),
                rendered_entities,
                profile_facts_stats.get("quote_not_found", 0),
            )

        entity_by_name: dict[str, dict[str, Any]] = {
            (item.get("name") or "").strip(): item
            for item in generated_entities
            if isinstance(item, dict) and (item.get("name") or "").strip()
        }

        def _entity_will_be_created(name: str, item: dict[str, Any]) -> bool:
            """与第一阶段创建条件一致：被跳过（重名/泛称/第一人称别名）的实体不参与体检。"""
            if not name or name in existing_names or name in _GENERIC_PERSON_NAMES:
                return False
            return not (is_first_person and _is_first_person_alias_name(name))

        creatable_names = [
            name for name, item in entity_by_name.items() if _entity_will_be_created(name, item)
        ]
        new_org_names = [name for name in creatable_names if entity_by_name[name].get("is_organization")]
        new_char_names = [name for name in creatable_names if not entity_by_name[name].get("is_organization")]
        # 可解析的组织名 = 本次生成的组织 + 库中已有组织（append 场景）
        resolvable_org_names = set(organization_name_to_obj) | set(new_org_names)

        def _iter_new_memberships() -> list[dict[str, Any]]:
            """本次生成实体上的 organization_memberships（角色侧），只保留会落库的实体。"""
            entries: list[dict[str, Any]] = []
            for name in new_char_names:
                memberships = entity_by_name[name].get("organization_memberships")
                if not isinstance(memberships, list):
                    continue
                entries.extend(m for m in memberships if isinstance(m, dict))
            return entries

        def _count_resolvable_memberships() -> int:
            """能解析到已知组织名的成员关系条数（修复判据）。"""
            return sum(
                1
                for membership in _iter_new_memberships()
                if (org_name := str(membership.get("organization_name") or "").strip())
                and org_name in resolvable_org_names
            )

        async def _repair_memberships() -> str:
            """一次成员关系补全调用（只补关系，不产出实体），返回统计状态。"""
            prompt = (
                "【任务】下面是已生成的组织名单与角色名单，请只输出它们之间的从属（成员）关系，"
                "不要输出角色/组织档案，不要新增名字。\n"
                f"【组织名单】{'、'.join(sorted(resolvable_org_names))}\n"
                f"【角色名单】{'、'.join(new_char_names + [c.name for c in existing_chars if not c.is_organization])}\n"
                "【输出格式】返回纯 JSON 数组，每项形如 "
                '{"character_name":"角色名单中的名字","organization_name":"组织名单中的名字",'
                '"position":"职位","rank":0,"loyalty":50}；'
                "没有从属关系就返回空数组 []；名字必须严格取自上面的名单。\n"
                f"输出语言：{generation_language}。"
            )
            try:
                data = await ai_service.call_with_json_retry(
                    prompt=prompt,
                    max_retries=1,
                    expected_type="array",
                    validator=_validate_membership_repair_batch,
                    reasoning_effort="low",
                )
            except Exception as exc:
                # 补全调用是「可选增补」：主生成结果此时已拿到，不能因为一次补全失败
                # 把整批实体判死（与主生成「失败=整批归零、非审核异常必须上抛」不同）。
                # 内容审核 / 输出截断本就不可重试（单次尝试），其他异常同样只记原因。
                code = getattr(exc, "code", None)
                if _is_content_filtered(exc) or _is_output_truncated(exc):
                    logger.warning("拆书导入：组织成员关系补全被上游拒绝（%s），放弃本次补全", code)
                else:
                    logger.warning(
                        "拆书导入：组织成员关系补全调用失败（%s: %s），放弃本次补全",
                        type(exc).__name__,
                        str(exc)[:120],
                    )
                return f"aborted:{code or type(exc).__name__}"

            applied = 0
            for entry in data if isinstance(data, list) else []:
                if not isinstance(entry, dict):
                    continue
                char_name = str(entry.get("character_name") or "").strip()
                org_name = str(entry.get("organization_name") or "").strip()
                item = entity_by_name.get(char_name)
                if not item or item.get("is_organization") or not _entity_will_be_created(char_name, item):
                    continue
                if org_name not in resolvable_org_names:
                    continue
                memberships = item.get("organization_memberships")
                if not isinstance(memberships, list):
                    memberships = []
                    item["organization_memberships"] = memberships
                if any(
                    str(m.get("organization_name") or "").strip() == org_name
                    for m in memberships
                    if isinstance(m, dict)
                ):
                    continue
                memberships.append(
                    {
                        "organization_name": org_name,
                        "position": str(entry.get("position") or "成员")[:100],
                        "rank": entry.get("rank", 0),
                        "loyalty": entry.get("loyalty", 50),
                    }
                )
                applied += 1
            if applied:
                logger.info("拆书导入：组织成员关系补全成功 %s 条", applied)
                return f"applied:{applied}"
            logger.warning("拆书导入：组织成员关系补全未产出可用条目")
            return "empty"

        membership_repair_note = "not_needed"
        if resolvable_org_names and new_char_names:
            # 有组织但一条成员关系都对不上 → 模型漏了 organization_memberships，
            # 用「组织名 + 角色名」再要一次（唯一一次，不递归）。
            if _count_resolvable_memberships() == 0:
                membership_repair_note = await _repair_memberships()
        stats["membership_repair"] = membership_repair_note

        def _thin_profiles() -> dict[str, list[str]]:
            thin: dict[str, list[str]] = {}
            for name in creatable_names:
                missing = _missing_profile_fields(entity_by_name[name])
                if missing:
                    thin[name] = missing
            return thin

        async def _repair_profiles(thin: dict[str, list[str]]) -> str:
            """一次档案补全调用（只补必填字段），返回统计状态。"""
            payload = []
            for name, missing in thin.items():
                item = entity_by_name[name]
                fields = (
                    _ORG_PROFILE_REQUIRED_FIELDS if item.get("is_organization") else _PROFILE_REQUIRED_FIELDS
                )
                payload.append(
                    {
                        "name": name,
                        "is_organization": bool(item.get("is_organization")),
                        "missing_fields": missing,
                        "known_fields": {
                            field: str(item.get(field)).strip()
                            for field in fields
                            if not _profile_field_is_thin(item.get(field))
                        },
                    }
                )
            prompt = (
                "【任务】下面这些实体的档案字段为空或过薄，请只补全 missing_fields 列出的字段，"
                "不要改名、不要新增实体。\n"
                f"【世界观】时间：{project.world_time_period or '未设定'}；"
                f"地点：{project.world_location or '未设定'}；"
                f"氛围：{project.world_atmosphere or '未设定'}；"
                f"主题：{project.theme or '未设定'}；类型：{project.genre or '未设定'}\n"
                f"【待补全实体】{json.dumps(payload, ensure_ascii=False)}\n"
                "【输出要求】返回纯 JSON 数组，每项形如 "
                '{"name":"实体名","background":"...","appearance":"...",'
                '"current_state":"..."}（角色可另给 personality，组织不要给）；'
                f"每个字段至少 {_MIN_PROFILE_FIELD_CHARS} 字、必须是该实体独有的具体描写；"
                "禁止「同上」「见前文」这类占位表述，禁止抄录原文句子/对话；"
                "正文没有明确描写时可基于上面的世界观与已有字段合理推断，但不得与之矛盾。\n"
                f"{PROSE_TRAIT_HINT}"
                f"输出语言：{generation_language}。"
            )
            try:
                data = await ai_service.call_with_json_retry(
                    prompt=prompt,
                    max_retries=1,
                    expected_type="array",
                    validator=_validate_profile_repair_batch,
                    reasoning_effort="low",
                )
            except Exception as exc:
                # 同上：档案补全只是增补，失败不得让整批实体落空。
                code = getattr(exc, "code", None)
                if _is_content_filtered(exc) or _is_output_truncated(exc):
                    logger.warning("拆书导入：档案字段补全被上游拒绝（%s），放弃本次补全", code)
                else:
                    logger.warning(
                        "拆书导入：档案字段补全调用失败（%s: %s），放弃本次补全",
                        type(exc).__name__,
                        str(exc)[:120],
                    )
                return f"aborted:{code or type(exc).__name__}"

            applied = 0
            rejected = 0
            for entry in data if isinstance(data, list) else []:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "").strip()
                item = entity_by_name.get(name)
                if item is None or not _entity_will_be_created(name, item):
                    continue
                for field in thin.get(name, []):
                    value = entry.get(field)
                    if not isinstance(value, str) or _profile_field_is_thin(value):
                        continue
                    # issue #188：补全结果同样要过内容体检，别把剧情复述写进档案
                    if looks_like_profile_narration(value):
                        rejected += 1
                        continue
                    item[field] = value.strip()
                    applied += 1
            if applied or rejected:
                logger.info(
                    "拆书导入：档案字段补全成功 %s 个字段（丢弃剧情复述 %s 个）",
                    applied,
                    rejected,
                )
                return f"applied:{applied}" if applied else f"rejected:{rejected}"
            logger.warning("拆书导入：档案字段补全未产出可用内容")
            return "empty"

        # issue #190：facts 模式下「薄字段补全」必须关闭。补全用的是旧提示词，
        # 产出的是无法核对的自由文本，会绕过引文校验；facts 的语义本来就是
        # 「没有原文依据就留空」，用无依据文本填空与方案相悖。
        if _PROFILE_FACTS_PROMPT_ENABLED and db_chapters:
            profile_repair_note = "skipped:profile_facts"
            thin_before: dict[str, list[str]] = {}
            thin_after: dict[str, list[str]] = {}
            still_thin_count = sum(
                1 for item in generated_entities
                if isinstance(item, dict) and not all(
                    (item.get(field) or "").strip() for field in _PROFILE_REQUIRED_FIELDS[:3]
                )
            )
            if still_thin_count:
                logger.info(
                    "拆书导入：档案事实模式下 %s 个实体仍有必填字段为空（按设计留空）",
                    still_thin_count,
                )
                stats["profiles_still_thin_count"] = still_thin_count
        else:
            profile_repair_note = "not_needed"
            thin_before = _thin_profiles()
            if thin_before:
                profile_repair_note = await _repair_profiles(thin_before)
            thin_after = _thin_profiles()
        stats["profile_repair"] = profile_repair_note
        if thin_before:
            stats["profiles_thin"] = sorted(thin_before)[:20]
        if thin_after:
            logger.warning(
                "拆书导入：%s 个实体的必填档案字段补全后仍为空/过薄：%s",
                len(thin_after),
                "、".join(sorted(thin_after)[:20]),
            )
            stats["profiles_still_thin"] = sorted(thin_after)[:20]
            stats["profiles_still_thin_count"] = len(thin_after)

        async with self._step_write_guard(user_id, use_lock=use_write_lock):
            try:
                created = 0
                created_items: list[tuple[Character, dict[str, Any]]] = []

                # 第一阶段：创建 Character / Organization 实体
                for item in generated_entities:
                    if not isinstance(item, dict):
                        continue

                    raw_name = (item.get("name") or "").strip()
                    if not raw_name or raw_name in existing_names:
                        continue
                    # 无信息量的代词/泛称（"他"/"男人"/"路人"等）不带任何姓名信息，
                    # 跳过创建（不加入 existing_names），避免污染角色列表
                    if raw_name in _GENERIC_PERSON_NAMES:
                        logger.debug("跳过泛称创建角色: %r", raw_name)
                        continue
                    # 明确第一人称文本中，别名核心名（"我"/"我（男主角）"等）不是真实角色名，
                    # 跳过创建（不加入 existing_names），避免污染角色列表
                    if is_first_person and _is_first_person_alias_name(raw_name):
                        logger.debug("跳过第一人称别名核心名创建角色: %r", raw_name)
                        continue

                    is_organization = bool(item.get("is_organization", False))
                    # 名称来源约束：原文中出现 → imported；编造名 → AI 补充标记
                    source = "imported" if _name_appears_in_source(raw_name, source_text) else SOURCE_AI_AUGMENTED
                    character = Character(
                        project_id=project.id,
                        name=raw_name[:100],
                        age=(str(item.get("age")) if item.get("age") is not None else None) if not is_organization else None,
                        gender=item.get("gender") if not is_organization else None,
                        is_organization=is_organization,
                        role_type=(item.get("role_type") or "supporting")[:50],
                        personality=None if is_organization else item.get("personality"),
                        background=item.get("background"),
                        appearance=item.get("appearance"),
                        preferences=None if is_organization else item.get("preferences"),
                        # issue #173：current_state 已在提示词里要求生成，旧实现只生成不落库
                        current_state=item.get("current_state"),
                        organization_type=item.get("organization_type") if is_organization else None,
                        organization_purpose=item.get("organization_purpose") if is_organization else None,
                        organization_members=(
                            json.dumps(item.get("organization_members"), ensure_ascii=False)
                            if item.get("organization_members") is not None else None
                        ),
                        traits=json.dumps(item.get("traits", []), ensure_ascii=False) if item.get("traits") else None,
                        aliases=(
                            json.dumps(item.get("aliases"), ensure_ascii=False)
                            if item.get("aliases") else None
                        ),
                        # issue #174：登记「档案由 AI 生成」，后续同步才允许覆盖演进
                        ai_profile_snapshot=_profile_snapshot_json(
                            personality=None if is_organization else item.get("personality"),
                            background=item.get("background"),
                            appearance=item.get("appearance"),
                            preferences=None if is_organization else item.get("preferences"),
                            current_state=item.get("current_state"),
                        ),
                        # issue #190：档案事实落库做溯源（渲染文本由这些事实拼出）
                        profile_facts=(
                            json.dumps(item.get("profile_facts"), ensure_ascii=False)
                            if item.get("profile_facts") else None
                        ),
                        profile_facts_updated_at=(
                            datetime.utcnow() if item.get("profile_facts") else None
                        ),
                        source=source,
                    )
                    db.add(character)
                    await db.flush()

                    if is_organization:
                        organization = Organization(
                            character_id=character.id,
                            project_id=project.id,
                            power_level=max(0, min(_to_int(item.get("power_level", 50), 50), 100)),
                            member_count=0,
                            location=item.get("location"),
                            motto=item.get("motto"),
                            color=item.get("color"),
                        )
                        db.add(organization)
                        await db.flush()
                        organization_name_to_obj[character.name] = organization

                    created_items.append((character, item))
                    character_name_to_obj[character.name] = character
                    existing_names.add(raw_name)
                    created += 1

                # 第三阶段：创建角色关系（relationships_array / relationships）
                for character, item in created_items:
                    if character.is_organization:
                        continue

                    relationships_data = item.get("relationships_array")
                    if not isinstance(relationships_data, list):
                        legacy_relationships = item.get("relationships")
                        relationships_data = legacy_relationships if isinstance(legacy_relationships, list) else []

                    for rel in relationships_data:
                        if not isinstance(rel, dict):
                            continue

                        target_name = (rel.get("target_character_name") or "").strip()
                        if not target_name:
                            continue

                        target_char = character_name_to_obj.get(target_name)
                        if not target_char or target_char.is_organization:
                            continue
                        if target_char.id == character.id:
                            continue

                        pair = (character.id, target_char.id)
                        if pair in relationship_pairs:
                            continue

                        raw_types = rel.get("relationship_types")
                        if not isinstance(raw_types, list):
                            raw_types = [rel.get("relationship_type")]
                        type_names = []
                        for raw in raw_types:
                            name = normalize_relationship_type_name(raw)
                            if name and not is_probably_proper_noun_type(name):
                                type_names.append(name)
                        type_names = normalize_relationship_type_set(type_names)
                        relationship_name = "、".join(type_names) or "未知关系"
                        relationship_name = relationship_name[:100]
                        intimacy_level = max(-100, min(_to_int(rel.get("intimacy_level", 50), 50), 100))
                        status = (rel.get("status") or "active")[:20]
                        description = rel.get("description")
                        if description is not None:
                            description = str(description)

                        unordered_pair = frozenset({character.id, target_char.id})
                        all_symmetric = bool(type_names) and all(
                            is_symmetric_relationship_type(t) for t in type_names
                        )
                        matched_symmetric: Optional[CharacterRelationship] = None
                        if all_symmetric:
                            incoming_type_set = set(type_names)
                            for existing_rel in rel_by_pair.get(unordered_pair, []):
                                existing_types = rel_types_by_id.get(existing_rel.id, [])
                                if (set(existing_types) & incoming_type_set) or (
                                    existing_types
                                    and all(is_symmetric_relationship_type(t) for t in existing_types)
                                ):
                                    matched_symmetric = existing_rel
                                    break

                        if matched_symmetric is not None:
                            if matched_symmetric.source == "manual":
                                continue
                            merged_types = normalize_relationship_type_set(
                                rel_types_by_id.get(matched_symmetric.id, []) + type_names
                            )
                            type_ids = await resolve_relationship_type_ids(
                                db,
                                project.id,
                                merged_types,
                                source="import",
                                max_auto_types=MAX_PROJECT_TYPES_PER_IMPORT,
                            )
                            await sync_relationship_links(db, matched_symmetric, type_ids, merge=True)
                            rel_types_by_id[matched_symmetric.id] = merged_types
                            if merged_types:
                                merged_name = "、".join(merged_types)[:100]
                                matched_symmetric.relationship_name = merged_name
                                if merged_name in relationship_type_map:
                                    matched_symmetric.relationship_type_id = relationship_type_map[merged_name]
                            if (
                                matched_symmetric.intimacy_level is None
                                and intimacy_level is not None
                            ):
                                matched_symmetric.intimacy_level = intimacy_level
                            elif (
                                matched_symmetric.intimacy_level is not None
                                and intimacy_level is not None
                                and matched_symmetric.intimacy_level != intimacy_level
                            ):
                                matched_symmetric.intimacy_level = round(
                                    (matched_symmetric.intimacy_level + intimacy_level) / 2
                                )
                            if description:
                                desc_clean = description.strip()
                                existing_desc = (matched_symmetric.description or "").strip()
                                if desc_clean and desc_clean not in existing_desc:
                                    matched_symmetric.description = (
                                        f"{existing_desc}\n{desc_clean}" if existing_desc else desc_clean
                                    )
                            continue

                        rel_obj = CharacterRelationship(
                            project_id=project.id,
                            character_from_id=character.id,
                            character_to_id=target_char.id,
                            relationship_type_id=relationship_type_map.get(relationship_name),
                            relationship_name=relationship_name,
                            intimacy_level=intimacy_level,
                            status=status,
                            description=description,
                            source="ai",
                        )
                        db.add(rel_obj)
                        await db.flush()
                        type_ids = await resolve_relationship_type_ids(
                            db,
                            project.id,
                            type_names,
                            source="import",
                            max_auto_types=MAX_PROJECT_TYPES_PER_IMPORT,
                        )
                        await sync_relationship_links(db, rel_obj, type_ids)
                        relationship_pairs.add(pair)
                        rel_by_pair.setdefault(unordered_pair, []).append(rel_obj)
                        rel_types_by_id[rel_obj.id] = list(type_names)

                # 第四阶段：创建组织成员关系（优先使用角色上的 organization_memberships）
                # issue #172：两处解析失败原本是静默 continue，导致 organization_member_count 恒为 0
                # 且无从排查；现在每条都计入 requested/resolved/unresolved 并把名字写进本地日志。
                membership_stats = {"requested": 0, "resolved": 0, "unresolved": 0}
                unresolved_membership_names: list[str] = []

                def _note_membership(outcome: Optional[str] = None) -> None:
                    """记一条成员关系：outcome=None 只计 requested，随后再补 resolved/unresolved。"""
                    key = "requested" if outcome is None else outcome
                    membership_stats[key] += 1

                for character, item in created_items:
                    if character.is_organization:
                        continue

                    org_memberships = item.get("organization_memberships")
                    if not isinstance(org_memberships, list):
                        continue

                    for membership in org_memberships:
                        if not isinstance(membership, dict):
                            continue

                        _note_membership()
                        org_name = (membership.get("organization_name") or "").strip()
                        org = organization_name_to_obj.get(org_name) if org_name else None
                        if not org:
                            logger.warning(
                                "拆书导入：成员关系无法解析组织名 %r（角色 %r），已跳过",
                                org_name,
                                character.name,
                            )
                            unresolved_membership_names.append(org_name or "<空组织名>")
                            _note_membership("unresolved")
                            continue

                        pair = (org.id, character.id)
                        if pair in member_pairs:
                            _note_membership("resolved")
                            continue

                        db.add(
                            OrganizationMember(
                                organization_id=org.id,
                                character_id=character.id,
                                position=(membership.get("position") or "成员")[:100],
                                rank=max(0, min(_to_int(membership.get("rank", 0), 0), 10)),
                                loyalty=max(0, min(_to_int(membership.get("loyalty", 50), 50), 100)),
                                joined_at=membership.get("joined_at"),
                                status=(membership.get("status") or "active")[:20],
                                source="ai",
                            )
                        )
                        member_pairs.add(pair)
                        org.member_count = (org.member_count or 0) + 1
                        _note_membership("resolved")

                # 第五阶段：回填组织对象里的 organization_members（按名称补充成员）
                for character, item in created_items:
                    if not character.is_organization:
                        continue

                    org = organization_name_to_obj.get(character.name)
                    if not org:
                        continue

                    member_names_raw = item.get("organization_members")
                    member_names: list[str] = []
                    if isinstance(member_names_raw, list):
                        member_names = [str(name).strip() for name in member_names_raw if str(name).strip()]
                    elif isinstance(member_names_raw, str) and member_names_raw.strip():
                        member_names = [member_names_raw.strip()]

                    for member_name in member_names:
                        _note_membership()
                        member_char = character_name_to_obj.get(member_name)
                        if not member_char or member_char.is_organization:
                            logger.warning(
                                "拆书导入：组织 %r 的成员名 %r 无法解析到角色，已跳过",
                                character.name,
                                member_name,
                            )
                            unresolved_membership_names.append(member_name)
                            _note_membership("unresolved")
                            continue

                        pair = (org.id, member_char.id)
                        if pair in member_pairs:
                            _note_membership("resolved")
                            continue

                        db.add(
                            OrganizationMember(
                                organization_id=org.id,
                                character_id=member_char.id,
                                position="成员",
                                rank=0,
                                loyalty=50,
                                status="active",
                                source="ai",
                            )
                        )
                        member_pairs.add(pair)
                        # issue #172：本阶段新建成员也要同步 member_count，否则组织成员数仍为 0
                        org.member_count = (org.member_count or 0) + 1
                        _note_membership("resolved")

                stats["memberships_requested"] = membership_stats["requested"]
                stats["memberships_resolved"] = membership_stats["resolved"]
                stats["memberships_unresolved"] = membership_stats["unresolved"]
                if unresolved_membership_names:
                    stats["unresolved_membership_names"] = unresolved_membership_names[:20]

                if use_write_lock or commit_writes:
                    await db.commit()
            except Exception:
                if use_write_lock or commit_writes:
                    await db.rollback()
                raise

        return created

    async def _extract_relationship_batch(
        self,
        *,
        batch: list[Any],
        template: str,
        project: Any,
        ai_service: AIService,
        generation_language: Optional[str],
        skipped: list[dict[str, Any]],
        known_characters: str = "（暂无）",
        per_chapter_chars: int = 3600,
    ) -> list[Any]:
        """批量关系抽取；命中内容审核时按章二分降级（issue #168）。

        - 成功 → 返回模型输出的 item 列表；
        - `ai.content_filtered` 且 `len(batch) > 1` → 递归左右两半并按原顺序拼接；
        - `ai.content_filtered` 且只剩单章 → 跳过该章（记入 skipped），返回空列表；
        - 其他异常一律向上抛（非审核类错误不得被降级逻辑吞掉）。
        """
        chapters_text = "\n\n".join(
            f"【第{c.chapter_number}章 {c.title}】\n{_slice_chapter_head_tail(c.content or '', per_chapter_chars)}"
            for c in batch
        )
        prompt = PromptService.format_prompt(
            template,
            title=project.title or "未命名",
            genre=project.genre or "通用",
            known_characters=known_characters,
            chapters_text=chapters_text,
            content_language=generation_language,
        )
        try:
            ai_data = await ai_service.call_with_json_retry(
                prompt=prompt,
                max_retries=2,
                expected_type="array",
                validator=lambda data: _ensure_json_list(data, "relationships_data"),
                reasoning_effort="low",
            )
        except Exception as exc:
            if not _is_content_filtered(exc):
                raise
            if len(batch) <= 1:
                logger.warning(
                    "拆书导入：第 %s 章原文触发内容审核，跳过该章关系抽取",
                    getattr(batch[0], "chapter_number", "?") if batch else "?",
                )
                if batch:
                    _append_skipped_chapter(skipped, getattr(batch[0], "chapter_number", None), "relationships")
                return []
            mid = len(batch) // 2
            left = await self._extract_relationship_batch(
                batch=batch[:mid],
                template=template,
                project=project,
                ai_service=ai_service,
                generation_language=generation_language,
                skipped=skipped,
                known_characters=known_characters,
                per_chapter_chars=per_chapter_chars,
            )
            right = await self._extract_relationship_batch(
                batch=batch[mid:],
                template=template,
                project=project,
                ai_service=ai_service,
                generation_language=generation_language,
                skipped=skipped,
                known_characters=known_characters,
                per_chapter_chars=per_chapter_chars,
            )
            return left + right
        if not isinstance(ai_data, list):
            return []
        cleaned = sanitize_relationships(ai_data)
        if len(cleaned) < len(ai_data):
            logger.info(
                "拆书导入：原文关系批次项级清洗丢弃 %d/%d 条畸形记录",
                len(ai_data) - len(cleaned),
                len(ai_data),
            )
        return cleaned

    async def _extract_relationships_from_chapters(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project: Project,
        chapters: list[Any],
        ai_service: Optional[AIService] = None,
        content_language: Optional[str] = None,
        isolate_batch_sessions: bool = False,
        use_write_lock: bool = False,
        commit_writes: bool = False,
    ) -> dict[str, Any]:
        """从导入章节原文抽取人物关系，补录项目级类型、自动补角色并落库。

        issue #168：上游内容审核拦截（ai.content_filtered）时按章二分降级，
        被拦单章跳过并记入返回值的 skipped_chapters；其他异常照旧上抛。
        先锁外 Map（纯 LLM 抽取），再锁内 Reduce（按原始批次顺序串行写库并 commit）。
        """
        if not chapters:
            return {
                "extracted_relationships": 0,
                "created_types": 0,
                "created_characters": 0,
                "skipped_chapters": [],
            }

        if not isolate_batch_sessions and ai_service is None:
            ai_service = await self._build_user_ai_service(db=db, user_id=user_id)
        template = await PromptService.get_template("RELATIONSHIP_EXTRACTION", user_id, db)
        # 解析最终生成语言：任务级 per-gen override > 用户偏好 > UI 语言 > zh（todo 17）
        generation_language = await resolve_user_generation_language(db, user_id, content_language)

        # 名称来源约束：自动补角色名必须出现在原文中，否则标记 AI 补充。
        # 与模型所见一致：每批喂 3600 字符/章（首尾切片），这里用同一 excerpt 口径做匹配源。
        source_text = self._build_chapter_excerpt(chapters, per_chapter_chars=3600)

        # 预加载角色与关系，便于名称匹配与去重
        chars = (
            await db.execute(select(Character).where(Character.project_id == project.id))
        ).scalars().all()
        char_by_name: dict[str, Character] = {c.name: c for c in chars}
        known_characters_text = _format_known_characters(chars)
        # 别名→角色 精确映射：AI 关系输出用别名（"姐姐"/"小妍"）指代角色时，
        # 解析到既有角色，而不是新建一个重复角色
        alias_to_char: dict[str, Character] = _build_alias_to_char_map(chars)
        relationships = (
            await db.execute(
                select(CharacterRelationship).where(CharacterRelationship.project_id == project.id)
            )
        ).scalars().all()
        # 关系对索引：无视方向（A→B 与 B→A 视为同一对），用于合并判定
        rel_by_pair: dict[frozenset, list[CharacterRelationship]] = {}
        for rel in relationships:
            rel_by_pair.setdefault(frozenset({rel.character_from_id, rel.character_to_id}), []).append(rel)

        # 主角别名映射：仅当文本为明确第一人称且项目已生成主角时才启用。
        # 键覆盖别名 token 及其括号变体（"我（男主角）"等），统一经核心名判定。
        protagonist_name: Optional[str] = None
        full_text = "".join((c.content or "") for c in chapters)
        if self._is_clear_first_person(full_text):
            protagonist_char = next(
                (c for c in chars if c.role_type == "protagonist" and not c.is_organization), None
            )
            if protagonist_char:
                protagonist_name = protagonist_char.name
        alias_map = {name: protagonist_name for name in FIRST_PERSON_ALIAS_TOKENS if protagonist_name}

        extracted_count = 0
        created_type_count = 0
        created_char_count = 0
        skipped: list[dict[str, Any]] = []
        batch_size = 5

        # 存在度门禁（issue #184）：自动补角色前先统计候选名出现在多少章正文里。
        # 只出现在 1-2 章的"两句领盒饭"角色不建行——它们不会在后续剧情里承接作用，
        # 建行只会占用角色表、档案同步预算和 MAX_IMPORTED_CHARACTERS_PER_IMPORT 名额。
        # 计数按需惰性计算并缓存：候选名通常只有几十个，章节正文已在内存里。
        _mention_chapter_cache: dict[str, int] = {}

        def _chapter_mentions(name: str) -> int:
            if not name:
                return 0
            cached = _mention_chapter_cache.get(name)
            if cached is None:
                cached = sum(1 for chapter in chapters if name in (chapter.content or ""))
                _mention_chapter_cache[name] = cached
            return cached

        # ---- Map 段（锁外）：受控并发逐批 LLM 抽取，零 DB 写 ----
        # 每个并发批使用不可变项目快照与独立 skipped_local，按原始批次顺序合并，
        # 保证乱序返回时 Reduce 结果与串行一致。
        project_snapshot = _ProjectSnapshot(
            id=str(getattr(project, "id", "") or ""),
            title=str(getattr(project, "title", "") or ""),
            genre=str(getattr(project, "genre", "") or ""),
            theme=str(getattr(project, "theme", "") or ""),
            narrative_perspective=str(getattr(project, "narrative_perspective", "") or ""),
        )
        concurrency = _resolve_import_llm_concurrency()
        semaphore = asyncio.Semaphore(concurrency)
        batch_slices = [
            chapters[start:start + batch_size]
            for start in range(0, len(chapters), batch_size)
        ]

        async def _run_batch(batch: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
            async with semaphore:
                batch_skipped_local: list[dict[str, Any]] = []
                if isolate_batch_sessions:
                    async with self._open_step_session(user_id) as batch_db:
                        batch_ai = ai_service or await self._build_user_ai_service(
                            db=batch_db, user_id=user_id
                        )
                        items = await self._extract_relationship_batch(
                            batch=batch,
                            template=template,
                            project=project_snapshot,
                            ai_service=batch_ai,
                            generation_language=generation_language,
                            skipped=batch_skipped_local,
                            known_characters=known_characters_text,
                        )
                else:
                    items = await self._extract_relationship_batch(
                        batch=batch,
                        template=template,
                        project=project_snapshot,
                        ai_service=ai_service,
                        generation_language=generation_language,
                        skipped=batch_skipped_local,
                        known_characters=known_characters_text,
                    )
                return (items if isinstance(items, list) else []), batch_skipped_local

        batch_tasks = [
            asyncio.create_task(_run_batch(batch)) for batch in batch_slices
        ]
        try:
            batch_results = await asyncio.gather(*batch_tasks)
        except BaseException:
            for batch_task in batch_tasks:
                if not batch_task.done():
                    batch_task.cancel()
            await asyncio.gather(*batch_tasks, return_exceptions=True)
            raise

        all_batch_items: list[Any] = []
        for items, batch_skipped_local in batch_results:
            all_batch_items.extend(items)
            skipped.extend(batch_skipped_local)

        # ---- Reduce 段（锁内）：按原始批次顺序串行写库并提交 ----
        async with self._step_write_guard(user_id, use_lock=use_write_lock):
            try:
                for item in all_batch_items:
                    if not isinstance(item, dict):
                        continue
                    char_a = (item.get("character_a") or "").strip()
                    char_b = (item.get("character_b") or "").strip()
                    if not char_a or not char_b:
                        continue

                    # 第一人称别名映射：仅在明确第一人称且找到主角时启用（alias_map 非空）。
                    # 映射发生在自动补角色之前，保证"我"不会被创建成新角色；
                    # 映射后两端相同的（如"我"-"我"）由下方 char_a == char_b 兜底跳过。
                    # 括号变体（"我（男主角）"）经核心名判定映射到主角；映射未启用时保持原名。
                    char_a = alias_map.get(char_a) or (
                        protagonist_name if protagonist_name and _is_first_person_alias_name(char_a) else char_a
                    )
                    char_b = alias_map.get(char_b) or (
                        protagonist_name if protagonist_name and _is_first_person_alias_name(char_b) else char_b
                    )
                    if char_a == char_b:
                        continue

                    type_names_raw = item.get("relationship_types")
                    if not isinstance(type_names_raw, list):
                        type_names_raw = [item.get("relationship_type")]
                    type_names: list[str] = []
                    for raw in type_names_raw:
                        name = normalize_relationship_type_name(raw)
                        if name and not is_probably_proper_noun_type(name):
                            type_names.append(name)
                    type_names = normalize_relationship_type_set(type_names)
                    if not type_names:
                        continue

                    # 自动补角色：只在确实不存在时创建，且受上限保护。
                    # 未映射的别名 token 及括号变体（如第一人称但未找到主角）也不得创建为角色。
                    # 别名命中的名字（alias_to_char 中有映射）视为已有角色，不触发创建。
                    for name in (char_a, char_b):
                        if (
                            name not in char_by_name
                            and name not in alias_to_char
                            and not _is_first_person_alias_name(name)
                            and not _is_generic_epithet(name)
                            and _chapter_mentions(name) >= _MIN_CHAPTERS_FOR_AUTO_CHARACTER
                            and created_char_count < MAX_IMPORTED_CHARACTERS_PER_IMPORT
                        ):
                            # 档案字段一律留空：关系抽取的输出契约（RELATIONSHIP_EXTRACTION）
                            # 里根本没有 personality/background/appearance/age/gender，
                            # 此前这里的 item.get(...) 恒为 None，而把 evidence 塞进 personality
                            # 只会得到"原文碎片"。建档后由档案同步
                            # （character_profile_sync_service，依据章节原文、无据留空）回填。
                            new_char = Character(
                                project_id=project.id,
                                name=name[:100],
                                role_type="supporting",
                                # 名称来源约束：原文中出现 → imported；编造名 → AI 补充标记
                                source="imported" if _name_appears_in_source(name, source_text) else SOURCE_AI_AUGMENTED,
                            )
                            db.add(new_char)
                            await db.flush()
                            char_by_name[name] = new_char
                            created_char_count += 1

                    source_char = _resolve_character_by_name_or_alias(
                        char_a, char_by_name=char_by_name, alias_to_char=alias_to_char
                    )
                    target_char = _resolve_character_by_name_or_alias(
                        char_b, char_by_name=char_by_name, alias_to_char=alias_to_char
                    )
                    if not source_char or not target_char or source_char.is_organization or target_char.is_organization:
                        continue

                    type_ids = await resolve_relationship_type_ids(
                        db,
                        project.id,
                        type_names,
                        source="import",
                        max_auto_types=MAX_PROJECT_TYPES_PER_IMPORT,
                    )
                    created_type_count += len(type_ids)

                    # 合并规则：同一对角色（无视方向）且来源在白名单内（含 import）即合并，
                    # 并集类型链接；但已有的 manual 关系不可被覆盖——只并类型、不追加描述。
                    pair = frozenset({source_char.id, target_char.id})
                    matched: Optional[CharacterRelationship] = None
                    for rel in rel_by_pair.get(pair, []):
                        if rel.source in ("ai", "analysis", "manual", "import"):
                            matched = rel
                            break

                    if matched:
                        # 使用 merge=True 增量并集已存在的全部类型链接，并由 sync_relationship_links
                        # 内部即时 flush 避免 autoflush=False 下同事务多次命中同一关系对触发 UNIQUE 冲突。
                        await sync_relationship_links(db, matched, type_ids, merge=True)
                        if matched.source != "manual":
                            matched.description = _merge_chapter_relationship_note(
                                matched.description,
                                item.get("chapter_number", "?"),
                                item.get("description") or "",
                            )
                        merged = True
                        extracted_count += 1
                    else:
                        merged = False

                    if not merged:
                        rel = CharacterRelationship(
                            project_id=project.id,
                            character_from_id=source_char.id,
                            character_to_id=target_char.id,
                            relationship_name="、".join(type_names),
                            intimacy_level=max(-100, min(int(item.get("intimacy_level", 50) or 50), 100)),
                            status=item.get("status") or "active",
                            description=item.get("description") or item.get("evidence") or "",
                            source="import",
                        )
                        db.add(rel)
                        await db.flush()
                        await sync_relationship_links(db, rel, type_ids)
                        relationships.append(rel)
                        rel_by_pair.setdefault(pair, []).append(rel)
                        extracted_count += 1

                await db.flush()
                if use_write_lock or commit_writes:
                    await db.commit()
            except Exception:
                if use_write_lock or commit_writes:
                    await db.rollback()
                raise

        return {
            "extracted_relationships": extracted_count,
            "created_types": created_type_count,
            "created_characters": created_char_count,
            "skipped_chapters": _finalize_skipped_chapters(skipped),
        }

    async def _extract_style_profile(
        self,
        *,
        db: AsyncSession,
        user_id: str,
        project: Project,
        chapters: list[Any],
        ai_service: Optional[AIService] = None,
        content_language: Optional[str] = None,
        extract_mode: str = "full",
    ) -> dict[str, Any]:
        """从抽样正文抽取文笔画像（issue #254）。

        只归纳、不创作：模型返回结构化 JSON，经 ``validate_style_profile`` 校验后由
        确定性渲染器转成 ``prompt_content``。模型不可用/输出不合法时降级为本地统计
        兜底（``degraded=True``），由调用方决定是否记失败步骤。

        脱敏：日志与 returned ``description`` 只含章号/字数/采样模式，不含原文、
        书名或角色名。
        """
        sample = build_style_sample(chapters, mode=extract_mode)
        sample_chars = int((sample.meta or {}).get("char_count") or 0)
        if sample_chars < SAMPLE_MIN_CHARS:
            # 样本不足时不写画像：避免本地统计的默认值顶掉项目默认风格（issue #254）。
            return {
                "skipped": True,
                "sample_chars": sample_chars,
                "degraded": False,
                "confidence": None,
            }

        # 本地统计只算一次：模型失败兜底与「实测覆盖 metrics」共用同一份结果
        local_profile = local_stats_fallback(sample)
        metrics_sample = build_corpus_sample(chapters)
        measured_metrics = (
            local_profile["metrics"]
            if not metrics_sample.text.strip()
            else local_stats_fallback(metrics_sample)["metrics"]
        )
        fingerprint = analyze_corpus_fingerprint(chapters)
        metrics_distribution = compute_chapter_metric_distribution(chapters)

        batches = build_multi_scene_batches(chapters, mode=extract_mode)
        if not batches:
            batches = [sample]

        merged_numbers: list[int] = []
        merged_ranges: list[dict[str, int]] = []
        merged_chars = 0
        for batch in batches:
            for ch_no in (batch.meta or {}).get("chapter_numbers") or []:
                if ch_no not in merged_numbers:
                    merged_numbers.append(ch_no)
            merged_ranges.extend((batch.meta or {}).get("ranges") or [])
            merged_chars += int((batch.meta or {}).get("char_count") or 0)
        merged_numbers.sort()
        merged_sample = StyleSample(
            text="\n\n".join(batch.text for batch in batches),
            meta={
                "chapter_numbers": merged_numbers,
                "ranges": merged_ranges,
                "char_count": merged_chars,
                "strategy": (batches[0].meta or {}).get("strategy") or "layered",
                "tail": extract_mode == "tail",
                "truncated": any(bool((b.meta or {}).get("truncated")) for b in batches),
            },
        )

        degraded = False
        generation_language = "zh"
        active_sample = merged_sample
        try:
            ai_service = ai_service or await self._build_user_ai_service(db=db, user_id=user_id)
            generation_language = await resolve_user_generation_language(
                db, user_id, content_language
            )
            fingerprint_json = json.dumps(fingerprint, ensure_ascii=False)
            if len(batches) == 1:
                batch = batches[0]
                active_sample = batch
                template = await PromptService.get_template(
                    "BOOK_IMPORT_STYLE_PROFILE_V2", user_id, db
                )
                prompt = PromptService.format_prompt(
                    template,
                    title=project.title or "",
                    genre=project.genre or "",
                    theme=project.theme or "",
                    narrative_perspective=project.narrative_perspective or "",
                    corpus_fingerprint=fingerprint_json,
                    batch_observations="无（单批完整样本）",
                    sampled_text=batch.text,
                    sample_meta=json.dumps(batch.meta, ensure_ascii=False),
                    content_language=generation_language,
                )
                data = await ai_service.call_with_json_retry(
                    prompt=prompt,
                    temperature=0.1,
                    max_tokens=8192,
                    max_retries=3,
                    reasoning_effort="low",
                    expected_type="object",
                    validator=lambda payload: validate_style_profile(
                        payload, sampled_text=batch.text
                    ),
                )
            else:
                batch_template = await PromptService.get_template(
                    "BOOK_IMPORT_STYLE_PROFILE_BATCH", user_id, db
                )

                # 顺序错峰请求，避免并发瞬间触发上游 503 限流；给足 max_tokens 并设 low 思考预算防止推理吃光输出
                observations: list[dict[str, Any]] = []
                for idx, batch_item in enumerate(batches):
                    if idx > 0:
                        await asyncio.sleep(0.35)
                    batch_prompt = PromptService.format_prompt(
                        batch_template,
                        title=project.title or "",
                        genre=project.genre or "",
                        narrative_perspective=project.narrative_perspective or "",
                        sampled_text=batch_item.text,
                        sample_meta=json.dumps(batch_item.meta, ensure_ascii=False),
                        content_language=generation_language,
                    )
                    try:
                        obs = await ai_service.call_with_json_retry(
                            prompt=batch_prompt,
                            temperature=0.1,
                            max_tokens=8192,
                            max_retries=3,
                            reasoning_effort="low",
                            expected_type="object",
                            validator=lambda payload, txt=batch_item.text: validate_batch_observation(
                                payload, sampled_text=txt
                            ),
                        )
                        if isinstance(obs, dict):
                            observations.append(
                                {
                                    "chapters": (batch_item.meta or {}).get("chapter_numbers") or [],
                                    **obs,
                                }
                            )
                    except Exception as batch_exc:
                        if isinstance(batch_exc, ApiError) and (
                            getattr(batch_exc, "status", 0) in (401, 403)
                            or str(getattr(batch_exc, "code", "")).startswith("validation.")
                        ):
                            raise
                        logger.warning(
                            "拆书导入：多场景文笔观察第 %s 批跳过（异常类型 %s，章节 %s）",
                            idx + 1,
                            type(batch_exc).__name__,
                            (batch_item.meta or {}).get("chapter_numbers") or "-",
                        )

                reduce_template = await PromptService.get_template(
                    "BOOK_IMPORT_STYLE_PROFILE_V2", user_id, db
                )
                if not observations:
                    # 极端情况全部批次跳过时，退回单批精简样本再尝试一次 Reduce，避免直接全量退化
                    active_sample = sample
                    fallback_prompt = PromptService.format_prompt(
                        reduce_template,
                        title=project.title or "",
                        genre=project.genre or "",
                        theme=project.theme or "",
                        narrative_perspective=project.narrative_perspective or "",
                        corpus_fingerprint=fingerprint_json,
                        batch_observations="无（由单批代表样本直接归纳）",
                        sampled_text=sample.text,
                        sample_meta=json.dumps(sample.meta, ensure_ascii=False),
                        content_language=generation_language,
                    )
                    data = await ai_service.call_with_json_retry(
                        prompt=fallback_prompt,
                        temperature=0.1,
                        max_tokens=8192,
                        max_retries=3,
                        reasoning_effort="low",
                        expected_type="object",
                        validator=lambda payload: validate_style_profile(
                            payload, sampled_text=sample.text
                        ),
                    )
                else:
                    reduce_prompt = PromptService.format_prompt(
                        reduce_template,
                        title=project.title or "",
                        genre=project.genre or "",
                        theme=project.theme or "",
                        narrative_perspective=project.narrative_perspective or "",
                        corpus_fingerprint=fingerprint_json,
                        batch_observations=json.dumps(observations, ensure_ascii=False),
                        sampled_text="（已由多场景分批观察汇总，请基于全书指纹与分批观察综合归纳）",
                        sample_meta=json.dumps(merged_sample.meta, ensure_ascii=False),
                        content_language=generation_language,
                    )
                    data = await ai_service.call_with_json_retry(
                        prompt=reduce_prompt,
                        temperature=0.1,
                        max_tokens=8192,
                        max_retries=3,
                        reasoning_effort="low",
                        expected_type="object",
                        validator=lambda payload: validate_style_profile(
                            payload, sampled_text=merged_sample.text
                        ),
                    )
        except Exception as exc:
            active_sample = sample
            logger.warning(
                "拆书导入：文笔画像抽取失败，改用本地统计兜底"
                f"（异常类型 {type(exc).__name__}，章节 {active_sample.meta.get('chapter_numbers') or '-'}）"
            )
            data = local_profile
            degraded = True

        if not isinstance(data, dict):
            active_sample = sample
            data = local_profile
            degraded = True

        model_metrics = data.get("metrics") if isinstance(data.get("metrics"), dict) else {}
        deviations = [
            note
            for key, value in measured_metrics.items()
            for note in (_metric_override_note(key, model_metrics.get(key), value),)
            if note
        ]
        if deviations:
            logger.info(
                "文笔画像：metrics 以实测覆盖模型估计（偏差>30%%: %s）",
                ", ".join(deviations),
            )
        merged_data: dict[str, Any] = {**data, "metrics": measured_metrics}
        if int(merged_data.get("version") or 1) >= 2 and fingerprint:
            merged_data["fingerprint"] = fingerprint
        data = reconcile_advice_with_metrics(merged_data, measured_metrics)

        active_chars = int((active_sample.meta or {}).get("char_count") or 0) or sample_chars
        profile_data: dict[str, Any] = {
            **data,
            "source": "local" if degraded else "model",
            "metrics_source": "measured",
        }
        if metrics_distribution:
            profile_data["metrics_distribution"] = metrics_distribution
        anchor_ranges = build_tail_anchor_ranges(chapters)
        return {
            "skipped": False,
            "prompt_content": render_style_profile(
                data,
                active_sample.meta,
                title=project.title or "",
                language=generation_language or "zh",
            ),
            "description": self._describe_style_sample(active_sample, extract_mode),
            "degraded": degraded,
            "confidence": data.get("confidence"),
            "sample_chars": active_chars,
            "profile_data": profile_data,
            "profile_version": int(data.get("version") or 1),
            "ranges": list(active_sample.meta.get("ranges") or []),
            "anchor_ranges": anchor_ranges,
        }

    @staticmethod
    def _describe_style_sample(sample: Any, extract_mode: str) -> str:
        """画像行的 description：只写元信息（章号/字数/采样模式），不含原文（issue #254）。"""
        meta = getattr(sample, "meta", None) or {}
        raw_numbers = meta.get("chapter_numbers") or []
        if isinstance(raw_numbers, (int, float)):
            raw_numbers = [raw_numbers]
        numbers = sorted({
            int(n) for n in raw_numbers
            if isinstance(n, int) or (isinstance(n, str) and str(n).isdigit())
        })
        char_count = meta.get("char_count")
        if not isinstance(char_count, int):
            char_count = len(getattr(sample, "text", "") or "")
        mode_label = "tail 采样" if (meta.get("tail") or extract_mode == "tail") else "全章采样"

        if numbers:
            # [1,2,3,5,9] → "第 1–3、5、9 章"
            parts: list[str] = []
            start = prev = numbers[0]
            for n in numbers[1:]:
                if n == prev + 1:
                    prev = n
                    continue
                parts.append(f"{start}–{prev}" if prev > start else str(start))
                start = prev = n
            parts.append(f"{start}–{prev}" if prev > start else str(start))
            return (
                f"由拆书导入自动抽取，可编辑；样本：第 {'、'.join(parts)} 章"
                f"（共 {char_count} 字，{mode_label}）"
            )
        return f"由拆书导入自动抽取，可编辑；样本：共 {char_count} 字，{mode_label}"

    async def _upsert_project_profile_style(
        self,
        *,
        db: AsyncSession,
        project: Project,
        user_id: str,
        prompt_content: str,
        description: str,
        replace_default: bool,
        allow_overwrite_edited: bool = False,
        profile_data: Optional[dict[str, Any]] = None,
        profile_version: Optional[int] = None,
    ) -> Optional[int]:
        """按 ``preset_id=profile:<project_id>`` 写入/更新项目画像行，返回 style id。

        ``None`` 表示画像行已被用户手改（``profile_edited``）且未获授权覆盖，调用方
        据此提示"保留用户编辑"（issue #254 §5.3）。
        """
        preset_id = profile_preset_id(project.id)
        rows = (
            await db.execute(
                select(WritingStyle).where(
                    WritingStyle.user_id == user_id,
                    WritingStyle.preset_id == preset_id,
                )
            )
        ).scalars().all()
        row = rows[0] if rows else None

        if row is not None and row.style_type == PROFILE_EDITED_STYLE_TYPE and not allow_overwrite_edited:
            logger.info(f"项目 {project.id} 的文笔画像已被用户编辑，跳过覆盖")
            return None

        name = f"文笔画像·{((project.title or '').strip() or '未命名项目')[:20]}"
        profile_json = (
            json.dumps(profile_data, ensure_ascii=False) if profile_data is not None else None
        )
        if row is not None:
            row.name = name
            row.description = description
            row.prompt_content = prompt_content
            row.style_type = PROFILE_STYLE_TYPE
            if profile_json is not None:
                row.profile_json = profile_json
                row.profile_version = profile_version
            style_id = row.id
        else:
            row = WritingStyle(
                user_id=user_id,
                name=name,
                style_type=PROFILE_STYLE_TYPE,
                preset_id=preset_id,
                description=description,
                prompt_content=prompt_content,
                profile_json=profile_json,
                profile_version=profile_version,
                order_index=0,
            )
            db.add(row)
            await db.flush()
            style_id = row.id

        if replace_default:
            # 与 writing_styles.py 的 set-default 同语义：先删后插（每项目唯一）
            await db.execute(
                delete(ProjectDefaultStyle).where(ProjectDefaultStyle.project_id == project.id)
            )
            db.add(ProjectDefaultStyle(project_id=project.id, style_id=style_id))
            await db.flush()

        return style_id

    def _build_summary(self, content: str, max_len: int = 300) -> Optional[str]:
        if not content:
            return None
        normalized = re.sub(r"\s+", " ", content).strip()
        if len(normalized) <= max_len:
            return normalized
        return normalized[:max_len] + "…"

    async def _get_task(self, *, task_id: str, user_id: str) -> _BookImportTask:
        async with self._tasks_lock:
            task = self._tasks.get(task_id)

        if not task:
            raise ApiError(code="not_found.task")
        if task.user_id != user_id:
            raise ApiError(code="forbidden.task_access")
        return task

    def _to_status(self, task: _BookImportTask) -> BookImportTaskStatusResponse:
        return BookImportTaskStatusResponse(
            task_id=task.task_id,
            status=task.status,  # type: ignore[arg-type]
            progress=task.progress,
            message=task.message,
            error=task.error,
            status_code=task.status_code,
            status_params=task.status_params,
            error_code=task.error_code,
            error_params=task.error_params,
            failed_steps=[
                BookImportFailedStep(
                    step_name=f.step_name,
                    step_label=f.step_label,
                    error=f.error_message,
                    retry_count=f.retry_count,
                    error_code=f.error_code,
                    error_params=f.error_params,
                )
                for f in task.failed_steps
            ],
            skipped_chapters=task.skipped_chapters,
            created_at=task.created_at,
            updated_at=task.updated_at,
        )

    def _set_task_state(
        self,
        task: _BookImportTask,
        *,
        status: str,
        progress: int,
        message: Optional[str],
        error: Optional[str] = None,
        code: Optional[str] = None,
        params: Optional[dict] = None,
        error_code: Optional[str] = None,
        error_params: Optional[dict] = None,
    ) -> None:
        """写入任务状态。

        i18n 双通道：code/params 设置时随任务状态记录结构化码（task.status_code/
        status_params），message 原文案字节不变；error_code/error_params 同理记录
        error 文本的结构化码（issue #33）。缺省（None）时各字段清空，与旧版行为
        完全一致。
        """
        task.status = status
        task.progress = max(0, min(100, progress))
        task.message = message
        task.error = error
        task.status_code = code
        task.status_params = params
        task.error_code = error_code
        task.error_params = error_params
        task.updated_at = datetime.utcnow()

    def _check_cancelled(self, task: _BookImportTask) -> None:
        if task.cancelled or task.status == "cancelled":
            raise asyncio.CancelledError("任务已取消")


book_import_service = BookImportService()
