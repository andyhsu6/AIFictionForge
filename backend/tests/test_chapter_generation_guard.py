"""断点保存 / 断点续写 / 篇幅补足的契约测试。

背景（issue #295 后续）：生成期间原本只在流结束后一次性落库，请求一断就零产出；
低/中思考档还会提前收尾（3,000 字目标实测出现 2,252 字且 finish_reason=stop）。

这些行为都发生在"模型说了算"的边界上，只能靠单元 + 源码接线守卫钉住：
- 断点写入必须失败降级（不能因为保存失败把生成打断）；
- 只有 writing + 足够长的草稿才允许续写（否则会接着一个空壳/垃圾继续）；
- 只有 finish_reason=stop 且正文偏短才补写（预算耗尽是另一条路径）。
"""
import asyncio

import pytest

from app.services.chapter_generation_guard import (
    ChapterCheckpointer,
    LENGTH_FLOOR_RATIO,
    MIN_RESUMABLE_CHARS,
    build_continuation_block,
    build_resume_plan,
    length_floor_for,
    needs_top_up,
    restore_before_top_up,
    should_resume,
    top_up_max_tokens,
)


# ===== 下限计算 =====


@pytest.mark.parametrize(
    "target,expected",
    [(3000, int(3000 * LENGTH_FLOOR_RATIO)), (5000, int(5000 * LENGTH_FLOOR_RATIO))],
)
def test_length_floor_tracks_target(target, expected):
    assert length_floor_for(target) == expected


def test_length_floor_has_a_minimum_and_handles_missing_target():
    assert length_floor_for(500) == 500  # max(500, 465)
    assert length_floor_for(None) == 0
    assert length_floor_for(0) == 0
    assert length_floor_for("bad") == 0


# ===== 续写判定 =====


def test_should_resume_only_for_interrupted_drafts():
    assert should_resume("writing", "字" * 400) is True
    assert should_resume("writing", "字" * (MIN_RESUMABLE_CHARS - 1)) is False
    assert should_resume("completed", "字" * 4000) is False
    assert should_resume("draft", "字" * 4000) is False
    assert should_resume(None, None) is False


# ===== 补写判定 =====


def test_needs_top_up_for_short_but_completed_output():
    assert needs_top_up(2252, 3000, "stop") is True


def test_needs_top_up_skips_budget_exhaustion_and_empty_output():
    assert needs_top_up(2252, 3000, "length") is False
    assert needs_top_up(120, 3000, "stop") is False
    assert needs_top_up(3000, 3000, "stop") is False
    assert needs_top_up(2252, None, "stop") is False
    # 3000-6000 软提倡下，达到 2500 字自然成章不再被 6000 目标强迫凑字补写
    assert needs_top_up(3200, 6000, "stop") is False


def test_generation_system_prompt_prioritizes_style_over_skill():
    from app.api.chapters import _build_generation_system_prompt

    prompt = _build_generation_system_prompt("本书文笔画像内容", "SKILL_STORY_DESLOP")
    assert prompt is not None
    assert "本书写作风格要求 - 最高优先级" in prompt
    assert prompt.index("本书文笔画像内容") < prompt.index("Skill 辅助参考")
    assert "严禁输出 Skill 自带的检测报告、统计表格或目录结构模板" in prompt


def test_every_generation_path_uses_unified_style_skill_builder():
    source = _CHAPTERS_PY.read_text(encoding="utf-8")
    assert source.count("= _build_generation_system_prompt(") == 3, (
        "SSE/后台/批量三条生成路径必须共用同一系统提示词构建器，避免优先级漂移"
    )


# ===== 接续提示词 =====


def test_continuation_block_carries_tail_and_remaining_budget():
    block = build_continuation_block("甲" * 2000, 3000, "zh")
    assert "已有正文" in block
    assert "至少再写" in block
    # 只带末尾 1200 字，避免把整章再灌一遍
    assert block.count("甲") == 1200
    # 补写阈值 = target × 0.80（3000 → 2400），已写 2000 → 还差 400
    assert "400" in block

    # 6000 目标且触发异常短章补写时，仍只按软兜底 2500 提示剩余字数，不逼写 3580 字
    block_6k = build_continuation_block("甲" * 2000, 6000, "zh")
    assert "500" in block_6k
    assert "3580" not in block_6k


def test_continuation_block_english_and_resume_wording():
    zh = build_continuation_block("字" * 500, 3000, "zh", reason="resume")
    assert "续写中断的草稿" in zh
    en = build_continuation_block("word " * 100, 2000, "en")
    assert "at least" in en and "existing text" in en


def test_top_up_budget_scales_with_remaining_and_respects_ceiling():
    budget = top_up_max_tokens(1000, 3000, 99999)
    assert 800 < budget <= 99999
    assert top_up_max_tokens(9000, 3000, 99999) == 800  # 已达标 → 仍给最小预算
    assert top_up_max_tokens(1000, 3000, 3000) == 3000  # 不超过本轮计算的上限


# ===== 源码接线守卫 =====

from pathlib import Path as _Path  # noqa: E402

_CHAPTERS_PY = _Path(__file__).resolve().parents[1] / "app" / "api" / "chapters.py"


def test_every_full_chapter_path_checkpoints_and_continues():
    """三条全章路径都必须接上断点保存、断点续写、篇幅补足。

    这三件事都没有行为级断言能守住（要真跑模型），因此和写作规格尾块一样
    用源码守卫钉住接线：漏一处就等于该路径回到"中断即零产出 / 短章照收"。
    """
    source = _CHAPTERS_PY.read_text(encoding="utf-8")
    assert source.count("ChapterCheckpointer(") == 4, (
        "断点写入器必须覆盖 SSE/后台/批量三条生成路径，外加落库失败时的正文保底"
    )
    assert source.count("build_resume_plan(") == 3, (
        "续写判定必须三条路径各一次（提示词块与初值同源，不能各判一次）"
    )
    assert source.count("needs_top_up(") == 3, "篇幅补足必须覆盖 SSE/后台/批量"
    assert source.count("restore_before_top_up(") == 3, "补写失败必须三条路径都截回快照点"


# ===== 续写计划：提示词块与初值必须同源 =====


def test_resume_plan_returns_block_and_initial_content_together():
    content = "字" * 1500
    block, initial = build_resume_plan("writing", content, 3000, "zh")
    assert initial == content
    assert "已有正文" in block
    assert block.count  # 非空


def test_resume_plan_is_empty_when_not_resumable():
    for status, content in (("completed", "字" * 4000), ("draft", ""), ("writing", "字" * 10)):
        block, initial = build_resume_plan(status, content, 3000, "zh")
        assert (block, initial) == ("", "")


def test_restore_before_top_up_drops_partial_continuation():
    saved = "甲" * 2000 + "乙" * 40  # 补写中途追加了 40 字
    assert restore_before_top_up(saved, 2000) == "甲" * 2000
    assert restore_before_top_up("甲" * 10, 0) == "甲" * 10


# ===== 真实 AsyncSession：断点必须用独立会话，锁冲突不得打断生成 =====


def _sqlite_engine(path, timeout=0.2):
    from sqlalchemy.ext.asyncio import create_async_engine

    return create_async_engine(
        f"sqlite+aiosqlite:///{path}", future=True, connect_args={"timeout": timeout}
    )


async def _prepare_sqlite(engine):
    from app.database import Base
    from app.models.chapter import Chapter  # noqa: F401 - 注册表
    from app.models.outline import Outline  # noqa: F401 - Chapter 的外键目标
    from app.models.project import Project  # noqa: F401 - Chapter 的外键目标

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@pytest.mark.anyio
async def test_checkpointer_writes_through_its_own_session(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

    from app.models.chapter import Chapter
    from app.models.project import Project

    engine = _sqlite_engine(tmp_path / "ok.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as seed:
            seed.add(Project(id="p1", user_id="u1", title="t", description="d"))
            seed.add(Chapter(id="c1", project_id="p1", chapter_number=1, title="c", status="draft"))
            await seed.commit()

        async with Session() as db:
            chapter = (
                await db.execute(select(Chapter).where(Chapter.id == "c1"))
            ).scalar_one()
            cp = ChapterCheckpointer(db, chapter)
            assert await cp.maybe_checkpoint("字" * 1500, force=True) is True
            assert chapter.status == "writing"
            assert cp.writes == 1

        # 独立会话读到的是真正的断点（不是内存对象）
        async with Session() as verify:
            saved = (
                await verify.execute(select(Chapter).where(Chapter.id == "c1"))
            ).scalar_one()
            assert saved.status == "writing"
            assert saved.content == "字" * 1500
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_checkpointer_survives_a_database_lock(tmp_path):
    """真实 database is locked：断点返回 False，不抛异常，调用方 session 仍可用。"""
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

    from app.models.chapter import Chapter
    from app.models.project import Project

    path = tmp_path / "locked.db"
    engine = _sqlite_engine(path)
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    blocker = None
    try:
        async with Session() as seed:
            seed.add(Project(id="p1", user_id="u1", title="t", description="d"))
            seed.add(Chapter(id="c1", project_id="p1", chapter_number=1, title="c", status="draft"))
            await seed.commit()

        # 另一个连接持有写锁
        blocker = await engine.connect()
        await blocker.execute(text("BEGIN IMMEDIATE"))

        async with Session() as db:
            chapter = (
                await db.execute(select(Chapter).where(Chapter.id == "c1"))
            ).scalar_one()
            cp = ChapterCheckpointer(db, chapter)
            assert await cp.maybe_checkpoint("字" * 1500, force=True) is False
            assert cp.writes == 0
            # 关键：调用方 session 没有被 rollback 搞坏（rollback 会过期 ORM 对象，
            # 之后再碰 chapter 的属性就会抛 MissingGreenlet）
            assert chapter.status == "draft"
            assert (await db.execute(text("SELECT 1"))).scalar() == 1
    finally:
        if blocker is not None:
            try:
                await blocker.rollback()
            finally:
                await blocker.close()
        await engine.dispose()


@pytest.mark.anyio
async def test_checkpointer_never_overwrites_a_completed_chapter(tmp_path):
    """重生成失败不能把已有成稿替换成半截草稿。"""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

    from app.models.chapter import Chapter
    from app.models.project import Project

    engine = _sqlite_engine(tmp_path / "done.db")
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as db:
            db.add(Project(id="p1", user_id="u1", title="t", description="d"))
            db.add(
                Chapter(
                    id="c1",
                    project_id="p1",
                    chapter_number=1,
                    title="c",
                    status="completed",
                    content="原来的成稿",
                )
            )
            await db.commit()

        async with Session() as db:
            chapter = (await db.execute(select(Chapter).where(Chapter.id == "c1"))).scalar_one()
            cp = ChapterCheckpointer(db, chapter)
            assert cp.enabled is False
            assert await cp.maybe_checkpoint("字" * 1500, force=True) is False

        async with Session() as verify:
            saved = (await verify.execute(select(Chapter).where(Chapter.id == "c1"))).scalar_one()
            assert saved.content == "原来的成稿"
            assert saved.status == "completed"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_checkpointer_does_not_dirty_caller_session_or_self_lock_on_select(tmp_path):
    """断点提交后不得把调用方 session 的 ORM 对象标脏，否则后续 SELECT 触发 autoflush 自锁。"""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

    from app.models.chapter import Chapter
    from app.models.project import Project

    engine = _sqlite_engine(tmp_path / "autoflush.db", timeout=0.2)
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as seed:
            seed.add(Project(id="p1", user_id="u1", title="t", description="d"))
            seed.add(Chapter(id="c1", project_id="p1", chapter_number=1, title="c", status="draft"))
            await seed.commit()

        async with Session() as db:
            chapter = (
                await db.execute(select(Chapter).where(Chapter.id == "c1"))
            ).scalar_one()
            cp = ChapterCheckpointer(db, chapter)
            assert await cp.maybe_checkpoint("甲" * 300, force=True) is True
            assert chapter.status == "writing"
            assert chapter.content == "甲" * 300
            # 核心不变量：不得污染调用方 session 的 dirty 集合
            assert chapter not in db.dirty

            # 模拟批量流式循环里调用方 session 执行 SELECT（autoflush 默认开启）
            await db.execute(select(Project.id).where(Project.id == "p1"))

            # 如果上面 autoflush 刷出了未提交 UPDATE，这里独立会话写入必撞 database is locked
            final_text = "乙" * 1600
            assert await cp.maybe_checkpoint(final_text, force=True) is True
            assert cp.writes == 2
            assert chapter not in db.dirty

            # 即使最终正文与最后一次断点完全一致，切到 completed 仍能正常落库
            chapter.content = final_text
            chapter.status = "completed"
            await db.commit()

        async with Session() as verify:
            saved = (await verify.execute(select(Chapter).where(Chapter.id == "c1"))).scalar_one()
            assert saved.status == "completed"
            assert saved.content == final_text
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_checkpointer_cools_down_after_write_failure(tmp_path):
    """断点写入失败后必须按冷却退避跳过后续 chunk，不能每个 chunk 都撞锁超时。"""
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

    from app.models.chapter import Chapter
    from app.models.project import Project

    engine = _sqlite_engine(tmp_path / "cooldown.db", timeout=0.05)
    await _prepare_sqlite(engine)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    blocker = None
    try:
        async with Session() as seed:
            seed.add(Project(id="p1", user_id="u1", title="t", description="d"))
            seed.add(Chapter(id="c1", project_id="p1", chapter_number=1, title="c", status="draft"))
            await seed.commit()

        now = 100.0
        write_attempts = 0

        async with Session() as db:
            chapter = (
                await db.execute(select(Chapter).where(Chapter.id == "c1"))
            ).scalar_one()
            cp = ChapterCheckpointer(db, chapter, clock=lambda: now)
            orig_write = cp._write

            async def _counting_write(text_val: str) -> None:
                nonlocal write_attempts
                write_attempts += 1
                await orig_write(text_val)

            cp._write = _counting_write  # type: ignore[method-assign]

            blocker = await engine.connect()
            await blocker.execute(text("BEGIN IMMEDIATE"))

            # 第 1 次达到字数阈值但锁冲突失败
            now = 106.0
            assert await cp.maybe_checkpoint("甲" * 1300) is False
            assert write_attempts == 1

            # 冷却期内（+6s、+12s、+24s）即便继续吐字，也不能反复尝试写库
            for dt in (6.0, 12.0, 24.0):
                now = 106.0 + dt
                assert await cp.maybe_checkpoint("甲" * (1300 + int(dt) * 10)) is False
            assert write_attempts == 1

            # 超过首次冷却（>=30s）后允许再次探测；仍锁住时继续退避（翻倍到 60s）
            now = 137.0
            assert await cp.maybe_checkpoint("甲" * 1800) is False
            assert write_attempts == 2

            now = 170.0  # 仅过 33s < 60s，仍在二次冷却中
            assert await cp.maybe_checkpoint("甲" * 2000) is False
            assert write_attempts == 2

            # 释放写锁并跨过二次冷却后恢复保存，且重置退避
            await blocker.rollback()
            await blocker.close()
            blocker = None

            now = 200.0
            assert await cp.maybe_checkpoint("甲" * 2500) is True
            assert write_attempts == 3
            assert cp.writes == 1

            # 验证重置退避：再次遇到写锁失败，冷却应回到 30s（而非 120s）
            blocker = await engine.connect()
            await blocker.execute(text("BEGIN IMMEDIATE"))
            now = 206.0
            assert await cp.maybe_checkpoint("甲" * 2800) is False
            assert write_attempts == 4
            now = 230.0  # +24s < 30s，仍在首次冷却中
            assert await cp.maybe_checkpoint("甲" * 3100) is False
            assert write_attempts == 4
            now = 237.0  # +31s >= 30s，冷却结束允许重试
            assert await cp.maybe_checkpoint("甲" * 3400) is False
            assert write_attempts == 5

            # 连续失败达到 1025 次不触发浮点溢出；failure_cooldown=0 时不退避
            cp_zero = ChapterCheckpointer(db, chapter, failure_cooldown=0.0, clock=lambda: now)
            cp_zero._consecutive_failures = 1030
            assert await cp_zero.maybe_checkpoint("甲" * 4000, force=True) is False
    finally:
        if blocker is not None:
            try:
                await blocker.rollback()
            finally:
                await blocker.close()
        await engine.dispose()


@pytest.mark.anyio
async def test_batch_generate_checkpoint_and_cancel_check_do_not_self_lock(tmp_path, monkeypatch):
    """端到端回归：批量生成流式期间断点保存 + 取消检查 + 外部写入互不锁死，且能感知并发取消。"""
    import asyncio
    from types import SimpleNamespace
    from sqlalchemy import event, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession, create_async_engine

    from app.api import chapters as chapters_api
    from app.database import Base
    from app.models.batch_generation_task import BatchGenerationTask
    from app.models.chapter import Chapter
    from app.models.project import Project
    from app.models.writing_style import WritingStyle
    from app.services import prompt_service as prompt_service_mod

    db_path = tmp_path / "batch_lock.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        future=True,
        connect_args={"timeout": 0.2},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _wal(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=200")
        cur.close()

    await _prepare_sqlite(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with Session() as seed:
            seed.add(Project(id="p1", user_id="u1", title="proj", description="d", outline_mode="one-to-many"))
            seed.add(Chapter(id="c1", project_id="p1", chapter_number=1, title="ch1", status="draft"))
            seed.add(
                BatchGenerationTask(
                    id="b1",
                    project_id="p1",
                    user_id="u1",
                    start_chapter_number=1,
                    chapter_count=1,
                    chapter_ids=["c1"],
                    total_chapters=1,
                    target_word_count=3000,
                    status="running",
                )
            )
            await seed.commit()

        class _FakeBuilder:
            def __init__(self, *args, **kwargs):
                pass

            async def build(self, **kwargs):
                return SimpleNamespace(
                    chapter_outline="outline",
                    chapter_characters="",
                    chapter_careers="",
                    foreshadow_reminders="",
                    relevant_memories="",
                    continuation_point="",
                    previous_chapter_summary="",
                    recent_chapters_context="",
                    full_book_context="",
                    volume_context="",
                    world_context="",
                    context_stats={},
                )

        async def _fake_template(*args, **kwargs):
            return "{project_title} {chapter_number} {chapter_title} {chapter_outline} {target_word_count} {genre} {narrative_perspective} {characters_info} {chapter_careers} {foreshadow_reminders} {relevant_memories}"

        async def _fake_noop(*args, **kwargs):
            return None

        async def _fake_style_content(*args, **kwargs):
            return None

        async def _fake_anchors(*args, **kwargs):
            return None

        async def _fake_lang(*args, **kwargs):
            return "zh"

        async def _fake_names(*args, **kwargs):
            return ""

        async def _fake_style_check(*args, **kwargs):
            return {"available": False}

        async def _fake_auto_plant(*args, **kwargs):
            return {"planted_count": 0}

        monkeypatch.setattr(chapters_api, "OneToManyContextBuilder", _FakeBuilder)
        monkeypatch.setattr(prompt_service_mod.PromptService, "get_template", staticmethod(_fake_template))
        monkeypatch.setattr(chapters_api, "_resolve_project_style_content", _fake_style_content)
        monkeypatch.setattr(chapters_api, "append_project_style_anchors", _fake_anchors)
        monkeypatch.setattr(chapters_api, "_resolve_full_book_budget", _fake_noop)
        monkeypatch.setattr(chapters_api, "resolve_user_generation_language", _fake_lang)
        monkeypatch.setattr(chapters_api, "build_established_names_block", _fake_names)
        monkeypatch.setattr(chapters_api, "compute_style_check_safely", _fake_style_check)
        monkeypatch.setattr(chapters_api.foreshadow_service, "auto_plant_pending_foreshadows", _fake_auto_plant)

        external_writes_ok = []

        checkpoint_snapshots = []

        class _FakeAIService:
            default_model = "fake-model"
            base_url = "https://example.invalid/v1"

            async def resolve_effective_window_tokens(self, model):
                return 1000000

            async def generate_text_stream(self, **kwargs):
                finish_sink = kwargs.get("finish_sink")
                # 吐出 18 个块，每块 250 字（触发多次 1200 字阈值断点和第 10 chunk 取消检查）
                for idx in range(18):
                    yield "文" * 250
                    if idx == 12:
                        # 验证流式途中断点已经真正落库为 writing（不只是内存）
                        async with Session() as check_db:
                            mid = await check_db.get(Chapter, "c1")
                            checkpoint_snapshots.append((mid.status, len(mid.content or "")))
                        # 模拟用户在生成过程中并发点击「生成全书画像」落库
                        async with Session() as ext:
                            ext.add(
                                WritingStyle(
                                    user_id="u1",
                                    name="profile",
                                    style_type="profile",
                                    preset_id="profile:p1",
                                    prompt_content="style",
                                    order_index=0,
                                )
                            )
                            await ext.commit()
                            external_writes_ok.append(True)
                if finish_sink is not None:
                    finish_sink["finish_reason"] = "stop"

        async with Session() as db_session:
            chapter = (await db_session.execute(select(Chapter).where(Chapter.id == "c1"))).scalar_one()
            result = await chapters_api.generate_single_chapter_for_batch(
                db_session=db_session,
                chapter=chapter,
                user_id="u1",
                style_id=None,
                target_word_count=3000,
                ai_service=_FakeAIService(),
                write_lock=asyncio.Lock(),
                batch_id="b1",
                enable_mcp=False,
            )
            assert result["summary"]
            assert external_writes_ok == [True]
            assert checkpoint_snapshots and checkpoint_snapshots[0][0] == "writing"
            assert checkpoint_snapshots[0][1] >= 1200

        async with Session() as verify1:
            saved1 = await verify1.get(Chapter, "c1")
            assert saved1.status == "completed"
            assert saved1.content == "文" * 4500

        # 再验证：流式过程中外部会话将任务置为 cancelled，_is_batch_cancelled 能立即读到并中止
        async with Session() as seed2:
            seed2.add(Chapter(id="c2", project_id="p1", chapter_number=2, title="ch2", status="draft"))
            await seed2.commit()

        class _CancellingAIService(_FakeAIService):
            async def generate_text_stream(self, **kwargs):
                for idx in range(25):
                    yield "字" * 250
                    if idx == 5:
                        async with Session() as cancel_db:
                            task = await cancel_db.get(BatchGenerationTask, "b1")
                            task.status = "cancelled"
                            await cancel_db.commit()

        async with Session() as db_session2:
            chapter2 = (await db_session2.execute(select(Chapter).where(Chapter.id == "c2"))).scalar_one()
            with pytest.raises(Exception, match="批量生成任务已取消"):
                await chapters_api.generate_single_chapter_for_batch(
                    db_session=db_session2,
                    chapter=chapter2,
                    user_id="u1",
                    style_id=None,
                    target_word_count=3000,
                    ai_service=_CancellingAIService(),
                    write_lock=asyncio.Lock(),
                    batch_id="b1",
                    enable_mcp=False,
                )

        async with Session() as verify2:
            saved2 = await verify2.get(Chapter, "c2")
            assert saved2.status == "writing"
            assert len(saved2.content or "") >= 1200
    finally:
        await engine.dispose()
