"""拆书角色生成 Phase 3 对称关系去重集成测试。"""
import asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import CharacterRelationship, RelationshipType, RelationshipTypeLink
from app.services.book_import_service import BookImportService


async def _run_in_memory(coro_factory):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        await coro_factory(session)
    await engine.dispose()


class _StubAIService:
    def __init__(self, payload: list[dict]):
        self._payload = payload
        self.calls = 0

    async def call_with_json_retry(self, *args, **kwargs):
        self.calls += 1
        return self._payload


def _rich_profile(name: str, role_type: str, relationships: list[dict]) -> dict:
    return {
        "name": name,
        "role_type": role_type,
        "personality": f"{name}性格沉稳克制，善于观察局势变化并在关键节点做出冷静判断。",
        "background": f"{name}出身于普通工坊家庭，历经多年历练后逐渐成长为团队核心人物。",
        "appearance": f"{name}身形挺拔，常穿深色长衫，眉眼间带着常年奔波留下的沉着气息。",
        "current_state": f"{name}目前正在边城据点整顿旧部，准备应对即将到来的势力格局变动。",
        "relationships": relationships,
    }


def test_phase3_deduplicates_symmetric_and_preserves_asymmetric_relationships():
    async def scenario(session: AsyncSession):
        project = Project(
            id="proj-rel-dedup-1",
            user_id="user-1",
            title="测试拆书项目",
            description="用于验证角色关系对称去重逻辑的测试项目。",
            genre="都市",
        )
        session.add(project)
        await session.flush()

        payload = [
            _rich_profile(
                "角色甲",
                "protagonist",
                [
                    {
                        "target_character_name": "角色乙",
                        "relationship_type": "朋友",
                        "intimacy_level": 70,
                        "description": "自幼相识的同窗好友。",
                    },
                    {
                        "target_character_name": "角色丙",
                        "relationship_type": "上司",
                        "intimacy_level": 25,
                        "description": "负责统筹外勤任务的直属上级。",
                    },
                ],
            ),
            _rich_profile(
                "角色乙",
                "supporting",
                [
                    {
                        "target_character_name": "角色甲",
                        "relationship_type": "朋友",
                        "intimacy_level": 75,
                        "description": "多次并肩化解危机的挚友。",
                    }
                ],
            ),
            _rich_profile(
                "角色丙",
                "supporting",
                [
                    {
                        "target_character_name": "角色甲",
                        "relationship_type": "下属",
                        "intimacy_level": 25,
                        "description": "听从调遣执行一线侦查的部下。",
                    }
                ],
            ),
            _rich_profile(
                "角色丁",
                "supporting",
                [
                    {
                        "target_character_name": "角色戊",
                        "relationship_type": "情侣",
                        "intimacy_level": 80,
                        "description": "相伴多年的恋人。",
                    }
                ],
            ),
            _rich_profile(
                "角色戊",
                "supporting",
                [
                    {
                        "target_character_name": "角色丁",
                        "relationship_type": "恋人",
                        "intimacy_level": 85,
                        "description": "相伴多年的恋人。",
                    }
                ],
            ),
        ]

        service = BookImportService()
        stub_ai = _StubAIService(payload)
        created_count = await service._generate_characters_and_organizations_from_project(
            db=session,
            user_id="user-1",
            project=project,
            count=5,
            ai_service=stub_ai,
        )
        assert created_count == 5

        chars = (
            await session.execute(select(Character).where(Character.project_id == project.id))
        ).scalars().all()
        id_by_name = {c.name: c.id for c in chars}

        rels = (
            await session.execute(
                select(CharacterRelationship).where(CharacterRelationship.project_id == project.id)
            )
        ).scalars().all()

        # 1. 对称关系（角色甲 <-> 角色乙 朋友）应合并为 1 条，亲密度取均值 round((70+75)/2)=72，描述无重复合并
        ab_pair = {id_by_name["角色甲"], id_by_name["角色乙"]}
        ab_rels = [r for r in rels if {r.character_from_id, r.character_to_id} == ab_pair]
        assert len(ab_rels) == 1
        assert ab_rels[0].intimacy_level == 72
        assert "自幼相识的同窗好友。" in (ab_rels[0].description or "")
        assert "多次并肩化解危机的挚友。" in (ab_rels[0].description or "")

        # 2. 同义对称关系（角色丁 <-> 角色戊 情侣/恋人）应合并为 1 条，亲密度 round((80+85)/2)=82，重复描述不叠写
        de_pair = {id_by_name["角色丁"], id_by_name["角色戊"]}
        de_rels = [r for r in rels if {r.character_from_id, r.character_to_id} == de_pair]
        assert len(de_rels) == 1
        assert de_rels[0].intimacy_level == 82
        assert de_rels[0].description == "相伴多年的恋人。"

        # 3. 非对称关系（角色甲->角色丙 上司，角色丙->角色甲 下属）应保留 2 条有向记录
        ac_pair = {id_by_name["角色甲"], id_by_name["角色丙"]}
        ac_rels = [r for r in rels if {r.character_from_id, r.character_to_id} == ac_pair]
        assert len(ac_rels) == 2
        assert {r.relationship_name for r in ac_rels} == {"上司", "下属"}

    asyncio.run(_run_in_memory(scenario))


def test_phase3_does_not_swallow_existing_asymmetric_relationship_with_symmetric_reverse():
    async def scenario(session: AsyncSession):
        project = Project(
            id="proj-rel-dedup-2",
            user_id="user-1",
            title="测试混合关系项目",
            description="验证已有非对称关系不会被反向对称关系吞并。",
            genre="都市",
        )
        session.add(project)
        await session.flush()

        payload = [
            _rich_profile(
                "角色甲",
                "protagonist",
                [
                    {
                        "target_character_name": "角色丙",
                        "relationship_type": "上司",
                        "intimacy_level": 40,
                        "description": "工作上的直属上级。",
                    }
                ],
            ),
            _rich_profile(
                "角色丙",
                "supporting",
                [
                    {
                        "target_character_name": "角色甲",
                        "relationship_type": "朋友",
                        "intimacy_level": 65,
                        "description": "私下里也能聊得来的朋友。",
                    }
                ],
            ),
        ]

        service = BookImportService()
        stub_ai = _StubAIService(payload)
        created_count = await service._generate_characters_and_organizations_from_project(
            db=session,
            user_id="user-1",
            project=project,
            count=2,
            ai_service=stub_ai,
        )
        assert created_count == 2

        rels = (
            await session.execute(
                select(CharacterRelationship).where(CharacterRelationship.project_id == project.id)
            )
        ).scalars().all()
        assert len(rels) == 2
        assert {r.relationship_name for r in rels} == {"上司", "朋友"}

    asyncio.run(_run_in_memory(scenario))


def test_phase3_preserves_existing_manual_symmetric_relationship_untouched():
    async def scenario(session: AsyncSession):
        project = Project(
            id="proj-rel-dedup-manual",
            user_id="user-1",
            title="测试手动关系保护项目",
            description="验证已有 manual 对称关系不会被拆书导入改写类型、亲密度或描述。",
            genre="都市",
        )
        session.add(project)
        char_a = Character(
            id="char-manual-a",
            project_id=project.id,
            name="角色甲",
            role_type="protagonist",
            personality="角色甲性格沉稳克制，善于观察局势变化并在关键节点做出冷静判断。",
            background="角色甲出身于普通工坊家庭，历经多年历练后逐渐成长为团队核心人物。",
        )
        char_b = Character(
            id="char-manual-b",
            project_id=project.id,
            name="角色乙",
            role_type="supporting",
            personality="角色乙处事果断，擅长统筹外勤事务并与同伴保持长期默契配合。",
            background="角色乙早年在商行任职，后来加入调查团队负责联络与情报核验。",
        )
        session.add_all([char_a, char_b])
        await session.flush()

        manual_rel = CharacterRelationship(
            id="rel-manual-1",
            project_id=project.id,
            character_from_id=char_a.id,
            character_to_id=char_b.id,
            relationship_name="朋友",
            intimacy_level=90,
            description="作者手工维护的挚友设定。",
            source="manual",
        )
        session.add(manual_rel)
        await session.flush()

        # 角色丙为新角色，角色乙与角色甲已存在，AI 反向输出 角色乙 -> 角色甲（同事）不应污染 manual 关系
        payload = [
            _rich_profile(
                "角色丙",
                "supporting",
                [],
            ),
            _rich_profile(
                "角色乙",
                "supporting",
                [
                    {
                        "target_character_name": "角色甲",
                        "relationship_type": "同事",
                        "intimacy_level": 30,
                        "description": "AI 推断的普通同事关系。",
                    }
                ],
            ),
        ]

        service = BookImportService()
        stub_ai = _StubAIService(payload)
        await service._generate_characters_and_organizations_from_project(
            db=session,
            user_id="user-1",
            project=project,
            count=2,
            ai_service=stub_ai,
        )

        rels = (
            await session.execute(
                select(CharacterRelationship).where(CharacterRelationship.project_id == project.id)
            )
        ).scalars().all()
        assert len(rels) == 1
        assert rels[0].id == "rel-manual-1"
        assert rels[0].relationship_name == "朋友"
        assert rels[0].intimacy_level == 90
        assert rels[0].description == "作者手工维护的挚友设定。"

    asyncio.run(_run_in_memory(scenario))
