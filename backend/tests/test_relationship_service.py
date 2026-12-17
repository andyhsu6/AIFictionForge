"""关系多类型与项目级类型 helper 测试。"""
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import CharacterRelationship
from app.services.character_state_update_service import CharacterStateUpdateService
from app.services.relationship_service import (
    has_chapter_note,
    is_probably_proper_noun_type,
    is_symmetric_relationship_type,
    merge_chapter_note,
    normalize_relationship_type_name,
    strip_chapter_notes,
)


def test_normalize_type_name_trims_and_caps_length():
    assert normalize_relationship_type_name(" 同门 ") == "同门"
    assert normalize_relationship_type_name("") is None
    assert normalize_relationship_type_name(None) is None
    long_name = "长" * 60
    normalized = normalize_relationship_type_name(long_name)
    assert normalized is not None and len(normalized) == 50


def test_proper_noun_types_are_rejected_but_generic_accepted():
    assert is_probably_proper_noun_type("玄天宗记名弟子")
    assert is_probably_proper_noun_type("九尾狐契约")
    assert is_probably_proper_noun_type("林家三少爷")
    assert not is_probably_proper_noun_type("同门")
    assert not is_probably_proper_noun_type("宗门记名弟子")
    assert not is_probably_proper_noun_type("主仆")
    assert not is_probably_proper_noun_type("契约")


def test_is_symmetric_relationship_type_handles_synonyms_and_asymmetric_types():
    assert is_symmetric_relationship_type("朋友") is True
    assert is_symmetric_relationship_type("情侣") is True
    assert is_symmetric_relationship_type("恋人") is True
    assert is_symmetric_relationship_type("夫妻") is True
    assert is_symmetric_relationship_type("宿敌") is True
    assert is_symmetric_relationship_type(" 好友 ") is True
    assert is_symmetric_relationship_type("上司") is False
    assert is_symmetric_relationship_type("下属") is False
    assert is_symmetric_relationship_type("父子") is False
    assert is_symmetric_relationship_type("母女") is False
    assert is_symmetric_relationship_type("师父") is False
    assert is_symmetric_relationship_type("徒弟") is False
    assert is_symmetric_relationship_type("暗恋") is False
    assert is_symmetric_relationship_type("") is False


def test_merge_chapter_note_reorders_dedupes_and_normalizes():
    # 乱序写入自动升序自愈
    order_text = "【总述】占位关系\n[第1章] 初识\n[第6章] 合作\n[第31章] 决裂"
    merged = merge_chapter_note(order_text, 2, "同行")
    assert merged == "【总述】占位关系\n[第1章] 初识\n[第2章] 同行\n[第6章] 合作\n[第31章] 决裂"

    # 同章覆盖幂等
    assert merge_chapter_note(merged, 2, "更新描述") == (
        "【总述】占位关系\n[第1章] 初识\n[第2章] 更新描述\n[第6章] 合作\n[第31章] 决裂"
    )

    # 保留顶部非章号总述 + 输入自带前缀不双拼 + 内部换行折叠单行
    assert merge_chapter_note("基础总述", 3, "[第3章] 第一行\n第二行\n\n第三行") == (
        "基础总述\n[第3章] 第一行 第二行 第三行"
    )

    # 空格变体规范化为标准格式
    normalized = merge_chapter_note("[第 2 章] 旧记录", 5, "新记录")
    assert normalized == "[第2章] 旧记录\n[第5章] 新记录"

    # 非数字/非法章号降级去重不抛异常
    for bad_chapter in ("?", None, 0, True):
        degraded = merge_chapter_note("基础总述\n[第1章] 旧记录", bad_chapter, "无章号备注")
        assert degraded == "基础总述\n[第?章] 无章号备注\n[第1章] 旧记录"
        again = merge_chapter_note(degraded, bad_chapter, "无章号备注")
        assert again == degraded

    # 空备注或无有效正文时保持原文
    assert merge_chapter_note("  [第1章] 占位  ", 2, "   ") == "[第1章] 占位"


def test_has_chapter_note_matches_standard_space_variant_and_rejects_invalid():
    text = "[第1章] 初识\n[第 2 章] 同行\n纯文本总述"
    assert has_chapter_note(text, 1) is True
    assert has_chapter_note(text, 2) is True
    assert has_chapter_note(text, 3) is False
    assert has_chapter_note(text, 0) is False
    assert has_chapter_note(text, True) is False
    assert has_chapter_note(None, 1) is False


def test_strip_chapter_notes_target_after_and_preserves_summary():
    text = "基础总述\n[第1章] 初识\n[第2章] 推进\n[第5章] 回收"
    cleaned_target, remaining_target = strip_chapter_notes(text, target_chapter=2)
    assert cleaned_target == "基础总述\n[第1章] 初识\n[第5章] 回收"
    assert remaining_target == [1, 5]

    cleaned_after, remaining_after = strip_chapter_notes(text, after_chapter=2)
    assert cleaned_after == "基础总述\n[第1章] 初识\n[第2章] 推进"
    assert remaining_after == [1, 2]

    cleaned_both, remaining_both = strip_chapter_notes(
        text, target_chapter=1, after_chapter=2
    )
    assert cleaned_both == "基础总述\n[第2章] 推进"
    assert remaining_both == [2]


def test_update_relationships_intimacy_idempotent_and_no_double_prefix():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            project = Project(
                id="proj-rel-placeholder",
                user_id="user-placeholder",
                title="占位测试项目",
            )
            char_a = Character(
                id="char-a", project_id=project.id, name="角色甲"
            )
            char_b = Character(
                id="char-b", project_id=project.id, name="角色乙"
            )
            session.add_all([project, char_a, char_b])
            await session.commit()

            characters_by_name = {"角色甲": char_a, "角色乙": char_b}
            await CharacterStateUpdateService._update_relationships(
                db=session,
                project_id=project.id,
                character=char_a,
                relationship_changes={"角色乙": "[第2章] 关系改善"},
                chapter_number=2,
                chapter_id="ch-2",
                characters_by_name=characters_by_name,
                changes=[],
            )
            rel = (
                await session.execute(
                    select(CharacterRelationship).where(
                        CharacterRelationship.project_id == project.id
                    )
                )
            ).scalar_one()
            assert rel.description == "[第2章] 关系改善"
            assert rel.intimacy_level == 60

            await CharacterStateUpdateService._update_relationships(
                db=session,
                project_id=project.id,
                character=char_a,
                relationship_changes={"角色乙": "[第2章] 关系改善"},
                chapter_number=2,
                chapter_id="ch-3",
                characters_by_name=characters_by_name,
                changes=[],
            )
            await session.flush()
            await session.refresh(rel)
            assert rel.description == "[第2章] 关系改善"
            assert rel.intimacy_level == 60

            await CharacterStateUpdateService._update_relationships(
                db=session,
                project_id=project.id,
                character=char_a,
                relationship_changes={"角色乙": "再次冲突"},
                chapter_number=1,
                chapter_id="ch-1",
                characters_by_name=characters_by_name,
                changes=[],
            )
            await session.flush()
            await session.refresh(rel)
            assert rel.description == "[第1章] 再次冲突\n[第2章] 关系改善"

        await engine.dispose()

    asyncio.run(scenario())
