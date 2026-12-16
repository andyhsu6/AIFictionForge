"""拆书导入三个生成步骤的字段级 schema 校验器。

每个校验器签名均为 ``validator(data: Any) -> None``，与
``AIService.call_with_json_retry(validator=...)`` 钩子兼容：
- 校验通过 → 无返回（返回 None）
- 校验失败 → 抛 ``ValueError``，错误信息必须指明具体违规字段，
  以便注入重试提示后模型能针对性修正

三个步骤：
1. 世界观生成：``validate_world_building``
2. 角色/组织生成（分批）：``validate_characters_batch``
3. 原文关系抽取：``validate_relationships``
"""
import re
from typing import Any

# 角色 role_type 枚举（对应 CHARACTERS_BATCH_GENERATION 模板）
ROLE_TYPE_ENUM = {"protagonist", "supporting", "antagonist"}
# 关系 status 枚举（对应 RELATIONSHIP_EXTRACTION 模板 constraints）
RELATIONSHIP_STATUS_ENUM = {"active", "broken", "past", "complicated"}
# 关系类型数量：至少 1 个，最多 4 个（对应 RELATIONSHIP_EXTRACTION 模板）
RELATIONSHIP_TYPES_RANGE = (1, 4)
# 亲密度合法区间（-100..100，负值表示敌对，对应模板数值范围）
INTIMACY_LEVEL_RANGE = (-100, 100)
# 组织影响力合法区间（对应模板 power_level: 70-95，放宽为 0-100 兜底）
POWER_LEVEL_RANGE = (0, 100)

WORLD_BUILDING_FIELDS = ("time_period", "location", "atmosphere", "rules")


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


# 角色字段质量检查：禁止把正文句子/对话/内心独白原样抄入 personality/background/appearance。
# 保守启发式，只拦截明确"疑似粘贴原文"的信号，避免误伤正常生成的角色设定。
PASTED_NARRATION_ELLIPSIS = ("……", "…")
PASTED_NARRATION_QUOTES = ("「", "」", "『", "』")
PASTED_NARRATION_FIRST_PERSON_MIN_LEN = 60
CHARACTER_FIELD_QUALITY_KEYS = ("personality", "background", "appearance", "preferences")


def _looks_like_pasted_narration(text: str) -> bool:
    """判断字段内容是否疑似从正文抄录的叙述/对话片段（省略号/引号/第一人称长句三个信号）。"""
    if not isinstance(text, str) or not text.strip():
        return False
    if any(mark in text for mark in PASTED_NARRATION_ELLIPSIS):
        return True
    if any(mark in text for mark in PASTED_NARRATION_QUOTES):
        return True
    if (
        len(text) > PASTED_NARRATION_FIRST_PERSON_MIN_LEN
        and "，" in text
        and "我" in text
    ):
        return True
    return False


# 第三人称叙述句的信号：主语 + 因果/转折连词 或 亲属/师门称谓 + 多分句。
# 目的是挡住「因为她和丈夫不仅是夫妻，还是师兄妹，她的骑术和刀法都不在……之下」这类
# 关系/情节叙述被写进「性格特点」——它不是性格，而是剧情复述。
NARRATION_SUBJECTS = ("他", "她", "他们", "她们", "二人", "两人")
NARRATION_MARKERS = ("因为", "所以", "于是", "但是", "然而", "不仅", "而且", "虽然", "可是", "不过", "却")
NARRATION_RELATION_NOUNS = (
    "丈夫", "妻子", "夫君", "娘子", "父亲", "母亲", "儿子", "女儿",
    "师父", "师傅", "师兄", "师姐", "师弟", "师妹", "夫妻", "父子", "母女", "兄弟", "姐妹",
)
NARRATION_MIN_LEN = 30


def looks_like_profile_narration(text: str) -> bool:
    """档案字段（性格/背景/外貌）的内容体检：抄录片段或第三人称剧情复述都算不合格。

    比 `_looks_like_pasted_narration` 多一条「叙述句」判定，用于所有会写档案的路径
    （角色生成校验、档案补全、档案同步），避免同一类错误在不同入口反复出现。
    """
    if _looks_like_pasted_narration(text):
        return True
    if not isinstance(text, str):
        return False
    value = text.strip()
    if len(value) < NARRATION_MIN_LEN or "，" not in value:
        return False
    has_subject = any(token in value for token in NARRATION_SUBJECTS)
    if not has_subject:
        return False
    has_marker = any(token in value for token in NARRATION_MARKERS)
    has_relation = any(token in value for token in NARRATION_RELATION_NOUNS)
    return has_marker or has_relation


def validate_world_building(data: Any) -> None:
    """世界观：必须是 dict，且 time_period/location/atmosphere/rules 四字段均为非空字符串。"""
    if not isinstance(data, dict):
        raise ValueError("字段 world_data 必须是对象（JSON object），实际为 " + type(data).__name__)

    for field in WORLD_BUILDING_FIELDS:
        value = data.get(field)
        if not _is_nonempty_str(value):
            raise ValueError(
                f"字段 {field} 必须是非空字符串，实际为 {value!r}（类型 {type(value).__name__}）"
            )


def _validate_age(value: Any, idx: int) -> None:
    """年龄：int / 数字字符串 / None 均可；其他类型报错。"""
    if value is None or isinstance(value, int):
        return
    if isinstance(value, str) and value.strip().isdigit():
        return
    raise ValueError(f"字段 characters[{idx}].age 必须是整数、数字字符串或 null，实际为 {value!r}")


def validate_characters_batch(data: Any) -> None:
    """角色/组织批量生成：必须是数组；每个对象必须有非空 name，role_type 枚举合法等。"""
    if not isinstance(data, list):
        raise ValueError("字段 characters_data 必须是数组（JSON array），实际为 " + type(data).__name__)

    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"字段 characters[{idx}] 必须是对象，实际为 {type(item).__name__}")

        name = item.get("name")
        if not _is_nonempty_str(name):
            raise ValueError(f"字段 characters[{idx}].name 必须是非空字符串，实际为 {name!r}")

        role_type = item.get("role_type")
        if role_type is not None and role_type not in ROLE_TYPE_ENUM:
            raise ValueError(
                f"字段 characters[{idx}].role_type 枚举值非法: {role_type!r}，"
                f"仅允许 {sorted(ROLE_TYPE_ENUM)}"
            )

        is_organization = item.get("is_organization")
        if is_organization is not None and not isinstance(is_organization, bool):
            raise ValueError(
                f"字段 characters[{idx}].is_organization 必须是布尔值，实际为 {type(is_organization).__name__}"
            )

        _validate_age(item.get("age"), idx)

        for field in CHARACTER_FIELD_QUALITY_KEYS:
            field_value = item.get(field)
            if field_value is not None and not isinstance(field_value, str):
                raise ValueError(
                    f"字段 characters[{idx}].{field} 必须是字符串，实际为 {type(field_value).__name__}"
                )
            if _looks_like_pasted_narration(field_value or ""):
                raise ValueError(
                    f"字段 characters[{idx}].{field} 疑似抄录原文叙述，"
                    f"请勿把正文句子/对话/内心独白原样抄入；无明确描写时请输出空字符串"
                )

        if is_organization:
            power_level = item.get("power_level")
            if power_level is not None:
                if not isinstance(power_level, int) or isinstance(power_level, bool):
                    raise ValueError(
                        f"字段 characters[{idx}].power_level 必须是整数，实际为 {power_level!r}"
                    )
                if not (POWER_LEVEL_RANGE[0] <= power_level <= POWER_LEVEL_RANGE[1]):
                    raise ValueError(
                        f"字段 characters[{idx}].power_level 必须为 {POWER_LEVEL_RANGE[0]}-{POWER_LEVEL_RANGE[1]} 整数，"
                        f"实际为 {power_level}"
                    )


def validate_relationships(data: Any) -> None:
    """原文关系抽取：必须是数组；character_a/character_b 非空且不相等，关系类型 1-4 个等。"""
    if not isinstance(data, list):
        raise ValueError("字段 relationships_data 必须是数组（JSON array），实际为 " + type(data).__name__)

    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"字段 relationships[{idx}] 必须是对象，实际为 {type(item).__name__}")

        char_a = item.get("character_a")
        char_b = item.get("character_b")
        if not _is_nonempty_str(char_a):
            raise ValueError(f"字段 relationships[{idx}].character_a 必须是非空字符串，实际为 {char_a!r}")
        if not _is_nonempty_str(char_b):
            raise ValueError(f"字段 relationships[{idx}].character_b 必须是非空字符串，实际为 {char_b!r}")
        if char_a.strip() == char_b.strip():
            raise ValueError(f"字段 relationships[{idx}].character_a 与 character_b 不能相同: {char_a!r}")

        types = item.get("relationship_types")
        if not isinstance(types, list):
            raise ValueError(
                f"字段 relationships[{idx}].relationship_types 必须是数组，实际为 {type(types).__name__}"
            )
        min_types, max_types = RELATIONSHIP_TYPES_RANGE
        if not (min_types <= len(types) <= max_types):
            raise ValueError(
                f"字段 relationships[{idx}].relationship_types 数量必须为 {min_types}-{max_types} 个，"
                f"实际为 {len(types)} 个"
            )
        for t_idx, rel_type in enumerate(types):
            if not _is_nonempty_str(rel_type):
                raise ValueError(
                    f"字段 relationships[{idx}].relationship_types[{t_idx}] 必须是非空字符串，"
                    f"实际为 {rel_type!r}"
                )

        status = item.get("status")
        if status is not None and status not in RELATIONSHIP_STATUS_ENUM:
            raise ValueError(
                f"字段 relationships[{idx}].status 枚举值非法: {status!r}，"
                f"仅允许 {sorted(RELATIONSHIP_STATUS_ENUM)}"
            )

        intimacy = item.get("intimacy_level")
        if intimacy is not None:
            if not isinstance(intimacy, int) or isinstance(intimacy, bool):
                raise ValueError(
                    f"字段 relationships[{idx}].intimacy_level 必须是整数，实际为 {intimacy!r}"
                )
            lo, hi = INTIMACY_LEVEL_RANGE
            if not (lo <= intimacy <= hi):
                raise ValueError(
                    f"字段 relationships[{idx}].intimacy_level 必须为 {lo}-{hi} 整数，实际为 {intimacy}"
                )


# ---------- 拆书导入：世界设定抽取（issue #242 P0） ----------

# 原文没有交代某方面时模型必须使用该标记，而不是用类型惯例补全。
WORLD_EXTRACTION_NOT_MENTIONED = "原文未提及"
# 字段正文里出现这些空泛标签即视为"没做抽取，只套了类型模板"。
GENERIC_WORLD_PHRASES = (
    "一个充满",
    "架空时代",
    "以现实逻辑为基础",
    "充满冒险",
    "氛围紧张",
    "人物驱动",
)
# 引文长度口径（与 WORLD_BUILDING_EXTRACTION 模板一致，放宽上限避免误伤）。
WORLD_QUOTE_MIN_LEN = 8
WORLD_QUOTE_MAX_LEN = 60
# 非"未提及"字段的最短正文长度：低于该值通常是类型标签而不是设定。
WORLD_FIELD_MIN_LEN = 20


def _chapter_content_map(chapters: Any) -> dict[int, str]:
    """把导入章节列表映射为 章节号 -> 正文（忽略无正文条目）。"""
    mapping: dict[int, str] = {}
    for chapter in chapters or []:
        number = getattr(chapter, "chapter_number", None)
        content = getattr(chapter, "content", "") or ""
        if isinstance(number, int) and content:
            mapping[number] = content
    return mapping


_BRACKET_NOT_MENTIONED_RE = re.compile(
    r"[（(][^（）()]*" + re.escape(WORLD_EXTRACTION_NOT_MENTIONED) + r"[^（）()]*[）)]"
)
_TRAILING_NOT_MENTIONED_RE = re.compile(
    r"(?:[，,；;。.\s]*)[^，,；;。.\n]*"
    + re.escape(WORLD_EXTRACTION_NOT_MENTIONED)
    + r"[。！!；;，,、.\s]*$"
)
_EDGE_PUNCTUATION_RE = re.compile(
    r"^[\s，,。.；;：:、！!？?—\-…]+|[\s，,。.；;：:、！!？?—\-…]+$"
)
_NON_EFFECTIVE_CHAR_RE = re.compile(
    r"[\s，,。.；;：:、！!？?—\-…()（）\[\]【】「」『』\"'“”‘’]+"
)


def normalize_world_building_extraction(data: Any) -> Any:
    """确定性归一化模型对「原文未提及」的括号说明或句尾尾注。

    只剥离两类安全位置：括号内子句、句尾子句；句中夹带保持原样交由
    后续校验拒绝（防止夹带标记绕过 evidence 与长度检查）。
    """
    if not isinstance(data, dict):
        return data

    for field in WORLD_BUILDING_FIELDS:
        text = data.get(field)
        if not isinstance(text, str) or not text.strip():
            continue
        if (
            WORLD_EXTRACTION_NOT_MENTIONED not in text
            or text.strip() == WORLD_EXTRACTION_NOT_MENTIONED
        ):
            continue

        cleaned = _BRACKET_NOT_MENTIONED_RE.sub("", text)
        while True:
            next_cleaned = _TRAILING_NOT_MENTIONED_RE.sub("", cleaned)
            if next_cleaned == cleaned:
                break
            cleaned = next_cleaned

        if WORLD_EXTRACTION_NOT_MENTIONED in cleaned:
            continue

        cleaned = _EDGE_PUNCTUATION_RE.sub("", cleaned).strip()
        if len(_NON_EFFECTIVE_CHAR_RE.sub("", cleaned)) < 4:
            data[field] = WORLD_EXTRACTION_NOT_MENTIONED
        else:
            data[field] = cleaned

    return data


_QUOTE_PUNCT_TRANS = str.maketrans("：，；！？（）", ":,;!?()")


def _normalize_quote_for_match(text: str) -> str:
    """轻度归一化用于引文回查：去除空白与中英文引号差异，统一全半角常见标点。"""
    normalized = (text or "").translate(_QUOTE_PUNCT_TRANS)
    return re.sub(r'[\s"\'“”‘’「」『』]+', "", normalized)


def _find_quote_in_chapters(
    quote_text: str,
    chapter_number: int | None,
    contents: dict[int, str],
) -> int | None:
    """回查引文所在章节号：优先精确匹配指定章，再轻度归一化匹配，最后跨章回查。

    返回命中的章节号；全书均未命中返回 None。
    """
    if not quote_text or not contents:
        return None

    # 1. 指定章号精确匹配
    if isinstance(chapter_number, int) and chapter_number in contents:
        if quote_text in contents[chapter_number]:
            return chapter_number

    norm_quote = _normalize_quote_for_match(quote_text)
    if not norm_quote:
        return None

    # 2. 指定章号轻度归一化匹配（容忍空白/全半角引号差异）
    if isinstance(chapter_number, int) and chapter_number in contents:
        if norm_quote in _normalize_quote_for_match(contents[chapter_number]):
            return chapter_number

    # 3. 跨章回查：先查相邻章，再查全书（模型常把第 N 章记偏成第 N±1 章）
    ordered_chapters = sorted(contents.keys())
    if isinstance(chapter_number, int):
        ordered_chapters.sort(key=lambda ch: (abs(ch - chapter_number), ch))

    for ch in ordered_chapters:
        if ch == chapter_number:
            continue
        if quote_text in contents[ch]:
            return ch

    for ch in ordered_chapters:
        if ch == chapter_number:
            continue
        if norm_quote in _normalize_quote_for_match(contents[ch]):
            return ch

    return None


def sanitize_world_building_extraction(data: Any, chapters: Any) -> dict[str, Any]:
    """条级/字段级清洗世界设定抽取结果：保留已验证字段与引文，仅降级无效部分。

    与旧版一票否决（1 条引文未命中即炸掉全部 4 个字段）不同：
    - 顶层非 dict 仍抛 ValueError（结构硬错）；
    - 每个字段独立判定：仅丢弃未命中的单条引文，只要保留 >=1 条有效引文即保留该字段；
    - 某字段无有效引文、过短或含空泛标签时，仅将该字段降级为「原文未提及」，不连坐其他字段；
    - 支持引文轻度归一化（空白/引号）与跨章回查（自动修正 chapter 编号）。
    """
    if not isinstance(data, dict):
        raise ValueError("字段 world_data 必须是对象（JSON object），实际为 " + type(data).__name__)

    normalize_world_building_extraction(data)

    contents = _chapter_content_map(chapters)
    raw_evidence = data.get("evidence")
    evidence = raw_evidence if isinstance(raw_evidence, dict) else {}

    clean_evidence: dict[str, list[dict[str, Any]]] = {}
    stats: dict[str, Any] = {
        "kept_fields": [],
        "degraded_fields": [],
        "quotes_kept": 0,
        "quotes_dropped": 0,
        "chapter_remapped": 0,
    }

    for field in WORLD_BUILDING_FIELDS:
        value = data.get(field)
        if not _is_nonempty_str(value):
            data[field] = WORLD_EXTRACTION_NOT_MENTIONED
            clean_evidence[field] = []
            continue

        text = value.strip()
        if text == WORLD_EXTRACTION_NOT_MENTIONED:
            data[field] = WORLD_EXTRACTION_NOT_MENTIONED
            clean_evidence[field] = []
            continue

        # 空泛标签 / 句中夹带未提及 / 过短 → 仅降级当前字段，不炸其余字段
        if (
            any(phrase in text for phrase in GENERIC_WORLD_PHRASES)
            or WORLD_EXTRACTION_NOT_MENTIONED in text
            or len(text) < WORLD_FIELD_MIN_LEN
        ):
            data[field] = WORLD_EXTRACTION_NOT_MENTIONED
            clean_evidence[field] = []
            stats["degraded_fields"].append(field)
            continue

        items = evidence.get(field)
        verified_items: list[dict[str, Any]] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    stats["quotes_dropped"] += 1
                    continue
                chapter_number = item.get("chapter")
                if not isinstance(chapter_number, int) or isinstance(chapter_number, bool):
                    chapter_number = None
                quote = item.get("quote")
                if not _is_nonempty_str(quote):
                    stats["quotes_dropped"] += 1
                    continue
                quote_text = quote.strip()
                if len(quote_text) < WORLD_QUOTE_MIN_LEN or len(quote_text) > WORLD_QUOTE_MAX_LEN:
                    stats["quotes_dropped"] += 1
                    continue
                matched_chapter = _find_quote_in_chapters(quote_text, chapter_number, contents)
                if matched_chapter is None:
                    stats["quotes_dropped"] += 1
                    continue
                if chapter_number is not None and matched_chapter != chapter_number:
                    stats["chapter_remapped"] += 1
                verified_items.append({"chapter": matched_chapter, "quote": quote_text})
                stats["quotes_kept"] += 1

        if verified_items:
            data[field] = text
            clean_evidence[field] = verified_items
            stats["kept_fields"].append(field)
        else:
            data[field] = WORLD_EXTRACTION_NOT_MENTIONED
            clean_evidence[field] = []
            stats["degraded_fields"].append(field)

    data["evidence"] = clean_evidence
    return stats


def sanitize_characters_batch(data: Any) -> list[dict[str, Any]]:
    """项级/字段级清洗角色/组织批量生成结果：单条瑕疵局部修复或丢弃，不炸整批。"""
    if not isinstance(data, list):
        raise ValueError("字段 characters_data 必须是数组（JSON array），实际为 " + type(data).__name__)

    cleaned: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not _is_nonempty_str(name):
            continue

        entry = dict(item)
        entry["name"] = name.strip()

        role_type = entry.get("role_type")
        if role_type is not None and role_type not in ROLE_TYPE_ENUM:
            entry["role_type"] = "supporting"

        is_org = entry.get("is_organization")
        if is_org is not None and not isinstance(is_org, bool):
            entry["is_organization"] = bool(is_org)

        age = entry.get("age")
        if age is not None:
            if isinstance(age, bool):
                entry["age"] = None
            elif isinstance(age, int):
                pass
            elif isinstance(age, str) and age.strip().isdigit():
                entry["age"] = age.strip()
            else:
                entry["age"] = None

        for field in CHARACTER_FIELD_QUALITY_KEYS:
            field_value = entry.get(field)
            if field_value is not None and not isinstance(field_value, str):
                entry[field] = None
            elif isinstance(field_value, str) and _looks_like_pasted_narration(field_value):
                entry[field] = ""

        if entry.get("is_organization"):
            power_level = entry.get("power_level")
            if power_level is not None:
                if isinstance(power_level, bool):
                    entry["power_level"] = 50
                else:
                    try:
                        pl_int = int(power_level)
                        entry["power_level"] = max(POWER_LEVEL_RANGE[0], min(pl_int, POWER_LEVEL_RANGE[1]))
                    except (TypeError, ValueError):
                        entry["power_level"] = 50

        cleaned.append(entry)
    return cleaned


def sanitize_relationships(data: Any) -> list[dict[str, Any]]:
    """项级/字段级清洗原文关系抽取结果：单条畸形关系丢弃或钳制，不炸整批。"""
    if not isinstance(data, list):
        raise ValueError("字段 relationships_data 必须是数组（JSON array），实际为 " + type(data).__name__)

    min_types, max_types = RELATIONSHIP_TYPES_RANGE
    lo, hi = INTIMACY_LEVEL_RANGE
    cleaned: list[dict[str, Any]] = []

    for item in data:
        if not isinstance(item, dict):
            continue
        char_a = item.get("character_a")
        char_b = item.get("character_b")
        if not _is_nonempty_str(char_a) or not _is_nonempty_str(char_b):
            continue
        char_a_clean = char_a.strip()
        char_b_clean = char_b.strip()
        if char_a_clean == char_b_clean:
            continue

        raw_types = item.get("relationship_types")
        if isinstance(raw_types, str):
            raw_types = [raw_types]
        if not isinstance(raw_types, list):
            fallback_type = item.get("relationship_type")
            raw_types = [fallback_type] if _is_nonempty_str(fallback_type) else []
        valid_types = [t.strip() for t in raw_types if _is_nonempty_str(t)][:max_types]
        if len(valid_types) < min_types:
            continue

        entry = dict(item)
        entry["character_a"] = char_a_clean
        entry["character_b"] = char_b_clean
        entry["relationship_types"] = valid_types

        status = entry.get("status")
        if status is not None and status not in RELATIONSHIP_STATUS_ENUM:
            entry["status"] = "active"

        intimacy = entry.get("intimacy_level")
        if intimacy is not None:
            if isinstance(intimacy, bool):
                entry["intimacy_level"] = 50
            else:
                try:
                    entry["intimacy_level"] = max(lo, min(int(intimacy), hi))
                except (TypeError, ValueError):
                    entry["intimacy_level"] = 50

        cleaned.append(entry)
    return cleaned


def validate_world_building_extraction(data: Any, chapters: Any) -> None:
    """拆书导入的世界设定抽取严格校验（保留供单测与严格断言调用）。"""
    if not isinstance(data, dict):
        raise ValueError("字段 world_data 必须是对象（JSON object），实际为 " + type(data).__name__)

    normalize_world_building_extraction(data)

    contents = _chapter_content_map(chapters)
    evidence = data.get("evidence")
    if evidence is None:
        evidence = {}
    if not isinstance(evidence, dict):
        raise ValueError("字段 evidence 必须是对象（章节号+引文），实际为 " + type(evidence).__name__)

    for field in WORLD_BUILDING_FIELDS:
        value = data.get(field)
        if not _is_nonempty_str(value):
            raise ValueError(
                f"字段 {field} 必须是非空字符串，实际为 {value!r}（类型 {type(value).__name__}）"
            )
        text = value.strip()

        for phrase in GENERIC_WORLD_PHRASES:
            if phrase in text:
                raise ValueError(
                    f"字段 {field} 出现空泛标签「{phrase}」：必须写原文中的具体专名，不要套类型模板"
                )

        # 只允许"整段就写未提及"的豁免；夹带在段落里的未提及直接拒绝，
        # 否则自造内容只要带上这四个字就能绕过 evidence 与长度检查（issue #251）。
        if WORLD_EXTRACTION_NOT_MENTIONED in text and text != WORLD_EXTRACTION_NOT_MENTIONED:
            raise ValueError(
                f"字段 {field} 不得在段落中夹带「{WORLD_EXTRACTION_NOT_MENTIONED}」："
                "要么整段写该标记，要么写具体设定"
            )
        if text == WORLD_EXTRACTION_NOT_MENTIONED:
            continue
        if len(text) < WORLD_FIELD_MIN_LEN:
            raise ValueError(
                f"字段 {field} 过短（{len(text)} 字，下限 {WORLD_FIELD_MIN_LEN}）："
                f"请写具体设定，或写「{WORLD_EXTRACTION_NOT_MENTIONED}」"
            )

        items = evidence.get(field)
        if not isinstance(items, list) or not items:
            raise ValueError(
                f"字段 {field} 缺少 evidence：每个非「{WORLD_EXTRACTION_NOT_MENTIONED}」字段"
                "必须至少给出一条 {chapter, quote}"
            )
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"字段 {field} 的 evidence[{index}] 必须是对象（chapter/quote）")
            chapter_number = item.get("chapter")
            quote = item.get("quote")
            if not isinstance(chapter_number, int):
                raise ValueError(f"字段 {field} 的 evidence[{index}].chapter 必须是章节号整数")
            if not _is_nonempty_str(quote):
                raise ValueError(f"字段 {field} 的 evidence[{index}].quote 必须是非空字符串")
            quote_text = quote.strip()
            if len(quote_text) < WORLD_QUOTE_MIN_LEN or len(quote_text) > WORLD_QUOTE_MAX_LEN:
                raise ValueError(
                    f"字段 {field} 的 evidence[{index}].quote 长度必须在 "
                    f"{WORLD_QUOTE_MIN_LEN}-{WORLD_QUOTE_MAX_LEN} 字之间（实际 {len(quote_text)}）"
                )
            chapter_text = contents.get(chapter_number)
            if chapter_text is None:
                raise ValueError(
                    f"字段 {field} 的 evidence[{index}].chapter={chapter_number} 不在本次导入章节范围内"
                )
            if quote_text not in chapter_text:
                raise ValueError(
                    f"字段 {field} 的 evidence[{index}].quote 无法在第 {chapter_number} 章正文中逐字找到："
                    "必须逐字复制原文，不得改写、拼接或补字"
                )
