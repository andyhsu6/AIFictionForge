"""角色档案原子事实校验（issue #190 / P1 纯函数层）。

本模块只做三件事，全部是纯函数、无 IO、无日志、无模型调用：

1. ``parse_profile_payload``：判定一份返回是"原子事实格式"还是旧的长文本格式
   （旧格式回退路径，兼容旧提示词/旧项目/同步链路）。
2. ``validate_profile_facts``：校验模型给出的"原子事实 + 原文引用"，只判断
   **可判定真假**的条件——引文在批次正文里字面存在、字段合法、claim 不含
   叙述残留、谓词与字段匹配。
3. ``render_profile``：把通过校验的事实拼成三个自由文本字段。

第一版：字面存在性 + 字段谓词，谓词层是兜底、不是主保证。
真正的保证来自"引文必须在原文里字面存在"这一条；谓词（关系断言句式、
事件短语）只是挡住最明显的错位，**不判断纯语义错位**（门派归属写进外貌
这类），也不能替代模型按字段理解语义。
"""

from __future__ import annotations

import difflib
import json
import os
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

# issue #190：档案改走「原子事实 + 原文引用」的总开关，所有写入路径共用这一处。
# 线上回退旧提示词（三段长文本 + 启发式门禁）：PROFILE_FACTS_PROMPT=0。
PROFILE_FACTS_PROMPT_ENABLED = os.getenv("PROFILE_FACTS_PROMPT", "1").strip().lower() not in {
    "0",
    "false",
    "off",
    "no",
}

FACT_FIELDS = ("personality", "background", "appearance", "preferences")  # current_state 由章节分析链路拥有，不在范围内
MIN_QUOTE_CHARS = 8
# 80：原子事实是「一条可判真假的短断言」，不是句子；上限过紧会把
# 「身份 + 师承 + 关键经历」这类合法短事实挡在门外（issue #221）。
MAX_CLAIM_CHARS = 80
MAX_FACTS_PER_FIELD = 6
# 按字段的渲染条数上限：background 承载身份/师承/经历，信息密度最高；
# appearance 靠 4-6 条覆盖体态/容貌/衣着，preferences 只留少量稳定习惯，再多就是堆叠。
# personality 放宽到 8：全量重算时具体特质容易因配额过紧被挤出（issue #221）。
FACT_FIELD_LIMITS = {"personality": 8, "background": 8, "appearance": 6, "preferences": 4}
# personality 推断事实软上限：只在直接证据（inferred=False）填不满配额时补位，
# 避免模型把「行为推断出的性格」堆满整个字段、挤掉有原文直述的具体特质（issue #221）。
MAX_INFERRED_PERSONALITY_FACTS = 2
# 纯中文性格词条的二元组 Jaccard 近义阈值：「克己自律」/「克己自束」= 0.50，
# 低于此值视为不同特质；仅用于 personality 且两条均为纯中文 ≥4 字（issue #221）。
PERSONALITY_NEAR_SYNONYM_JACCARD = 0.5
# 性格双字词干簇通用前后缀停用表：这些前缀/后缀本身不代表同一性格特质（issue #375）。
_GENERIC_PERSONALITY_PREFIXES = frozenset(
    {
        "性情", "性格", "为人", "待人", "行事", "颇为", "十分", "极其",
        "生性", "天性", "内心", "表面", "对外", "对内", "习惯",
    }
)
_GENERIC_PERSONALITY_SUFFIXES = frozenset({"之人", "性格", "性情", "态度", "作风", "风格"})
# L4 纯中文近似句字符相似度阈值（issue #375）。
NEAR_SENTENCE_SIMILARITY_THRESHOLD = 0.80
_APPROX_MARKERS = ("约", "左右", "上下", "余", "多")
_CN_NUMERAL_RE = re.compile(r"[零一二两三四五六七八九十百千万]+")
_MINOR_MODIFIER_RE = re.compile(r"(?:一[只个把条柄件身枚颗双副套]|之)")
# 组织档案只保留 background 与 appearance（issue #210）：性格与习惯偏好都属于
# 组织不应拥有的个体特征，代码层按 kind 硬丢弃，不依赖提示词。
ORG_EXCLUDED_FIELDS = frozenset({"personality", "preferences"})
# background 首尾双锚配额：最早确立的 3 条核心身世永久锁定不被挤出，后 5 条按最新里程碑滚动
BACKGROUND_ANCHOR_SLOTS = 3
BACKGROUND_ROLLING_SLOTS = 5

# claim 里出现这些字符说明模型还在写句子/多句叙述，不是原子事实
_BANNED_CLAIM_CHARS = "。！？；!?;\n\r"

# 关系断言句式：说明把"关系"当成"性格"（如「某角色之妻」「与丈夫并称双刀」）。
# 只匹配断言结构，不匹配称谓词的任意出现——「视下属如兄弟」是性格，不是关系。
_RELATION_ASSERTION_RE = re.compile(
    r"(之[妻夫子女父母兄姐弟妹]"
    r"|的(丈夫|妻子|夫君|娘子|父亲|母亲|儿子|女儿|师父|师傅|师兄|师姐|师弟|师妹)"
    r"|(?:与|和|跟)(?:丈夫|妻子|夫君|娘子|父亲|母亲|兄弟|姐妹|师父|师傅|师兄|师姐|师弟|师妹))"
)

# 事件短语：出现在 personality 里说明把"发生过的事"当成了"性格"。
# 刻意用短语而非单字：单字「杀」会误杀「杀伐果断」「冷面杀手」，
# 单字「婚」会误杀「婚姻观」，单字「生」会误杀「生性」。
_PERSONALITY_EVENT_PHRASES = (
    "死于",
    "而死",
    "被杀",
    "杀死",
    "杀害",
    "战死",
    "战败",
    "身亡",
    "去世",
    "自尽",
    "获救",
    "被俘",
    "即位",
    "登基",
    "怀孕",
    "出生",
    "嫁人",
    "娶妻",
    "成婚",
    "结婚",
    "复仇",
    "报仇",
)

# 事件短语：出现在 appearance 里说明把"行为/结局"当成了"外貌"。
# 同样不用单字（「战袍」「杀气」都是合法外貌/气质描述）。
_APPEARANCE_EVENT_PHRASES = (
    "死于",
    "被杀",
    "战死",
    "自尽",
    "被俘",
    "杀敌",
    "挥刀",
    "救下",
    "嫁人",
    "娶妻",
)

# 与 str 的 \s 保持一致，额外显式列出全角空格，避免不同实现差异
_WHITESPACE_RE = re.compile(r"[\s\u3000]+")

# 渲染时剥掉的句末标点
_TRAILING_PUNCT = "。！？；"

# 嵌套判定时视为措辞差异的结构助词
_STRUCTURAL_PARTICLES = "的地得"

# 判定「包含关系是不是同一特质」时用的极性标记（见 _folded_contains）。
# 只做保守判定：长串里**通篇**出现任一标记就不折叠。中文的否定标记与中心语
# 之间距离是开放的（副词、能愿动词、后置补语都会插进来，「不」还能出现在中心语
# 之后），按「紧邻前后缀」枚举追不完，所以改成通篇扫描。
_NEGATION_CHARS = "不没无非未勿莫别弗無沒唔甭"
# 反问/疑问同样会把「X」写成「X 过吗」「岂能 X」「焉能 X」
_RHETORICAL_CHARS = "岂焉何"
_QUESTION_CHARS = "吗呢"
_QUESTION_MARKS = ("？", "?")

_STAT_KEYS = (
    "facts_in",
    "facts_accepted",
    "field_invalid",
    "claim_invalid",
    "quote_invalid",
    "quote_not_found",
    "chapter_invalid",
    "inferred_not_allowed",
    "org_personality_dropped",
    "org_preferences_dropped",
    "chapter_corrected",
)


@dataclass
class ProfileFactResult:
    """一次校验的结果。"""

    entity: str
    facts: list[dict]
    stats: dict[str, int]


def _new_stats() -> dict[str, int]:
    stats = {key: 0 for key in _STAT_KEYS}
    stats["payload_invalid"] = 0
    return stats


def normalize_quote(text: str) -> str:
    """去掉全部空白字符（含换行、制表符、全角空格），得到用于字面比对的串。

    这里刻意**不归一标点**：本模块唯一的硬校验是"引文在原文中字面存在"，
    一旦把 `，`/`。` 之类统一，模型编造的近似句子就会通过，硬校验退化成
    启发式猜测，反而更难发现伪造引用。空白属于排版差异，才允许折叠。
    """
    if not isinstance(text, str):
        return ""
    return _WHITESPACE_RE.sub("", text)


def normalize_claim_form(text: str) -> str:
    """claim 的「措辞归一」串，只用于同一字段内判断两条 claim 是否互相嵌套。

    去空白、去标点、去结构助词（的/地/得）——这些只是同一特质的措辞差异：
    「甲庄园的管家」与「甲庄园管家」、「甲之妻、乙之母」与「乙之母」
    说的是同一件事。

    与 ``normalize_quote`` 刻意分开：后者服务于「引文必须在原文里字面存在」这条
    硬校验，归一得越多越容易放过伪造引用；本函数只回答「是不是同一特质的再次
    表述」，**不得**外泄到引文校验路径。
    """
    if not isinstance(text, str):
        return ""
    return "".join(
        char
        for char in text
        if not char.isspace()
        and not unicodedata.category(char).startswith("P")
        and char not in _STRUCTURAL_PARTICLES
    )


def _preferred_text(current: str, candidate: str) -> str:
    """归一串相同的两条里挑哪条做渲染文本：信息量优先，其次与顺序无关。"""
    def key(text: str) -> tuple[int, int, str]:
        return (len(text.replace("、", "")), -text.count("、"), text)

    return candidate if key(candidate) > key(current) else current


def _folded_contains(outer: str, inner: str) -> bool:
    """``inner`` 是否可作为 ``outer`` 的重复表述被吸收。

    字面包含不足以判定重复：

    1. **否定与反问**：「克制」被「不克制」「克制不了」「并不十分克制」包含，
       「耐心」被「耐心全无」「不太耐心」包含，说的都是相反或另一件事；按字面
       吸收会静默删掉较短的一条，让档案断言反转。中文否定标记与中心语的距离是
       开放的（`不克制` / `克制不了` / `并不十分克制` / `未必克制`），按紧邻
       前后缀枚举追不完，所以改成**通篇扫描**：长串里出现任一否定语素或反问
       标记就不折叠。代价是少数含这些字的正常短语不再合并（宁可少合并，不要写反）。
       **已知残余**：词汇性否定（「失去X」「缺乏X」「难以X」「否认X」）不含标记字，
       不在闸内——它们属开放词类，穷举需要句法分析，与「确定性纯函数」的定位冲突；
       当前语料零命中，如将来出现，用 ``measure_fact_dedupe.py`` 复核后按需扩表。
    2. **纯 ASCII 不折叠**：英文没有可依赖的词边界（去标点去空格后更没有了），
       「care」在「careless」里、「friend」在「boyfriend」里，都属于不同词而非
       措辞差异。被吸收的一方是 ASCII 即豁免——混排 claim 里同样没有词边界。
    3. **单字不折叠**：一个字的表述几乎总是恰好在更长的表述里出现，吸收它只会丢信息。
    """
    if inner == outer or len(inner) < 2:
        return False
    if inner.isascii():
        return False
    if any(char in outer for char in _NEGATION_CHARS + _RHETORICAL_CHARS + _QUESTION_CHARS):
        return False
    # 上游 normalize_claim_form 已剥掉全部标点，这两条只是防御：直接调用本函数
    # （例如测量脚本）传入未归一文本时仍然成立。
    if any(mark in outer for mark in _QUESTION_MARKS):
        return False
    return inner in outer


def _is_pure_cjk(text: str) -> bool:
    """``text`` 是否全部由 CJK 统一表意文字（``\\u4e00``–``\\u9fff``）构成。

    含数字、ASCII、标点的混排串不参与近义判定：``"personality特征0"`` 与
    ``"personality特征1"`` 这类模板串的二元组重合度很高，但显然是不同条目。
    """
    if not text:
        return False
    return all("\u4e00" <= char <= "\u9fff" for char in text)


def _cjk_bigram_jaccard(a: str, b: str) -> float:
    """两个纯中文串的二元组 Jaccard 相似度（交集 / 并集）。

    只做确定性字面比较，不引入 embedding：性格四字词换一个字的近义堆叠
    （「克己自律」/「克己自束」）二元组交集 2、并集 4 → 0.50；不同特质
    （「性情沉稳」/「果断决绝」）交集为 0。少于 2 字的串视为不相似。
    """
    if len(a) < 2 or len(b) < 2:
        return 0.0
    grams_a = {a[i : i + 2] for i in range(len(a) - 1)}
    grams_b = {b[i : i + 2] for i in range(len(b) - 1)}
    union = grams_a | grams_b
    if not union:
        return 0.0
    return len(grams_a & grams_b) / len(union)


def _has_polarity_marker(text: str) -> bool:
    """检测文本是否包含否定、反问或疑问极性标记。"""
    return any(char in text for char in _NEGATION_CHARS + _RHETORICAL_CHARS + _QUESTION_CHARS) or any(
        mark in text for mark in _QUESTION_MARKS
    )


def _strip_minor_modifiers(text: str) -> str:
    """剥离不影响核心语义的轻量修饰词（如量词「一只」或文言助词「之」）。"""
    return _MINOR_MODIFIER_RE.sub("", text)


def _chinese_numerals_conflict(a: str, b: str) -> bool:
    """两条纯中文串的中文数字是否存在实质冲突（issue #375）。

    精确数字不同（「三路」vs「五路」）必须判定冲突、严禁合并；
    仅当双方各含 1 处中文数字、至少一方带约数标记，且满足约数包含
    （「二十三四」包含「二十三」或「二十四」）时放行合并。
    """
    nums_a = _CN_NUMERAL_RE.findall(a)
    nums_b = _CN_NUMERAL_RE.findall(b)
    if not nums_a or not nums_b or nums_a == nums_b:
        return False
    if len(nums_a) == 1 and len(nums_b) == 1:
        has_approx = any(marker in a or marker in b for marker in _APPROX_MARKERS)
        if has_approx:
            na, nb = nums_a[0], nums_b[0]
            long_n, short_n = (na, nb) if len(na) >= len(nb) else (nb, na)
            if len(long_n) == len(short_n) + 1 and (
                short_n == long_n[:-1] or short_n == long_n[:-2] + long_n[-1]
            ):
                return False
    return True


def _near_sentence_duplicate(form_a: str, form_b: str) -> bool:
    """L4：两条纯中文 ``normalize_claim_form`` 串是否互为 1-2 字差异近似句（issue #375）。"""
    if form_a == form_b:
        return False
    if len(form_a) < 5 or len(form_b) < 5:
        return False
    if not (_is_pure_cjk(form_a) and _is_pure_cjk(form_b)):
        return False
    if _has_polarity_marker(form_a) or _has_polarity_marker(form_b):
        return False
    if _chinese_numerals_conflict(form_a, form_b):
        return False
    norm_a = _strip_minor_modifiers(form_a)
    norm_b = _strip_minor_modifiers(form_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b or _folded_contains(norm_a, norm_b) or _folded_contains(norm_b, norm_a):
        return True
    return difflib.SequenceMatcher(None, norm_a, norm_b).ratio() >= NEAR_SENTENCE_SIMILARITY_THRESHOLD


def _personality_near_synonym(form_a: str, form_b: str) -> bool:
    """两条 ``normalize_claim_form`` 串是否互为性格近义重复（issue #221 / #375）。

    仅当两条都是纯中文且长度 ≥4 时才比较，短词（「寡言」/「沉默」）与含
    ASCII/数字的模板串一律不折叠；命中否定/反问极性标记一律不折叠。
    在原有 bigram Jaccard 基础上，对 4–5 字纯中文词条补充非通用双字前/后缀词干簇。
    """
    if form_a == form_b:
        return False
    if len(form_a) < 4 or len(form_b) < 4:
        return False
    if not (_is_pure_cjk(form_a) and _is_pure_cjk(form_b)):
        return False
    if _has_polarity_marker(form_a) or _has_polarity_marker(form_b):
        return False
    if _cjk_bigram_jaccard(form_a, form_b) >= PERSONALITY_NEAR_SYNONYM_JACCARD:
        return True
    if 4 <= len(form_a) <= 5 and 4 <= len(form_b) <= 5:
        if form_a[:2] == form_b[:2] and form_a[:2] not in _GENERIC_PERSONALITY_PREFIXES:
            return True
        if form_a[-2:] == form_b[-2:] and form_a[-2:] not in _GENERIC_PERSONALITY_SUFFIXES:
            return True
    return False


def _dedupe_fact_groups(groups: list[dict], *, field: str) -> list[dict]:
    """统一 L3（性格近义/词干簇）与 L4（全字段纯中文近似句）顺序无关去重（issue #375）。

    供 ``render_profile``、``_merge_non_background_facts``、``_merge_background_with_anchors``
    在各自完成 ``_folded_contains`` 真子串折叠后共享调用。
    """
    ordered = sorted(
        groups,
        key=lambda g: (
            0 if not g["inferred"] else 1,
            -len(g["form"]),
            0 if g["is_existing"] else 1,
            g["chapter_or_inf"],
            -len(g["text"].replace("、", "")),
            g["text"].count("、"),
            g["text"],
            g["order_idx"],
        ),
    )
    reps: list[dict] = []
    for g in ordered:
        matched = None
        for rep in reps:
            if rep["inferred"] and not g["inferred"]:
                continue
            if (
                field == "personality" and _personality_near_synonym(rep["form"], g["form"])
            ) or _near_sentence_duplicate(rep["form"], g["form"]):
                matched = rep
                break
        if matched is None:
            reps.append(g)
        else:
            matched["min_pos"] = min(matched["min_pos"], g["min_pos"])
            matched["min_chapter"] = min(matched["min_chapter"], g["min_chapter"])
    return reps


def normalize_chapters(chapters_by_number: dict[int, str]) -> dict[int, str]:
    """把批次正文一次性归一化，供多处引文定位复用（避免逐条事实重复跑正则）。"""
    return {
        number: normalize_quote(content or "")
        for number, content in (chapters_by_number or {}).items()
    }


def _locate(needle: str, normalized_chapters: dict[int, str], claimed: int) -> int | None:
    """在已归一化的批次正文里定位引文；先查 claimed，再按章距升序扫其余章。"""
    if not needle:
        return None
    if claimed in normalized_chapters and needle in normalized_chapters[claimed]:
        return claimed
    others = sorted(
        (number for number in normalized_chapters if number != claimed),
        key=lambda number: (abs(number - claimed), number),
    )
    for number in others:
        if needle in normalized_chapters[number]:
            return number
    return None


def locate_quote(quote: str, chapters_by_number: dict[int, str], claimed: int) -> int | None:
    """在批次正文中定位引文，返回真实章号；找不到返回 None。

    先查 ``claimed`` 章；未命中则按"与 claimed 的距离"升序查其余章——这样
    模型记错章号时能纠正而不是把真实引用丢掉。
    """
    return _locate(normalize_quote(quote), normalize_chapters(chapters_by_number), claimed)


def _is_positive_int(value: Any) -> bool:
    # bool 是 int 的子类，但 True/False 不是合法章号
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _claim_has_banned_text(claim: str) -> bool:
    if any(char in claim for char in _BANNED_CLAIM_CHARS):
        return True
    # 省略号意味着叙述残留（"他……"），不是原子事实
    return "…" in claim


def _claim_matches_field(field: str, claim: str) -> bool:
    """字段谓词兜底：claim 是否与声明字段相容。

    只挡"形状上明显属于另一类"的内容（关系断言、事件短语），
    不判断"门派归属写进外貌"这类纯语义错位——那类问题确定性规则挡不住，
    由"引文必须字面存在"与提示词约束负责，不在这一层假装能解决。
    """
    if field == "personality":
        if _RELATION_ASSERTION_RE.search(claim):
            return False
        if any(phrase in claim for phrase in _PERSONALITY_EVENT_PHRASES):
            return False
    elif field == "appearance":
        if any(phrase in claim for phrase in _APPEARANCE_EVENT_PHRASES):
            return False
    return True


def validate_profile_facts(
    payload: Any,
    chapters_by_number: dict[int, str],
    *,
    kind: str = "character",
) -> ProfileFactResult:
    """逐条校验实体事实，丢弃不合格的条目并计数，不抛异常。

    ``kind="organization"`` 时 ``personality`` 一律丢弃（计入
    ``org_personality_dropped``）：组织不设性格字段，见 issue #210。
    每条事实任一条件不满足即丢弃并计入对应统计；只有全部通过才进入 facts。
    """
    stats = _new_stats()

    if not isinstance(payload, dict):
        stats["payload_invalid"] = 1
        return ProfileFactResult(entity="", facts=[], stats=stats)

    raw_name = payload.get("name")
    entity = raw_name if isinstance(raw_name, str) else ""

    raw_facts = payload.get("facts")
    if not isinstance(raw_facts, list):
        stats["payload_invalid"] = 1
        return ProfileFactResult(entity=entity, facts=[], stats=stats)

    stats["facts_in"] = len(raw_facts)
    normalized_chapters = normalize_chapters(chapters_by_number)
    accepted: list[dict] = []

    for raw in raw_facts:
        # 非对象条目没有 field 可判，归入 field_invalid
        if not isinstance(raw, dict):
            stats["field_invalid"] += 1
            continue

        field = raw.get("field")
        if field not in FACT_FIELDS:
            stats["field_invalid"] += 1
            continue

        # 组织只保留 background 与 appearance（issue #210）：模型分不清「组织作风」
        # 与「作为/资源/结构/立场」，也分不清「成员个人习惯」与「组织特征」，
        # 三轮实测放宽与收紧都会写出不该有的字段。
        # 这里按 kind 硬丢弃，不依赖提示词——提示词只是让模型少产出，代码才是保证。
        if kind == "organization" and field in ORG_EXCLUDED_FIELDS:
            if field == "personality":
                stats["org_personality_dropped"] += 1
            else:
                stats["org_preferences_dropped"] += 1
            continue

        claim = raw.get("claim")
        if (
            not isinstance(claim, str)
            or not claim.strip()
            or _claim_has_banned_text(claim)
            or len(claim) > MAX_CLAIM_CHARS
        ):
            stats["claim_invalid"] += 1
            continue

        quote = raw.get("quote")
        if not isinstance(quote, str) or len(normalize_quote(quote)) < MIN_QUOTE_CHARS:
            stats["quote_invalid"] += 1
            continue

        claimed = raw.get("chapter_number")
        chapter_ok = _is_positive_int(claimed)
        # 章号非法时仍允许定位（定位失败优先计 quote_not_found），用 0 作为参考点
        located = _locate(normalize_quote(quote), normalized_chapters, claimed if chapter_ok else 0)
        if located is None:
            stats["quote_not_found"] += 1
            continue
        if not chapter_ok:
            stats["chapter_invalid"] += 1
            continue

        if not _claim_matches_field(field, claim):
            stats["claim_invalid"] += 1
            continue

        inferred = raw.get("inferred") is True
        if inferred and field != "personality":
            # 背景/外貌必须是原文直述，不接受推断
            stats["inferred_not_allowed"] += 1
            continue

        if located != claimed:
            stats["chapter_corrected"] += 1

        stats["facts_accepted"] += 1
        accepted.append(
            {
                "field": field,
                "claim": claim,
                "quote": quote,
                "chapter_number": located,
                "inferred": inferred,
            }
        )

    return ProfileFactResult(entity=entity, facts=accepted, stats=stats)


def render_profile(facts: list[dict], *, kind: str = "character") -> dict[str, str]:
    """把通过校验的事实渲染成 ``personality``/``background``/``appearance`` 文本。

    同一字段内做两级去重（都是确定性纯函数，无 IO、无模型调用）：

    1. **精确去重**：按 ``normalize_quote(claim)``，先到先留；
    2. **嵌套去重**（issue #201 第 2 项）：按 ``normalize_claim_form``（去空白、
       标点、结构助词）比较。归一串完全相同（只差标点或「的」）合并为一条、保留
       原文较长者；若甲的归一串是乙的归一串的**真子串**，丢弃甲、保留乙——同存
       只是同义堆叠。否定语境（「甲」与「不甲」）、纯 ASCII 形式、单字表述一律
       不折叠，理由见 ``_folded_contains``。三条以上互相嵌套时保留最长者，
       长度相等但内容不同的串不会互为真子串，因此不会互相吞并。

    这是确定性的字面比较，不做语义判断，所以它只回答「这一条是不是另一条的
    子串」。刻意不用语义相似度（embedding）：前序实测本地 ONNX 模型对真库 claim
    全配对时，人工确认过的真实重复相似度低于 0.89 进不了候选档，而 0.90 档里
    过半是误合并、0.95 档一条都抓不到——误合并率远高于字面规则。两种口径都能用
    ``backend/scripts/measure_fact_dedupe.py`` 重跑复核。

    两级去重**之后**才按 ``FACT_FIELD_LIMITS`` 截断（被合并掉的重复不占配额），
    每字段用 `、` 连接；渲染前剥一次句末标点（`。！？；`），仍为空则跳过该字段；
    没有事实返回 ``{}``。

    排序取存活项所在簇的最早位置；多父簇按「最短的包含者」定归属，因此同一批
    事实的**存活集合**与输入顺序无关，但多父簇场景下的相对次序不保证等于源顺序。
    复杂度 O(n²)：落库路径已按字段封顶，单批 payload 未封顶时仍可正常运行。

    ``kind="organization"`` 时不出 ``ORG_EXCLUDED_FIELDS``（personality / preferences）
    对应的段：这两个字段对组织已取消（issue #210），这里再兜一道，保证即使调用方
    绕过了 validate 也不会渲染出来。其余字段的渲染规则与角色相同。
    """
    buckets: dict[str, list[tuple[int, str, str, bool]]] = {field: [] for field in FACT_FIELDS}
    seen: dict[str, set[str]] = {field: set() for field in FACT_FIELDS}

    # 阶段 1：按字段收集 + 精确去重
    for fact in facts or []:
        if not isinstance(fact, dict):
            continue
        field = fact.get("field")
        if field not in FACT_FIELDS:
            continue
        if kind == "organization" and field in ORG_EXCLUDED_FIELDS:
            continue
        claim = fact.get("claim")
        if not isinstance(claim, str):
            continue

        key = normalize_quote(claim)
        if not key or key in seen[field]:
            continue
        seen[field].add(key)

        text = claim.strip().rstrip(_TRAILING_PUNCT).strip()
        form = normalize_claim_form(text)
        if not form:
            continue
        buckets[field].append((len(buckets[field]), text, form, fact.get("inferred") is True))

    rendered: dict[str, str] = {}
    for field, entries in buckets.items():
        if not entries:
            continue

        # 阶段 2：嵌套去重。entries 条数个位数，两两比较足够。
        # 2a. 归一串相同 → 同一特质的措辞差异（只差标点或「的」）：保留信息量最大的一条，
        #     也就是原文最长者（长度相同取先到的），位置取该组里最早的。
        #     非推断优先：同归于一条时，inferred=False 的表述不会被 inferred=True 顶掉。
        groups: list[dict] = []
        by_form: dict[str, dict] = {}
        for pos, text, form, inferred in entries:
            group = by_form.get(form)
            if group is None:
                group = {
                    "form": form,
                    "pos": pos,
                    "text": text,
                    "inferred": inferred,
                }
                by_form[form] = group
                groups.append(group)
                continue
            if group["inferred"] and not inferred:
                group["text"] = text
                group["inferred"] = False
            elif group["inferred"] == inferred and _preferred_text(group["text"], text) == text:
                # 择优键不数「、」：连接符本身不是信息，含它的原文反而会与渲染
                # 结果的分隔符混淆（渲染时就是用「、」连接各条）。键里带上原文本身，
                # 保证长度打平时结果也与输入顺序无关。
                group["text"] = text
            group["pos"] = min(group["pos"], pos)

        # 2b. 归一串是另一条的**真子串**才折叠；否定上下文与纯 ASCII 形式不折（见
        #     _folded_contains）。三条以上互相嵌套时只有最长者存活。
        #     推断项不得吞掉直接证据（issue #221）：若包含者 inferred=True 而被包含者
        #     inferred=False，保留两条。
        forms = [group["form"] for group in groups]
        survivors = [
            i
            for i, form in enumerate(forms)
            if not any(
                j != i
                and _folded_contains(forms[j], form)
                and not (groups[j]["inferred"] and not groups[i]["inferred"])
                for j in range(len(forms))
            )
        ]

        # 2c. 位置继承：每条被吸收项只归属**最短的**包含它的存活项（同长取更早的），
        #     不能像「凡包含我的都算我的簇」那样合并——一条短串同时被多条长串包含时，
        #     会让互不相关的簇全部塌到同一个位置，把排在后面的独立事实挤出配额。
        sort_pos = {i: groups[i]["pos"] for i in survivors}
        for i, form in enumerate(forms):
            if i in survivors:
                continue
            owners = [j for j in survivors if _folded_contains(forms[j], form)]
            if not owners:
                # 不可能发生：折叠要求严格更短，链长严格递增必有存活项。
                # 若真出现，说明规则被改坏了——宁可少继承一个位置，也不要报错。
                continue
            owner = min(owners, key=lambda j: (len(forms[j]), groups[j]["pos"]))
            sort_pos[owner] = min(sort_pos[owner], groups[i]["pos"])

        survivors.sort(key=lambda i: (sort_pos[i], i))

        # issue #375：所有字段统一经 _dedupe_fact_groups 做顺序无关的 L3/L4 去重，
        # 完成后按簇最早位置还原，保持既有单测输入顺序与配额语义。
        dedupe_inputs = [
            {
                "form": groups[i]["form"],
                "text": groups[i]["text"],
                "inferred": groups[i]["inferred"],
                "is_existing": False,
                "chapter_or_inf": 10**9,
                "order_idx": i,
                "min_pos": sort_pos[i],
                "min_chapter": 10**9,
            }
            for i in survivors
        ]
        reps = _dedupe_fact_groups(dedupe_inputs, field=field)
        reps.sort(key=lambda rep: (rep["min_pos"], rep["order_idx"]))

        limit = FACT_FIELD_LIMITS.get(field, MAX_FACTS_PER_FIELD)
        if field == "personality":
            direct = [rep for rep in reps if not rep["inferred"]]
            inferred_groups = [rep for rep in reps if rep["inferred"]]
            selected = direct[:limit]
            remaining = limit - len(selected)
            if remaining > 0:
                selected = selected + inferred_groups[
                    : min(MAX_INFERRED_PERSONALITY_FACTS, remaining)
                ]
            items = [rep["text"] for rep in selected]
        else:
            items = [rep["text"] for rep in reps[:limit]]
        if items:
            rendered[field] = "、".join(items)

    return rendered


# 旧格式（模型直接给三段长文本）与本模块的字段集合一致，直接复用
LEGACY_PROFILE_FIELDS = FACT_FIELDS


@dataclass
class ParsedProfile:
    """一次 payload 格式判定的结果。

    ``entity``：payload 的 ``name``（非 str 或缺失则为 ``""``）。
    ``mode``：``"facts"`` / ``"legacy"`` / ``"empty"``。
    ``facts``：``mode == "facts"`` 时的原始事实条目，不做校验、不预过滤。
    ``legacy``：``mode == "legacy"`` 时的字段文本，只含非空字段（已 strip）。
    """

    entity: str
    mode: str
    facts: list[dict]
    legacy: dict[str, str]


def parse_profile_payload(payload: Any) -> ParsedProfile:
    """判定一份角色档案返回是"原子事实格式"还是"旧长文本格式"（issue #190 P2）。

    这是旧格式的回退路径：提示词改为输出 ``profile_facts`` 原子事实后，旧项目、
    用户自定义提示词与同步链路仍会给出 ``personality``/``background``/
    ``appearance`` 三段长文本，需要先分清格式再交给下游。

    判定顺序：

    1. 非 dict → ``mode="empty"``，不抛异常；
    2. ``profile_facts``（优先）或 ``facts`` 是非空 list → ``mode="facts"``，
       原始条目原样返回，此时忽略旧文本字段；
    3. 否则收集旧文本字段中的非空字符串（strip 后），非空即 ``mode="legacy"``；
    4. 都没有 → ``mode="empty"``。

    事实条目本身不校验（字段、引文、章号交给 ``validate_profile_facts``），
    空 list 与非 list 都只是"不是事实格式"，继续走旧文本分支，不报错。
    """
    if not isinstance(payload, dict):
        return ParsedProfile(entity="", mode="empty", facts=[], legacy={})

    raw_name = payload.get("name")
    entity = raw_name if isinstance(raw_name, str) else ""

    raw_facts = payload.get("profile_facts")
    if not isinstance(raw_facts, list) or not raw_facts:
        raw_facts = payload.get("facts")
    if isinstance(raw_facts, list) and raw_facts:
        return ParsedProfile(entity=entity, mode="facts", facts=raw_facts, legacy={})

    legacy: dict[str, str] = {}
    for field in LEGACY_PROFILE_FIELDS:
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            legacy[field] = value.strip()

    return ParsedProfile(
        entity=entity,
        mode="legacy" if legacy else "empty",
        facts=[],
        legacy=legacy,
    )


def strip_org_personality(item: dict, facts: list[dict]) -> list[dict]:
    """组织只保留 background 与 appearance（issue #210）：清掉排除字段，并过滤溯源事实。

    提示词只能让模型「少产出」，实测三轮都能被近义词绕过；模型还可能完全无视
    字段说明，直接给出顶层 ``personality``/``preferences``。``validate_profile_facts``
    的 kind 守卫只覆盖 ``facts`` 数组这条车道，所以落库前必须在这里再剥一次。

    函数名保留 ``strip_org_personality`` 以兼容全仓调用方；实际按
    ``ORG_EXCLUDED_FIELDS`` 同时剥离 ``personality`` 与 ``preferences``。

    原地修改 ``item``，返回过滤后的事实列表（调用方负责写回）。
    """
    for field in ORG_EXCLUDED_FIELDS:
        item.pop(field, None)
    return [
        fact
        for fact in facts or []
        if not (isinstance(fact, dict) and fact.get("field") in ORG_EXCLUDED_FIELDS)
    ]


def filter_org_profile_values(values: dict, is_organization: bool) -> dict:
    """组织只保留 background 与 appearance：从 legacy/同步回传的字段字典里剔除排除字段。"""
    if not is_organization:
        return values
    return {key: value for key, value in values.items() if key not in ORG_EXCLUDED_FIELDS}


def drop_org_personality_field(fields: dict, is_organization: bool) -> dict:
    """组织只保留 background 与 appearance：写入前去掉排除字段（原地修改并返回同一 dict）。

    见 issue #210；这条是 issue #214 补的收口：``strip_org_personality`` 与
    ``filter_org_profile_values`` 拦的是模型/同步/导入导出车道，而人工 API 与
    agent 工具是「人/agent 主动指定」的车道，需要在这里统一再拦一次。
    """
    if is_organization:
        for field in ORG_EXCLUDED_FIELDS:
            fields.pop(field, None)
    return fields


def resolve_profile_fields(
    payload: Any,
    chapters_by_number: dict[int, str],
    *,
    kind: str = "character",
) -> tuple[dict[str, str], dict[str, int], list[dict]]:
    """把一份实体返回解析成可直接落库的档案文本，并给出统计。

    这是 P4 接线的唯一入口，保证三条写入路径用同一套判定：

    - ``facts`` 格式 → 校验 + 渲染，返回只含非空字段的 ``{field: text}``；
    - ``legacy`` / ``empty`` 格式 → 返回空 dict，**调用方保持原行为**
      （旧门禁 ``looks_like_profile_narration`` 仍在旧路径上生效，
      这里不重复判断，避免两套口径打架）。

    统计在 ``validate_profile_facts`` 的 stats 基础上追加：

    - ``payloads_facts`` / ``payloads_legacy`` / ``payloads_empty``：格式计数；
    - ``facts_rendered``：通过校验的事实条数；
    - ``facts_field_personality`` / ``facts_field_background`` /
      ``facts_field_appearance``：各字段通过校验的条数（用于观察覆盖率）。

    第三个返回值是**通过校验的事实本身**（只含 accepted 条目），供落库做溯源
    （``characters.profile_facts``）；legacy/empty 格式返回空列表。
    """
    parsed = parse_profile_payload(payload)
    stats: dict[str, int] = {f"payloads_{parsed.mode}": 1}
    if parsed.mode != "facts":
        return {}, stats, []

    result = validate_profile_facts(
        {"name": parsed.entity, "facts": parsed.facts},
        chapters_by_number,
        kind=kind,
    )
    for key, value in result.stats.items():
        stats[key] = stats.get(key, 0) + value
    for fact in result.facts:
        key = f"facts_field_{fact.get('field')}"
        stats[key] = stats.get(key, 0) + 1
    stats["facts_rendered"] = len(result.facts)

    return render_profile(result.facts, kind=kind), stats, result.facts


def _fact_chapter_sort_key(fact: dict, fallback_idx: int) -> tuple[int, int]:
    ch = fact.get("chapter_number")
    if isinstance(ch, int) and not isinstance(ch, bool) and ch > 0:
        return (ch, fallback_idx)
    return (10**9, fallback_idx)


def _chapter_or_inf(fact: dict) -> int:
    """排序用的章号：合法正整数取自身，缺失/非法视作无穷大（排在最后）。"""
    ch = fact.get("chapter_number")
    if isinstance(ch, int) and not isinstance(ch, bool) and ch > 0:
        return ch
    return 10**9


def _merge_non_background_facts(
    items: list[tuple[bool, int, dict]], field: str, limit: int
) -> list[dict]:
    """``personality`` / ``appearance`` / ``preferences`` 的去重、排序与截断。

    ``items`` 是 ``(is_existing, order_idx, fact)`` 三元组：``is_existing`` 标记
    该条来自已有溯源（全量重算时会被重跑覆盖），``order_idx`` 是输入顺序。

    处理分四步（issue #221）：

    1. **精确 + 嵌套子串去重**（与 ``_merge_background_with_anchors`` 同构）：按
       ``normalize_claim_form`` 归组，同组保留 ``inferred=False`` 与 ``_preferred_text``；
       再折叠真子串，但推断项**不得**吞掉直接证据。
    2. **性格近义去重**（仅 ``personality``）：按优先级扫描，命中纯中文二元组
       Jaccard 阈值的后到项丢弃。
    3. **证据优先 + 具体度排序截断**：直接证据先占配额，排序键为
       ``(-有效长度, 已有优先, 章号, 原序)``——全量重算时新抽的短抽象词挤不掉
       原有具体事实；``personality`` 仅当直接证据未满配额时才用推断项补位，
       且最多 ``MAX_INFERRED_PERSONALITY_FACTS`` 条。
    4. **输出排序**：``(是否推断, 章号, 原序)``，直接证据在前、时间线清晰、
       多次重算结果一致。
    """
    if not items:
        return []

    # 1a. 归组
    groups: list[dict] = []
    by_form: dict[str, dict] = {}
    for is_existing, order_idx, fact in items:
        claim = str(fact.get("claim") or "").strip().rstrip(_TRAILING_PUNCT).strip()
        form = normalize_claim_form(claim)
        if not form:
            continue
        inferred = fact.get("inferred") is True
        group = by_form.get(form)
        if group is None:
            group = {
                "form": form,
                "order_idx": order_idx,
                "is_existing": is_existing,
                "inferred": inferred,
                "fact": dict(fact),
                "text": claim,
            }
            by_form[form] = group
            groups.append(group)
            continue

        group["is_existing"] = group["is_existing"] or is_existing
        group["order_idx"] = min(group["order_idx"], order_idx)
        if group["inferred"] and not inferred:
            # 非推断优先：直接证据的表述覆盖推断表述
            group["fact"] = dict(fact)
            group["text"] = claim
            group["inferred"] = False
        elif group["inferred"] == inferred:
            if _preferred_text(group["text"], claim) == claim:
                group["fact"] = dict(fact)
                group["text"] = claim
        # 推断项不得把已有章号洗成缺失：保留已确立的合法章号
        if _chapter_or_inf(group["fact"]) == 10**9 and _chapter_or_inf(fact) < 10**9:
            group["fact"]["chapter_number"] = fact.get("chapter_number")

    # 1b. 嵌套子串折叠；推断项不得吞掉直接证据
    forms = [group["form"] for group in groups]
    survivors = [
        i
        for i, form in enumerate(forms)
        if not any(
            j != i
            and _folded_contains(forms[j], form)
            and not (groups[j]["inferred"] and not groups[i]["inferred"])
            for j in range(len(forms))
        )
    ]

    # 2. 统一 L3（性格近义/词干簇）与 L4（全字段纯中文近似句）去重（issue #375）
    dedupe_inputs = [
        {
            "form": groups[i]["form"],
            "text": groups[i]["text"],
            "inferred": groups[i]["inferred"],
            "is_existing": groups[i]["is_existing"],
            "chapter_or_inf": _chapter_or_inf(groups[i]["fact"]),
            "order_idx": groups[i]["order_idx"],
            "min_pos": groups[i]["order_idx"],
            "min_chapter": _chapter_or_inf(groups[i]["fact"]),
            "payload": i,
        }
        for i in survivors
    ]
    reps = _dedupe_fact_groups(dedupe_inputs, field=field)
    survivors = [rep["payload"] for rep in reps]

    # 3. 直接证据优先 + 具体度排序截断
    #    全量重算时 is_existing 标记的旧具体事实优先于同等长度的新事实，
    #    避免重跑把原有丰富事实换成更短的抽象词。
    def _select_key(i: int) -> tuple:
        return (
            -len(forms[i]),
            0 if groups[i]["is_existing"] else 1,
            _chapter_or_inf(groups[i]["fact"]),
            groups[i]["order_idx"],
        )

    direct = sorted(
        (i for i in survivors if not groups[i]["inferred"]), key=_select_key
    )
    inferred_items = sorted(
        (i for i in survivors if groups[i]["inferred"]), key=_select_key
    )

    selected = direct[:limit]
    if field == "personality" and len(selected) < limit:
        quota = min(MAX_INFERRED_PERSONALITY_FACTS, limit - len(selected))
        selected = selected + inferred_items[:quota]

    # 4. 输出排序：直接事实在前、章号升序、原序兜底
    selected.sort(
        key=lambda i: (
            0 if not groups[i]["inferred"] else 1,
            _chapter_or_inf(groups[i]["fact"]),
            groups[i]["order_idx"],
        )
    )

    result: list[dict] = []
    for i in selected:
        fact = dict(groups[i]["fact"])
        fact["claim"] = groups[i]["text"]
        fact["inferred"] = groups[i]["inferred"]
        result.append(fact)
    return result


def _merge_background_with_anchors(items: list[dict], limit: int) -> list[dict]:
    """background 首尾双锚合并：先做精确/嵌套去重，再锁前 3 条早期身世 + 后 5 条最新履历。"""
    if not items:
        return []

    groups: list[dict] = []
    by_form: dict[str, dict] = {}
    for idx, fact in enumerate(items):
        claim = str(fact.get("claim") or "").strip().rstrip(_TRAILING_PUNCT).strip()
        form = normalize_claim_form(claim)
        if not form:
            continue
        group = by_form.get(form)
        if group is None:
            group = {"form": form, "idx": idx, "fact": dict(fact), "text": claim}
            by_form[form] = group
            groups.append(group)
            continue
        old_ch = _fact_chapter_sort_key(group["fact"], group["idx"])[0]
        new_ch = _fact_chapter_sort_key(fact, idx)[0]
        if _preferred_text(group["text"], claim) == claim:
            group["fact"] = dict(fact)
            group["text"] = claim
        if min(old_ch, new_ch) < 10**9:
            group["fact"]["chapter_number"] = min(old_ch, new_ch)
        group["idx"] = min(group["idx"], idx)

    forms = [g["form"] for g in groups]
    survivors = [
        i
        for i, form in enumerate(forms)
        if not any(j != i and _folded_contains(forms[j], form) for j in range(len(forms)))
    ]
    dedupe_inputs = [
        {
            "form": groups[i]["form"],
            "text": groups[i]["text"],
            "inferred": False,
            "is_existing": False,
            "chapter_or_inf": _fact_chapter_sort_key(groups[i]["fact"], groups[i]["idx"])[0],
            "order_idx": groups[i]["idx"],
            "min_pos": groups[i]["idx"],
            "min_chapter": _fact_chapter_sort_key(groups[i]["fact"], groups[i]["idx"])[0],
            "payload": groups[i]["fact"],
        }
        for i in survivors
    ]
    reps = _dedupe_fact_groups(dedupe_inputs, field="background")
    deduped = []
    for rep in reps:
        fact = dict(rep["payload"])
        if rep["min_chapter"] < 10**9:
            fact["chapter_number"] = rep["min_chapter"]
        deduped.append((rep["min_pos"], fact))
    deduped.sort(key=lambda pair: _fact_chapter_sort_key(pair[1], pair[0]))

    if len(deduped) <= limit:
        return [fact for _, fact in deduped]

    anchor_count = min(BACKGROUND_ANCHOR_SLOTS, limit)
    rolling_count = max(0, limit - anchor_count)
    anchors = deduped[:anchor_count]
    rest = deduped[anchor_count:]
    rolling = rest[-rolling_count:] if rolling_count else []
    combined = anchors + rolling
    combined.sort(key=lambda pair: _fact_chapter_sort_key(pair[1], pair[0]))
    return [fact for _, fact in combined]


def merge_profile_facts(
    existing: Any,
    new_facts: list[dict],
    *,
    replace_chapters: Iterable[int] | None = None,
    replace_fields: Iterable[str] | None = None,
) -> str | None:
    """把新事实并入已有溯源 JSON，返回新的 JSON 串（无事实时返回 None）。

    合并规则（issue #221 / #375）：

    - 传入 ``replace_chapters`` 时，先从 ``existing`` 中剔除 ``chapter_number`` 落入该集合
      的旧事实（若同时传入 ``replace_fields``，则仅剔除所选字段；``replace_fields=None``
      表示全部字段，显式空集合不剔除任何字段；无合法章号的历史事实默认保留）。
    - 按 ``(field, normalize_quote(claim))`` 去重；同 key 时保留最新 ``quote`` /
      ``chapter_number``，但**不允许推断覆盖直接证据**：若已有条目
      ``inferred=False`` 而新条目 ``inferred=True``，保持 ``inferred=False``。
    - 对 ``background``：同 key 覆盖时保留最早确立的 ``chapter_number``，先做嵌套去重，
      再采用「前 3 条早期身世锚定 + 后 5 条动态履历滚动」首尾双锚，按章号升序输出；
    - ``personality`` / ``appearance`` / ``preferences``：走
      ``_merge_non_background_facts``——已有具体事实优先于同等长度的新事实，
      ``personality`` 的推断项最多补位 ``MAX_INFERRED_PERSONALITY_FACTS`` 条。
    """
    replace_chapters_set = (
        {ch for ch in replace_chapters if _is_positive_int(ch)}
        if replace_chapters is not None
        else set()
    )
    replace_fields_set = (
        None
        if replace_fields is None
        else {f for f in replace_fields if f in FACT_FIELDS}
    )
    merged: dict[str, list[dict]] = {field: [] for field in FACT_FIELDS}
    seen: dict[str, dict[str, dict]] = {field: {} for field in FACT_FIELDS}
    # 记录同 key 条目的来源与顺序，供 _merge_non_background_facts 判定「已有优先」
    origin: dict[str, dict[str, tuple[bool, int]]] = {field: {} for field in FACT_FIELDS}
    counters = {field: 0 for field in FACT_FIELDS}

    def _add(items: Any, *, is_existing: bool) -> None:
        if not isinstance(items, list):
            return
        for fact in items:
            if not isinstance(fact, dict):
                continue
            field = fact.get("field")
            claim = fact.get("claim")
            if field not in FACT_FIELDS or not isinstance(claim, str):
                continue
            if is_existing and replace_chapters_set:
                ch = fact.get("chapter_number")
                if (
                    _is_positive_int(ch)
                    and ch in replace_chapters_set
                    and (replace_fields_set is None or field in replace_fields_set)
                ):
                    continue
            key = normalize_quote(claim)
            if not key:
                continue
            prev = seen[field].get(key)
            item_copy = dict(fact)
            if field == "background" and prev is not None:
                old_ch = prev.get("chapter_number")
                new_ch = item_copy.get("chapter_number")
                if _is_positive_int(old_ch) and _is_positive_int(new_ch):
                    item_copy["chapter_number"] = min(old_ch, new_ch)
                elif _is_positive_int(old_ch):
                    item_copy["chapter_number"] = old_ch
            if prev is not None and prev.get("inferred") is False:
                # 已有直接证据，新推断不得把它降级；background 同样适用（issue #221）
                item_copy["inferred"] = False
            seen[field][key] = item_copy
            prev_origin = origin[field].get(key)
            if prev_origin is None:
                origin[field][key] = (is_existing, counters[field])
                counters[field] += 1
            else:
                # 同 key 再次出现：已有标记保持（任一侧为已有即视为已有事实）
                origin[field][key] = (prev_origin[0] or is_existing, prev_origin[1])

    if isinstance(existing, str) and existing.strip():
        try:
            _add(json.loads(existing), is_existing=True)
        except (ValueError, TypeError):
            # 溯源是附属信息，损坏时按"没有历史事实"处理，不影响本次写入
            pass
    _add(new_facts, is_existing=False)

    for field in FACT_FIELDS:
        limit = FACT_FIELD_LIMITS.get(field, MAX_FACTS_PER_FIELD)
        values = list(seen[field].items())
        if field == "background":
            ordered = _merge_background_with_anchors(
                [fact for _key, fact in values], limit
            )
            merged[field] = ordered
        else:
            items = [
                (origin[field][key][0], origin[field][key][1], fact)
                for key, fact in values
            ]
            merged[field] = _merge_non_background_facts(items, field, limit)

    facts = [fact for field in FACT_FIELDS for fact in merged[field]]
    if not facts:
        return None
    return json.dumps(facts, ensure_ascii=False)


def assess_field_diff_quality(
    field: str,
    old: str | None,
    new: str | None,
    facts: list[dict] | None = None,
) -> list[str]:
    """评估一次字段变更的降级风险（issue #221），返回预警码列表（无风险返回 ``[]``）。

    只针对「有旧值」的变更评估；新增字段（旧值为空）不算降级：

    - ``"length_drop"``：旧值 ``len(old.strip()) >= 24`` 且新值字数跌破旧值一半；
    - ``"mostly_inferred"``：``field == "personality"`` 且该字段非空 ``facts`` 中
      ``inferred is True`` 占比 > 0.5。

    纯函数，无 IO；调用方（diff preview）决定是否把它挂到差异行上。
    """
    if not isinstance(old, str) or not isinstance(new, str):
        return []
    old_text = old.strip()
    new_text = new.strip()
    if not old_text or not new_text:
        return []

    warnings: list[str] = []
    if len(old_text) >= 24 and len(new_text) < len(old_text) * 0.5:
        warnings.append("length_drop")

    if field == "personality" and isinstance(facts, list):
        field_facts = [
            fact
            for fact in facts
            if isinstance(fact, dict) and fact.get("field") == "personality"
        ]
        if field_facts:
            inferred_count = sum(1 for fact in field_facts if fact.get("inferred") is True)
            if inferred_count / len(field_facts) > 0.5:
                warnings.append("mostly_inferred")

    return warnings
