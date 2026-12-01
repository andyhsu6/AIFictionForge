"""章间连贯性与字数引导的回归护栏（continuity + word-count audit）。

背景（docs/handoffs/chapter-continuity-and-wordcount-audit.md）：
1. 生成落库曾用正文前 300 字覆写 ``Chapter.summary``，清空正文时又不清理它，
   残留旧稿会经 ``resolve_plan()`` 劫持下一章的 P0 大纲，造成章间割裂；
2. 全书写入边界写成 ``<= 当前章``，断点草稿会被塞进 ``full_book_context``；
3. 提示词模板与近因尾注硬编码「3000–6000 字不做硬限」，与
   ``target_word_count`` 相互矛盾，实测 3000 目标稳定产出 4,300–6,753 字。

这些用例钉住的是「不变量」而不是实现细节：
- 生成路径不得写 ``Chapter.summary``；
- 当前章草稿、已注入的上一章全文都不得再进全书块；
- 清空正文时旧稿摘要前缀必须自愈，用户显式编辑的摘要必须保留；
- ``target ± 15%`` 的引导下限永远不低于补写阈值（否则正常收尾会被强行补写）。
"""
import os
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.database import Base
from app.models.chapter import Chapter
from app.models.outline import Outline
from app.models.project import Project
from app.schemas.chapter import ChapterUpdate
from app.services.chapter_context_service import (
    OneToOneContextBuilder,
    derive_chapter_text_summary,
    is_summary_from_content,
)
from app.services.chapter_generation_guard import (
    SOFT_TOP_UP_FLOOR_CAP,
    build_continuation_block,
    length_floor_for,
    length_guidance_range,
    needs_top_up,
)
from app.services.memory_service import _collection_space, _distance_to_similarity


# ===== 摘要语义：派生 / 污染判定 =====


def test_derived_summary_keeps_the_chapter_ending():
    content = "开篇场景。" + "中" * 1000 + "章尾收束状态。"
    derived = derive_chapter_text_summary(content, 300)

    assert derived.endswith("章尾收束状态。"), "衔接摘要必须保留章尾状态"
    assert len(derived) <= 300
    assert "开篇场景。" in derived


def test_derived_summary_is_verbatim_for_short_chapters():
    assert derive_chapter_text_summary("短章正文", 300) == "短章正文"
    assert derive_chapter_text_summary("", 300) == ""
    assert derive_chapter_text_summary(None, 300) == ""


def test_pollution_detection_requires_a_long_verbatim_prefix():
    content = "正文" * 200
    assert is_summary_from_content(content[:300], content) is True
    assert is_summary_from_content("一段正常的章节规划概要", content) is False
    assert is_summary_from_content(content[:50], content) is False, "短文本可能是巧合"
    assert is_summary_from_content(content[:300], "") is False


def test_generation_paths_must_not_overwrite_chapter_summary():
    """`Chapter.summary` 只能是规划概要；赋值点必须白名单化。"""
    import re
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "app" / "api" / "chapters.py"
    ).read_text(encoding="utf-8")
    assigned = set(
        re.findall(r"^\s*(?:current_)?chapter\.summary\s*=\s*(.+?)\s*$", source, re.MULTILINE)
    )
    assert assigned == {"None", "summary_value"}, (
        f"只允许两处赋值：清空正文时自愈置空、规划编辑端点写入用户概要；实际={assigned}"
    )


def test_continuity_anchor_is_wired_into_all_three_generation_paths():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "app" / "api" / "chapters.py"
    ).read_text(encoding="utf-8")
    assert "= _append_continuity_anchor(" in source, (
        "公共上下文装配函数必须调用 _append_continuity_anchor"
    )
    assert source.count("= _append_generation_context_blocks(") == 3, (
        "SSE/后台/批量三条生成路径都必须经由 _append_generation_context_blocks 注入近因衔接锚点"
    )
    assert source.count("= _append_generation_tail_blocks(") == 3, (
        "SSE/后台/批量三条生成路径都必须经由 _append_generation_tail_blocks 注入硬红线与风格尾块"
    )


# ===== 全书注入边界与去重（真实 AsyncSession） =====


def _sqlite_engine(path):
    return create_async_engine(f"sqlite+aiosqlite:///{path}", future=True)


async def _prepare_sqlite(engine):
    from app.models.volume import Volume  # noqa: F401 - 外键目标/建表
    from app.models.character import Character  # noqa: F401
    from app.models.analysis_task import AnalysisTask  # noqa: F401
    from app.models.memory import PlotAnalysis, StoryMemory  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def _outline(project_id, number, summary):
    return Outline(
        id=f"o-{number}",
        project_id=project_id,
        title=f"第{number}章",
        content=f"第{number}章规划",
        structure=(
            '{"summary": "%s", "key_points": ["规划事件%d"], '
            '"characters": ["主角"], "scenes": []}' % (summary, number)
        ),
        order_index=number,
    )


@pytest.mark.anyio
async def test_full_book_context_excludes_current_draft_and_previous_chapter(tmp_path):
    """当前章断点草稿不得进全书块；已作衔接锚点注入的上一章全文不得重复。"""
    engine = _sqlite_engine(tmp_path / "continuity.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as seed:
            seed.add(
                Project(
                    id="p1",
                    user_id="u1",
                    title="项目",
                    description="d",
                    outline_mode="one-to-one",
                )
            )
            seed.add_all([_outline("p1", n, f"第{n}章概要") for n in (1, 2, 3)])
            seed.add_all(
                [
                    Chapter(
                        id="c1",
                        project_id="p1",
                        outline_id="o-1",
                        chapter_number=1,
                        title="第1章",
                        content="第一章已写成稿。",
                        status="completed",
                    ),
                    Chapter(
                        id="c2",
                        project_id="p1",
                        outline_id="o-2",
                        chapter_number=2,
                        title="第2章",
                        content="第二章已写成稿，结尾停在客栈门口。",
                        status="completed",
                    ),
                    Chapter(
                        id="c3",
                        project_id="p1",
                        outline_id="o-3",
                        chapter_number=3,
                        title="第3章",
                        content="第三章断点草稿不该进全书块。",
                        status="writing",
                    ),
                ]
            )
            await seed.commit()

        async with Session() as db:
            chapter = await db.get(Chapter, "c3")
            project = await db.get(Project, "p1")
            outline = await db.get(Outline, "o-3")
            builder = OneToOneContextBuilder(
                memory_service=None,
                foreshadow_service=None,
                full_book_budget_chars=100_000,
            )
            context = await builder.build(chapter, project, outline, "u1", db)

        assert context.continuation_point == "第二章已写成稿，结尾停在客栈门口。"
        assert "第三章断点草稿" not in (context.full_book_context or ""), (
            "当前章的断点草稿绝不能混进全书上下文"
        )
        assert "第二章已写成稿" not in (context.full_book_context or ""), (
            "已作为衔接锚点注入的上一章全文不得在全书块里重复"
        )
        assert "第一章已写成稿" in (context.full_book_context or "")
    finally:
        await engine.dispose()


# ===== 清空正文时自愈旧稿摘要 =====


@pytest.mark.anyio
async def test_clearing_content_heals_legacy_draft_summary(tmp_path, monkeypatch):
    from app.api import chapters as chapters_api

    engine = _sqlite_engine(tmp_path / "clear.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _noop(*args, **kwargs):
        return None

    async def _no_children(*args, **kwargs):
        return {}

    async def _no_foreshadows(*args, **kwargs):
        return {"deleted_count": 0}

    monkeypatch.setattr(chapters_api, "delete_chapter_children", _no_children)
    monkeypatch.setattr(chapters_api, "clamp_derived_state_after_delete", _noop)
    monkeypatch.setattr(
        chapters_api.memory_service, "delete_chapter_memories", _noop
    )
    monkeypatch.setattr(
        chapters_api.foreshadow_service, "delete_chapter_foreshadows", _no_foreshadows
    )

    polluted_body = "旧稿正文开头" + "铺陈" * 200
    try:
        async with Session() as seed:
            seed.add(
                Project(
                    id="p1",
                    user_id="u1",
                    title="项目",
                    description="d",
                    outline_mode="one-to-one",
                )
            )
            seed.add(_outline("p1", 1, "第1章概要"))
            seed.add(
                Chapter(
                    id="c1",
                    project_id="p1",
                    outline_id="o-1",
                    chapter_number=1,
                    title="第1章",
                    content=polluted_body,
                    # 旧代码落库时写入的「正文前 300 字」污染
                    summary=polluted_body[:300],
                    word_count=len(polluted_body),
                    status="completed",
                )
            )
            await seed.commit()

        request = SimpleNamespace(state=SimpleNamespace(user_id="u1"))
        async with Session() as db:
            await chapters_api.update_chapter(
                "c1", ChapterUpdate(content=""), request, db
            )

        async with Session() as verify:
            healed = await verify.get(Chapter, "c1")
            assert healed.content == ""
            assert healed.summary is None, "旧稿正文前缀必须被清掉，回退到大纲规划"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_clearing_content_keeps_user_edited_plan_summary(tmp_path, monkeypatch):
    from app.api import chapters as chapters_api

    engine = _sqlite_engine(tmp_path / "keep.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _noop(*args, **kwargs):
        return None

    async def _no_children(*args, **kwargs):
        return {}

    async def _no_foreshadows(*args, **kwargs):
        return {"deleted_count": 0}

    monkeypatch.setattr(chapters_api, "delete_chapter_children", _no_children)
    monkeypatch.setattr(chapters_api, "clamp_derived_state_after_delete", _noop)
    monkeypatch.setattr(
        chapters_api.memory_service, "delete_chapter_memories", _noop
    )
    monkeypatch.setattr(
        chapters_api.foreshadow_service, "delete_chapter_foreshadows", _no_foreshadows
    )

    try:
        async with Session() as seed:
            seed.add(
                Project(
                    id="p1",
                    user_id="u1",
                    title="项目",
                    description="d",
                    outline_mode="one-to-one",
                )
            )
            seed.add(_outline("p1", 1, "第1章概要"))
            seed.add(
                Chapter(
                    id="c1",
                    project_id="p1",
                    outline_id="o-1",
                    chapter_number=1,
                    title="第1章",
                    content="一段已经写好的正文。" * 20,
                    summary="用户手写的本章规划概要",
                    status="completed",
                )
            )
            await seed.commit()

        request = SimpleNamespace(state=SimpleNamespace(user_id="u1"))
        async with Session() as db:
            await chapters_api.update_chapter(
                "c1", ChapterUpdate(content=""), request, db
            )

        async with Session() as verify:
            kept = await verify.get(Chapter, "c1")
            assert kept.summary == "用户手写的本章规划概要"
    finally:
        await engine.dispose()


# ===== 字数引导：target ± 15% 与补写阈值不得互相矛盾 =====


@pytest.mark.parametrize(
    "target,expected",
    [
        (2000, (1700, 2300)),
        (2500, (2200, 2900)),
        (3000, (2600, 3500)),
        (4000, (3400, 4600)),
        (5000, (4300, 5800)),
    ],
)
def test_length_guidance_range_is_target_plus_minus_15_percent(target, expected):
    assert length_guidance_range(target) == expected


def test_length_guidance_range_handles_missing_and_small_targets():
    assert length_guidance_range(None) is None
    assert length_guidance_range(0) is None
    assert length_guidance_range("bad") is None
    low, high = length_guidance_range(800)
    assert low < 800 < high
    assert high - low < 300, "小目标按精确值保护，不向百位取整"


@pytest.mark.parametrize("target", [2000, 2500, 3000, 4000, 5000])
def test_guidance_floor_never_triggers_forced_top_up(target):
    """模型按引导区间正常收尾（写到 low）绝不能被 needs_top_up 反手补写。"""
    low, _high = length_guidance_range(target)
    assert needs_top_up(low, target, "stop") is False
    # 只有跌破补写硬底线（0.80 目标，且受软兜底 2500 封顶）才会触发补写
    effective_floor = min(SOFT_TOP_UP_FLOOR_CAP, length_floor_for(target))
    assert needs_top_up(effective_floor - 1, target, "stop") is True


def test_resume_block_carries_an_upper_bound():
    zh = build_continuation_block("字" * 500, 3000, "zh", reason="resume")
    assert "3500" in zh and "以内" in zh
    en = build_continuation_block("word " * 100, 3000, "en", reason="resume")
    assert "3500" in en
    # 补写（非续写）不受上限约束：只按软兜底补足
    assert "以内" not in build_continuation_block("字" * 1000, 3000, "zh")


# ===== 向量记忆：距离 → 相似度必须落在 [0,1] 且阈值可命中 =====


def test_cosine_space_uses_one_minus_distance():
    assert _distance_to_similarity(0.0, "cosine") == pytest.approx(1.0)
    assert _distance_to_similarity(0.4, "cosine") == pytest.approx(0.6)
    assert _distance_to_similarity(2.0, "cosine") == pytest.approx(0.0)


def test_legacy_l2_space_maps_to_bounded_similarity():
    """存量 L2 库的平方距离可以远超 1；旧实现 1-distance 恒为负，阈值永久失效。"""
    for distance in (0.0, 1.0, 2.0, 5.0, 50.0):
        similarity = _distance_to_similarity(distance, "l2")
        assert 0.0 <= similarity <= 1.0
    assert _distance_to_similarity(0.0, "l2") == pytest.approx(1.0)
    assert _distance_to_similarity(0.0, "l2") > _distance_to_similarity(1.0, "l2")
    # 高相关（距离 0.25）必须能过 0.60 阈值，低相关不能
    assert _distance_to_similarity(0.25, "l2") > 0.60
    assert _distance_to_similarity(5.0, "l2") < 0.60


def test_nan_distance_never_becomes_a_top_similarity():
    """异常距离不得换算成满分，否则会绕过 0.60 阈值直接进提示词。"""
    for space in ("cosine", "ip", "l2", "unknown"):
        assert _distance_to_similarity(float("nan"), space) == 0.0


def test_collection_space_reads_metadata_then_configuration():
    assert _collection_space(SimpleNamespace(metadata={"hnsw:space": "cosine"}, configuration={})) == "cosine"

    legacy = SimpleNamespace(metadata={"user_id": "u"}, configuration={"hnsw": {"space": "l2"}})
    assert _collection_space(legacy) == "l2"

    # 两处都取不到 → 按存量 L2 处理（不会 error）
    bare = SimpleNamespace(metadata=None, configuration=None)
    assert _collection_space(bare) == "l2"


# ===== 近因衔接锚点：位置契约与截断 =====


def test_continuity_anchor_sits_between_world_rules_and_style_tail():
    from app.api.chapters import (
        CONTINUITY_ANCHOR_CHARS,
        _append_continuity_anchor,
        _append_style_tail,
        _append_world_context,
    )

    previous = "前" * 100 + "上一章结尾状态"
    prompt = "BODY"
    prompt = _append_world_context(prompt, "世界规则占位")
    prompt = _append_continuity_anchor(
        prompt, previous * 20, chapter_number=3, language="zh"
    )
    prompt = _append_style_tail(prompt, "", 3000)

    assert prompt.index("<world_rules") < prompt.index("<continuity_anchor")
    assert prompt.index("<continuity_anchor") < prompt.index("【篇幅引导】")
    # 只带上一章结尾，不整章回灌
    tail_block = prompt[prompt.index("<continuity_anchor") : prompt.index("</continuity_anchor>")]
    assert len(tail_block) < CONTINUITY_ANCHOR_CHARS + 500
    # 三条硬规则必须齐备
    assert "时间倒流" in tail_block and "抢写下一章" in tail_block


def test_continuity_anchor_is_skipped_for_first_chapter_or_empty_context():
    from app.api.chapters import _append_continuity_anchor

    assert _append_continuity_anchor("BODY", "上文", chapter_number=1) == "BODY"
    assert _append_continuity_anchor("BODY", "", chapter_number=5) == "BODY"
    assert _append_continuity_anchor("BODY", None, chapter_number=5) == "BODY"


def test_continuity_anchor_has_english_variant():
    from app.api.chapters import _append_continuity_anchor

    prompt = _append_continuity_anchor("BODY", "previous ending", chapter_number=2, language="en")
    assert "<continuity_anchor" in prompt
    assert "No time rollback" in prompt


# ===== resolve_plan：存量污染 summary 不得进入本章大纲 =====


def test_resolve_plan_discards_draft_prefix_summary():
    """旧版落库留下的「正文前 300 字」不能以【章节概要】身份劫持本章大纲。"""
    from app.services.outline_plan_adapter import resolve_plan, render_plan_text

    content = "旧稿开头" + "铺陈" * 200
    chapter = SimpleNamespace(
        summary=content[:300],
        content=content,
        expansion_plan=None,
    )
    outline = SimpleNamespace(
        content="第3章规划：主角离开客栈向南。",
        structure='{"summary": "结构概要：主角离开客栈向南。", "key_points": ["离店"]}',
    )
    plan = resolve_plan(chapter, outline, target_word_count=3000)

    assert "旧稿开头" not in (plan.get("plot_summary") or "")
    # summary 被判污染后回退到 outline 规划文本（outline.content 优先于 structure.summary）
    assert plan.get("plot_summary") == "第3章规划：主角离开客栈向南。"
    assert "旧稿开头" not in render_plan_text(plan)


def test_resolve_plan_keeps_clean_plan_summary():
    from app.services.outline_plan_adapter import resolve_plan

    chapter = SimpleNamespace(
        summary="本章规划：主角与师父对峙。",
        content="正文开头与规划无关。" * 30,
        expansion_plan=None,
    )
    plan = resolve_plan(chapter, None, target_word_count=3000)
    assert plan["plot_summary"] == "本章规划：主角与师父对峙。"


def test_resolve_plan_prefers_expansion_plan_after_dropping_polluted_summary():
    import json

    from app.services.outline_plan_adapter import resolve_plan

    content = "旧稿正文" * 100
    chapter = SimpleNamespace(
        summary=content[:300],
        content=content,
        expansion_plan=json.dumps({"plot_summary": "plan 里的旧摘要", "key_events": ["事件A"]}),
    )
    plan = resolve_plan(chapter, None, target_word_count=3000)
    # summary 被判定为污染后，expansion_plan 的旧摘要成为兜底（不再是正文前缀）
    assert plan["plot_summary"] == "plan 里的旧摘要"
    assert plan["key_events"] == ["事件A"]


# ===== 1-N 构建器：同样的边界与去重 =====


@pytest.mark.anyio
async def test_one_to_many_builder_excludes_current_draft_and_previous_chapter(tmp_path):
    from app.services.chapter_context_service import OneToManyContextBuilder

    engine = _sqlite_engine(tmp_path / "continuity_1n.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as seed:
            seed.add(
                Project(
                    id="p1",
                    user_id="u1",
                    title="项目",
                    description="d",
                    outline_mode="one-to-many",
                )
            )
            seed.add_all([_outline("p1", n, f"第{n}章概要") for n in (1, 2, 3)])
            seed.add_all(
                [
                    Chapter(
                        id="c1",
                        project_id="p1",
                        outline_id="o-1",
                        chapter_number=1,
                        title="第1章",
                        content="第一章已写成稿。",
                        status="completed",
                    ),
                    Chapter(
                        id="c2",
                        project_id="p1",
                        outline_id="o-2",
                        chapter_number=2,
                        title="第2章",
                        content="第二章已写成稿，结尾停在渡口。",
                        status="completed",
                    ),
                    Chapter(
                        id="c3",
                        project_id="p1",
                        outline_id="o-3",
                        chapter_number=3,
                        title="第3章",
                        content="第三章断点草稿不该进全书块。",
                        status="writing",
                    ),
                ]
            )
            await seed.commit()

        async with Session() as db:
            chapter = await db.get(Chapter, "c3")
            project = await db.get(Project, "p1")
            outline = await db.get(Outline, "o-3")
            builder = OneToManyContextBuilder(
                memory_service=None,
                foreshadow_service=None,
                full_book_budget_chars=100_000,
            )
            context = await builder.build(chapter, project, outline, "u1", db)

        assert context.continuation_point == "第二章已写成稿，结尾停在渡口。"
        assert "第三章断点草稿" not in (context.full_book_context or "")
        assert "第二章已写成稿" not in (context.full_book_context or "")
        assert "第一章已写成稿" in (context.full_book_context or "")
    finally:
        await engine.dispose()


def test_small_target_guidance_never_sits_below_the_top_up_floor():
    """target=500（API 允许的最小值）时，引导下限必须被补写硬底线抬起。"""
    low, high = length_guidance_range(500)
    assert low >= length_floor_for(500) == 500
    assert low < high
    assert needs_top_up(low, 500, "stop") is False


def test_resume_block_asks_to_close_when_draft_already_reaches_target():
    block = build_continuation_block("字" * 3000, 3000, "zh", reason="resume")
    assert "直接收束" in block
    assert "至少再写 0 字" not in block

    en = build_continuation_block("word " * 600, 3000, "en", reason="resume")
    assert "close the chapter now" in en.lower()


@pytest.mark.anyio
async def test_one_to_one_keeps_previous_chapter_without_content_in_full_book(tmp_path):
    """无正文的上一章不会被当作衔接锚点剔除，仍以标题/规划留在全书块。"""
    engine = _sqlite_engine(tmp_path / "empty_prev.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as seed:
            seed.add(
                Project(
                    id="p1",
                    user_id="u1",
                    title="项目",
                    description="d",
                    outline_mode="one-to-one",
                )
            )
            seed.add_all([_outline("p1", n, f"第{n}章概要") for n in (1, 2, 3)])
            seed.add_all(
                [
                    Chapter(
                        id="c1",
                        project_id="p1",
                        outline_id="o-1",
                        chapter_number=1,
                        title="第1章",
                        content="第一章已写成稿。",
                        status="completed",
                    ),
                    Chapter(
                        id="c2",
                        project_id="p1",
                        outline_id="o-2",
                        chapter_number=2,
                        title="第2章空稿",
                        content="",
                        status="draft",
                    ),
                    Chapter(
                        id="c3",
                        project_id="p1",
                        outline_id="o-3",
                        chapter_number=3,
                        title="第3章",
                        content="",
                        status="draft",
                    ),
                ]
            )
            await seed.commit()

        async with Session() as db:
            chapter = await db.get(Chapter, "c3")
            project = await db.get(Project, "p1")
            outline = await db.get(Outline, "o-3")
            builder = OneToOneContextBuilder(
                memory_service=None,
                foreshadow_service=None,
                full_book_budget_chars=100_000,
            )
            context = await builder.build(chapter, project, outline, "u1", db)

        assert context.continuation_point is None
        assert "第2章空稿" in (context.full_book_context or ""), (
            "无正文的上一章没有被注入，就不能从全书块里剔除"
        )
    finally:
        await engine.dispose()
