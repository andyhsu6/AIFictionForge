"""issue #327 回归护栏：档案同步在 AI 调用期间不得持有 SQLite 写事务。

失效形态（实测 4 分 45 秒）：多批档案同步在单个会话内跨 AI 调用累积脏对象；任一后续
`SELECT`（例如能力探测的 `read_verdict` 查 `Settings`）触发 `autoflush`，把未提交
`UPDATE` 刷进库并占住 SQLite 全库写锁，随后跨网络 await 期间任何写入（断点保存、
成稿提交、任务心跳、新建任务）都 30s 超时，最终整批任务被打死。

本文件钉两条**可观察**契约（不读服务内部字段）：
1. 进入模型调用的那一刻，另一条连接能立刻写入（写锁未被持有）；
2. 该时刻会话的 `autoflush` 已关闭（同步入口必须显式挂上）。

另钉一条正确性契约：`autoflush` 关闭后，同一 payload 内重复出现的组织不得重复插入
成员行（否则关掉 autoflush 会引入数据重复）。

夹具全部为中性占位，不含任何导入原文（AGENTS.md 脱敏硬约束）。
"""
import asyncio
import sqlite3

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import Organization, OrganizationMember
from app.models.settings import Settings
from app.services.character_profile_sync_service import character_profile_sync_service


async def _make_env(tmp_path):
    db_path = tmp_path / "profile-sync-lock.db"
    with sqlite3.connect(db_path) as warmup:
        warmup.execute("PRAGMA journal_mode=WAL")

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE TABLE probe_marker (id INTEGER PRIMARY KEY, v TEXT)"))

    # 探针连接：busy_timeout 极短，只要有写锁被持有就立刻暴露
    probe_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 0.05}
    )
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    probe_factory = async_sessionmaker(bind=probe_engine, expire_on_commit=False)
    return engine, probe_engine, factory, probe_factory


class _ProbingAI:
    """AI 替身：进入调用的那一刻用另一条连接试写，并记录会话的 autoflush 状态。"""

    def __init__(self, probe_factory, sync_session):
        self._probe_factory = probe_factory
        self._sync_session = sync_session
        self.calls = 0
        self.autoflush_seen: list[bool] = []
        self.probe_errors: list[str] = []

    async def call_with_json_retry(self, **kwargs):
        self.calls += 1
        self.autoflush_seen.append(self._sync_session.autoflush)
        # 复刻生产顺序：模型调用前先走一次只读查询（read_verdict 那样的 Settings 读）。
        # autoflush 未关闭时，这一步会把上批累积的脏 UPDATE 刷进库并占住写锁。
        await self._sync_session.execute(
            select(Settings).where(Settings.user_id == "u-sync")
        )
        async with self._probe_factory() as probe:
            try:
                await probe.execute(text("INSERT INTO probe_marker (v) VALUES ('ai-call')"))
                await probe.commit()
            except OperationalError as exc:  # 写锁被持有 ⇒ 契约被破坏
                self.probe_errors.append(str(exc))
                await probe.rollback()
        return {"world": {"world_time_period": "stub-era"}, "facts": []}


@pytest.mark.anyio
async def test_world_sync_holds_no_write_lock_across_model_call(tmp_path, monkeypatch):
    """世界设定同步进入模型调用时：另一条连接能立刻写入，且 autoflush 已关闭。"""
    import app.services.character_profile_sync_service as sync_module

    # 压小归批预算 ⇒ 每章一批，第二批调用前项目对象已被改写（脏状态真实存在）
    monkeypatch.setattr(sync_module, "_PROMPT_CHAR_BUDGET", 5)
    engine, probe_engine, factory, probe_factory = await _make_env(tmp_path)
    try:
        async with factory() as session:
            session.add(Project(id="p-sync", user_id="u-sync", title="stub"))
            session.add(
                Chapter(
                    id="c-sync-1",
                    project_id="p-sync",
                    chapter_number=1,
                    title="stub-1",
                    content="stub-content-1",
                )
            )
            session.add(
                Chapter(
                    id="c-sync-2",
                    project_id="p-sync",
                    chapter_number=2,
                    title="stub-2",
                    content="stub-content-2",
                )
            )
            await session.commit()

        async with factory() as session:
            stub = _ProbingAI(probe_factory, session)
            await character_profile_sync_service.sync_world(
                db=session,
                user_id="u-sync",
                project_id="p-sync",
                ai_service=stub,
            )

            assert stub.calls >= 1
            assert stub.probe_errors == [], (
                "模型调用期间 SQLite 写锁被持有：" + "; ".join(stub.probe_errors)
            )
            assert stub.autoflush_seen == [False] * stub.calls, stub.autoflush_seen

            project = await session.get(Project, "p-sync")
            assert project.world_profile_synced_through_chapter == 2
            assert stub.calls >= 2, "归批预算未生效，本次用例未覆盖「脏状态跨批」"
    finally:
        await engine.dispose()
        await probe_engine.dispose()


@pytest.mark.anyio
async def test_character_sync_holds_no_write_lock_across_model_call(tmp_path):
    """角色档案同步同样不得在模型调用期间持有写锁。"""
    engine, probe_engine, factory, probe_factory = await _make_env(tmp_path)
    try:
        async with factory() as session:
            session.add(Project(id="p-sync2", user_id="u-sync", title="stub"))
            session.add(
                Character(
                    id="ch-hero",
                    project_id="p-sync2",
                    name="hero",
                    is_organization=False,
                )
            )
            session.add(
                Chapter(
                    id="c-sync2-1",
                    project_id="p-sync2",
                    chapter_number=1,
                    title="stub-1",
                    content="hero appears here",
                )
            )
            await session.commit()

        async with factory() as session:
            stub = _ProbingAI(probe_factory, session)
            await character_profile_sync_service.sync(
                db=session,
                user_id="u-sync",
                project_id="p-sync2",
                ai_service=stub,
            )

            assert stub.calls >= 1
            assert stub.probe_errors == [], (
                "模型调用期间 SQLite 写锁被持有：" + "; ".join(stub.probe_errors)
            )
            assert stub.autoflush_seen == [False] * stub.calls, stub.autoflush_seen
    finally:
        await engine.dispose()
        await probe_engine.dispose()


@pytest.mark.anyio
async def test_same_org_across_batches_inserts_member_once(tmp_path, monkeypatch):
    """autoflush 关闭后，同一组织从属关系跨批次只允许落一行（运行级去重）。

    旧实现把去重集合放在 `_apply_organizations` 内部，同一角色出现在多个章节批次里时，
    第二批看不到第一批未提交的成员行，会再插一行并再次累加 member_count。
    """
    import app.services.character_profile_sync_service as sync_module

    monkeypatch.setattr(sync_module, "_PROMPT_CHAR_BUDGET", 5)
    engine, probe_engine, factory, probe_factory = await _make_env(tmp_path)
    try:
        async with factory() as session:
            session.add(Project(id="p-org2", user_id="u-sync", title="stub"))
            session.add(
                Character(
                    id="ch-hero2", project_id="p-org2", name="hero", is_organization=False
                )
            )
            session.add(
                Character(
                    id="ch-org2", project_id="p-org2", name="org-a", is_organization=True
                )
            )
            session.add(
                Organization(
                    id="o-2", character_id="ch-org2", project_id="p-org2", member_count=0
                )
            )
            for number in (1, 2):
                session.add(
                    Chapter(
                        id=f"c-org2-{number}",
                        project_id="p-org2",
                        chapter_number=number,
                        title=f"stub-{number}",
                        content="hero appears here",
                    )
                )
            await session.commit()

        class _OrgAI:
            def __init__(self) -> None:
                self.calls = 0

            async def call_with_json_retry(self, **kwargs):
                self.calls += 1
                return {
                    "characters": [
                        {
                            "name": "hero",
                            "fields": {},
                            "organizations": [
                                {"organization_name": "org-a", "position": "长老"}
                            ],
                        }
                    ]
                }

        async with factory() as session:
            stub = _OrgAI()
            await character_profile_sync_service.sync(
                db=session,
                user_id="u-sync",
                project_id="p-org2",
                ai_service=stub,
            )

            assert stub.calls >= 2, f"未分成两批，未覆盖跨批次场景: {stub.calls}"

        async with factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(OrganizationMember).where(
                            OrganizationMember.organization_id == "o-2",
                            OrganizationMember.character_id == "ch-hero2",
                        )
                    )
                ).scalars()
            )
            assert len(rows) == 1, "跨批次重复插入了成员行"
            org = await session.get(Organization, "o-2")
            assert org.member_count == 1
    finally:
        await engine.dispose()
        await probe_engine.dispose()


@pytest.mark.anyio
async def test_repeated_org_entries_do_not_duplicate_members(tmp_path):
    """autoflush 关闭时，同一 payload 内重复组织只允许插入一条成员行。"""
    engine, probe_engine, factory, _ = await _make_env(tmp_path)
    try:
        async with factory() as session:
            session.add(Project(id="p-org", user_id="u-sync", title="stub"))
            session.add(
                Character(
                    id="ch-member", project_id="p-org", name="member", is_organization=False
                )
            )
            session.add(
                Character(
                    id="ch-org", project_id="p-org", name="org-a", is_organization=True
                )
            )
            session.add(
                Organization(id="o-1", character_id="ch-org", project_id="p-org", member_count=0)
            )
            await session.commit()

        async with factory() as session:
            member = await session.get(Character, "ch-member")
            with session.no_autoflush:  # 与同步入口一致：AI 调用期间禁止 autoflush
                changed = await character_profile_sync_service._apply_organizations(
                    db=session,
                    character=member,
                    organizations=[
                        {"organization_name": "org-a", "position": "长老"},
                        {"organization_name": "org-a", "position": "长老"},
                    ],
                )
            await session.commit()

            assert changed is True
            rows = list(
                (
                    await session.execute(
                        select(OrganizationMember).where(
                            OrganizationMember.organization_id == "o-1",
                            OrganizationMember.character_id == "ch-member",
                        )
                    )
                ).scalars()
            )
            assert len(rows) == 1, "重复组织条目插入了重复成员行"
            org = await session.get(Organization, "o-1")
            assert org.member_count == 1
    finally:
        await engine.dispose()
        await probe_engine.dispose()
