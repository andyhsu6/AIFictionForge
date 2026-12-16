"""D4 & D5a 回归：拆书预览裸序号一致性清洗与重复段落前置告警。"""
import asyncio

from app.services.book_import_service import (
    BookImportService,
    _BookImportTask,
    _should_strip_bare_number_prefix,
)
from app.services.chapter_heading_detector import strip_chapter_heading_prefix


def test_bare_number_prefix_stripped_when_matching_index_or_neighbor_sequence():
    # Ch 17 "17底线" -> True
    assert (
        _should_strip_bare_number_prefix(
            "17底线",
            idx=17,
            prev_raw_title="第16章 试探",
            next_raw_title="第18章 转折",
        )
        is True
    )
    # tail mode: idx=1 but raw titles are "41暗流", "42风暴" -> True
    assert (
        _should_strip_bare_number_prefix(
            "41暗流",
            idx=1,
            orig_idx=41,
            prev_raw_title=None,
            next_raw_title="42风暴",
        )
        is True
    )
    # 1-chapter tail slice with no neighbors: idx=1, orig_idx=41 -> True
    assert (
        _should_strip_bare_number_prefix(
            "41暗流",
            idx=1,
            orig_idx=41,
            prev_raw_title=None,
            next_raw_title=None,
        )
        is True
    )
    # tail mode with Chinese-numeral neighbors: "第十六章" / "17底线" / "第十八章" -> True
    assert (
        _should_strip_bare_number_prefix(
            "17底线",
            idx=1,
            prev_raw_title="第十六章 试探",
            next_raw_title="第十八章 转折",
        )
        is True
    )
    # Ch 5 "1984" (unrelated number) -> False
    assert (
        _should_strip_bare_number_prefix(
            "1984",
            idx=5,
            orig_idx=5,
            prev_raw_title="第4章 旧事",
            next_raw_title="第6章 新生",
        )
        is False
    )


def test_strip_chapter_prefix_keeps_quantifier_even_when_index_matches():
    assert strip_chapter_heading_prefix("17分钟", allow_bare_number=True) == "17分钟"
    assert strip_chapter_heading_prefix("17底线", allow_bare_number=True) == "底线"


def test_bare_number_prefix_guards_against_decimals_five_digit_numbers_and_parses_positional_cn():
    from app.services.book_import_service import _extract_leading_chapter_number

    assert _extract_leading_chapter_number("12.5 番外") is None
    assert _extract_leading_chapter_number("100.5 标题") is None
    assert _extract_leading_chapter_number("10000 天") is None
    assert _should_strip_bare_number_prefix("12.5 番外", idx=1, orig_idx=1) is False
    assert _should_strip_bare_number_prefix("100.5 标题", idx=10, orig_idx=10) is False
    assert _should_strip_bare_number_prefix("10000 天", idx=1000, orig_idx=1000) is False
    assert _extract_leading_chapter_number("第一〇一章 余波") == 101
    assert (
        _should_strip_bare_number_prefix(
            "102转折",
            idx=2,
            prev_raw_title="第一〇一章 余波",
            next_raw_title="第一〇三章 终局",
        )
        is True
    )


def test_build_preview_strips_sequence_matched_bare_numbers_and_keeps_unrelated():
    async def scenario():
        service = BookImportService()
        task = _BookImportTask(
            task_id="task-d4",
            user_id="user-1",
            project_id=None,
            create_new_project=True,
            import_mode="import",
            filename="测试小说.txt",
            extract_mode="tail",
            tail_chapter_count=5,
        )
        body = "这是足够长的章节正文段落，用于确保不会触发短章告警。" * 15
        chapters_data = [
            {"title": f"第{i}章 前情", "content": body} for i in range(1, 16)
        ] + [
            {"title": "第十六章 试探", "content": body},
            {"title": "17底线", "content": body},
            {"title": "1984", "content": body},
        ]
        preview = await service._build_preview(
            task=task,
            filename="测试小说.txt",
            task_id="task-d4",
            chapters_data=chapters_data,
        )
        assert [c.title for c in preview.chapters[-3:]] == ["试探", "底线", "1984"]

    asyncio.run(scenario())


def test_detect_duplicate_paragraphs_matches_health_check_threshold():
    from app.services.chapter_heading_detector import detect_duplicate_paragraphs

    para = "这是一段超过四十个字的正常小说正文段落，用来验证归一化重复段落检测在预览和体检中的一致口径。"
    content = "\n\n".join([para, "----------", para, para, para, "短行", "短行"])
    stats = detect_duplicate_paragraphs(content)
    assert stats.duplicate_count == 3
    assert stats.total_long_paragraphs == 4
    assert stats.ratio_pct == 75
    assert len(stats.samples) == 3
    assert all(sample.endswith("…") for sample in stats.samples)


def test_build_preview_emits_duplicate_paragraph_warning_on_noisy_chapter():
    async def scenario():
        service = BookImportService()
        task = _BookImportTask(
            task_id="task-d5a",
            user_id="user-1",
            project_id=None,
            create_new_project=True,
            import_mode="import",
            filename="重复正文测试.txt",
            extract_mode="full",
            tail_chapter_count=5,
        )
        para = "这是一段超过四十个字的正常小说正文段落，用于验证拆书预览对重复粘贴段落的前置告警能力。"
        noisy_content = "\n\n".join([para, para, para, para])
        clean_content = "\n\n".join(
            f"第{i}段完全不重复的正常小说正文内容，包含足够多的字数以便通过长段落检测逻辑。"
            for i in range(1, 10)
        )
        preview = await service._build_preview(
            task=task,
            filename="重复正文测试.txt",
            task_id="task-d5a",
            chapters_data=[
                {"title": "第1章 正常章", "content": clean_content},
                {"title": "第2章 重复粘贴章", "content": noisy_content},
            ],
        )
        dup_warnings = [
            w for w in preview.warnings if w.code == "import.warning.chapterDuplicateParagraphs"
        ]
        assert len(dup_warnings) == 1
        assert dup_warnings[0].params == {
            "title": "重复粘贴章",
            "duplicates": 3,
            "ratio": 75,
        }

    asyncio.run(scenario())
