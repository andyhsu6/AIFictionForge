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
