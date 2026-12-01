"""TDD 回归测试：独立只读章节约束体检模块（跨题材词汇 + 战力尺度膨胀）。"""
from __future__ import annotations

from app.services.constraint_checker import (
    check_chapter_text,
    format_check_report,
)


def test_clean_wuxia_prose_has_zero_hits():
    text = (
        "暮色沉下来，甲某收刀入鞘，沿青石巷缓步前行。"
        "他想起千里之外的京城旧事，又望向山崖下百丈深谷，只觉掌心微凉。"
        "方才那一记快刀虽只逼退对手半步，却已让他试出对方内劲虚实。"
    )
    result = check_chapter_text(text, label="第1章 测试")
    assert result.passed is True
    assert result.hits == []
    assert result.char_count == len(text)


def test_detects_cross_genre_xianxia_terms_with_snippets():
    text = (
        "他盘膝坐于石台，运转功法吸纳天地灵气，试图一举冲破筑基瓶颈，"
        "同时放出神识探查院外动静。"
    )
    result = check_chapter_text(text, label="第2章 越界样本")
    assert result.passed is False
    matched_terms = {hit.match for hit in result.hits}
    assert {"灵气", "筑基", "神识"}.issubset(matched_terms)
    for hit in result.hits:
        assert hit.category == "cross_genre_term"
        assert hit.severity == "high"
        assert hit.match in hit.snippet
        assert hit.offset >= 0


def test_detects_scale_inflation_and_non_wuxia_flight():
    text = (
        "来人冷笑一声，抬手挥出一道剑气横扫十丈开外的青石碑，"
        "随后足尖一点竟凌空而立，转眼便施展缩地成寸消失在夜色中。"
    )
    result = check_chapter_text(text, label="第3章 尺度膨胀样本")
    assert result.passed is False
    categories = {hit.category for hit in result.hits}
    assert "scale_inflation" in categories
    matches = " ".join(hit.match for hit in result.hits)
    assert "剑气" in matches
    assert "凌空而立" in matches
    assert "缩地成寸" in matches


def test_supports_extra_forbidden_terms_and_report_formatting():
    text = "他在案头翻开一本残卷，上面赫然写着禁忌秘法四字。"
    result = check_chapter_text(
        text,
        label="第4章 自定义词样本",
        extra_forbidden_terms=["禁忌秘法"],
    )
    assert result.passed is False
    assert len(result.hits) == 1
    assert result.hits[0].category == "custom_forbidden_term"
    assert result.hits[0].match == "禁忌秘法"

    report = format_check_report([result])
    assert "第4章 自定义词样本" in report
    assert "禁忌秘法" in report
    assert "1 处命中" in report
