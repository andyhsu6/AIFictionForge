"""伏笔三态闭环（planted / partially_resolved / resolved）全链路回归测试。

全部使用中性占位数据，仅使用临时内存 SQLite，不触碰本地书库。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.chapter import Chapter
from app.models.foreshadow import Foreshadow
from app.models.memory import PlotAnalysis
from app.models.project import Project
from app.schemas.foreshadow import (
    SyncFromAnalysisRequest,
    SyncFromAnalysisResponse,
)
from app.services.chapter_context_service import (
    OneToManyContextBuilder,
    OneToOneContextBuilder,
    _build_foreshadow_reminders,
)
from app.services.foreshadow_service import ForeshadowService
from app.services.plot_analyzer import PlotAnalyzer, _merge_chunk_analyses

PROJECT_ID = "proj-fs-three-state"


def _run(scenario) -> None:
    async def wrapper() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            await scenario(session)
        await engine.dispose()

    asyncio.run(wrapper())


async def _seed_project_and_chapters(session, numbers: tuple[int, ...]) -> None:
    session.add(
        Project(id=PROJECT_ID, user_id="user-placeholder", title="占位测试项目")
    )
    for number in numbers:
        session.add(
            Chapter(
                id=f"ch-{number}",
                project_id=PROJECT_ID,
                chapter_number=number,
                title=f"第{number}章",
                content=f"占位正文{number}",
            )
        )
    await session.commit()


async def _transition_to_resolved(session) -> Foreshadow:
    svc = ForeshadowService()
    await svc.auto_update_from_analysis(
        db=session,
        project_id=PROJECT_ID,
        chapter_id="ch-1",
        chapter_number=1,
        analysis_foreshadows=[
            {
                "title": "占位伏笔",
                "content": "占位伏笔内容",
                "type": "planted",
                "strength": 8,
                "subtlety": 7,
                "keyword": "占位关键词",
                "category": "mystery",
                "related_characters": ["角色甲"],
                "estimated_resolve_chapter": 10,
            }
        ],
    )
    fs = (
        await session.execute(
            select(Foreshadow).where(Foreshadow.project_id == PROJECT_ID)
        )
    ).scalar_one()
    await svc.auto_update_from_analysis(
        db=session,
        project_id=PROJECT_ID,
        chapter_id="ch-2",
        chapter_number=2,
        analysis_foreshadows=[
            {
                "title": "占位伏笔",
                "content": "推进内容",
                "type": "partially_resolved",
                "reference_foreshadow_id": fs.id,
                "strength": 8,
                "subtlety": 7,
                "keyword": "推进关键词",
                "category": "mystery",
                "related_characters": ["角色甲"],
                "estimated_resolve_chapter": 10,
            }
        ],
    )
    await svc.auto_update_from_analysis(
        db=session,
        project_id=PROJECT_ID,
        chapter_id="ch-5",
        chapter_number=5,
        analysis_foreshadows=[
            {
                "title": "占位伏笔",
                "content": "回收内容",
                "type": "resolved",
                "reference_foreshadow_id": fs.id,
                "strength": 8,
                "subtlety": 7,
                "keyword": "回收关键词",
                "category": "mystery",
                "related_characters": ["角色甲"],
                "estimated_resolve_chapter": 5,
            }
        ],
    )
    return fs


def test_three_state_transition_closes_loop():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2, 5))
        svc = ForeshadowService()

        stats1 = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-1",
            chapter_number=1,
            analysis_foreshadows=[
                {
                    "title": "占位伏笔",
                    "content": "占位伏笔内容",
                    "type": "planted",
                    "strength": 8,
                    "subtlety": 7,
                    "keyword": "占位关键词",
                    "category": "mystery",
                    "related_characters": ["角色甲"],
                    "estimated_resolve_chapter": 10,
                }
            ],
        )
        assert stats1["planted_count"] == 1
        fs = (
            await session.execute(
                select(Foreshadow).where(Foreshadow.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert fs.status == "planted"

        stats2 = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-2",
            chapter_number=2,
            analysis_foreshadows=[
                {
                    "title": "占位伏笔",
                    "content": "局部推进内容",
                    "type": "partially_resolved",
                    "reference_foreshadow_id": fs.id,
                    "strength": 8,
                    "subtlety": 7,
                    "keyword": "推进关键词",
                    "category": "mystery",
                    "related_characters": ["角色甲"],
                    "estimated_resolve_chapter": 10,
                }
            ],
        )
        assert stats2["partially_resolved_count"] == 1
        assert stats2["resolved_count"] == 0
        await session.refresh(fs)
        assert fs.status == "partially_resolved"
        assert fs.actual_resolve_chapter_id == "ch-2"
        assert fs.actual_resolve_chapter_number == 2
        assert fs.resolved_at is None
        assert fs.resolution_text == "[第2章] 局部推进内容"

        stats5 = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-5",
            chapter_number=5,
            analysis_foreshadows=[
                {
                    "title": "占位伏笔",
                    "content": "彻底回收内容",
                    "type": "resolved",
                    "reference_foreshadow_id": fs.id,
                    "strength": 8,
                    "subtlety": 7,
                    "keyword": "回收关键词",
                    "category": "mystery",
                    "related_characters": ["角色甲"],
                    "estimated_resolve_chapter": 5,
                }
            ],
        )
        assert stats5["resolved_count"] == 1
        assert stats5["partially_resolved_count"] == 0
        await session.refresh(fs)
        assert fs.status == "resolved"
        assert fs.actual_resolve_chapter_id == "ch-5"
        assert fs.actual_resolve_chapter_number == 5
        assert fs.resolved_at is not None
        assert fs.resolution_text == "[第2章] 局部推进内容\n[第5章] 彻底回收内容"

    _run(scenario)


def test_resolved_not_downgraded_and_null_reference_falls_back_to_content_match():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2, 3))
        resolved_at = datetime(2026, 1, 1, 8, 0, 0)
        session.add_all(
            [
                Foreshadow(
                    id="fs-resolved",
                    project_id=PROJECT_ID,
                    title="已完成占位伏笔",
                    content="占位内容甲",
                    status="resolved",
                    plant_chapter_number=1,
                    actual_resolve_chapter_id="ch-2",
                    actual_resolve_chapter_number=2,
                    resolved_at=resolved_at,
                    resolution_text="[第2章] 已回收内容",
                    source_type="analysis",
                ),
                Foreshadow(
                    id="fs-null",
                    project_id=PROJECT_ID,
                    title="空串回退占位甲",
                    content="占位内容乙",
                    status="planted",
                    plant_chapter_number=1,
                    target_resolve_chapter_number=10,
                    source_type="analysis",
                ),
                Foreshadow(
                    id="fs-empty",
                    project_id=PROJECT_ID,
                    title="空串回退占位乙",
                    content="占位内容丙",
                    status="planted",
                    plant_chapter_number=1,
                    target_resolve_chapter_number=10,
                    source_type="analysis",
                ),
            ]
        )
        await session.commit()
        svc = ForeshadowService()

        stats_no_downgrade = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-3",
            chapter_number=3,
            analysis_foreshadows=[
                {
                    "title": "已完成占位伏笔",
                    "content": "不应覆盖",
                    "type": "partially_resolved",
                    "reference_foreshadow_id": "fs-resolved",
                }
            ],
        )
        assert stats_no_downgrade["partially_resolved_count"] == 0
        resolved_fs = (
            await session.execute(
                select(Foreshadow).where(Foreshadow.id == "fs-resolved")
            )
        ).scalar_one()
        assert resolved_fs.status == "resolved"
        assert resolved_fs.resolved_at == resolved_at
        assert resolved_fs.resolution_text == "[第2章] 已回收内容"

        stats_null = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-3",
            chapter_number=3,
            analysis_foreshadows=[
                {
                    "title": "空串回退占位甲",
                    "content": "空串回退内容甲",
                    "type": "partially_resolved",
                    "reference_foreshadow_id": "null",
                }
            ],
        )
        assert stats_null["partially_resolved_count"] == 1
        assert stats_null.get("skipped_resolve_count", 0) == 0
        fs_null = (
            await session.execute(select(Foreshadow).where(Foreshadow.id == "fs-null"))
        ).scalar_one()
        assert fs_null.status == "partially_resolved"
        assert fs_null.resolution_text == "[第3章] 空串回退内容甲"

        stats_empty = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-3",
            chapter_number=3,
            analysis_foreshadows=[
                {
                    "title": "空串回退占位乙",
                    "content": "空串回退内容乙",
                    "type": "partially_resolved",
                    "reference_foreshadow_id": "",
                }
            ],
        )
        assert stats_empty["partially_resolved_count"] == 1
        fs_empty = (
            await session.execute(select(Foreshadow).where(Foreshadow.id == "fs-empty"))
        ).scalar_one()
        assert fs_empty.status == "partially_resolved"
        assert fs_empty.resolution_text == "[第3章] 空串回退内容乙"

    _run(scenario)


def test_partially_resolved_without_match_does_not_create_foreshadow():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2))
        session.add(
            Foreshadow(
                id="fs-existing",
                project_id=PROJECT_ID,
                title="已有占位伏笔",
                content="已有内容",
                status="planted",
                plant_chapter_number=1,
                target_resolve_chapter_number=10,
                source_type="analysis",
            )
        )
        await session.commit()
        svc = ForeshadowService()

        stats = await svc.auto_update_from_analysis(
            db=session,
            project_id=PROJECT_ID,
            chapter_id="ch-2",
            chapter_number=2,
            analysis_foreshadows=[
                {
                    "title": "完全不匹配的占位标题",
                    "content": "完全无关的占位推进内容",
                    "type": "partially_resolved",
                    "reference_foreshadow_id": "missing-placeholder-id",
                },
                {
                    "title": "另一条无 ID 的占位标题",
                    "content": "另一段无关的占位描述",
                    "type": "partially_resolved",
                },
            ],
        )
        assert stats["partially_resolved_count"] == 0
        assert stats.get("skipped_resolve_count", 0) == 2
        total = (
            await session.execute(
                select(func.count()).select_from(Foreshadow).where(
                    Foreshadow.project_id == PROJECT_ID
                )
            )
        ).scalar_one()
        assert total == 1

    _run(scenario)


def test_queries_urgency_and_reminders_include_partially_resolved():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2, 3, 4, 5, 7))
        session.add_all(
            [
                Foreshadow(
                    id="fs-must",
                    project_id=PROJECT_ID,
                    title="必须回收占位",
                    content="占位内容一",
                    status="partially_resolved",
                    plant_chapter_number=1,
                    target_resolve_chapter_number=5,
                    resolution_text="[第2章] 中段局部推进",
                    source_type="analysis",
                ),
                Foreshadow(
                    id="fs-overdue",
                    project_id=PROJECT_ID,
                    title="超期占位",
                    content="占位内容二",
                    status="partially_resolved",
                    plant_chapter_number=1,
                    target_resolve_chapter_number=3,
                    resolution_text="[第2章] 超期局部推进",
                    source_type="analysis",
                ),
                Foreshadow(
                    id="fs-upcoming",
                    project_id=PROJECT_ID,
                    title="近期占位",
                    content="占位内容三",
                    status="partially_resolved",
                    plant_chapter_number=1,
                    target_resolve_chapter_number=7,
                    resolution_text="[第2章] 近期局部推进",
                    source_type="analysis",
                ),
            ]
        )
        await session.commit()
        svc = ForeshadowService()

        pending = await svc.get_pending_resolve_foreshadows(session, PROJECT_ID, 5, lookahead=5)
        overdue = await svc.get_overdue_foreshadows(session, PROJECT_ID, 5)
        must = await svc.get_must_resolve_foreshadows(session, PROJECT_ID, 5)
        for_analysis = await svc.get_planted_foreshadows_for_analysis(session, PROJECT_ID)

        assert {f.id for f in pending} >= {"fs-must", "fs-overdue", "fs-upcoming"}
        assert {f.id for f in overdue} == {"fs-overdue"}
        assert {f.id for f in must} == {"fs-must"}
        assert {item["id"] for item in for_analysis} >= {
            "fs-must",
            "fs-overdue",
            "fs-upcoming",
        }
        assert all(item["status"] == "partially_resolved" for item in for_analysis)
        assert all(item["resolution_text"] for item in for_analysis)

        must_fs = next(f for f in must if f.id == "fs-must")
        overdue_fs = next(f for f in overdue if f.id == "fs-overdue")
        upcoming_fs = next(f for f in pending if f.id == "fs-upcoming")
        assert must_fs.get_urgency_level(5) == 2
        assert overdue_fs.get_urgency_level(5) == 3
        assert upcoming_fs.get_urgency_level(4) == 1
        assert upcoming_fs.get_urgency_level(1) == 0

        context = await svc.build_chapter_context(
            session, PROJECT_ID, 5, include_overdue=True, lookahead=5
        )
        text = context["context_text"]
        assert "必须回收占位[已部分推进]" in text
        assert "已有进展：[第2章] 中段局部推进" in text
        assert "超期占位[已部分推进]" in text
        assert "近期占位[已部分推进]" in text

        direct = await _build_foreshadow_reminders(svc, PROJECT_ID, 5, session)
        builder_1n = OneToManyContextBuilder(
            foreshadow_service=svc, full_book_budget_chars=1_000_000
        )
        builder_1_1 = OneToOneContextBuilder(
            foreshadow_service=svc, full_book_budget_chars=1_000_000
        )
        reminders_1n = await builder_1n._get_foreshadow_reminders(PROJECT_ID, 5, session)
        reminders_1_1 = await builder_1_1._get_foreshadow_reminders(
            PROJECT_ID, 5, session
        )
        for reminders in (direct, reminders_1n, reminders_1_1):
            assert reminders is not None
            assert "必须回收占位[已部分推进]" in reminders
            assert "已有进展：[第2章] 中段局部推进" in reminders
            assert "超期占位[已部分推进]" in reminders
            assert "近期占位[已部分推进]" in reminders

    _run(scenario)


def test_revert_handles_multi_chapter_rollback_and_middle_chapter_protection():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2, 5))
        fs = await _transition_to_resolved(session)
        svc = ForeshadowService()

        reverted_ch5 = await svc._revert_chapter_resolutions(session, PROJECT_ID, "ch-5")
        assert reverted_ch5 == 1
        await session.refresh(fs)
        assert fs.status == "partially_resolved"
        assert fs.actual_resolve_chapter_number == 2
        assert fs.actual_resolve_chapter_id == "ch-2"
        assert fs.resolved_at is None
        assert fs.resolution_text == "[第2章] 推进内容"

        reverted_ch2 = await svc._revert_chapter_resolutions(session, PROJECT_ID, "ch-2")
        assert reverted_ch2 == 1
        await session.refresh(fs)
        assert fs.status == "planted"
        assert fs.actual_resolve_chapter_id is None
        assert fs.actual_resolve_chapter_number is None
        assert fs.resolved_at is None
        assert fs.resolution_text is None

    _run(scenario)


def test_revert_middle_chapter_keeps_later_resolved_state():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2, 5))
        fs = await _transition_to_resolved(session)
        svc = ForeshadowService()
        await session.refresh(fs)
        resolved_at = fs.resolved_at

        reverted = await svc._revert_chapter_resolutions(session, PROJECT_ID, "ch-2")
        assert reverted == 1
        await session.refresh(fs)
        assert fs.status == "resolved"
        assert fs.actual_resolve_chapter_id == "ch-5"
        assert fs.actual_resolve_chapter_number == 5
        assert fs.resolved_at == resolved_at
        assert fs.resolution_text == "[第5章] 回收内容"

    _run(scenario)


def test_revert_legacy_plain_resolution_text():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 5))
        session.add(
            Foreshadow(
                id="fs-legacy",
                project_id=PROJECT_ID,
                title="历史纯文本占位",
                content="占位内容",
                status="resolved",
                plant_chapter_number=1,
                actual_resolve_chapter_id="ch-5",
                actual_resolve_chapter_number=5,
                resolved_at=datetime(2026, 1, 2, 3, 4, 5),
                resolution_text="旧版无章号前缀的纯文本揭示",
                source_type="analysis",
            )
        )
        await session.commit()
        svc = ForeshadowService()

        reverted = await svc._revert_chapter_resolutions(session, PROJECT_ID, "ch-5")
        assert reverted == 1
        fs = (
            await session.execute(select(Foreshadow).where(Foreshadow.id == "fs-legacy"))
        ).scalar_one()
        assert fs.status == "planted"
        assert fs.actual_resolve_chapter_id is None
        assert fs.actual_resolve_chapter_number is None
        assert fs.resolved_at is None
        assert fs.resolution_text is None

    _run(scenario)


def test_sync_from_analysis_replays_in_chapter_order_and_response_schema():
    async def scenario(session):
        await _seed_project_and_chapters(session, (1, 2, 5))
        analyses = [
            PlotAnalysis(
                id="pa-5",
                project_id=PROJECT_ID,
                chapter_id="ch-5",
                foreshadows=[
                    {
                        "title": "占位伏笔",
                        "content": "第5章彻底回收",
                        "type": "resolved",
                        "strength": 7,
                    }
                ],
            ),
            PlotAnalysis(
                id="pa-1",
                project_id=PROJECT_ID,
                chapter_id="ch-1",
                foreshadows=[
                    {
                        "title": "占位伏笔",
                        "content": "占位伏笔内容",
                        "type": "planted",
                        "strength": 7,
                        "subtlety": 6,
                        "keyword": "占位关键词",
                        "category": "mystery",
                        "related_characters": [],
                        "estimated_resolve_chapter": 10,
                    }
                ],
            ),
            PlotAnalysis(
                id="pa-2",
                project_id=PROJECT_ID,
                chapter_id="ch-2",
                foreshadows=[
                    {
                        "title": "占位伏笔",
                        "content": "第2章局部推进",
                        "type": "partially_resolved",
                        "strength": 7,
                        "subtlety": 6,
                        "keyword": "推进占位关键词",
                        "category": "mystery",
                        "related_characters": [],
                        "estimated_resolve_chapter": 10,
                    }
                ],
            ),
        ]
        session.add_all(analyses)
        await session.commit()
        svc = ForeshadowService()

        result = await svc.sync_from_analysis(
            session, PROJECT_ID, SyncFromAnalysisRequest()
        )
        assert result["synced_count"] == 3
        assert result["partially_resolved_count"] == 1
        assert result["resolved_count"] == 1
        assert result["skipped_count"] == 0

        response = SyncFromAnalysisResponse.model_validate(result)
        assert response.partially_resolved_count == 1
        assert response.resolved_count == 1
        assert response.synced_count == 3

        fs = (
            await session.execute(
                select(Foreshadow).where(Foreshadow.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert fs.status == "resolved"
        assert fs.resolution_text == "[第2章] 第2章局部推进\n[第5章] 第5章彻底回收"

    _run(scenario)


def test_merge_chunk_analyses_prefers_resolved_over_partially_resolved():
    chunk1 = {
        "foreshadows": [
            {
                "type": "partially_resolved",
                "reference_foreshadow_id": "fs-placeholder-1",
                "title": "占位伏笔",
                "strength": 9,
            }
        ]
    }
    chunk2 = {
        "foreshadows": [
            {
                "type": "resolved",
                "reference_foreshadow_id": "fs-placeholder-1",
                "title": "占位伏笔",
                "strength": 5,
            }
        ]
    }
    merged = _merge_chunk_analyses([chunk1, chunk2], [100, 100])
    assert len(merged["foreshadows"]) == 1
    assert merged["foreshadows"][0]["type"] == "resolved"


def test_memory_extraction_and_summary_cover_partially_resolved():
    analyzer = PlotAnalyzer(SimpleNamespace())
    analysis = {
        "foreshadows": [
            {
                "type": "partially_resolved",
                "title": "占位推进伏笔",
                "content": "占位推进内容",
                "keyword": "占位关键词",
                "strength": 7,
            },
            {
                "type": "partially_resolved",
                "title": "",
                "content": "无标题占位内容",
                "keyword": "",
                "strength": 6,
            },
            {
                "type": "partially_resolved",
                "title": "长" * 250,
                "content": "超长标题占位内容",
                "keyword": "",
                "strength": 5,
            },
        ],
        "scores": {},
        "plot_stage": "发展",
    }
    memories = analyzer.extract_memories_from_analysis(
        analysis,
        chapter_id="ch-2",
        chapter_number=2,
        chapter_content="占位关键词出现在这里。",
        chapter_title="第二章",
    )
    fs_memories = [m for m in memories if m["type"] == "foreshadow"]
    assert len(fs_memories) == 3

    first = fs_memories[0]
    assert first["title"] == "推进伏笔：占位推进伏笔"
    assert first["metadata"]["tags"] == ["伏笔", "partially_resolved"]
    assert first["metadata"]["is_foreshadow"] == 1
    assert first["metadata"]["foreshadow_type"] == "partially_resolved"

    second = fs_memories[1]
    assert second["title"] == "推进伏笔"
    assert "：" not in second["title"]

    third = fs_memories[2]
    assert len(third["title"]) <= 200
    assert third["title"].startswith("推进伏笔：")

    with_partial = {
        "scores": {},
        "plot_stage": "发展",
        "foreshadows": [
            {"type": "planted"},
            {"type": "partially_resolved"},
            {"type": "resolved"},
        ],
    }
    summary_with_partial = analyzer.generate_analysis_summary(with_partial)
    assert "【伏笔分析】埋下1个, 推进1个, 回收1个" in summary_with_partial

    without_partial = {
        "scores": {},
        "plot_stage": "发展",
        "foreshadows": [{"type": "planted"}, {"type": "resolved"}],
    }
    summary_without_partial = analyzer.generate_analysis_summary(without_partial)
    assert "【伏笔分析】埋下1个, 回收1个" in summary_without_partial
    assert "推进0个" not in summary_without_partial
