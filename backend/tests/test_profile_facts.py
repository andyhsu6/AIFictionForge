"""profile_facts 纯函数层测试（issue #190 / P1）。"""

import json

import pytest

from app.services.profile_facts import (
    FACT_FIELDS,
    FACT_FIELD_LIMITS,
    MAX_CLAIM_CHARS,
    MAX_FACTS_PER_FIELD,
    MIN_QUOTE_CHARS,
    ProfileFactResult,
    _claim_matches_field,
    locate_quote,
    normalize_quote,
    parse_profile_payload,
    render_profile,
    validate_profile_facts,
)

# 一批"原文"：第 3 章有可定位引文，第 5 章另有一句
CHAPTERS = {
    3: "他听完只是点了点头，没有说话。\n随后转身离开。",
    5: "雨下了一整夜，院子里空无一人。",
}


def _fact(**overrides):
    base = {
        "field": "personality",
        "claim": "性情沉稳",
        "quote": "他听完只是点了点头",
        "chapter_number": 3,
        "inferred": True,
    }
    base.update(overrides)
    return base


# 1. normalize_quote：折叠空白，不归一标点
def test_normalize_quote_collapses_whitespace_only():
    assert normalize_quote("他听完\n\t只是 点了\r点头\u3000") == "他听完只是点了点头"
    assert normalize_quote("他，点头") != normalize_quote("他。点头")
    assert normalize_quote(None) == ""  # type: ignore[arg-type]


# 2. 正常事实通过，chapter_number 保留
def test_valid_fact_accepted():
    result = validate_profile_facts({"name": "角色甲", "facts": [_fact()]}, CHAPTERS)
    assert isinstance(result, ProfileFactResult)
    assert result.entity == "角色甲"
    assert len(result.facts) == 1
    fact = result.facts[0]
    assert fact["field"] == "personality"
    assert fact["claim"] == "性情沉稳"
    assert fact["chapter_number"] == 3
    assert fact["inferred"] is True
    assert result.stats["facts_in"] == 1
    assert result.stats["facts_accepted"] == 1
    assert result.stats["chapter_corrected"] == 0


# 3. 编造的引文
def test_fabricated_quote_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(quote="这句话在原文里根本不存在")]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["quote_not_found"] == 1
    assert result.stats["facts_accepted"] == 0


# 4. 章号写错但引文在别的章存在 → 纠正章号
def test_chapter_number_corrected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(chapter_number=5)]},
        CHAPTERS,
    )
    assert len(result.facts) == 1
    assert result.facts[0]["chapter_number"] == 3
    assert result.stats["chapter_corrected"] == 1
    assert result.stats["facts_accepted"] == 1


def test_locate_quote_prefers_claimed_chapter():
    assert locate_quote("他听完只是点了点头", CHAPTERS, 3) == 3
    assert locate_quote("雨下了一整夜", CHAPTERS, 3) == 5
    assert locate_quote("完全不存在的一句话", CHAPTERS, 3) is None


# 5. 引文过短
def test_short_quote_rejected():
    assert len(normalize_quote("他点头")) < MIN_QUOTE_CHARS
    result = validate_profile_facts({"name": "角色甲", "facts": [_fact(quote="他点头")]}, CHAPTERS)
    assert result.facts == []
    assert result.stats["quote_invalid"] == 1


# 6. claim 含句号 → 叙述残留
def test_claim_with_period_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(claim="性情沉稳。")]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["claim_invalid"] == 1


def test_claim_with_ellipsis_or_too_long_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(claim="他……"), _fact(claim="性" * (MAX_CLAIM_CHARS + 1))]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["claim_invalid"] == 2


# 7. 关系当性格
def test_kinship_claim_in_personality_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(claim="某角色之妻")]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["claim_invalid"] == 1


# 8. 事件当性格
def test_event_claim_in_personality_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(claim="因救主角而死")]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["claim_invalid"] == 1


# 9. 关系断言混在更长短语里
def test_kinship_token_inside_longer_claim_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(claim="武功高强，与丈夫并称双刀")]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["claim_invalid"] == 1


# 9b. 谓词层不得误杀合法性格/外貌（单字标记会杀掉「杀伐果断」这类成语）
def test_legit_trait_phrases_pass_predicate():
    legit = [
        ("personality", "重情重义，视下属如兄弟"),
        ("personality", "杀伐果断，行事果决"),
        ("personality", "冷面杀手"),
        ("personality", "婚姻观保守"),
        ("personality", "生性多疑"),
        ("appearance", "身披战袍"),
        ("appearance", "杀气凛然"),
        ("appearance", "身形瘦削，面色蜡黄"),
    ]
    for field, claim in legit:
        assert _claim_matches_field(field, claim) is True, (field, claim)


# 10. background 不接受 inferred
def test_inferred_not_allowed_outside_personality():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(field="background", claim="出身寒门", inferred=True)]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["inferred_not_allowed"] == 1


def test_background_without_inferred_accepted():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(field="background", claim="出身寒门", inferred=False)]},
        CHAPTERS,
    )
    assert len(result.facts) == 1
    assert result.facts[0]["field"] == "background"


# 11. 外貌里写动作
def test_action_claim_in_appearance_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(field="appearance", claim="挥刀杀敌", inferred=False)]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["claim_invalid"] == 1


# 12. 未知字段
def test_unknown_field_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(field="current_state")]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["field_invalid"] == 1
    assert "current_state" not in FACT_FIELDS


def test_invalid_chapter_number_rejected():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact(chapter_number=0), _fact(chapter_number="3"), _fact(chapter_number=True)]},
        CHAPTERS,
    )
    assert result.facts == []
    assert result.stats["chapter_invalid"] == 3


# 13. render_profile：去重、顿号连接、每字段上限、空输入
def test_render_profile_dedup_and_join():
    facts = [
        {"field": "personality", "claim": "性情沉稳"},
        {"field": "personality", "claim": "性情 沉稳"},  # normalize_quote 后与上一条相同
        {"field": "personality", "claim": "寡言少语。"},
        {"field": "appearance", "claim": "身材修长"},
        {"field": "background", "claim": "   "},
        {"field": "current_state", "claim": "正在逃亡"},
    ]
    rendered = render_profile(facts)
    assert rendered == {
        "personality": "性情沉稳、寡言少语",
        "appearance": "身材修长",
    }


def test_render_profile_caps_per_field():
    facts = [
        {"field": "personality", "claim": f"特质{i}"}
        for i in range(FACT_FIELD_LIMITS["personality"] + 3)
    ]
    rendered = render_profile(facts)
    assert len(rendered["personality"].split("、")) == FACT_FIELD_LIMITS["personality"]


def test_render_profile_empty():
    assert render_profile([]) == {}
    assert render_profile([{"field": "personality", "claim": "。"}]) == {}


# 14. payload 形状不对不抛异常
def test_invalid_payload_shapes():
    for payload in ("不是对象", None, 42, [], {"facts": "不是列表"}):
        result = validate_profile_facts(payload, CHAPTERS)
        assert isinstance(result, ProfileFactResult)
        assert result.facts == []
        assert result.stats["payload_invalid"] == 1
        assert result.stats["facts_accepted"] == 0


def test_stats_always_contain_all_keys():
    result = validate_profile_facts({"name": "角色甲", "facts": []}, CHAPTERS)
    for key in (
        "facts_in",
        "facts_accepted",
        "field_invalid",
        "claim_invalid",
        "quote_invalid",
        "quote_not_found",
        "chapter_invalid",
        "inferred_not_allowed",
        "chapter_corrected",
    ):
        assert result.stats[key] == 0


# 15. parse_profile_payload：事实格式优先，原始条目原样返回
def test_parse_payload_facts_preferred():
    payload = {
        "name": "角色甲",
        "profile_facts": [
            {"field": "personality", "claim": "性情沉稳", "quote": "他听完只是点了点头", "chapter_number": 3, "inferred": True},
        ],
        "personality": "旧格式文本",
    }
    parsed = parse_profile_payload(payload)
    assert parsed.mode == "facts"
    assert parsed.entity == "角色甲"
    assert parsed.facts == payload["profile_facts"]
    assert parsed.facts[0]["inferred"] is True
    assert parsed.facts[0]["chapter_number"] == 3
    assert parsed.legacy == {}


def test_parse_payload_accepts_short_facts_key():
    payload = {"name": "角色甲", "facts": [{"field": "appearance", "claim": "身材修长"}]}
    parsed = parse_profile_payload(payload)
    assert parsed.mode == "facts"
    assert parsed.facts == payload["facts"]


# 16. 旧三字段格式：只收非空字段，值已 strip
def test_parse_payload_legacy_fields():
    parsed = parse_profile_payload(
        {
            "name": "角色甲",
            "personality": "  性情沉稳  ",
            "background": "出身寒门",
            "appearance": "   ",
        }
    )
    assert parsed.mode == "legacy"
    assert parsed.facts == []
    assert parsed.legacy == {"personality": "性情沉稳", "background": "出身寒门"}


# 17. 两种格式同时存在 → facts 优先
def test_parse_payload_facts_beat_legacy_when_both_present():
    parsed = parse_profile_payload(
        {
            "name": "角色甲",
            "profile_facts": [{"field": "personality", "claim": "性情沉稳"}],
            "personality": "性情沉稳",
            "background": "出身寒门",
        }
    )
    assert parsed.mode == "facts"
    assert parsed.legacy == {}


# 18. 空数组不能把旧文本判成 empty
def test_parse_payload_empty_facts_list_falls_back_to_legacy():
    parsed = parse_profile_payload(
        {"name": "角色甲", "profile_facts": [], "personality": "性情沉稳"}
    )
    assert parsed.mode == "legacy"
    assert parsed.facts == []
    assert parsed.legacy == {"personality": "性情沉稳"}


def test_parse_payload_empty_facts_list_without_text_is_empty():
    parsed = parse_profile_payload({"name": "角色甲", "profile_facts": []})
    assert parsed.mode == "empty"
    assert parsed.facts == []
    assert parsed.legacy == {}


# 19. 非 dict 入参不抛异常
def test_parse_payload_non_dict_is_empty():
    for payload in (None, "字符串", [1, 2]):
        parsed = parse_profile_payload(payload)
        assert parsed.mode == "empty"
        assert parsed.entity == ""
        assert parsed.facts == []
        assert parsed.legacy == {}


# 20. 旧字段值非法（空白/非字符串）被忽略
def test_parse_payload_ignores_blank_and_non_str_legacy_values():
    parsed = parse_profile_payload(
        {"name": "角色甲", "personality": "   ", "background": 123, "appearance": "身材修长"}
    )
    assert parsed.mode == "legacy"
    assert parsed.legacy == {"appearance": "身材修长"}


# 21. name 缺失或非字符串
def test_parse_payload_entity_defaults_to_empty_string():
    assert parse_profile_payload({"personality": "性情沉稳"}).entity == ""
    assert parse_profile_payload({"name": 123, "personality": "性情沉稳"}).entity == ""


def test_render_profile_uses_per_field_limits():
    """issue #190：background 承载身份/经历，限额高于 personality；appearance 只留 4 条。"""
    from app.services.profile_facts import FACT_FIELD_LIMITS

    facts = []
    for field, limit in FACT_FIELD_LIMITS.items():
        facts.extend(
            {"field": field, "claim": f"{field}特征{i}"} for i in range(limit + 3)
        )

    rendered = render_profile(facts)

    assert set(rendered) == set(FACT_FIELD_LIMITS)
    for field, limit in FACT_FIELD_LIMITS.items():
        assert len(rendered[field].split("、")) == limit


def test_merge_profile_facts_dedupes_and_prefers_new_value():
    """issue #190：同步回流时事实按 (field, claim) 去重，新值覆盖旧值。"""
    from app.services.profile_facts import merge_profile_facts

    existing = json.dumps(
        [{"field": "personality", "claim": "性情沉稳", "quote": "旧引文", "chapter_number": 1}],
        ensure_ascii=False,
    )
    merged = json.loads(
        merge_profile_facts(
            existing,
            [{"field": "personality", "claim": "性情沉稳", "quote": "新引文", "chapter_number": 9}],
        )
    )

    assert len(merged) == 1
    assert merged[0]["quote"] == "新引文"
    assert merged[0]["chapter_number"] == 9


def test_merge_profile_facts_keeps_only_recent_per_field():
    """issue #221：全量重算时更短的新抽象词不得挤出已有的具体事实，且总数不超限。"""
    from app.services.profile_facts import FACT_FIELD_LIMITS, merge_profile_facts

    limit = FACT_FIELD_LIMITS["appearance"]
    existing = [
        {"field": "appearance", "claim": f"外貌特征{i}", "quote": f"引文{i}", "chapter_number": i}
        for i in range(limit)
    ]
    # 新事实更短：具体度排序下不得挤掉已有的具体外貌
    new = [{"field": "appearance", "claim": "短发", "quote": "新引文", "chapter_number": 99}]

    merged = json.loads(merge_profile_facts(json.dumps(existing, ensure_ascii=False), new))

    claims = [fact["claim"] for fact in merged]
    assert len(claims) == limit
    assert all(fact["claim"].startswith("外貌特征") for fact in merged)
    assert "短发" not in claims


def test_merge_profile_facts_ignores_invalid_and_empty():
    from app.services.profile_facts import merge_profile_facts

    assert merge_profile_facts(None, []) is None
    assert merge_profile_facts("not json", []) is None
    assert merge_profile_facts(None, [{"field": "current_state", "claim": "处境"}]) is None
    assert merge_profile_facts(None, [{"field": "personality"}]) is None


# --------------------------------------------------------------------------- #
# issue #201 第 2 项：render_profile 的嵌套去重（确定性规则，不用语义相似度）
# --------------------------------------------------------------------------- #
def _claims(field: str, *claims: str) -> list[dict]:
    return [{"field": field, "claim": claim} for claim in claims]


def test_normalize_claim_form_strips_punct_and_particles():
    from app.services.profile_facts import normalize_claim_form

    # 只差标点与结构助词 → 同一特质的措辞差异
    assert normalize_claim_form("山庄的管家、") == normalize_claim_form("山庄管家")
    assert normalize_claim_form(None) == ""  # type: ignore[arg-type]
    # 引文校验用的 normalize_quote 语义不受影响（不归一标点）
    assert normalize_quote("他，点头") != normalize_quote("他。点头")


def test_render_profile_nested_dedup_keeps_longer():
    rendered = render_profile(_claims("personality", "隐忍克制", "克制"))
    assert rendered == {"personality": "隐忍克制"}


def test_render_profile_nested_dedup_merges_equal_form():
    # 归一后完全相同（只差结构助词）也合并为一条；保留原文较长者，
    # 与「子串折叠保留最长」保持同一准则（谁活下来不该取决于输入顺序）
    rendered = render_profile(_claims("background", "甲峰管家", "甲峰的管家"))
    assert rendered == {"background": "甲峰的管家"}


def test_render_profile_nested_three_levels_keeps_longest():
    rendered = render_profile(
        _claims("background", "神捕", "六扇门神捕", "六扇门神捕，办案二十年")
    )
    assert rendered == {"background": "六扇门神捕，办案二十年"}


def test_render_profile_nested_dedup_keeps_earliest_position():
    # 被丢弃项的位置让给保留下来的那条：长串虽在第 3 位，仍占据簇内最早的第 1 位
    rendered = render_profile(_claims("personality", "克制", "寡言", "隐忍克制", "沉默"))
    assert rendered == {"personality": "隐忍克制、寡言、沉默"}


def test_render_profile_limit_applies_after_dedup():
    from app.services.profile_facts import FACT_FIELD_LIMITS

    limit = FACT_FIELD_LIMITS["appearance"]
    assert limit == 6
    facts = _claims(
        "appearance",
        "黑衣",  # 被下一条吸收，不应占用配额
        "黑衣与黑长衫",
        "身形瘦削",
        "面无血色",
        "手指纤细",
        "腰间悬剑",
        "鬓角斑白",
    )
    rendered = render_profile(facts)
    items = rendered["appearance"].split("、")
    assert items == [
        "黑衣与黑长衫",
        "身形瘦削",
        "面无血色",
        "手指纤细",
        "腰间悬剑",
        "鬓角斑白",
    ]


def test_render_profile_similar_but_unrelated_phrases_not_merged():
    # 防误合并回归：共字但不互为子串的短语是不同特质
    rendered = render_profile(_claims("personality", "甲家公子", "乙峰之孙"))
    assert rendered == {"personality": "甲家公子、乙峰之孙"}


def test_render_profile_punctuation_only_claims_ignored():
    facts = _claims("personality", "。", "！！", "  ", "的地得")
    facts.append({"field": "appearance", "claim": "。"})
    rendered = render_profile(facts)
    assert "personality" not in rendered
    assert "appearance" not in rendered


def test_render_profile_dedup_is_per_field():
    # 不同字段互不去重：personality 的短串不该吃掉 background 的长串
    facts = _claims("personality", "克制") + _claims("background", "隐忍克制")
    rendered = render_profile(facts)
    assert rendered == {"personality": "克制", "background": "隐忍克制"}


def test_render_profile_is_deterministic():
    facts = _claims("personality", "克制", "寡言", "隐忍克制", "沉默")
    facts += _claims("background", "甲峰管家", "甲峰的管家")
    first = render_profile(facts)
    second = render_profile(facts)
    assert first == second


def test_render_profile_keeps_negated_claim():
    """否定形式不是「措辞差异」：按字面吸收会把档案写成相反结论。

    独立复核给出的反例：短串是长串的子串，但长串带否定标记。
    """
    rendered = render_profile(_claims("personality", "克制", "不克制"))
    assert rendered == {"personality": "克制、不克制"}
    rendered = render_profile(_claims("personality", "耐心", "没有耐心"))
    assert rendered == {"personality": "耐心、没有耐心"}


def test_render_profile_does_not_fold_ascii_claims():
    """纯英文没有可靠词边界，子串折叠会误并不同词。"""
    rendered = render_profile(_claims("personality", "care", "careless"))
    assert rendered == {"personality": "care、careless"}
    rendered = render_profile(_claims("personality", "friend", "boyfriend"))
    assert rendered == {"personality": "friend、boyfriend"}


def test_render_profile_does_not_swallow_single_char_claim():
    """单字表述几乎总是更长的串的子串，吸收它只会丢信息。"""
    rendered = render_profile(_claims("personality", "高", "高大威猛"))
    assert rendered == {"personality": "高、高大威猛"}


def test_render_profile_multi_parent_cluster_does_not_starve_independent_fact():
    """多条长串共享同一个短串时，位置继承不能把独立事实挤出配额。

    旧实现把「凡包含我的都算我的簇」合并，几条存活项全部继承短串的最早位置，
    排在后面的独立事实因此跌出上限。
    """
    limit = FACT_FIELD_LIMITS["appearance"]
    facts = _claims(
        "appearance",
        "黑衣",
        "黑衣与长发",
        "甲之独立特征",
        "黑衣与瘦削",
        "黑衣与苍白",
        "黑衣与纹路",
        "腰间旧伤",  # 独立事实，撑满配额
    )
    items = render_profile(facts)["appearance"].split("、")
    assert len(items) == limit
    assert "甲之独立特征" in items
    # 短串被吸收后不占配额
    assert "黑衣" not in items


def test_render_profile_equal_form_prefers_longer_text_in_any_order():
    """归一串相同的两条，谁活下来不应由输入顺序决定。"""
    forward = render_profile(_claims("background", "甲家管家", "甲家的管家"))
    backward = render_profile(_claims("background", "甲家的管家", "甲家管家"))
    assert forward == backward == {"background": "甲家的管家"}


def test_render_profile_nesting_rejects_postposed_and_detached_negation():
    """否定不总紧贴在中心语前面：后置补语、能愿动词、副词插入都会把意思改反。

    只按「紧邻前后缀」判否定会漏掉这一整类，所以判定改成通篇扫描极性标记。
    """
    for short, long in (
        ("克制", "克制不了"),
        ("耐心", "耐心全无"),
        ("克制", "并不十分克制"),
        ("耐心", "不太耐心"),
        ("克制", "不能克制"),
        ("克制", "未必克制"),
        ("克制", "何曾克制"),
    ):
        rendered = render_profile(_claims("personality", short, long))
        assert rendered == {"personality": f"{short}、{long}"}, (short, long)


def test_render_profile_nesting_skips_mixed_ascii_claim():
    """混排 claim 里的 ASCII 片段同样没有词边界，作为被吸收方一律豁免。"""
    rendered = render_profile(_claims("personality", "AI", "AI与术法"))
    assert rendered == {"personality": "AI、AI与术法"}


def test_render_profile_form_equal_ignores_join_separator_in_choice():
    """择优长度不数「、」：连接符不是信息，且会与渲染分隔符混淆。"""
    forward = render_profile(_claims("personality", "克制隐忍", "克制、隐忍"))
    backward = render_profile(_claims("personality", "克制、隐忍", "克制隐忍"))
    assert forward == backward == {"personality": "克制隐忍"}


# 组织不设 personality（issue #210）：代码层按 kind 硬丢弃，不依赖提示词
def test_organization_personality_fact_is_dropped():
    payload = {
        "name": "组织甲",
        "facts": [
            _fact(),
            _fact(
                field="background",
                claim="雨夜独行",
                quote="雨下了一整夜，院子里空无一人",
                chapter_number=5,
                inferred=False,
            ),
        ],
    }
    result = validate_profile_facts(payload, CHAPTERS, kind="organization")
    assert [f["field"] for f in result.facts] == ["background"]
    assert result.stats["org_personality_dropped"] == 1
    assert result.stats["facts_accepted"] == 1


def test_character_keeps_personality_fact():
    result = validate_profile_facts(
        {"name": "角色甲", "facts": [_fact()]}, CHAPTERS, kind="character"
    )
    assert [f["field"] for f in result.facts] == ["personality"]
    assert result.stats["org_personality_dropped"] == 0


def test_render_profile_omits_personality_for_organization():
    facts = [
        {
            "field": "personality",
            "claim": "隐秘不露",
            "quote": "他听完只是点了点头",
            "chapter_number": 3,
            "inferred": False,
        },
        {
            "field": "background",
            "claim": "雨夜独行",
            "quote": "雨下了一整夜，院子里空无一人",
            "chapter_number": 5,
            "inferred": False,
        },
    ]
    assert "personality" not in render_profile(facts, kind="organization")
    assert render_profile(facts, kind="character")["personality"] == "隐秘不露"


# issue #210：组织 personality 的两处落库前剥离（book import / legacy 回流）
def test_strip_org_personality_drops_field_and_facts():
    from app.services.profile_facts import strip_org_personality

    item = {"name": "组织甲", "personality": "性情沉稳", "background": "山门"}
    facts = [
        {"field": "personality", "claim": "性情沉稳"},
        {"field": "background", "claim": "山门"},
    ]
    kept = strip_org_personality(item, facts)
    assert "personality" not in item
    assert [f["field"] for f in kept] == ["background"]
    assert item["background"] == "山门"


def test_filter_org_profile_values_only_touches_organizations():
    from app.services.profile_facts import filter_org_profile_values

    values = {"personality": "性情沉稳", "background": "山门"}
    assert filter_org_profile_values(values, True) == {"background": "山门"}
    assert filter_org_profile_values(values, False) == values


def test_merge_background_preserves_earliest_three_anchors():
    from app.services.profile_facts import (
        BACKGROUND_ANCHOR_SLOTS,
        FACT_FIELD_LIMITS,
        merge_profile_facts,
    )

    assert BACKGROUND_ANCHOR_SLOTS == 3
    existing = [
        {
            "field": "background",
            "claim": f"第{i}号身世",
            "quote": f"第{i}章原文引文片段",
            "chapter_number": i,
            "inferred": False,
        }
        for i in range(1, 9)
    ]
    new_facts = [
        {
            "field": "background",
            "claim": f"第{i}号身世",
            "quote": f"第{i}章原文引文片段",
            "chapter_number": i,
            "inferred": False,
        }
        for i in range(9, 13)
    ]

    merged = json.loads(
        merge_profile_facts(json.dumps(existing, ensure_ascii=False), new_facts)
    )
    claims = [f["claim"] for f in merged]
    chapters = [f["chapter_number"] for f in merged]

    assert len(merged) == FACT_FIELD_LIMITS["background"] == 8
    assert chapters == [1, 2, 3, 8, 9, 10, 11, 12]
    assert claims[:3] == ["第1号身世", "第2号身世", "第3号身世"]
    assert claims[3:] == ["第8号身世", "第9号身世", "第10号身世", "第11号身世", "第12号身世"]


def test_merge_background_same_key_keeps_earliest_chapter():
    from app.services.profile_facts import merge_profile_facts

    existing = [
        {
            "field": "background",
            "claim": "名门嫡传弟子",
            "quote": "第一章确立出身的原文引文",
            "chapter_number": 1,
            "inferred": False,
        },
        *[
            {
                "field": "background",
                "claim": f"阶段经历{i}",
                "quote": f"第{i}章经历原文引文",
                "chapter_number": i,
                "inferred": False,
            }
            for i in range(2, 11)
        ],
    ]
    new_facts = [
        {
            "field": "background",
            "claim": "名门嫡传弟子",
            "quote": "第二十章再次提及出身的原文",
            "chapter_number": 20,
            "inferred": False,
        }
    ]
    merged = json.loads(
        merge_profile_facts(json.dumps(existing, ensure_ascii=False), new_facts)
    )
    by_claim = {f["claim"]: f for f in merged}
    assert "名门嫡传弟子" in by_claim
    assert by_claim["名门嫡传弟子"]["chapter_number"] == 1
    assert by_claim["名门嫡传弟子"]["quote"] == "第二十章再次提及出身的原文"


def test_merge_background_dedupes_nested_before_anchoring():
    from app.services.profile_facts import merge_profile_facts

    existing = [
        {"field": "background", "claim": "边城守将", "quote": "第一章原文片段甲", "chapter_number": 1, "inferred": False},
        {"field": "background", "claim": "北境边城守将", "quote": "第二章更完整原文片段", "chapter_number": 2, "inferred": False},
        {"field": "background", "claim": "寒门出身", "quote": "第三章原文片段乙", "chapter_number": 3, "inferred": False},
        {"field": "background", "claim": "师承玄铁门", "quote": "第四章原文片段丙", "chapter_number": 4, "inferred": False},
    ]
    new_facts = [
        {"field": "background", "claim": f"后期经历{i}", "quote": f"第{i}章经历引文", "chapter_number": i, "inferred": False}
        for i in range(5, 13)
    ]
    merged = json.loads(
        merge_profile_facts(json.dumps(existing, ensure_ascii=False), new_facts)
    )
    claims = [f["claim"] for f in merged]
    assert "边城守将" not in claims
    assert claims[:3] == ["北境边城守将", "寒门出身", "师承玄铁门"]
    assert len(claims) == 8


def test_preferences_fact_accepted_and_inferred_rejected():
    chapters = {1: "他常年佩一枚旧玉佩，素来喜饮清茶而从不沾酒。"}
    payload = {
        "name": "占位角色",
        "facts": [
            {
                "field": "preferences",
                "claim": "常年佩戴旧玉佩",
                "quote": "他常年佩一枚旧玉佩",
                "chapter_number": 1,
                "inferred": False,
            },
            {
                "field": "preferences",
                "claim": "偏好清淡饮食",
                "quote": "素来喜饮清茶而从不沾酒",
                "chapter_number": 1,
                "inferred": True,
            },
        ],
    }
    result = validate_profile_facts(payload, chapters, kind="character")
    assert [f["claim"] for f in result.facts] == ["常年佩戴旧玉佩"]
    assert result.stats["facts_accepted"] == 1
    assert result.stats["inferred_not_allowed"] == 1
    rendered = render_profile(result.facts, kind="character")
    assert rendered == {"preferences": "常年佩戴旧玉佩"}


def test_organization_drops_preferences_in_validate_render_and_helpers():
    from app.services.profile_facts import (
        ORG_EXCLUDED_FIELDS,
        drop_org_personality_field,
        filter_org_profile_values,
        strip_org_personality,
    )

    assert ORG_EXCLUDED_FIELDS == frozenset({"personality", "preferences"})
    chapters = {1: "青云阁素来喜焚沉香，山门立于城北高崖。"}
    payload = {
        "name": "青云阁",
        "facts": [
            {
                "field": "preferences",
                "claim": "常年喜焚沉香",
                "quote": "青云阁素来喜焚沉香",
                "chapter_number": 1,
                "inferred": False,
            },
            {
                "field": "background",
                "claim": "山门立于城北高崖",
                "quote": "山门立于城北高崖",
                "chapter_number": 1,
                "inferred": False,
            },
        ],
    }
    result = validate_profile_facts(payload, chapters, kind="organization")
    assert [f["field"] for f in result.facts] == ["background"]
    assert result.stats["org_preferences_dropped"] == 1

    # 即使绕过 validate 直接传给 render_profile 也必须硬跳过
    rendered = render_profile(
        [
            {"field": "preferences", "claim": "喜焚沉香"},
            {"field": "background", "claim": "山门立于城北"},
        ],
        kind="organization",
    )
    assert "preferences" not in rendered
    assert rendered == {"background": "山门立于城北"}

    item = {"name": "青云阁", "personality": "隐秘", "preferences": "沉香", "background": "城北"}
    kept = strip_org_personality(
        item,
        [
            {"field": "personality", "claim": "隐秘"},
            {"field": "preferences", "claim": "沉香"},
            {"field": "background", "claim": "城北"},
        ],
    )
    assert "personality" not in item and "preferences" not in item
    assert [f["field"] for f in kept] == ["background"]

    filtered = filter_org_profile_values(
        {"personality": "甲", "preferences": "乙", "background": "丙"}, True
    )
    assert filtered == {"background": "丙"}

    fields = {"personality": "甲", "preferences": "乙", "appearance": "青袍"}
    drop_org_personality_field(fields, True)
    assert fields == {"appearance": "青袍"}


# --------------------------------------------------------------------------- #
# issue #221 第 1b 步：新合并策略与差异质量评估的补全单测
# --------------------------------------------------------------------------- #
def _personality_facts(claims: list[str], inferred: bool) -> list[dict]:
    return [
        {
            "field": "personality",
            "claim": claim,
            "quote": "占位引文片段",
            "chapter_number": 1,
            "inferred": inferred,
        }
        for claim in claims
    ]


def test_merge_personality_prioritizes_direct_over_inferred_and_caps_inferred():
    """直接证据先占配额，推断项只在空位补位且最多 2 条。"""
    from app.services.profile_facts import (
        MAX_INFERRED_PERSONALITY_FACTS,
        merge_profile_facts,
    )

    assert MAX_INFERRED_PERSONALITY_FACTS == 2

    # 6 条 direct + 10 条 inferred：留全部 6 条 direct + 2 条 inferred
    direct_6 = [f"直特质标的{i}" for i in range(6)]
    inferred_10 = [f"推断标的{i}" for i in range(10)]
    merged = json.loads(
        merge_profile_facts(
            None,
            _personality_facts(direct_6, False) + _personality_facts(inferred_10, True),
        )
    )
    kept = [fact["claim"] for fact in merged]
    assert len(merged) == 8
    assert [c for c in kept if c in direct_6] == direct_6
    assert sum(1 for fact in merged if fact["inferred"] is True) == 2

    # 8 条 direct 已填满配额：推断项一条都不补
    direct_8 = [f"直特质标的{i}" for i in range(8)]
    merged = json.loads(
        merge_profile_facts(
            None,
            _personality_facts(direct_8, False) + _personality_facts(inferred_10, True),
        )
    )
    assert [fact["claim"] for fact in merged] == direct_8
    assert all(fact["inferred"] is False for fact in merged)


def test_merge_full_recompute_preserves_richer_existing_concrete_facts():
    """全量重算追加更短的抽象事实时，已有具体事实不被挤出，且重跑结果稳定。"""
    from app.services.profile_facts import merge_profile_facts

    existing = [
        {
            "field": "personality",
            "claim": "刚正不阿且疾恶如仇的性情",
            "quote": "占位旧引文甲",
            "chapter_number": 1,
            "inferred": False,
        },
        {
            "field": "personality",
            "claim": "重情重义且念旧护短",
            "quote": "占位旧引文乙",
            "chapter_number": 2,
            "inferred": False,
        },
        {
            "field": "appearance",
            "claim": "身形瘦削面色蜡黄",
            "quote": "占位旧引文丙",
            "chapter_number": 3,
            "inferred": False,
        },
        {
            "field": "appearance",
            "claim": "常穿洗得发白的青布长衫",
            "quote": "占位旧引文丁",
            "chapter_number": 4,
            "inferred": False,
        },
    ]
    # 全量重算新抽出的短抽象事实
    new_facts = [
        {
            "field": "personality",
            "claim": "多疑",
            "quote": "占位新引文甲",
            "chapter_number": 9,
            "inferred": True,
        },
        {
            "field": "appearance",
            "claim": "清瘦",
            "quote": "占位新引文乙",
            "chapter_number": 9,
            "inferred": False,
        },
    ]

    existing_json = json.dumps(existing, ensure_ascii=False)
    first = merge_profile_facts(existing_json, new_facts)
    claims_first = [fact["claim"] for fact in json.loads(first)]

    # 已有的具体事实不被更短的抽象事实挤出
    assert "刚正不阿且疾恶如仇的性情" in claims_first
    assert "重情重义且念旧护短" in claims_first
    assert "身形瘦削面色蜡黄" in claims_first
    assert "常穿洗得发白的青布长衫" in claims_first

    # 以第一次合并结果为既有溯源再重跑一次：结果完全一致
    second = merge_profile_facts(first, new_facts)
    assert second == first


def test_merge_and_render_dedupes_personality_near_synonyms():
    """纯中文近义四字性格折叠为一条，direct 优先于 inferred；不同特质不误合并。"""
    from app.services.profile_facts import merge_profile_facts

    # render_profile：三条「克己自*」近义折叠成一条，直接证据优先
    rendered = render_profile(
        [
            {"field": "personality", "claim": "克己自律", "inferred": True},
            {"field": "personality", "claim": "克己自束", "inferred": True},
            {"field": "personality", "claim": "克己自缚", "inferred": False},
            {"field": "personality", "claim": "性情沉稳", "inferred": False},
            {"field": "personality", "claim": "果断决绝", "inferred": False},
        ]
    )
    items = rendered["personality"].split("、")
    assert len([item for item in items if item.startswith("克己自")]) == 1
    assert "克己自缚" in items, "direct 表述优先于 inferred"
    assert "性情沉稳" in items and "果断决绝" in items, "不同特质不得误合并"

    # merge_profile_facts 同口径折叠
    merged = json.loads(
        merge_profile_facts(
            None,
            [
                {"field": "personality", "claim": "克己自律", "quote": "占位引文甲", "chapter_number": 1, "inferred": True},
                {"field": "personality", "claim": "克己自束", "quote": "占位引文乙", "chapter_number": 2, "inferred": True},
                {"field": "personality", "claim": "克己自缚", "quote": "占位引文丙", "chapter_number": 3, "inferred": False},
                {"field": "personality", "claim": "性情沉稳", "quote": "占位引文丁", "chapter_number": 3, "inferred": False},
            ],
        )
    )
    claims = [fact["claim"] for fact in merged]
    assert len([c for c in claims if c.startswith("克己自")]) == 1
    assert "克己自缚" in claims
    assert "性情沉稳" in claims


def test_assess_field_diff_quality_flags_length_drop_and_mostly_inferred():
    """length_drop 与 mostly_inferred 的精确触发与正常放行。"""
    from app.services.profile_facts import assess_field_diff_quality

    long_old = "占位旧性格描述文本占位旧性格描述文本占位旧性格描述文本"
    short_new = "占位新性格"

    # 仅长度骤降
    assert (
        assess_field_diff_quality("appearance", long_old, short_new, None)
        == ["length_drop"]
    )

    # 仅推断占比过半（personality）
    facts_mostly_inferred = [
        {"field": "personality", "claim": "甲", "inferred": True},
        {"field": "personality", "claim": "乙", "inferred": True},
        {"field": "personality", "claim": "丙", "inferred": False},
    ]
    assert assess_field_diff_quality(
        "personality", "占位旧", "占位旧", facts_mostly_inferred
    ) == ["mostly_inferred"]

    # 长度骤降 + 推断过半 同时命中
    assert assess_field_diff_quality(
        "personality", long_old, short_new, facts_mostly_inferred
    ) == ["length_drop", "mostly_inferred"]

    # 仅推断过半（非长度骤降）→ 仅 mostly_inferred
    assert assess_field_diff_quality("personality", "占位旧", "占位新", facts_mostly_inferred) == [
        "mostly_inferred"
    ]
    # 无降级 / 无旧值 / 仅长度骤降 / 半数以下推断（<= 0.5）边界
    assert assess_field_diff_quality("appearance", long_old, long_old, None) == []
    assert assess_field_diff_quality("personality", None, short_new, None) == []
    assert assess_field_diff_quality("personality", long_old, short_new, []) == ["length_drop"]
    balanced = [
        {"field": "personality", "claim": "甲", "inferred": True},
        {"field": "personality", "claim": "乙", "inferred": False},
    ]
    assert assess_field_diff_quality("personality", "占位旧", "占位旧", balanced) == []


# --------------------------------------------------------------------------- #
# issue #375 PR 1：merge_profile_facts 按章节与字段替换旧事实
# --------------------------------------------------------------------------- #
def test_merge_profile_facts_replace_chapters_evicts_stale_chapter_facts():
    from app.services.profile_facts import merge_profile_facts

    existing = json.dumps(
        [
            {"field": "background", "claim": "旧版可调遣七十二处暗哨", "chapter_number": 84},
            {"field": "background", "claim": "早年曾任北境参军", "chapter_number": 12},
            {"field": "background", "claim": "无章号历史身世"},
        ],
        ensure_ascii=False,
    )
    new_facts = [
        {"field": "background", "claim": "获授三路暗哨调遣权", "chapter_number": 84},
    ]
    merged = merge_profile_facts(existing, new_facts, replace_chapters={84})
    claims = [f["claim"] for f in json.loads(merged)]
    assert "旧版可调遣七十二处暗哨" not in claims
    assert "获授三路暗哨调遣权" in claims
    assert "早年曾任北境参军" in claims
    assert "无章号历史身世" in claims


def test_merge_profile_facts_replace_chapters_with_empty_new_facts_returns_none():
    from app.services.profile_facts import merge_profile_facts

    existing = json.dumps(
        [{"field": "appearance", "claim": "左额有旧疤", "chapter_number": 10}],
        ensure_ascii=False,
    )
    assert merge_profile_facts(existing, [], replace_chapters=[10]) is None


def test_merge_profile_facts_replace_fields_scopes_eviction_to_selected_fields():
    from app.services.profile_facts import merge_profile_facts

    existing = json.dumps(
        [
            {"field": "background", "claim": "旧版第84章身世", "chapter_number": 84},
            {"field": "appearance", "claim": "旧版第84章外貌", "chapter_number": 84},
        ],
        ensure_ascii=False,
    )
    new_facts = [
        {"field": "background", "claim": "新版第84章身世", "chapter_number": 84},
    ]
    merged = merge_profile_facts(
        existing,
        new_facts,
        replace_chapters={84},
        replace_fields={"background"},
    )
    by_field = {f["field"]: f["claim"] for f in json.loads(merged)}
    assert by_field["background"] == "新版第84章身世"
    assert by_field["appearance"] == "旧版第84章外貌"

    # 显式传入空 replace_fields 集合时不得回退为全字段替换
    kept = merge_profile_facts(existing, [], replace_chapters={84}, replace_fields=set())
    assert len(json.loads(kept)) == 2


# --------------------------------------------------------------------------- #
# issue #375 PR 1：L3 性格双字词干簇 + L4 纯中文近似句去重
# --------------------------------------------------------------------------- #
def test_personality_stem_cluster_dedupes_shared_prefix_and_suffix():
    from app.services.profile_facts import merge_profile_facts

    facts = [
        {"field": "personality", "claim": "清冷如霜", "chapter_number": 1},
        {"field": "personality", "claim": "清冷高傲", "chapter_number": 2},
        {"field": "personality", "claim": "清冷疏离", "chapter_number": 3},
        {"field": "personality", "claim": "清冷孤傲", "chapter_number": 4},
        {"field": "personality", "claim": "心思活络", "chapter_number": 5},
        {"field": "personality", "claim": "心思灵巧", "chapter_number": 6},
        {"field": "personality", "claim": "脑子活络", "chapter_number": 7},
    ]
    merged = json.loads(merge_profile_facts(None, facts))
    rendered = render_profile(facts)
    assert len(merged) == 2
    assert len(rendered["personality"].split("、")) == 2


def test_personality_generic_prefix_and_suffix_not_merged():
    from app.services.profile_facts import merge_profile_facts

    facts = [
        {"field": "personality", "claim": "性情沉稳", "chapter_number": 1},
        {"field": "personality", "claim": "性情刚烈", "chapter_number": 2},
        {"field": "personality", "claim": "果断之人", "chapter_number": 3},
        {"field": "personality", "claim": "谨小之人", "chapter_number": 4},
    ]
    merged = json.loads(merge_profile_facts(None, facts))
    assert len(merged) == 4


def test_l4_near_sentence_dedupe_across_fields_and_background_min_chapter():
    from app.services.profile_facts import merge_profile_facts

    facts = [
        {"field": "background", "claim": "已破入宗师境界", "chapter_number": 40},
        {"field": "background", "claim": "已破入宗师之境", "chapter_number": 18},
        {"field": "preferences", "claim": "寒冬惯用鎏金手炉暖手", "chapter_number": 10},
        {"field": "preferences", "claim": "寒冬惯用一只鎏金手炉暖手", "chapter_number": 15},
    ]
    merged = json.loads(merge_profile_facts(None, facts))
    bg = [f for f in merged if f["field"] == "background"]
    pref = [f for f in merged if f["field"] == "preferences"]
    assert len(bg) == 1
    assert bg[0]["chapter_number"] == 18
    assert len(pref) == 1
    rendered = render_profile(facts)
    assert "、" not in rendered["background"]
    assert "、" not in rendered["preferences"]


@pytest.mark.parametrize(
    "order",
    [
        ["年约二十三岁", "年约二十四岁", "年约二十三四岁"],
        ["年约二十四岁", "年约二十三岁", "年约二十三四岁"],
        ["年约二十三四岁", "年约二十三岁", "年约二十四岁"],
    ],
)
def test_l4_approximate_age_triplet_is_order_independent(order):
    from app.services.profile_facts import merge_profile_facts

    facts = [
        {"field": "appearance", "claim": claim, "chapter_number": idx + 1}
        for idx, claim in enumerate(order)
    ]
    merged = json.loads(merge_profile_facts(None, facts))
    rendered = render_profile(facts)
    assert len(merged) == 1
    assert merged[0]["claim"] == "年约二十三四岁"
    assert rendered["appearance"] == "年约二十三四岁"


def test_l4_guards_preserve_exact_numerals_polarity_and_non_cjk_strings():
    from app.services.profile_facts import merge_profile_facts

    facts = [
        {"field": "background", "claim": "获授三路暗哨调遣权", "chapter_number": 10},
        {"field": "background", "claim": "获授五路暗哨调遣权", "chapter_number": 20},
        {"field": "preferences", "claim": "平日喜饮江南烈酒", "chapter_number": 11},
        {"field": "preferences", "claim": "平日不喜饮江南烈酒", "chapter_number": 12},
        {"field": "appearance", "claim": "直特质标的0号外貌", "chapter_number": 1},
        {"field": "appearance", "claim": "直特质标的1号外貌", "chapter_number": 2},
    ]
    merged = json.loads(merge_profile_facts(None, facts))
    assert len(merged) == 6

