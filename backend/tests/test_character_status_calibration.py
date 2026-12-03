"""角色/组织存活状态两级校准与删章回滚测试（PR 3 Tasks 8–11）。

覆盖：
1. Task 9：同章重分析回滚（含改写返回 active 及角色不再出场两种场景）+ 纯确定性重放；
2. Task 10：删除中间章（含非最大章号）精确重算状态、恢复级联关闭的关系与 OrganizationMember，
   以及钳制 status_override_through_chapter；
3. Task 11：一级 /status/recompute（个人清锁重算、组织返回 400）与二级 /status/override
   （枚举与非空原因校验、水位锁防同章/低章复发、后续高章自动解锁推进）；
4. Task 8：CharacterUpdate 不包含 status 字段，列表/详情响应完整暴露存活状态与水位锁。
"""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.api.characters as characters_module
from app.api.characters import (
    get_character,
    override_character_status,
    recompute_character_status,
)
from app.core.errors import ApiError
from app.database import Base
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.memory import PlotAnalysis
from app.models.project import Project
from app.models.relationship import CharacterRelationship, Organization, OrganizationMember
from app.schemas.character import CharacterStatusOverrideRequest, CharacterUpdate
from app.services.character_state_update_service import CharacterStateUpdateService
from app.services.derived_state import clamp_derived_state_after_delete

USER_ID = "user-status-1"


@pytest.fixture
async def db_session():
    db_path = f"/tmp/test_character_status_cal_{uuid.uuid4().hex}.db"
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


async def _seed_world(db):
    project = Project(id=f"proj-{uuid.uuid4().hex}", user_id=USER_ID, title="状态校准测试项目")
    db.add(project)

    hero = Character(
        project_id=project.id,
        name="占位角色甲",
        is_organization=False,
        role_type="protagonist",
        status="active",
    )
    ally = Character(
        project_id=project.id,
        name="占位角色乙",
        is_organization=False,
        role_type="supporting",
        status="active",
    )
    org_char = Character(
        project_id=project.id,
        name="占位组织甲",
        is_organization=True,
        role_type="supporting",
        status="active",
    )
    db.add_all([hero, ally, org_char])
    await db.flush()

    org = Organization(
        character_id=org_char.id,
        project_id=project.id,
        member_count=1,
        power_level=80,
    )
    db.add(org)
    await db.flush()

    rel = CharacterRelationship(
        project_id=project.id,
        character_from_id=hero.id,
        character_to_id=ally.id,
        relationship_name="同门",
        status="active",
    )
    member = OrganizationMember(
        organization_id=org.id,
        character_id=hero.id,
        position="长老",
        status="active",
    )
    db.add_all([rel, member])
    await db.commit()
    return project, hero, ally, org_char, org, rel, member


async def _add_chapter_with_analysis(
    db,
    project_id: str,
    chapter_number: int,
    character_states: list[dict] | None = None,
    content: str = "占位章节正文内容。",
) -> tuple[Chapter, PlotAnalysis | None]:
    ch = Chapter(
        project_id=project_id,
        chapter_number=chapter_number,
        title=f"第{chapter_number}章",
        content=content,
        word_count=len(content),
        status="completed",
    )
    db.add(ch)
    await db.flush()
    analysis = None
    if character_states is not None:
        analysis = PlotAnalysis(
            project_id=project_id,
            chapter_id=ch.id,
            character_states=character_states,
        )
        db.add(analysis)
    await db.commit()
    return ch, analysis


# --- Task 9: 同章重分析自动回滚 + 纯重放 ----------------------------------------


@pytest.mark.anyio
async def test_reanalyze_same_chapter_rolls_back_deceased_and_cascades(db_session):
    project, hero, _, _, _, rel, member = await _seed_world(db_session)
    ch5, analysis5 = await _add_chapter_with_analysis(
        db_session,
        project.id,
        5,
        [{"character_name": hero.name, "survival_status": "deceased", "key_event": "战死"}],
    )

    # 第 5 章初次分析判 deceased，级联关闭关系与组织成员
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=[{"character_name": hero.name, "survival_status": "deceased"}],
        chapter_id=ch5.id,
        chapter_number=5,
    )
    await db_session.refresh(hero)
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert hero.status == "deceased"
    assert hero.status_changed_chapter == 5
    assert rel.status == "past"
    assert member.status == "deceased"

    # 改写第 5 章重分析返回 active（正常出场）
    analysis5.character_states = [
        {"character_name": hero.name, "survival_status": "active", "state_after": "侥幸脱险"}
    ]
    await db_session.commit()

    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis5.character_states,
        chapter_id=ch5.id,
        chapter_number=5,
    )
    await db_session.refresh(hero)
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert hero.status == "active"
    assert hero.status_changed_chapter is None
    assert hero.current_state == "侥幸脱险"
    assert rel.status == "active"
    assert rel.ended_at is None
    assert member.status == "active"
    assert member.left_at is None


@pytest.mark.anyio
async def test_reanalyze_same_chapter_character_removed_rolls_back_deceased(db_session):
    """改写第 5 章后角色不再出现在 character_states 中，同样必须触发回滚。"""
    project, hero, _, _, _, rel, member = await _seed_world(db_session)
    ch5, analysis5 = await _add_chapter_with_analysis(
        db_session,
        project.id,
        5,
        [{"character_name": hero.name, "survival_status": "deceased"}],
    )
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis5.character_states,
        chapter_id=ch5.id,
        chapter_number=5,
    )
    assert hero.status == "deceased"

    analysis5.character_states = []
    await db_session.commit()
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=[],
        chapter_id=ch5.id,
        chapter_number=5,
    )
    await db_session.refresh(hero)
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert hero.status == "active"
    assert hero.status_changed_chapter is None
    assert rel.status == "active"
    assert member.status == "active"


@pytest.mark.anyio
async def test_recompute_replays_history_deterministically(db_session):
    project, hero, _, _, _, _, _ = await _seed_world(db_session)
    await _add_chapter_with_analysis(
        db_session, project.id, 3, [{"character_name": hero.name, "survival_status": "missing"}]
    )
    await _add_chapter_with_analysis(
        db_session,
        project.id,
        5,
        [{"character_name": hero.name, "survival_status": "active", "state_after": "平安归来"}],
    )
    _, analysis8 = await _add_chapter_with_analysis(
        db_session, project.id, 8, [{"character_name": hero.name, "survival_status": "deceased"}]
    )

    res1 = await CharacterStateUpdateService.recompute_character_status(
        db=db_session, project_id=project.id, character_id=hero.id, commit=True
    )
    assert (res1["status"], res1["status_changed_chapter"]) == ("deceased", 8)

    # 删除第 8 章分析记录后再重放，应回退到第 5 章恢复后的 active
    await db_session.delete(analysis8)
    await db_session.commit()

    res2 = await CharacterStateUpdateService.recompute_character_status(
        db=db_session, project_id=project.id, character_id=hero.id, commit=True
    )
    assert (res2["status"], res2["status_changed_chapter"]) == ("active", None)
    await db_session.refresh(hero)
    assert hero.current_state == "平安归来"


# --- Task 10: 删除中间章回滚与 OrganizationMember 恢复 --------------------------


@pytest.mark.anyio
async def test_delete_middle_chapter_rolls_back_status_and_org_member(db_session):
    project, hero, _, _, _, rel, member = await _seed_world(db_session)
    await _add_chapter_with_analysis(
        db_session, project.id, 1, [{"character_name": hero.name, "state_after": "初入城"}]
    )
    await _add_chapter_with_analysis(
        db_session, project.id, 2, [{"character_name": hero.name, "state_after": "筹备行动"}]
    )
    ch3, analysis3 = await _add_chapter_with_analysis(
        db_session, project.id, 3, [{"character_name": hero.name, "survival_status": "deceased"}]
    )
    await _add_chapter_with_analysis(db_session, project.id, 4, [])
    await _add_chapter_with_analysis(db_session, project.id, 5, [])

    # 第 3 章角色死亡并级联关闭关系与组织成员
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis3.character_states,
        chapter_id=ch3.id,
        chapter_number=3,
    )
    # 故意设置超前水位锁（如第 9 章），验证同步钳制到 cutoff=5
    hero.status_override_through_chapter = 9
    await db_session.commit()

    # 仅删除中间章（第 3 章），第 4、5 章仍在
    await db_session.delete(analysis3)
    await db_session.delete(ch3)
    await db_session.commit()

    stats = await clamp_derived_state_after_delete(
        db_session, project.id, deleted_chapter_number=3
    )
    await db_session.commit()

    await db_session.refresh(hero)
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert stats["cutoff"] == 5
    assert hero.status == "active"
    assert hero.status_changed_chapter is None
    assert hero.status_override_through_chapter == 5
    assert rel.status == "active"
    assert rel.ended_at is None
    assert member.status == "active"
    assert member.left_at is None


# --- Task 11: 二级受控纠偏 API 与防复发水位锁 -----------------------------------


@pytest.mark.anyio
async def test_override_watermark_blocks_reanalysis_and_unlocks_on_later_chapter(db_session):
    project, hero, _, _, _, rel, member = await _seed_world(db_session)
    ch10, analysis10 = await _add_chapter_with_analysis(
        db_session, project.id, 10, [{"character_name": hero.name, "survival_status": "deceased"}]
    )
    ch15, analysis15 = await _add_chapter_with_analysis(
        db_session, project.id, 15, [{"character_name": hero.name, "survival_status": "deceased"}]
    )

    # 第 10 章误判死亡
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis10.character_states,
        chapter_id=ch10.id,
        chapter_number=10,
    )
    await db_session.refresh(hero)
    assert hero.status == "deceased"

    # 作者通过二级纠偏接口纠偏为 active，并显式锁定至第 10 章
    override_res = await override_character_status(
        hero.id,
        CharacterStatusOverrideRequest(
            status="active",
            reason="第10章为假死传闻，角色实际存活",
            through_chapter=10,
        ),
        _make_request(),
        db_session,
    )
    assert override_res["status"] == "active"
    assert override_res["status_override_through_chapter"] == 10
    assert override_res["restored_relationships"] == 1
    assert override_res["restored_members"] == 1

    # 重跑第 10 章分析：水位锁生效，不得覆写回 deceased
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis10.character_states,
        chapter_id=ch10.id,
        chapter_number=10,
    )
    await db_session.refresh(hero)
    assert hero.status == "active"
    assert hero.status_override_through_chapter == 10

    # 第 15 章正文真写死：15 > 10，自动解锁并推进为 deceased
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis15.character_states,
        chapter_id=ch15.id,
        chapter_number=15,
    )
    await db_session.refresh(hero)
    assert hero.status == "deceased"
    assert hero.status_changed_chapter == 15
    assert hero.status_override_through_chapter is None


@pytest.mark.anyio
async def test_recompute_and_override_api_validation_and_org_guard(db_session):
    project, hero, _, org_char, _, _, member = await _seed_world(db_session)
    await _add_chapter_with_analysis(
        db_session, project.id, 4, [{"character_name": hero.name, "survival_status": "missing"}]
    )

    # 先纠偏个人角色为 active（置水位锁）
    await override_character_status(
        hero.id,
        CharacterStatusOverrideRequest(status="active", reason="测试锁定", through_chapter=4),
        _make_request(),
        db_session,
    )
    # 调一级重算接口：清除水位锁并按第 4 章历史重放为 missing
    recomp_res = await recompute_character_status(hero.id, _make_request(), db_session)
    assert recomp_res["status"] == "missing"
    assert recomp_res["status_changed_chapter"] == 4
    assert recomp_res["status_override_through_chapter"] is None

    # 详情接口暴露 status / status_changed_chapter / status_override_through_chapter
    detail = await get_character(hero.id, _make_request(), db_session)
    assert detail["status"] == "missing"
    assert detail["status_changed_chapter"] == 4
    assert detail["status_override_through_chapter"] is None

    # 组织实体调 /status/recompute 必须返回 400
    with pytest.raises(ApiError) as exc_info:
        await recompute_character_status(org_char.id, _make_request(), db_session)
    assert exc_info.value.code == "validation.org_status_recompute_unsupported"

    # 组织实体调 /status/override 拒收 deceased
    with pytest.raises(ApiError) as exc_info:
        await override_character_status(
            org_char.id,
            CharacterStatusOverrideRequest(status="deceased", reason="非法状态"),
            _make_request(),
            db_session,
        )
    assert exc_info.value.code == "validation.character_status_invalid"

    # 空白 reason 必须返回 400
    with pytest.raises(ApiError) as exc_info:
        await override_character_status(
            org_char.id,
            CharacterStatusOverrideRequest(status="destroyed", reason="   "),
            _make_request(),
            db_session,
        )
    assert exc_info.value.code == "validation.character_status_reason_required"

    # 组织实体合法纠偏为 destroyed 并再纠偏回 active
    org_down = await override_character_status(
        org_char.id,
        CharacterStatusOverrideRequest(status="destroyed", reason="剧情覆灭确认", through_chapter=4),
        _make_request(),
        db_session,
    )
    assert org_down["status"] == "destroyed"
    assert org_down["status_override_through_chapter"] == 4

    org_up = await override_character_status(
        org_char.id,
        CharacterStatusOverrideRequest(status="active", reason="误判恢复", through_chapter=4),
        _make_request(),
        db_session,
    )
    assert org_up["status"] == "active"
    assert org_up["status_changed_chapter"] is None
    assert org_up["status_override_through_chapter"] == 4

    # 确认 CharacterUpdate 不含 status 字段
    assert "status" not in CharacterUpdate.model_fields
    assert "status_override_through_chapter" not in CharacterUpdate.model_fields


@pytest.mark.anyio
async def test_override_same_abnormal_status_and_zero_chapter_roundtrip_restore_cascades(db_session):
    """回归：同异常状态延锁保留原 status_changed_chapter，0 章节项目纠偏回 active 完整恢复级联。"""
    project, hero, _, _, _, rel, member = await _seed_world(db_session)

    # 1. 0 章节项目纠偏为 deceased -> 写入「人工纠偏」标记 -> 再纠偏回 active 必须完整恢复关系与成员
    await override_character_status(
        hero.id,
        CharacterStatusOverrideRequest(status="deceased", reason="开篇前设定已故"),
        _make_request(),
        db_session,
    )
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert rel.status == "past" and rel.ended_at == "人工纠偏"
    assert member.status == "deceased" and member.left_at == "人工纠偏"

    restored = await override_character_status(
        hero.id,
        CharacterStatusOverrideRequest(status="active", reason="撤回开篇前设定"),
        _make_request(),
        db_session,
    )
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert restored["restored_relationships"] == 1
    assert restored["restored_members"] == 1
    assert rel.status == "active" and rel.ended_at is None
    assert member.status == "active" and member.left_at is None

    # 2. 第 5 章死亡后，在第 10 章对同状态 deceased 再次纠偏延锁，不漂移 status_changed_chapter，后续恢复仍能命中第 5 章级联
    ch5, analysis5 = await _add_chapter_with_analysis(
        db_session, project.id, 5, [{"character_name": hero.name, "survival_status": "deceased"}]
    )
    await CharacterStateUpdateService.update_from_analysis(
        db=db_session,
        project_id=project.id,
        character_states=analysis5.character_states,
        chapter_id=ch5.id,
        chapter_number=5,
    )
    re_lock = await override_character_status(
        hero.id,
        CharacterStatusOverrideRequest(status="deceased", reason="延锁至第10章", through_chapter=10),
        _make_request(),
        db_session,
    )
    assert re_lock["status_changed_chapter"] == 5
    assert re_lock["status_override_through_chapter"] == 10

    undo_res = await override_character_status(
        hero.id,
        CharacterStatusOverrideRequest(status="active", reason="改为存活", through_chapter=10),
        _make_request(),
        db_session,
    )
    await db_session.refresh(rel)
    await db_session.refresh(member)
    assert undo_res["restored_relationships"] == 1
    assert undo_res["restored_members"] == 1
    assert rel.status == "active"
    assert member.status == "active"
