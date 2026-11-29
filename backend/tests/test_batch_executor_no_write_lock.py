"""issue #327 项 4 回归护栏：批量执行器跨长 await 不得持有 SQLite 写事务。

事故形态：执行器在整批共用一个长会话（`autoflush=True`）。只要在进入模型调用 / 同步
分析这类**分钟级 await** 之前留下未提交的脏对象，await 期间任意一次 ORM 只读查询
（例如能力探测读 `Settings`）就会 autoflush 把脏 UPDATE 刷进库并占住 SQLite 全库写锁，
断点保存、成稿提交、心跳、分析落库全部 30s 超时，整批被打死。

本文件驱动**真实的** `execute_batch_generation_in_order`（不 stub 它，也不 stub
`generate_single_chapter_for_batch`），只在两个真实长 await 边界插探针：

1. `ai_service.generate_text_stream` —— 覆盖外层循环 + 单章生成从入库到模型调用前的
   完整准备链路（项目 / 大纲 / 风格 / 模板 / 建名块 / 输出预算 / 断点续写）；
2. `analyze_chapter_background` —— 定位在 `AnalysisTask` 插入 commit 之后、长分析 await
   之前，因此**该边界的有效断言是锁契约**（此刻会话按构造已清场，dirty 断言只是兜底
   网，不单独具备杀伤力）；`task.style_check` 的丢值回归由末尾的落库断言钉住。

探针进入时先做一次 ORM `select(Settings)`（复刻 `read_verdict` 那种会触发 autoflush
的只读查询），再用**另一条连接**（`busy_timeout=50ms`）写 `probe_marker`：

- 写失败 ⇒ 写锁当时被持有，契约被破坏（红）；
- 会话仍有 dirty/new/deleted ⇒ 已经在长 await 前埋雷（红）。

另钉一条功能契约（L5095 修复）：批量结束时 `task.style_check` 必须已落库，
不得被同步分析前的 `refresh(task)` 覆盖丢弃。

夹具全部为中性占位，不含任何导入原文（AGENTS.md 脱敏硬约束）。
"""
import sqlite3

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.database
from app.api import chapters as chapters_api
from app.database import Base
from app.models.batch_generation_task import BatchGenerationTask
from app.models.chapter import Chapter
from app.models.project import Project
from app.models.settings import Settings

PROBE_INSERT = text("INSERT INTO probe_marker (v) VALUES (:v)")


async def _make_env(tmp_path):
    db_path = tmp_path / "executor-lock.db"
    with sqlite3.connect(db_path) as warmup:
        warmup.execute("PRAGMA journal_mode=WAL")

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text("CREATE TABLE probe_marker (id INTEGER PRIMARY KEY, v TEXT)")
        )

    # 探针连接：busy_timeout 极短，只要有写锁被持有就立刻暴露
    probe_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 0.05}
    )
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    probe_factory = async_sessionmaker(bind=probe_engine, expire_on_commit=False)
    return engine, probe_engine, factory, probe_factory


class _LongAwaitProbe:
    """在长 await 边界上：先触发 autoflush 的 ORM 读，再用另一条连接试写。"""

    def __init__(self, probe_factory):
        self._probe_factory = probe_factory
        self.entries = []
        self.errors = []

    async def checkpoint(self, label: str, session) -> None:
        # 复刻能力探测 / read_verdict：长 await 前有一条 ORM 只读查询。
        # 注意必须是 ORM 查询：`text("SELECT 1")` 不会触发 autoflush（假测试）。
        await session.execute(select(Settings).where(Settings.user_id == "u-exec"))
        self.entries.append(
            {
                "label": label,
                "autoflush": session.autoflush,
                "dirty": len(session.dirty),
                "new": len(session.new),
                "deleted": len(session.deleted),
            }
        )
        async with self._probe_factory() as probe:
            try:
                await probe.execute(PROBE_INSERT, {"v": label})
                await probe.commit()
            except OperationalError as exc:  # 写锁被持有 ⇒ 契约被破坏
                self.errors.append(f"{label}: {exc.orig}")
                await probe.rollback()


class _ProbingAI:
    """模型替身：进入流式生成的那一刻打探针，然后吐一小段正文。"""

    def __init__(self, probe: _LongAwaitProbe, captured: dict):
        self._probe = probe
        self._captured = captured
        self.default_model = "stub-model"
        self.base_url = "http://stub.invalid"
        self.stream_calls = 0

    async def resolve_effective_window_tokens(self, model):
        return 200_000

    async def resolve_full_book_budget_chars(self, model):
        return 8_000

    async def generate_text_stream(self, **kwargs):
        self.stream_calls += 1
        await self._probe.checkpoint(
            "generate_text_stream", self._captured["session"]
        )
        yield "占位正文" * 20


def _capture_executor_session(monkeypatch) -> dict:
    """从生产代码自己创建的断点器上取到执行器会话（不入侵执行器实现）。"""
    captured: dict = {}
    original = chapters_api.ChapterCheckpointer

    class _RecordingCheckpointer(original):
        def __init__(self, db, chapter, **kwargs):
            captured.setdefault("session", db)
            super().__init__(db, chapter, **kwargs)

    monkeypatch.setattr(chapters_api, "ChapterCheckpointer", _RecordingCheckpointer)
    return captured


async def _seed(factory):
    async with factory() as session:
        session.add(Project(id="p-exec", user_id="u-exec", title="stub-project"))
        session.add(
            Chapter(
                id="c-exec-1",
                project_id="p-exec",
                chapter_number=1,
                title="stub-chapter",
                status="draft",
            )
        )
        session.add(
            BatchGenerationTask(
                id="b-exec",
                project_id="p-exec",
                user_id="u-exec",
                start_chapter_number=1,
                chapter_count=1,
                chapter_ids=["c-exec-1"],
                total_chapters=1,
                target_word_count=100,
                max_retries=1,
                enable_analysis=True,
                status="pending",
            )
        )
        await session.commit()


@pytest.mark.anyio
async def test_batch_executor_holds_no_write_lock_across_long_awaits(
    tmp_path, monkeypatch
):
    """两个真实长 await 边界都没有写锁、没有脏对象；style_check 必须落库。"""
    engine, probe_engine, factory, probe_factory = await _make_env(tmp_path)
    try:
        await _seed(factory)

        captured = _capture_executor_session(monkeypatch)
        probe = _LongAwaitProbe(probe_factory)
        ai = _ProbingAI(probe, captured)
        analysis_calls = []

        async def _probing_analyze(**kwargs):
            await probe.checkpoint("analyze_chapter_background", captured["session"])
            analysis_calls.append(kwargs["chapter_id"])
            return True

        async def _prerequisites_ok(db, chapter):
            return True, "", []

        async def _analysis_ready(db, chapter):
            return True, ""

        async def _fake_get_engine(user_id: str):
            return engine

        def _no_spawn(user_id, project_id, chapter_id):
            return None

        monkeypatch.setattr(app.database, "get_engine", _fake_get_engine)
        monkeypatch.setattr(
            chapters_api, "analyze_chapter_background", _probing_analyze
        )
        monkeypatch.setattr(
            chapters_api, "check_prerequisites", _prerequisites_ok
        )
        monkeypatch.setattr(
            chapters_api, "check_previous_analysis_ready", _analysis_ready
        )
        monkeypatch.setattr(
            chapters_api, "_spawn_character_profile_sync", _no_spawn
        )

        await chapters_api.execute_batch_generation_in_order(
            batch_id="b-exec",
            user_id="u-exec",
            ai_service=ai,
            enable_mcp=False,
        )

        # 两个边界都真的走过了（否则等于没测）；补写轮若出现会多打一次 stream 探针，
        # 那同样是长 await，不应让「边界覆盖」断言假红
        labels = [entry["label"] for entry in probe.entries]
        assert labels[0] == "generate_text_stream", labels
        assert labels.count("analyze_chapter_background") == 1, labels
        assert ai.stream_calls >= 1
        assert analysis_calls == ["c-exec-1"]

        # 契约 1：长 await 期间另一条连接能立刻写入
        assert probe.errors == [], "长 await 期间 SQLite 写锁被持有：" + "; ".join(
            probe.errors
        )

        # 契约 2：进入长 await 时会话不得带未提交变更
        assert probe.entries
        for entry in probe.entries:
            assert (entry["dirty"], entry["new"], entry["deleted"]) == (0, 0, 0), entry

        async with factory() as session:
            task = await session.get(BatchGenerationTask, "b-exec")
            chapter = await session.get(Chapter, "c-exec-1")

        # 批次正常跑完
        assert task.status == "completed"
        assert task.completed_chapters == 1
        assert (task.failed_chapters or []) == []
        assert chapter.content, "正文未落库"
        assert chapter.status == "completed"

        # 契约 3（L5095）：文笔自检结果必须在同步分析前的 refresh 之后仍落库
        assert task.style_check, "style_check 被 refresh(task) 覆盖丢失"
    finally:
        await engine.dispose()
        await probe_engine.dispose()
