"""分卷（Volume）AI 上下文与本卷优先 RAG 测试。

覆盖：
- 卷上下文块（含跨卷首章衔接）构建；
- RAG 记忆分层融合（本卷 7 条 + 跨卷伏笔/高重要度 3 条保底，metadata.chapter_id 路径）；
- 超预算全书注入优先当前卷；
- 分卷上下文与全书文笔画像 / 语感锚点的位置与逐字兼容（零破坏）；
- 大纲续写/展开的卷上下文注入与 `mode="new"` 误清空守卫。
"""
import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from types import SimpleNamespace

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.database import Base
from app.models.chapter import Chapter
from app.models.outline import Outline
from app.models.project import Project
from app.models.volume import Volume
from app.api.chapters import (
    _append_full_book_context,
    _append_volume_context,
    _append_world_context,
    _append_style_tail,
    _build_generation_system_prompt,
)
from app.services.chapter_context_service import _build_full_book_context
from app.services.style_anchors import ANCHOR_HEADER, build_style_anchor_block
from app.services.volume_context_service import (
    build_volume_context_block,
    build_volume_summaries_map,
    get_volume_chapter_ids,
    prioritize_volume_memories,
)

USER_ID = "user-1"

SAMPLE_STYLE_PROFILE = """本书文笔画像（测试占位）

## 整体印象
> 整体文笔通俗直白，段落短促，善用因果长句剖析博弈。

## 句式节奏与场景切换
- 全书统计参考：平均句长：29.7 字，短句占比：28%，对话占比：23%，段落长度中位：38 字

## 本书语言指纹（全书实测）
- 作者高频语感词（请保留自然使用，勿被去AI味误删）：可是、虽然、因为、仿佛
- 原文极少/几乎不出现（切勿滥用）：——、顿了顿、瞳孔一缩、识海
- 标点与章尾习惯：感叹号约 8.3 次/千字，破折号全书共 2 次；章尾对话收尾占比 56%

## 必须做到
1. 依据人物阶层区分口吻。
2. 交锋打斗时用因果逻辑长句写出博弈感。
"""


@pytest.fixture
async def db_session():
    db_path = f"/tmp/test_volume_ctx_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()
    if os.path.exists(db_path):
        os.remove(db_path)


async def _seed(db_session, *, outline_mode: str = "one-to-many"):
    project = Project(
        id="project-a", user_id=USER_ID, title="占位项目",
        outline_mode=outline_mode, current_words=0,
    )
    v1 = Volume(id="v1", project_id="project-a", volume_number=1, title="卷一",
                summary="第一卷卷纲：主角初入宗门，奠定主线。", time_span="第一年",
                theme_or_arc="成长与选择", boundary_constraints="不得提前揭示终局",
                target_chapters=10, status="completed", order_index=1)
    v2 = Volume(id="v2", project_id="project-a", volume_number=2, title="卷二",
                summary="第二卷卷纲：宗门大比与外部势力介入。", time_span="第二年",
                theme_or_arc="对抗与牺牲", boundary_constraints="不得让主角获得最终答案",
                target_chapters=12, status="writing", order_index=2)
    outlines = [
        Outline(id="o1", project_id="project-a", title="大纲一", order_index=1,
                content="大纲一内容", volume_id="v1"),
        Outline(id="o2", project_id="project-a", title="大纲二", order_index=2,
                content="大纲二内容", volume_id="v2"),
    ]
    chapters = [
        Chapter(id="c1", project_id="project-a", chapter_number=1, title="章一",
                content="第一卷正文占位内容。", word_count=10, outline_id="o1", volume_id="v1",
                summary="第一卷第一章摘要"),
        Chapter(id="c2", project_id="project-a", chapter_number=2, title="章二",
                content="第一卷第二章正文占位内容。", word_count=12, outline_id="o1", volume_id="v1"),
        Chapter(id="c3", project_id="project-a", chapter_number=3, title="章三",
                content="第二卷首章正文占位内容。", word_count=12, outline_id="o2", volume_id="v2"),
        Chapter(id="c4", project_id="project-a", chapter_number=4, title="章四",
                content=None, word_count=0, outline_id="o2", volume_id="v2"),
    ]
    db_session.add_all([project, v1, v2, *outlines, *chapters])
    await db_session.commit()
    return project, v1, v2, outlines, chapters


@pytest.mark.anyio
async def test_build_volume_context_block_and_cross_volume_opening(db_session):
    _project, v1, v2, _outlines, _chapters = await _seed(db_session)

    # 无分卷 → None
    assert await build_volume_context_block(db_session, "project-a", None) is None
    # 卷不存在 → None
    assert await build_volume_context_block(db_session, "project-a", "missing") is None

    block = await build_volume_context_block(
        db_session, "project-a", v2.id, current_chapter_number=4
    )
    assert "第2卷《卷二》" in block
    assert "时间跨度：第二年" in block
    assert "主题/角色弧光：对抗与牺牲" in block
    assert "卷纲：第二卷卷纲" in block
    assert "边界约束：不得让主角获得最终答案" in block
    assert "卷内进度" in block
    # 第 4 章是卷二第 2 章（卷首 2 章窗口内）→ 附带上一卷收束
    assert "跨卷衔接" in block
    assert "第一卷卷纲：主角初入宗门" in block
    assert "上一卷末章（第2章《章二》）收束：第一卷第二章正文占位内容" in block

    # 卷中后段不再重复跨卷衔接
    late = await build_volume_context_block(
        db_session, "project-a", v1.id, current_chapter_number=2
    )
    assert "跨卷衔接" not in late

    chapter_ids = await get_volume_chapter_ids(db_session, "project-a", v1.id)
    assert chapter_ids == {"c1", "c2"}


@pytest.mark.anyio
async def test_prioritize_volume_memories_metadata_path_quota_and_foreshadow_floor(db_session):
    _project, v1, _v2, _outlines, _chapters = await _seed(db_session)
    volume_ids = await get_volume_chapter_ids(db_session, "project-a", v1.id)

    memories = []
    # 9 条本卷记忆
    for index in range(9):
        memories.append({
            "id": f"vol-{index}",
            "content": f"本卷记忆{index}",
            "metadata": {"chapter_id": "c1" if index % 2 == 0 else "c2",
                         "chapter_number": 1, "importance": 0.5, "is_foreshadow": 0},
            "similarity": 0.9 - index * 0.01,
        })
    # 6 条跨卷记忆：2 条伏笔、1 条高重要度、3 条普通
    for index in range(6):
        memories.append({
            "id": f"cross-{index}",
            "content": f"跨卷记忆{index}",
            "metadata": {"chapter_id": "" if index == 0 else "c3",
                         "chapter_number": 3,
                         "importance": 0.8 if index == 1 else 0.3,
                         "is_foreshadow": 1 if index == 0 else 0},
            "similarity": 0.5,
        })

    selected = prioritize_volume_memories(memories, volume_ids, limit=10)
    ids = [memory["id"] for memory in selected]
    assert len(selected) == 10
    assert len([i for i in ids if i.startswith("vol-")]) == 7
    assert len([i for i in ids if i.startswith("cross-")]) == 3
    # 跨卷保底优先伏笔与高重要度
    assert {"cross-0", "cross-1"} <= {i for i in ids if i.startswith("cross-")}

    # 本卷不足 7 条 → 由跨卷补足到候选上限（3 本卷 + 6 跨卷 = 9）
    few_volume = memories[:3] + memories[9:]
    selected_few = prioritize_volume_memories(few_volume, volume_ids, limit=10)
    assert len(selected_few) == 9
    assert len([m for m in selected_few if m["id"].startswith("vol-")]) == 3

    # metadata.chapter_id 为空串一律视为跨卷；非 dict metadata 不崩溃
    noisy = [
        {"id": "empty", "content": "x", "metadata": {"chapter_id": ""}},
        {"id": "none", "content": "y"},
        {"id": "hit", "content": "z", "metadata": {"chapter_id": "c1"}},
    ]
    selected_noisy = prioritize_volume_memories(noisy, volume_ids)
    assert [m["id"] for m in selected_noisy][0] == "hit"


def _chapter(number, title, content, volume_id):
    return SimpleNamespace(
        chapter_number=number, title=title, content=content,
        volume_id=volume_id, summary=None, expansion_plan=None, id=f"ch-{number}",
    )


def test_full_book_context_over_budget_prefers_current_volume():
    chapters = [
        _chapter(1, "卷一之一", "旧卷正文" * 40, "v1"),
        _chapter(2, "卷一之二", "旧卷正文续" * 40, "v1"),
        _chapter(3, "卷二之一", "本卷正文甲" * 40, "v2"),
        _chapter(4, "卷二之二", "本卷正文乙" * 40, "v2"),
    ]
    summaries = {"v1": "第1卷《卷一》：旧卷卷纲收束"}

    weighted = _build_full_book_context(
        chapters,
        budget_chars=len("本卷正文甲" * 40) + 400,
        current_volume_id="v2",
        volume_summaries=summaries,
    )
    assert "本卷正文甲" in weighted
    assert "旧卷正文" not in weighted
    assert "第1卷《卷一》" in weighted
    assert "第2章《卷一之二》" in weighted or "第1章《卷一之一》" in weighted

    # 未分卷章节与当前卷同属「本卷」：混合场景下仍保留全文资格
    mixed = [
        _chapter(1, "未分卷第 1 章", "未分卷正文甲" * 40, None),
        _chapter(2, "卷二甲", "本卷正文" * 40, "v2"),
        _chapter(3, "卷一乙", "旧卷正文乙" * 40, "v1"),
    ]
    mixed_result = _build_full_book_context(
        mixed,
        budget_chars=len("未分卷正文甲" * 40) + len("本卷正文" * 40) + 50,
        current_volume_id="v2",
        volume_summaries={"v1": "第1卷《卷一》：旧卷卷纲"},
    )
    assert "未分卷正文甲" in mixed_result
    assert "本卷正文" in mixed_result
    assert "旧卷正文乙" not in mixed_result

    # 预算充足 → 仍全量注入，不做卷压缩
    full = _build_full_book_context(
        chapters,
        budget_chars=100000,
        current_volume_id="v2",
        volume_summaries=summaries,
    )
    assert "旧卷正文" in full and "本卷正文甲" in full


def test_volume_context_preserves_style_system_prompt_and_anchor_tail():
    baseline = _build_generation_system_prompt(
        SAMPLE_STYLE_PROFILE, None, log_prefix="基线 - "
    )
    with_volume = _build_generation_system_prompt(
        SAMPLE_STYLE_PROFILE, None, log_prefix="分卷 - "
    )
    assert baseline == with_volume, "System Prompt 风格块必须与无分卷时逐字一致"

    volume_context = "第2卷《卷二》\n卷纲：第二卷卷纲\n边界约束：不得越界"
    prompt = "【用户提示词】本章剧情"
    prompt = _append_full_book_context(prompt, "全书已发生剧情")
    prompt = _append_volume_context(prompt, volume_context)
    prompt = _append_world_context(prompt, "世界规则占位")
    style_with_anchor = (
        SAMPLE_STYLE_PROFILE
        + "\n"
        + build_style_anchor_block(["原文语感样本一：短句推进，因果长句收束。"])
    )
    prompt = _append_style_tail(prompt, style_with_anchor, target_chars=4000)

    assert "<volume_context priority=\"P0\">" in prompt
    assert "第二卷卷纲" in prompt
    # 位置契约：全书 → volume → world → 风格/锚点尾块
    assert prompt.index("<full_book_context") < prompt.index("<volume_context")
    assert prompt.index("<volume_context") < prompt.index("<world_rules")
    assert prompt.index("<volume_context") < prompt.index(ANCHOR_HEADER)
    # 尾块内容未被改写
    assert "依据人物阶层区分口吻" in prompt
    assert "本书原文语感锚点" in prompt


@pytest.mark.anyio
async def test_build_volume_summaries_map_for_over_budget_compression(db_session):
    _project, v1, v2, _outlines, _chapters = await _seed(db_session)
    summaries = await build_volume_summaries_map(db_session, "project-a")

    assert set(summaries) == {v1.id, v2.id}
    assert summaries[v1.id].startswith("第1卷《卷一》")
    assert "第一卷卷纲" in summaries[v1.id]
    assert "已完成 2 章" in summaries[v1.id]
    assert "已完成 1 章" in summaries[v2.id]


@pytest.mark.anyio
async def test_outline_generate_and_expand_inject_volume_context_and_guard_new_mode(db_session):
    from app.api.outlines import (
        _build_outline_continue_context,
        _normalize_outline_generation_mode,
    )
    from app.services.plot_expansion_service import PlotExpansionService

    project, v1, v2, outlines, _chapters = await _seed(db_session)

    # 指定分卷且已有大纲：mode="new" 必须被强制改为 continue（防止清空其它卷）
    data = {"mode": "new", "volume_id": v2.id}
    assert _normalize_outline_generation_mode(data, outlines) == "continue"
    # 未指定分卷时保留 new（历史行为）
    assert _normalize_outline_generation_mode({"mode": "new"}, outlines) == "new"
    # 没有大纲时指定分卷仍是 new
    assert _normalize_outline_generation_mode({"mode": "auto", "volume_id": v2.id}, []) == "new"

    context = await _build_outline_continue_context(
        project=project,
        latest_outlines=outlines,
        characters=[],
        chapter_count=5,
        plot_stage="development",
        story_direction="自然延续",
        requirements="原有要求",
        db=db_session,
        volume_id=v2.id,
    )
    assert "第二卷卷纲" in context["volume_context"]
    assert "不得让主角获得最终答案" in context["volume_context"]
    assert context["stats"]["total_length"] >= len(context["volume_context"])

    # 展开大纲：上下文包含所属卷的卷纲与边界约束
    service = PlotExpansionService(ai_service=None)
    outline_context = await service._get_outline_context(outlines[1], "project-a", db_session)
    assert "本卷设定" in outline_context
    assert "第二卷卷纲" in outline_context
    assert "不得让主角获得最终答案" in outline_context

