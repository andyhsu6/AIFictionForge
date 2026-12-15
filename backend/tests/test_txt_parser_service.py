"""TXT 解析服务回归测试。

覆盖缺陷：弱标题启发式在强标题（第X章）存在时仍被启用，导致正文对话/叙述短行
被误判为章节标题，产生空正文章节，进而触发 _build_summary('') 返回 None 后
(None or None).strip() 崩溃。
"""
from app.services.txt_parser_service import txt_parser_service


def test_split_chapters_ignores_weak_headings_when_strong_exist():
    """强标题存在时，正文中的短对话行（「妈妈……」等）不得被识别为章节标题。"""
    text = """第一章 相遇

这是第一章的正文内容，描写两个人在街上相遇的场景。

「妈妈……」

但是想了想还是算了…

第二章 离别

这是第二章的正文内容，描写离别时的场景。
"""
    chapters = txt_parser_service.split_chapters(text)

    assert len(chapters) == 2
    assert chapters[0]["title"] == "第一章 相遇"
    assert chapters[1]["title"] == "第二章 离别"
    # 每个章节必须有正文，不允许出现空正文章节
    assert all(c["content"].strip() for c in chapters)


def test_split_chapters_uses_strong_headings_only():
    """31 个强标题的真实文件形态：只按第X章切分，正文短行不参与切分。"""
    text = """第一章 开局

正文内容第一段。

他听后直接不耐烦的朝我挥手

正文内容第二段。

第二章 发展

正文内容第三段。
"""
    chapters = txt_parser_service.split_chapters(text)

    assert [c["title"] for c in chapters] == ["第一章 开局", "第二章 发展"]
    assert all(c["content"].strip() for c in chapters)


def test_split_chapters_weak_headings_fallback_when_no_strong():
    """全文没有强标题时，弱标题兜底仍然生效（保持原有兜底能力）。"""
    text = """引言

这是没有章节标题的小说开头段落，内容足够长。

过渡

这是第二个段落的正文内容。
"""
    chapters = txt_parser_service.split_chapters(text)

    assert len(chapters) >= 2
    assert all(c["content"].strip() for c in chapters)


def test_split_chapters_trailing_heading_without_body_keeps_chapter():
    """最后一个章节标题后无正文时，章节保留但正文为空（由上层兜底，不崩溃）。"""
    text = """第一章 有正文

这是第一章的正文内容。

第二章 空章节
"""
    chapters = txt_parser_service.split_chapters(text)

    assert [c["title"] for c in chapters] == ["第一章 有正文", "第二章 空章节"]
    # 末章正文为空是允许的输入形态，解析器不抛异常
    assert chapters[1]["content"] == ""

# ---------------------------------------------------------------------------
# 共享章头/发帖分隔行检测器黄金样本（PR 2 / issue #435，全部中性脱敏样例）
# ---------------------------------------------------------------------------
from app.services.chapter_heading_detector import detect_heading_blocks


def test_golden_detector_hash_and_standard_headings():
    cases = [
        ("#第30章拉链", "拉链"),
        ("## 第30章：拉链", "拉链"),
        ("#第30章", "第30章"),
    ]
    for text, expected_title in cases:
        blocks = detect_heading_blocks(text, min_chars_before_split=0)
        assert len(blocks) == 1, text
        assert blocks[0].kind == "hash_or_standard"
        assert blocks[0].cleaned_title == expected_title
        assert blocks[0].is_leading_header is True


def test_golden_detector_numbered_short_with_separator():
    for text in ("11.面包", "11、面包"):
        blocks = detect_heading_blocks(text, min_chars_before_split=0)
        assert len(blocks) == 1, text
        assert blocks[0].kind == "numbered_short"
        assert blocks[0].cleaned_title == "面包"


def test_golden_detector_numbered_short_bare_with_blank_lines():
    blocks = detect_heading_blocks("\n\n11面包\n\n", min_chars_before_split=0)
    assert len(blocks) == 1
    assert blocks[0].kind == "numbered_short"
    assert blocks[0].cleaned_title == "面包"


def test_golden_detector_forum_separator_heading_merges_meta_and_offsets():
    text = "作者：匿名\n发表于：2026-01-01 12:00\n\n夜半敲门\n正文..."
    blocks = detect_heading_blocks(text, min_chars_before_split=0)
    assert len(blocks) == 1
    block = blocks[0]
    assert block.kind == "forum_separator_heading"
    assert block.cleaned_title == "夜半敲门"
    assert block.raw_heading == "夜半敲门"
    assert block.block_start_line == 0
    assert block.title_line == 3
    assert block.body_start_line == 4
    assert text[block.block_start : block.block_end].startswith("作者：匿名")
    assert "正文..." not in text[block.block_start : block.block_end]
    assert text[block.body_start:].startswith("正文...")


def test_golden_detector_forum_separator_only_when_followed_by_long_paragraph():
    long_paragraph = "甲" * 80
    text = f"发表于：2026-01-01 12:00\n{long_paragraph}"
    blocks = detect_heading_blocks(text)
    assert len(blocks) == 1
    block = blocks[0]
    assert block.kind == "forum_separator_only"
    assert block.raw_heading == ""
    assert block.cleaned_title == ""
    assert block.title_line == block.block_start_line
    assert not detect_heading_blocks(text, include_separator_only=False)


def test_golden_detector_excludes_consecutive_number_list():
    text = "1. 准备材料\n2. 开始行动\n3. 收尾"
    assert detect_heading_blocks(text, min_chars_before_split=0) == []


def test_golden_detector_excludes_time_quantifier_and_decimal_short_lines():
    for text in ("10分钟后", "1.5万元", "3.5小时后", "2026.12"):
        assert detect_heading_blocks(text, min_chars_before_split=0) == [], text


def test_golden_detector_excludes_quoted_dialogue_and_long_sentence():
    long_sentence = "第一章的故事还没讲完，他就已经推门而入" + "，风穿过长廊" * 12
    assert len(long_sentence) > 60
    for text in ("「第3章他说完就走了。」", long_sentence):
        assert detect_heading_blocks(text, min_chars_before_split=0) == [], text


def test_golden_detector_leading_residue_marked_as_leading_header():
    text = "发表于：2026-01-01\n#第1章开端\n正文..."
    blocks = detect_heading_blocks(text, min_chars_before_split=0)
    assert blocks
    assert blocks[0].is_leading_header is True


def test_golden_detector_short_preface_suppresses_embedded_heading_at_200():
    text = "甲" * 80 + "\n\n#第2章次章\n正文"
    assert detect_heading_blocks(text, min_chars_before_split=200) == []
    blocks = detect_heading_blocks(text, min_chars_before_split=0)
    assert len(blocks) == 1
    assert blocks[0].kind == "hash_or_standard"
    assert blocks[0].cleaned_title == "次章"


def test_golden_detector_adjacent_numbered_chapters_not_killed_when_spaced():
    text = (
        "11.面包\n\n"
        + "甲" * 220
        + "\n\n12.牛奶\n\n"
        + "乙" * 220
    )
    blocks = detect_heading_blocks(text, min_chars_before_split=200)
    assert [b.kind for b in blocks] == ["numbered_short", "numbered_short"]
    assert [b.cleaned_title for b in blocks] == ["面包", "牛奶"]


def test_golden_detector_prior_chars_resets_at_last_accepted_body_start():
    text = (
        "#第1章开端\n\n"
        + "甲" * 250
        + "\n\n#第2章次章\n\n"
        + "乙" * 50
        + "\n\n#第3章短段"
    )
    blocks = detect_heading_blocks(text, min_chars_before_split=200)
    assert [b.raw_heading for b in blocks] == ["#第1章开端", "#第2章次章"]


def test_split_chapters_mixed_headings_with_forum_separator():
    text = """第1章 开端

这是第一章正文，内容足够长。

11.面包

这是第二章正文，面包很香。

发表于：2026-01-01
夜半敲门

这是第三章正文，夜半有人敲门。
"""
    chapters = txt_parser_service.split_chapters(text)

    assert [c["title"] for c in chapters] == ["第1章 开端", "11.面包", "夜半敲门"]
    assert "发表于：2026-01-01" not in chapters[0]["content"]
    assert "这是第一章正文，内容足够长。" in chapters[0]["content"]
    assert chapters[2]["title"] == "夜半敲门"
    assert "发表于" not in chapters[2]["title"]
    assert "这是第三章正文，夜半有人敲门。" in chapters[2]["content"]


def test_split_chapters_strips_edge_forum_noise_per_chapter():
    text = """#第1章开端

作者：匿名
发表于：2026-01-01

第一章正文内容。

#第2章次章

作者：匿名
发表于：2026-01-02

第二章正文内容。
"""
    chapters = txt_parser_service.split_chapters(text)

    assert [c["title"] for c in chapters] == ["#第1章开端", "#第2章次章"]
    for chapter in chapters:
        assert "作者：" not in chapter["content"]
        assert "发表于：" not in chapter["content"]
    assert chapters[0]["content"].startswith("第一章正文内容。")
    assert chapters[1]["content"].startswith("第二章正文内容。")


def test_split_chapters_folds_crawler_wrapper_heading_before_real_chapter():
    text = "示例书名\n\n第 1 章 - 【小说】示例书名\n\n第1章 晨光\n\n清晨六点半，闹钟还没响，主角已经醒了。"
    chapters, meta = txt_parser_service.split_chapters_with_meta(text)

    assert [c["title"] for c in chapters] == ["第1章 晨光"]
    assert chapters[0]["chapter_number"] == 1
    assert meta["skipped_empty_headings"] == 1


def test_split_chapters_folds_volume_header_and_toc_block():
    text = (
        "第一章 晨光\n第二章 夜幕\n第三章 归途\n\n"
        "第一卷 启程\n\n"
        "第1章 晨光\n\n这是第一章真正的正文内容，人物在晨光中醒来。\n\n"
        "第2章 夜幕\n\n这是第二章真正的正文内容，城市沉入夜色之中。"
    )
    chapters, meta = txt_parser_service.split_chapters_with_meta(text)

    assert len(chapters) == 2
    assert [c["chapter_number"] for c in chapters] == [1, 2]
    assert meta["skipped_empty_headings"] == 4


def test_split_chapters_folds_duplicate_heading_with_divider_only():
    text = "第1章 晨光\n\n---\n===\n\n第1章 晨光\n\n真正的正文从这里开始。"
    chapters, meta = txt_parser_service.split_chapters_with_meta(text)

    assert len(chapters) == 1
    assert chapters[0]["chapter_number"] == 1
    assert "真正的正文" in chapters[0]["content"]
    assert meta["skipped_empty_headings"] == 1


def test_split_chapters_preserves_short_substantive_chapter():
    text = "第1章 楔子\n\n雨夜里，他推开了那扇铁门。\n\n第2章 正篇\n\n次日清晨阳光洒进窗台。"
    chapters, meta = txt_parser_service.split_chapters_with_meta(text)

    assert len(chapters) == 2
    assert chapters[0]["content"].strip()
    assert meta["skipped_empty_headings"] == 0


def test_split_chapters_weak_headings_folds_empty_non_trailing():
    text = "卷首\n\n引言\n\n这是真正的第一段正文内容。\n\n尾声\n\n这是第二段正文内容。"
    chapters, meta = txt_parser_service.split_chapters_with_meta(text)

    assert [c["title"] for c in chapters] == ["引言", "尾声"]
    assert [c["chapter_number"] for c in chapters] == [1, 2]
    assert meta["skipped_empty_headings"] == 1
