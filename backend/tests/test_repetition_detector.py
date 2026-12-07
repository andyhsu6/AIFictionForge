"""跨章 N-gram 复读检测器单元测试。

测试文本全部使用中性占位词，不包含任何真实书名、角色名或小说原文。
"""

import random
import time

from app.services.repetition_detector import (
    RepetitionHit,
    detect_cross_chapter_repetitions,
    split_paragraphs_with_offsets,
)


def test_split_paragraphs_with_offsets_exact_offsets() -> None:
    text = "第一段内容\r\n\r\n第二段内容\n   \n第三段"
    paragraphs = split_paragraphs_with_offsets(text)

    assert [(index, paragraph) for index, _s, _e, paragraph in paragraphs] == [
        (0, "第一段内容"),
        (1, "第二段内容"),
        (2, "第三段"),
    ]
    for _index, start, end, paragraph in paragraphs:
        assert text[start:end] == paragraph


def test_split_paragraphs_with_offsets_empty_and_blank() -> None:
    assert split_paragraphs_with_offsets("") == []
    assert split_paragraphs_with_offsets("   \n\r\n\t ") == []


def test_cjk_cross_chapter_hit_and_to_dict() -> None:
    phrase = "院子里的树叶轻轻落下"
    recent = [
        {
            "chapter_number": 3,
            "content": "开场白是完全不同的一小段文字。" + phrase + "结尾也不一样。",
        }
    ]
    current = "别的内容。\n" + phrase + "。"

    hits = detect_cross_chapter_repetitions(current, recent)

    assert len(hits) == 1
    hit = hits[0]
    assert isinstance(hit, RepetitionHit)
    assert hit.paragraph_index == 1
    assert hit.matched_text == phrase
    assert hit.source_chapters == [3]
    assert hit.char_count == len(phrase)

    payload = hit.to_dict()
    assert payload == {
        "paragraph_index": 1,
        "matched_text": phrase,
        "source_chapters": [3],
        "char_count": len(phrase),
    }
    payload["source_chapters"].append(99)
    assert hit.source_chapters == [3]


def test_cjk_long_repeat_merges_into_single_hit() -> None:
    sentence = "清晨的天空中风从山谷缓缓吹向远方"
    assert len(sentence) == 16
    recent = [
        {
            "chapter_number": 2,
            "content": "前缀文字。" + sentence + "后缀文字。",
        }
    ]

    hits = detect_cross_chapter_repetitions(sentence, recent)

    assert len(hits) == 1
    assert hits[0].matched_text == sentence
    assert hits[0].char_count == 16
    assert hits[0].source_chapters == [2]


def test_exempt_terms_prevent_names_from_indexing() -> None:
    name = "角色甲的正式名称"
    current = name
    recent = [
        {
            "chapter_number": 4,
            "content": "其他内容完全不同的一段话" + name + "继续不同的内容",
        }
    ]

    assert len(detect_cross_chapter_repetitions(current, recent)) == 1
    assert (
        detect_cross_chapter_repetitions(
            current, recent, exempt_terms=[name, "别名乙", "组织丙"]
        )
        == []
    )


def test_exempt_terms_do_not_glue_surrounding_text() -> None:
    recent = [{"chapter_number": 1, "content": "山间小溪角色甲林间小路。"}]
    current = "山间小溪林间小路"

    assert (
        detect_cross_chapter_repetitions(
            current, recent, exempt_terms=["角色甲"]
        )
        == []
    )


def test_colloquial_phrases_are_exempt() -> None:
    phrase = "我不知道你在说什么"
    recent = [
        {
            "chapter_number": 1,
            "content": "甲说：" + phrase + "，然后转身离开了房间。",
        }
    ]

    assert detect_cross_chapter_repetitions(phrase, recent) == []


def test_english_repeat_merges_overlapping_words() -> None:
    phrase = "the silver river flows beyond the quiet hills"
    recent = [
        {
            "chapter_number": 5,
            "content": "Different opening words here. " + phrase + ". Different closing words.",
        }
    ]

    hits = detect_cross_chapter_repetitions(phrase, recent)

    assert len(hits) == 1
    assert hits[0].matched_text == phrase
    assert hits[0].source_chapters == [5]
    assert hits[0].char_count == len(phrase)


def test_english_stopword_only_phrase_is_ignored() -> None:
    phrase = "and then it was there"
    recent = [{"chapter_number": 7, "content": phrase + "."}]

    assert detect_cross_chapter_repetitions(phrase, recent) == []


def test_english_exempt_term_is_case_insensitive() -> None:
    recent = [
        {
            "chapter_number": 8,
            "content": "Zarnak said hello to everyone there today.",
        }
    ]
    current = "zarnak said hello to everyone there today."

    hits = detect_cross_chapter_repetitions(
        current, recent, exempt_terms=["zArNaK"]
    )

    assert len(hits) == 1
    assert hits[0].matched_text == "said hello to everyone there today"
    assert "zarnak" not in hits[0].matched_text.lower()


def test_empty_input_and_recent_chapter_window() -> None:
    phrase = "院子里的树叶轻轻落下"

    assert detect_cross_chapter_repetitions("", [{"chapter_number": 1, "content": "任意内容"}]) == []
    assert detect_cross_chapter_repetitions("任意内容", []) == []

    chapters = [
        {
            "chapter_number": 1,
            "content": "完全不同的一段文字。" + phrase + "另一段。",
        },
        {"chapter_number": 2, "content": "这里的内容同样完全不相干啊。"},
        {"chapter_number": 3, "content": "这一章也是独立无关的另一个内容。"},
    ]

    assert detect_cross_chapter_repetitions(phrase, chapters, max_recent_chapters=2) == []

    hits = detect_cross_chapter_repetitions(phrase, chapters, max_recent_chapters=10)
    assert len(hits) == 1
    assert hits[0].source_chapters == [1]


def test_performance_3000_chars_times_10_chapters() -> None:
    rng = random.Random(20240607)
    alphabet = "山水风云天地日月星辰花草树木江河湖海人事心情光影声音远近高低大小长短明暗冷暖"

    def make_text(length: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(length))

    recent = [
        {"chapter_number": number, "content": make_text(3000)}
        for number in range(1, 11)
    ]
    current = make_text(3000)

    started = time.perf_counter()
    hits = detect_cross_chapter_repetitions(current, recent)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.05, f"检测耗时 {elapsed * 1000:.1f}ms，超过 50ms 上限"
    assert isinstance(hits, list)


def test_english_breaks_on_cjk_sandwich_and_different_numbers() -> None:
    recent_cjk = [
        {"chapter_number": 1, "content": "alpha beta gamma 某段中文 delta epsilon zeta"}
    ]
    current_cjk = "alpha beta gamma 另一段中文 delta epsilon zeta"
    assert detect_cross_chapter_repetitions(current_cjk, recent_cjk) == []

    recent_num = [
        {"chapter_number": 2, "content": "quiet lantern 3 days later north"}
    ]
    current_num = "quiet lantern 9 days later north"
    assert detect_cross_chapter_repetitions(current_num, recent_num) == []


def test_misaligned_overlap_never_synthesizes_nonexistent_span() -> None:
    full_cjk = "山谷清晨的风声轻轻吹过林"
    assert len(full_cjk) == 12
    ch1_cjk = full_cjk[:10]
    ch2_cjk = full_cjk[2:]
    chapters = {
        1: "甲段开场。" + ch1_cjk + "甲段收尾。",
        2: "乙段开场。" + ch2_cjk + "乙段收尾。",
    }
    recent = [
        {"chapter_number": number, "content": content}
        for number, content in chapters.items()
    ]

    hits = detect_cross_chapter_repetitions(full_cjk, recent)

    assert len(hits) == 2
    assert all(hit.matched_text != full_cjk for hit in hits)
    for hit in hits:
        for ch_num in hit.source_chapters:
            assert hit.matched_text in chapters[ch_num]
    assert {(hit.matched_text, tuple(hit.source_chapters)) for hit in hits} == {
        (ch1_cjk, (1,)),
        (ch2_cjk, (2,)),
    }

    en_words = ["silver", "river", "flows", "beyond", "quiet", "stone", "bridge"]
    en_full = " ".join(en_words)
    en_chapters = {
        3: "Opening words. " + " ".join(en_words[:6]) + ".",
        4: "Other words. " + " ".join(en_words[1:]) + ".",
    }
    en_recent = [
        {"chapter_number": number, "content": content}
        for number, content in en_chapters.items()
    ]
    en_hits = detect_cross_chapter_repetitions(en_full, en_recent)

    assert len(en_hits) == 2
    assert all(hit.matched_text != en_full for hit in en_hits)
    for hit in en_hits:
        for ch_num in hit.source_chapters:
            assert hit.matched_text in en_chapters[ch_num]


def test_english_boundary_phrases_extend_at_start_and_end() -> None:
    phrase_start = "silver river flows smoothly past quiet green hills"
    phrase_end = "golden lanterns glow softly along distant stone walls"
    recent = [
        {"chapter_number": 1, "content": phrase_start + ". Unrelated trailing sentence."},
        {"chapter_number": 2, "content": "Unrelated opening words. " + phrase_end},
    ]

    hits_start = detect_cross_chapter_repetitions(phrase_start, recent)
    assert len(hits_start) == 1
    assert hits_start[0].matched_text == phrase_start
    assert hits_start[0].source_chapters == [1]

    hits_end = detect_cross_chapter_repetitions(phrase_end, recent)
    assert len(hits_end) == 1
    assert hits_end[0].matched_text == phrase_end
    assert hits_end[0].source_chapters == [2]


def test_long_repeat_containing_colloquial_phrase_still_hits() -> None:
    long_sentence = "门外说我不知道你在说什么然后走"
    recent = [
        {"chapter_number": 1, "content": "前缀内容。" + long_sentence + "。后缀内容。"}
    ]

    hits = detect_cross_chapter_repetitions(long_sentence, recent)

    assert len(hits) == 1
    assert hits[0].matched_text == long_sentence
    assert hits[0].source_chapters == [1]


def test_exempt_terms_with_newlines_do_not_misalign_paragraphs() -> None:
    phrase = "院子里的树叶轻轻落下"
    current = "第一段无关内容。\n\n第二段命中：" + phrase + "。\n第三段收尾。"
    recent = [{"chapter_number": 1, "content": "前文。" + phrase + "后文。"}]

    hits = detect_cross_chapter_repetitions(
        current,
        recent,
        exempt_terms=["第一段无关内容。\n\n第二段", "无关内容\r\n第二段", "角色甲"],
    )

    assert len(hits) == 1
    assert hits[0].paragraph_index == 1
    assert hits[0].matched_text == phrase
    assert hits[0].source_chapters == [1]


def test_performance_hot_path_verbatim_multi_paragraph_under_50ms() -> None:
    rng = random.Random(20240608)
    alphabet = "山水风云天地日月星辰花草树木江河湖海人事心情光影声音远近高低大小长短明暗冷暖"

    def make_text(length: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(length))

    recent = [
        {"chapter_number": number, "content": make_text(3000)}
        for number in range(1, 11)
    ]
    current_paragraphs = [
        recent[idx % len(recent)]["content"][idx * 50 : idx * 50 + 100]
        for idx in range(30)
    ]
    current = "\n".join(current_paragraphs)
    exempt_terms = [f"专名编号{i}" for i in range(50)] + [
        f"TermAlpha{i}" for i in range(50)
    ]

    started = time.perf_counter()
    hits = detect_cross_chapter_repetitions(
        current, recent, exempt_terms=exempt_terms
    )
    elapsed = time.perf_counter() - started

    assert elapsed < 0.05, f"热路径耗时 {elapsed * 1000:.1f}ms，超过 50ms 上限"
    assert len(hits) >= 30


def test_phase_shifted_self_repeat_finds_true_longest_match() -> None:
    # 历史章内部存在同一 8 字前缀的两次出现：第一处后断掉（10 字），
    # 第二处从偏移 +1 开始延续出完整 20 字最长复读，不能被 covered_end 剪枝漏报。
    prefix = "甲乙丙丁戊己庚辛"  # 8 字
    longest = "乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌"  # 20 字，从 prefix[1:] 延续
    current = "甲" + longest  # 21 字，前 10 字匹配历史第一处，后 20 字匹配历史第二处
    recent = [
        {
            "chapter_number": 1,
            "content": prefix + "壬癸" + "无关阻隔词。" + longest,
        }
    ]

    hits = detect_cross_chapter_repetitions(current, recent)

    matched_texts = [hit.matched_text for hit in hits]
    assert longest in matched_texts
    for hit in hits:
        assert hit.matched_text in recent[0]["content"]
