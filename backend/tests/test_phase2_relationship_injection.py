"""Phase 2：CharacterRelationship 注入闭环（active 过滤 / 同场优先 / 动态摘要 / 无 N+1 / 去数值化）。"""
from __future__ import annotations

import asyncio

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import CharacterRelationship, RelationshipType, RelationshipTypeLink
from app.services.relationship_service import (
    extract_latest_relationship_note,
    load_and_format_character_relationships,
)

PROJECT_ID = "p-rel"
USER_ID = "u-rel"


def _run(scenario) -> None:
    async def wrapper() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(bind=engine, expire_on_commit=False)
            async with factory() as session:
                await scenario(session)
        finally:
            await engine.dispose()

    asyncio.run(wrapper())


def _seed_project(session) -> None:
    session.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目", outline_mode="one-to-many"))


def _char(cid: str, name: str) -> Character:
    return Character(id=cid, project_id=PROJECT_ID, name=name, role_type="supporting", is_organization=False)


def _rel(
    rid: str,
    a: str,
    b: str,
    *,
    status: str = "active",
    name: str = "",
    description: str = "",
    intimacy: int = 50,
) -> CharacterRelationship:
    return CharacterRelationship(
        id=rid,
        project_id=PROJECT_ID,
        character_from_id=a,
        character_to_id=b,
        relationship_name=name,
        status=status,
        description=description,
        intimacy_level=intimacy,
    )


def test_filters_out_past_relationships():
    async def scenario(session):
        _seed_project(session)
        session.add_all([_char("a", "甲"), _char("b", "乙"), _char("c", "丙")])
        session.add_all(
            [
                _rel("r1", "a", "b", name="师徒", description="[第2章] 拜入师门"),
                _rel("r2", "a", "c", status="past", name="宿敌", description="[第1章] 已了结"),
            ]
        )
        await session.commit()

        result = await load_and_format_character_relationships(
            session, project_id=PROJECT_ID, character_ids=["a", "b", "c"]
        )
        text = "；".join(result["a"])
        assert "师徒" in text
        assert "宿敌" not in text

    _run(scenario)


def test_injects_description_even_when_relationship_name_empty():
    async def scenario(session):
        _seed_project(session)
        session.add_all([_char("a", "甲"), _char("b", "乙")])
        # 模拟 character_state_update_service 自动新建关系：无名称、无类型、仅动态
        session.add(_rel("r1", "a", "b", description="[第3章] 并肩退敌后互生信任"))
        await session.commit()

        result = await load_and_format_character_relationships(
            session, project_id=PROJECT_ID, character_ids=["a", "b"]
        )
        text = result["a"][0]
        assert "互生信任" in text
        assert "未知关系" not in text
        assert "乙" in text

    _run(scenario)


def test_selects_latest_chapter_note_and_respects_target_chapter_cutoff():
    description = "[第1章] 初次照面互怀戒心\n[第5章] 联手破局结为同盟\n[第12章] 反目成仇"
    assert "第12章" in extract_latest_relationship_note(description)
    assert "第5章" in extract_latest_relationship_note(description, target_chapter=8)
    assert "第12章" not in extract_latest_relationship_note(description, target_chapter=8)
    # 全部记录都在目标章之后 → 不注入
    assert extract_latest_relationship_note("[第9章] 未来事件", target_chapter=3) == ""

    async def scenario(session):
        _seed_project(session)
        session.add_all([_char("a", "甲"), _char("b", "乙")])
        session.add(_rel("r1", "a", "b", description=description))
        await session.commit()

        no_cutoff = await load_and_format_character_relationships(
            session, project_id=PROJECT_ID, character_ids=["a"]
        )
        assert "反目成仇" in no_cutoff["a"][0]

        cutoff = await load_and_format_character_relationships(
            session, project_id=PROJECT_ID, character_ids=["a"], target_chapter=8
        )
        assert "联手破局" in cutoff["a"][0]
        assert "反目成仇" not in cutoff["a"][0]

    _run(scenario)


def test_prioritizes_cooccurring_character_pairs_over_arbitrary_slice():
    async def scenario(session):
        _seed_project(session)
        session.add_all([_char("a", "甲"), _char("b", "乙"), _char("c", "丙")])
        session.add_all([_char(f"x{i}", f"路人{i}") for i in range(5)])
        # 先插入 5 条不同场关系，再把 2 条同场关系追加到末尾
        for i in range(5):
            session.add(_rel(f"r{i}", "a", f"x{i}", name=f"同僚{i}"))
        session.add(_rel("r-b", "a", "b", name="盟友"))
        session.add(_rel("r-c", "a", "c", name="血亲"))
        await session.commit()

        result = await load_and_format_character_relationships(
            session,
            project_id=PROJECT_ID,
            character_ids=["a", "b", "c"],
            max_per_character=3,
        )
        lines = result["a"]
        assert len(lines) == 3
        joined = "；".join(lines)
        assert "盟友" in joined, "同场角色对必须优先保留"
        assert "血亲" in joined, "同场角色对必须优先保留"

    _run(scenario)


def test_never_injects_numeric_intimacy_level():
    async def scenario(session):
        _seed_project(session)
        session.add_all([_char("a", "甲"), _char("b", "乙"), _char("c", "丙")])
        session.add_all(
            [
                _rel("r1", "a", "b", name="恋人", intimacy=85),
                _rel("r2", "a", "c", name="仇敌", intimacy=-60),
            ]
        )
        await session.commit()

        result = await load_and_format_character_relationships(
            session, project_id=PROJECT_ID, character_ids=["a"]
        )
        joined = "；".join(result["a"])
        assert "亲密度" not in joined
        assert "85" not in joined
        assert "-60" not in joined

    _run(scenario)


def test_relationship_type_names_come_from_links_without_n_plus_one():
    async def scenario(session):
        _seed_project(session)
        rt = RelationshipType(project_id=None, name="师徒", category="professional", is_system=True)
        session.add(rt)
        await session.flush()
        session.add_all([_char("a", "甲"), _char("b", "乙")])
        rel = _rel("r1", "a", "b")
        rel.relationship_type_id = rt.id
        session.add(rel)
        session.add(RelationshipTypeLink(relationship_id="r1", relationship_type_id=rt.id))
        await session.commit()

        result = await load_and_format_character_relationships(
            session, project_id=PROJECT_ID, character_ids=["a"]
        )
        assert "师徒" in result["a"][0]

    _run(scenario)


def test_one_to_one_context_builder_does_not_scale_relationship_queries():
    """角色数从 5 增到 10 时，关系相关 SQL 条数必须保持不变（无 N+1）。"""
    from app.services.chapter_context_service import OneToOneContextBuilder

    async def _count(char_count: int) -> tuple[int, str]:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(bind=engine, expire_on_commit=False)

            statements: list[str] = []

            def _capture(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", _capture)

            async with factory() as session:
                _seed_project(session)
                chars = [Character(id=f"c{i}", project_id=PROJECT_ID, name=f"角色{i}", role_type="supporting",
                                   is_organization=False) for i in range(char_count)]
                session.add_all(chars)
                session.add(_rel("r0", "c0", "c1", name="盟友", description="[第2章] 并肩作战"))
                await session.commit()

                statements.clear()
                text = await OneToOneContextBuilder(full_book_budget_chars=1000)._build_characters(
                    session, PROJECT_ID, chars, target_chapter=5
                )
        finally:
            await engine.dispose()

        related = [
            s for s in statements
            if "character_relationships" in s or "relationship_type" in s
        ]
        return len(related), text

        related = [
            s for s in statements
            if "character_relationships" in s or "relationship_type" in s
        ]
        return len(related), text

    count5, text5 = asyncio.run(_count(5))
    count10, text10 = asyncio.run(_count(10))
    assert count5 == count10, f"关系查询应恒定，5人={count5} 10人={count10}"
    assert "并肩作战" in text5
    assert "亲密度" not in text5
