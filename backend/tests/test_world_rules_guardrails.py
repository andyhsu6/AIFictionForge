"""D1 回归：world_rules 剧情流水账拦截与【硬红线】结构化保留。"""
from __future__ import annotations

import json
import os
import uuid
from typing import Any, Dict

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.chapter import Chapter
from app.models.project import Project
from app.services.chapter_context_service import extract_world_hard_limits
from app.services.character_profile_sync_service import (
    CharacterProfileSyncService,
    _looks_like_world_rules_plot_log,
    _preserve_ban_zone_in_world_rules,
)
from app.services.book_import_service import _clean_extracted_world_values
from app.services.world_facts import load_world_facts, looks_like_world_plot_log


class _StubAIService:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    async def call_with_json_retry(self, **_kwargs: Any) -> Dict[str, Any]:
        return self._payload


def test_plot_log_detector_rejects_chapter_by_chapter_recap():
    assert (
        _looks_like_world_rules_plot_log(
            "保留第15—33章既有规则。第32章：审计组进场；第33章：主角参加校际比赛。"
        )
        is True
    )
    assert _looks_like_world_rules_plot_log("第三章：主角在车站与旧友重逢并交换线索。") is True
    assert _looks_like_world_rules_plot_log("保留第1-12章既有规则，随后主角离城。") is True
    assert (
        _looks_like_world_rules_plot_log(
            "现代都市背景，无超自然体系。企业财务审计须遵循合规红线，违者面临监管处罚。"
        )
        is False
    )
    assert _looks_like_world_rules_plot_log("") is False


def test_preserve_ban_zone_keeps_existing_hard_limits_and_respects_1000_char_limit():
    prev = "旧规则。\n\n【硬红线】\n禁止出现玄幻修仙设定"
    incoming = "新长期规则：" + "甲" * 1100
    merged = _preserve_ban_zone_in_world_rules(prev, incoming)
    assert len(merged) <= 1000
    assert "【硬红线】" in merged
    assert "禁止出现玄幻修仙设定" in merged
    assert extract_world_hard_limits(merged) == "禁止出现玄幻修仙设定"


def test_preserve_ban_zone_merges_when_incoming_drops_existing_hard_limit_lines():
    prev = "旧规则。\n\n【硬红线】\n禁止出现玄幻修仙设定\n禁止出现穿越系统"
    incoming = "更新后的长期制度规则。\n\n【硬红线】\n禁止出现玄幻修仙设定"
    merged = _preserve_ban_zone_in_world_rules(prev, incoming)
    hard_limits = extract_world_hard_limits(merged)
    assert "禁止出现玄幻修仙设定" in hard_limits
    assert "禁止出现穿越系统" in hard_limits


def test_preserve_ban_zone_protects_newly_introduced_hard_limits_over_limit():
    incoming = "新长期规则：" + "乙" * 1100 + "\n\n【硬红线】\n禁止出现穿越系统"
    merged = _preserve_ban_zone_in_world_rules("无红线的旧规则。", incoming)
    assert len(merged) <= 1000
    assert extract_world_hard_limits(merged) == "禁止出现穿越系统"
    assert _looks_like_world_rules_plot_log("第一百零一章：主角完成关键谈判。") is True


def test_sync_world_rejects_plot_log_and_preserves_ban_zone_even_when_force_true():
    import asyncio

    asyncio.run(_run_sync_world_guardrails_case())


async def _run_sync_world_guardrails_case():
    db_path = f"/tmp/test_world_rules_guardrails_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

        initial_rules = "现代都市背景，无超自然能力。\n\n【硬红线】\n禁止出现玄幻修仙设定"
        async with session_factory() as db:
            db.add(
                Project(
                    id="proj-d1",
                    user_id="user-d1",
                    title="占位测试项目",
                    world_rules=initial_rules,
                    ai_world_profile_snapshot=json.dumps(
                        {"world_rules": initial_rules}, ensure_ascii=False
                    ),
                )
            )
            db.add(
                Chapter(
                    id="chap-1",
                    project_id="proj-d1",
                    chapter_number=1,
                    title="第一章",
                    content="这是一段用于验证世界设定同步护栏的正文内容，包含常规商战与审计场景。",
                )
            )
            await db.commit()

        service = CharacterProfileSyncService()

        # 1. 模型返回分章流水账 -> world_rules 不被覆盖，stats["fields_rejected"] >= 1
        plot_log_ai = _StubAIService(
            {
                "world": {
                    "world_time_period": "现代都市，2020年代中期商业环境。",
                    "world_rules": "保留第1—5章既有规则。第1章：审计组进驻总部并封存账目。",
                },
                "facts": [],
            }
        )
        async with session_factory() as db:
            stats_rejected = await service.sync_world(
                db=db,
                user_id="user-d1",
                project_id="proj-d1",
                through_chapter=1,
                ai_service=plot_log_ai,
                force=True,
            )
            proj = (
                await db.execute(select(Project).where(Project.id == "proj-d1"))
            ).scalar_one()
            assert stats_rejected["fields_rejected"] >= 1
            assert proj.world_rules == initial_rules
            snapshot = json.loads(proj.ai_world_profile_snapshot or "{}")
            assert "第1章：" not in (snapshot.get("world_rules") or "")

        # 2. 项目已有【硬红线】且 force=True，模型返回新规则不含【硬红线】 -> 写回后【硬红线】仍完整保留
        async with session_factory() as db:
            proj = (
                await db.execute(select(Project).where(Project.id == "proj-d1"))
            ).scalar_one()
            proj.world_profile_synced_through_chapter = 0
            await db.commit()

        valid_rules_ai = _StubAIService(
            {
                "world": {
                    "world_rules": "现代商战背景，核心规则为合规审查与股权表决约束，所有交易须留痕。",
                },
                "facts": [],
            }
        )
        async with session_factory() as db:
            stats_updated = await service.sync_world(
                db=db,
                user_id="user-d1",
                project_id="proj-d1",
                through_chapter=1,
                ai_service=valid_rules_ai,
                force=True,
            )
            proj = (
                await db.execute(select(Project).where(Project.id == "proj-d1"))
            ).scalar_one()
            assert stats_updated["fields_updated"] >= 1
            assert "核心规则为合规审查与股权表决约束" in (proj.world_rules or "")
            assert extract_world_hard_limits(proj.world_rules) == "禁止出现玄幻修仙设定"
    finally:
        await engine.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)


@pytest.mark.parametrize(
    "text",
    [
        "第32章：审计组进场并封存账目。",
        "第3章紧接前文，主角转入新的谈判阶段。",
        "第4章细化宗门内部的长老席位安排。",
        "第5章为后续冲突埋下线索。",
        "保留第15—33章既有规则。",
        "保留第1-12章既有规则，随后主角离城。",
        "现代都市背景，核心规则稳定。\n第18章主角抵达新城市。",
        "第一百零一章：主角完成关键谈判。",
    ],
)
def test_looks_like_world_plot_log_rejects_plot_logs(text: str):
    assert looks_like_world_plot_log(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "前10章无某物品，第11章获得后开启新阶段。",
        "第10章前禁止越级使用高阶术法。",
        "第10章之前禁止越级使用高阶术法。",
        "该规则自第10章起生效，至第20章为止。",
        "以第10章为分界点，此后进入新阶段。",
        "主角在第35章初见该器物时仅觉眼熟。",
        "现代都市背景，无超自然体系。企业财务审计须遵循合规红线，违者面临监管处罚。",
        "",
        "   ",
        None,
    ],
)
def test_looks_like_world_plot_log_allows_legitimate_milestones(text: Any):
    assert looks_like_world_plot_log(text) is False


def test_sync_world_rejects_plot_log_across_all_four_fields():
    import asyncio

    asyncio.run(_run_sync_world_all_four_fields_case())


async def _run_sync_world_all_four_fields_case():
    db_path = f"/tmp/test_world_rules_guardrails_four_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

        quote = "合规审查与股权表决约束是所有交易的基本前提。"
        existing_rules = "长期规则：所有交易须留痕。"
        async with session_factory() as db:
            db.add(
                Project(
                    id="proj-four",
                    user_id="user-four",
                    title="占位测试项目",
                    world_time_period="现代都市，2020年代中期商业环境。",
                    world_location="临海城市中心商务区。",
                    world_atmosphere="克制冷静的商战基调。",
                    world_rules=existing_rules,
                    ai_world_profile_snapshot=json.dumps(
                        {
                            "world_time_period": "现代都市，2020年代中期商业环境。",
                            "world_location": "临海城市中心商务区。",
                            "world_atmosphere": "克制冷静的商战基调。",
                            "world_rules": existing_rules,
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            db.add(
                Chapter(
                    id="chap-four-1",
                    project_id="proj-four",
                    chapter_number=1,
                    title="第一章",
                    content=f"这是一段占位正文内容，用于验证同步护栏。{quote}后续剧情照常推进。",
                )
            )
            await db.commit()

        ai_service = _StubAIService(
            {
                "world": {
                    "world_time_period": "第1章：审计组进驻总部并封存账目。",
                    "world_location": "第2章紧接上章，主角抵达新城市。",
                    "world_atmosphere": "第3章：暴雨笼罩城市中心。",
                    "world_rules": "第4章承接前文，主角立下新规。",
                },
                "facts": [
                    {
                        "field": "world_rules",
                        "text": "合规审查与股权表决约束是所有交易的基本前提。",
                        "evidence": [{"chapter": 1, "quote": quote}],
                    }
                ],
            }
        )
        service = CharacterProfileSyncService()
        async with session_factory() as db:
            stats = await service.sync_world(
                db=db,
                user_id="user-four",
                project_id="proj-four",
                through_chapter=1,
                ai_service=ai_service,
                force=True,
            )
            proj = (
                await db.execute(select(Project).where(Project.id == "proj-four"))
            ).scalar_one()
            assert stats["fields_rejected"] == 4
            assert proj.world_time_period == "现代都市，2020年代中期商业环境。"
            assert proj.world_location == "临海城市中心商务区。"
            assert proj.world_atmosphere == "克制冷静的商战基调。"
            assert proj.world_rules == existing_rules
            facts = load_world_facts(proj.world_facts)
            assert any(
                f.get("field") == "world_rules"
                and f.get("text") == "合规审查与股权表决约束是所有交易的基本前提。"
                for f in facts
            )
    finally:
        await engine.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)


def test_clean_extracted_world_values_filters_plot_logs():
    cleaned = _clean_extracted_world_values(
        {
            "time_period": "第1章：主角穿越到异界并加入学院。",
            "location": "临海城市中心商务区，临靠港湾。",
            "atmosphere": "第2章紧接上章，城市陷入暴雨紧张氛围。",
            "rules": "第10章前禁止越级使用高阶术法，违者受罚。",
        }
    )
    assert cleaned == {
        "world_location": "临海城市中心商务区，临靠港湾。",
        "world_rules": "第10章前禁止越级使用高阶术法，违者受罚。",
    }
