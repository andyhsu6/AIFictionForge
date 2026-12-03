"""人物「习惯与偏好（preferences）」全链路契约测试（PR 2 Task 6）。

覆盖：
1. 章节上下文构建 1-N 与 1-1 双模式：非组织角色独立注入 `习惯与偏好:` 且截断上限 120 字，
   组织实体即使库中有脏值也不注入；
2. 导入导出服务（`ImportExportService`）：个人角色往返保留 `preferences`，组织实体剥离；
3. CRUD API（`create_character` / `update_character`）：个人读写正常，组织自动置 None，
   角色翻转为组织时清零旧 `preferences`；
4. Project Agent 工具：个人支持查询/更新/创建 `preferences`，组织实体写入自动剥离。
"""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.api.characters as characters_module
from app.api.characters import create_character, get_character, update_character
from app.database import Base
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.project import Project
from app.schemas.character import CharacterCreate, CharacterUpdate
from app.services.chapter_context_service import (
    OneToManyContextBuilder,
    OneToOneContextBuilder,
)
from app.services.import_export_service import ImportExportService
from app.services.project_agent_tools import ProjectAgentToolRegistry

USER_ID = "user-pref-1"


@pytest.fixture
async def db_session():
    db_path = f"/tmp/test_character_preferences_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()
    if os.path.exists(db_path):
        os.remove(db_path)


@pytest.fixture(autouse=True)
def allow_project_access(monkeypatch):
    async def _allow(project_id, user_id, db):
        return None

    monkeypatch.setattr(characters_module, "verify_project_access", _allow)


def _make_request(user_id: str = USER_ID) -> Request:
    req = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    req.state.user_id = user_id
    return req


async def _seed_project(db) -> tuple[Project, Character, Character]:
    project = Project(id=f"proj-{uuid.uuid4().hex}", user_id=USER_ID, title="占位测试项目")
    db.add(project)
    long_prefs = "常年佩戴青玉坠，素来喜饮苦茶且忌口辛辣。" + "固定习惯细节" * 20 + "TAIL_TRUNCATED_MARKER"
    assert len(long_prefs) > 120
    person = Character(
        project_id=project.id,
        name="占位角色甲",
        is_organization=False,
        role_type="protagonist",
        appearance="身姿挺拔，常着浅青长衫",
        preferences=long_prefs,
    )
    # 故意在库中写入脏 preferences，验证读取/注入层兜底剥离
    org = Character(
        project_id=project.id,
        name="占位组织甲",
        is_organization=True,
        role_type="supporting",
        appearance="青瓦朱门，旗悬云纹",
        preferences="脏组织偏好不应出现",
    )
    db.add_all([person, org])
    await db.commit()
    return project, person, org


# --- 1. 章节上下文 1-N 与 1-1 双模式注入 ---------------------------------------


@pytest.mark.anyio
async def test_chapter_context_1n_and_1_1_inject_preferences_for_person_only(db_session):
    project, person, _ = await _seed_project(db_session)
    chapter = Chapter(
        project_id=project.id,
        chapter_number=1,
        title="第一章占位标题",
        content="",
        word_count=0,
        status="draft",
    )
    db_session.add(chapter)
    await db_session.commit()

    expected_preview = person.preferences[:120]

    # 1-N 模式
    builder_1n = OneToManyContextBuilder(full_book_budget_chars=1_000_000)
    text_1n, _ = await builder_1n._build_chapter_characters_1n(
        chapter=chapter, project=project, outline=None, db=db_session
    )
    assert f"  习惯与偏好: {expected_preview}" in text_1n
    assert "TAIL_TRUNCATED_MARKER" not in text_1n
    assert "脏组织偏好不应出现" not in text_1n

    # 1-1 模式
    all_chars = (
        await db_session.execute(select(Character).where(Character.project_id == project.id))
    ).scalars().all()
    builder_1_1 = OneToOneContextBuilder(full_book_budget_chars=1_000_000)
    text_1_1, _ = await builder_1_1._build_characters_and_careers(
        db=db_session,
        project_id=project.id,
        characters=all_chars,
        target_chapter=1,
    )
    assert f"  习惯与偏好: {expected_preview}" in text_1_1
    assert "TAIL_TRUNCATED_MARKER" not in text_1_1
    assert "脏组织偏好不应出现" not in text_1_1


# --- 2. 导入导出往返 ----------------------------------------------------------


@pytest.mark.anyio
async def test_import_export_roundtrip_preserves_person_preferences_and_strips_org(db_session):
    project, person, _ = await _seed_project(db_session)
    exported = await ImportExportService._export_characters(project.id, db_session)
    by_name = {item.name: item for item in exported}
    assert by_name["占位角色甲"].preferences == person.preferences
    assert by_name["占位组织甲"].preferences is None

    # 导入到新项目（含脏组织偏好），验证往返与剥离
    target_project = Project(id=f"proj-{uuid.uuid4().hex}", user_id=USER_ID, title="导入目标项目")
    db_session.add(target_project)
    await db_session.commit()

    payload = [
        item.model_dump() for item in exported
    ]
    for item in payload:
        if item["is_organization"]:
            item["preferences"] = "导入时夹带的组织脏偏好"

    await ImportExportService._import_characters(target_project.id, payload, db_session)
    await db_session.commit()

    imported = {
        c.name: c
        for c in (
            await db_session.execute(
                select(Character).where(Character.project_id == target_project.id)
            )
        ).scalars().all()
    }
    assert imported["占位角色甲"].preferences == person.preferences
    assert imported["占位组织甲"].preferences is None


# --- 3. CRUD API 读写与组织置 None ---------------------------------------------


@pytest.mark.anyio
async def test_crud_api_preferences_for_person_and_organization(db_session):
    project, _, _ = await _seed_project(db_session)

    # 创建个人角色：保留 preferences
    created_person = await create_character(
        CharacterCreate(
            project_id=project.id,
            name="新建角色丙",
            is_organization=False,
            preferences="素来喜饮梅花酿，腰间常佩铜铃",
        ),
        _make_request(),
        db_session,
    )
    assert created_person["preferences"] == "素来喜饮梅花酿，腰间常佩铜铃"

    fetched = await get_character(created_person["id"], _make_request(), db_session)
    assert fetched["preferences"] == "素来喜饮梅花酿，腰间常佩铜铃"

    # 更新个人角色：正常更新
    updated = await update_character(
        created_person["id"],
        CharacterUpdate(preferences="改佩白玉铃，忌食辛辣"),
        _make_request(),
        db_session,
    )
    assert updated["preferences"] == "改佩白玉铃，忌食辛辣"

    # 创建组织实体：强制置 None
    created_org = await create_character(
        CharacterCreate(
            project_id=project.id,
            name="新建组织丁",
            is_organization=True,
            preferences="组织不应有偏好",
        ),
        _make_request(),
        db_session,
    )
    assert created_org["preferences"] is None

    # 更新组织实体：强制置 None
    updated_org = await update_character(
        created_org["id"],
        CharacterUpdate(preferences="试图写给组织的偏好", background="城南据点"),
        _make_request(),
        db_session,
    )
    assert updated_org["preferences"] is None
    assert updated_org["background"] == "城南据点"

    # 个人角色翻转为组织：旧 preferences 清零
    flipped = await update_character(
        created_person["id"],
        CharacterUpdate(is_organization=True, preferences="翻转时传入的偏好"),
        _make_request(),
        db_session,
    )
    assert flipped["is_organization"] is True
    assert flipped["preferences"] is None


# --- 4. Project Agent 工具 ----------------------------------------------------


@pytest.mark.anyio
async def test_agent_tools_support_person_preferences_and_strip_org(db_session):
    project, person, org = await _seed_project(db_session)
    registry = ProjectAgentToolRegistry(project, db_session)

    # 查询详情：个人返回 preferences，组织返回 None
    person_detail = await registry._get_character_detail({"character_id": person.id})
    assert person_detail["preferences"] == person.preferences
    org_detail = await registry._get_character_detail({"character_id": org.id})
    assert org_detail["preferences"] is None

    # update_character：个人保留，组织剥离
    _, person_fields, _ = await registry._resolve_update(
        "update_character",
        {"character_id": person.id, "preferences": "随身带折扇"},
    )
    assert person_fields == {"preferences": "随身带折扇"}

    _, org_fields, _ = await registry._resolve_update(
        "update_character",
        {"character_id": org.id, "preferences": "组织脏偏好", "background": "新据点"},
    )
    assert org_fields == {"background": "新据点"}
