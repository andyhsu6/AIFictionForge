"""拆书导入服务回归测试。

覆盖缺陷：
1. _build_fallback_outline_structure 对空正文章节（content='' 且 summary=None）
   执行 (None or None).strip() 抛 AttributeError: 'NoneType' object has no attribute 'strip'。
2. I1 回归：apply_import / apply_import_stream 的 try 守卫必须放行 ApiError
   （verify_project_access 抛 not_found.project_or_forbidden，404），
   不得落入 except Exception 包装成 HTTPException(500, "导入失败: ...")。
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.core.errors import ApiError
from app.schemas.book_import import BookImportApplyRequest, BookImportChapter, ProjectSuggestion
from app.services.book_import_service import BookImportService, _BookImportTask


def test_fallback_outline_structure_handles_empty_chapter():
    """空正文章节（content='' 且 summary=None）必须返回默认 summary，不抛异常。"""
    svc = BookImportService()
    chapter = BookImportChapter(title="末章", content="", chapter_number=1, summary=None)

    result = svc._build_fallback_outline_structure(chapter)

    assert isinstance(result, dict)
    assert result["summary"]  # 非空，应为默认文案
    assert result["summary"] == "本章围绕主要人物与核心冲突推进剧情。"


def test_fallback_outline_structure_handles_none_summary_with_content():
    """summary=None 但有正文时，summary 取正文前 120 字，不抛异常。"""
    svc = BookImportService()
    content = "这是有正文的章节内容，用于验证 summary 从正文生成。"
    chapter = BookImportChapter(title="有正文", content=content, chapter_number=1, summary=None)

    result = svc._build_fallback_outline_structure(chapter)

    assert isinstance(result, dict)
    assert result["summary"] == content


def _completed_task(task_id: str) -> _BookImportTask:
    """构造一个已完成解析、可进入 apply 阶段的内存任务。"""
    return _BookImportTask(
        task_id=task_id,
        user_id="user-1",
        filename="book.txt",
        project_id=None,
        create_new_project=True,
        import_mode="append",
        status="completed",
    )


def _apply_payload() -> BookImportApplyRequest:
    return BookImportApplyRequest(
        project_suggestion=ProjectSuggestion(title="守卫回归测试"),
        chapters=[],
    )


@pytest.mark.parametrize("method_name", ["apply_import", "apply_import_stream"])
def test_apply_guards_propagate_api_error_unwrapped(monkeypatch, method_name):
    """I1 回归：守卫不得把 ApiError 包装成 500 "导入失败"。

    try 块内 verify_project_access 现抛 ApiError("not_found.project_or_forbidden")（404）；
    守卫必须先 rollback 再原样放行（镜像 retry_failed_steps_stream 的形状），
    而不是落入 except Exception → HTTPException(500, "导入失败: [not_found. ...]")。
    """
    svc = BookImportService()
    task = _completed_task("t-guard-1")
    svc._tasks[task.task_id] = task

    async def _raise_access_api_error(*args, **kwargs):
        raise ApiError(code="not_found.project_or_forbidden")

    # 模拟 try 块内 _prepare_project → verify_project_access 抛 ApiError
    monkeypatch.setattr(svc, "_prepare_project", _raise_access_api_error)
    db = AsyncMock()

    kwargs = dict(task_id=task.task_id, user_id=task.user_id, payload=_apply_payload(), db=db)
    if method_name == "apply_import_stream":
        kwargs["progress_callback"] = None

    with pytest.raises(ApiError) as exc_info:
        asyncio.run(getattr(svc, method_name)(**kwargs))

    assert exc_info.value.code == "not_found.project_or_forbidden"
    assert exc_info.value.status == 404
    assert "导入失败" not in exc_info.value.detail
    assert "[not_found." not in exc_info.value.detail
    db.rollback.assert_awaited()  # 守卫先 rollback 再 raise

def _make_task(task_id: str, *, user_id: str = "u1", status: str = "completed", applied: bool = False, failed: bool = False, created_at=None):
    from datetime import datetime
    task = _BookImportTask(
        task_id=task_id,
        user_id=user_id,
        filename=f"{task_id}.txt",
        project_id=None,
        create_new_project=True,
        import_mode="new",
        status=status,
        applied=applied,
    )
    if failed:
        from app.services.book_import_service import _StepFailure
        task.failed_steps = [_StepFailure(step_name="characters", step_label="角色", error_message="boom")]
    if created_at is not None:
        task.created_at = created_at
    return task


def test_get_active_task_returns_latest_unapplied_task():
    """本地 taskId 丢失后，应能找回最近一个未应用的导入任务（issue #155）。"""
    from datetime import datetime, timedelta

    svc = BookImportService()
    now = datetime.utcnow()
    svc._tasks["old"] = _make_task("old", created_at=now - timedelta(hours=3))
    svc._tasks["new"] = _make_task("new", created_at=now)

    result = asyncio.run(svc.get_active_task(user_id="u1"))

    assert result["task_id"] == "new"
    assert result["filename"] == "new.txt"
    assert "preview" not in result  # 不得回传章节正文


def test_get_active_task_skips_applied_without_failures():
    """已成功应用的导入不再作为可恢复任务返回。"""
    svc = BookImportService()
    svc._tasks["done"] = _make_task("done", applied=True)

    assert asyncio.run(svc.get_active_task(user_id="u1")) is None


def test_get_active_task_keeps_applied_with_failed_steps():
    """已应用但仍有失败步骤的任务要保留，否则用户没有重试入口。"""
    svc = BookImportService()
    svc._tasks["partial"] = _make_task("partial", applied=True, failed=True)

    result = asyncio.run(svc.get_active_task(user_id="u1"))

    assert result["task_id"] == "partial"
    assert result["has_failed_steps"] is True


def test_get_active_task_ignores_other_users_and_terminal_states():
    svc = BookImportService()
    svc._tasks["other"] = _make_task("other", user_id="u2")
    svc._tasks["cancelled"] = _make_task("cancelled", status="cancelled")
    svc._tasks["failed"] = _make_task("failed", status="failed")

    assert asyncio.run(svc.get_active_task(user_id="u1")) is None

def _apply_with_generated_world(monkeypatch, generated_world: int, import_mode: str):
    """跑一遍非流式 apply_import，把成功路径上的重活全部替换成桩。"""
    import app.services.book_import_service as bis
    from types import SimpleNamespace

    svc = BookImportService()
    task = _completed_task(f"t-world-warning-{import_mode}")
    svc._tasks[task.task_id] = task
    project = SimpleNamespace(id="proj-world-warning", current_words=0, character_count=0)

    async def _prepare(*args, **kwargs):
        return project

    async def _outlines(*args, **kwargs):
        return {}

    async def _chapters(*args, **kwargs):
        return (0, 0)

    async def _generate_world(*args, **kwargs):
        return generated_world

    async def _generate_characters(*args, **kwargs):
        return 0

    async def _extract_relationships(*args, **kwargs):
        return {
            "extracted_relationships": 0,
            "created_types": 0,
            "created_characters": 0,
            "skipped_chapters": [],
        }

    async def _extract_style(*args, **kwargs):
        return {"skipped": True, "sample_chars": 0}

    monkeypatch.setattr(svc, "_prepare_project", _prepare)
    monkeypatch.setattr(svc, "_import_outlines", _outlines)
    monkeypatch.setattr(svc, "_import_chapters", _chapters)
    monkeypatch.setattr(svc, "_generate_world_building_from_project", _generate_world)
    monkeypatch.setattr(svc, "_generate_characters_and_organizations_from_project", _generate_characters)
    monkeypatch.setattr(svc, "_extract_relationships_from_chapters", _extract_relationships)
    monkeypatch.setattr(svc, "_extract_style_profile", _extract_style)
    monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *args, **kwargs: None)

    payload = BookImportApplyRequest(
        project_suggestion=ProjectSuggestion(title="占位导入项目"),
        chapters=[],
        import_mode=import_mode,
    )
    return asyncio.run(
        svc.apply_import(
            task_id=task.task_id,
            user_id=task.user_id,
            payload=payload,
            db=AsyncMock(),
        )
    )


def test_non_stream_import_warns_when_world_extraction_wrote_nothing(monkeypatch):
    """create/overwrite：世界抽取 0 字段必须显式告警，不能表现为成功。"""
    response = _apply_with_generated_world(monkeypatch, 0, "overwrite")
    assert [warning.code for warning in response.warnings] == [
        "import.warning.worldExtractionFailed"
    ]


def test_non_stream_append_zero_world_fields_does_not_warn(monkeypatch):
    """append：0 条新字段属正常（已有设定无需补写），不应误报。"""
    response = _apply_with_generated_world(monkeypatch, 0, "append")
    assert response.warnings == []


def _retry_fixture(monkeypatch, task_id: str, failed_steps: list[str]):
    import app.api.common as api_common
    import app.services.book_import_service as bis
    from types import SimpleNamespace
    from app.services.book_import_service import _StepFailure

    svc = BookImportService()
    task = _completed_task(task_id)
    task.imported_project_id = "p1"
    task.failed_steps = [
        _StepFailure(step_name=name, step_label=name, error_message="boom")
        for name in failed_steps
    ]
    svc._tasks[task.task_id] = task
    project = SimpleNamespace(
        id="p1",
        character_count=5,
        world_time_period="",
        world_location="",
        world_atmosphere="",
        world_rules="",
    )

    async def fake_verify(project_id, user_id, db):
        return project

    monkeypatch.setattr(api_common, "verify_project_access", fake_verify)
    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        bis,
        "_schedule_profile_sync",
        lambda user_id, project_id: scheduled.append((user_id, project_id)),
    )
    return svc, task, project, scheduled


def _recording_retry_callback(calls: list[dict]):
    async def cb(message, progress, status="processing", code=None, params=None):
        calls.append({
            "message": message,
            "progress": progress,
            "status": status,
            "code": code,
            "params": params,
        })
    return cb


def test_retry_partial_steps_preserves_unselected_failed_steps(monkeypatch):
    from unittest.mock import MagicMock

    svc, task, _project, _scheduled = _retry_fixture(
        monkeypatch, "t-retry-partial", ["world_building", "characters"]
    )

    async def fake_generate_world(**kwargs):
        return 1

    monkeypatch.setattr(svc, "_generate_world_building_from_project", fake_generate_world)
    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.return_value = exec_result

    calls: list[dict] = []
    result = asyncio.run(svc.retry_failed_steps_stream(
        task_id=task.task_id,
        user_id=task.user_id,
        steps_to_retry=["world_building"],
        db=db,
        progress_callback=_recording_retry_callback(calls),
        ai_service=None,
    ))

    assert [f.step_name for f in task.failed_steps] == ["characters"]
    assert [f["step_name"] for f in result["still_failed"]] == ["characters"]
    failure_calls = [c for c in calls if c["status"] == "step_failures"]
    assert len(failure_calls) == 1
    payload = __import__("json").loads(failure_calls[0]["message"])
    assert [f["step_name"] for f in payload["failed_steps"]] == ["characters"]
    assert "skipped_chapters" in payload


def test_retry_queries_chapters_ordered_by_chapter_number_and_passes_skipped(monkeypatch):
    from unittest.mock import MagicMock

    svc, task, _project, _scheduled = _retry_fixture(
        monkeypatch,
        "t-retry-ordered",
        ["world_building", "characters", "relationship_extraction", "style_profile"],
    )
    task.skipped_chapters = [
        {"chapter_number": 1, "reason": "content_filter", "scope": "characters"},
        {"chapter_number": 2, "reason": "content_filter", "scope": "relationships"},
    ]

    statements: list[str] = []

    async def fake_execute(stmt):
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        statements.append(compiled)
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        result.scalar_one_or_none.return_value = None
        return result

    db = AsyncMock()
    db.execute.side_effect = fake_execute

    async def fake_generate_world(**kwargs):
        return 1

    async def fake_generate_characters(**kwargs):
        kwargs["skipped_chapters"].append(
            {"chapter_number": 3, "reason": "content_filter", "scope": "characters"}
        )
        kwargs["profile_stats"]["profiles_still_thin_count"] = 2
        return 2

    async def fake_extract_relationships(**kwargs):
        return {
            "extracted_relationships": 1,
            "created_types": 0,
            "created_characters": 0,
            "skipped_chapters": [
                {"chapter_number": 4, "reason": "content_filter", "scope": "relationships"}
            ],
        }

    async def fake_extract_style_profile(**kwargs):
        return {
            "prompt_content": "占位画像",
            "description": "占位描述",
            "profile_data": {},
            "profile_version": 1,
            "anchor_ranges": [],
        }

    async def fake_upsert_style_profile(**kwargs):
        return None

    monkeypatch.setattr(svc, "_generate_world_building_from_project", fake_generate_world)
    monkeypatch.setattr(
        svc, "_generate_characters_and_organizations_from_project", fake_generate_characters
    )
    monkeypatch.setattr(svc, "_extract_relationships_from_chapters", fake_extract_relationships)
    monkeypatch.setattr(svc, "_extract_style_profile", fake_extract_style_profile)
    monkeypatch.setattr(svc, "_upsert_project_profile_style", fake_upsert_style_profile)

    result = asyncio.run(svc.retry_failed_steps_stream(
        task_id=task.task_id,
        user_id=task.user_id,
        steps_to_retry=[
            "world_building",
            "characters",
            "relationship_extraction",
            "style_profile",
        ],
        db=db,
        progress_callback=None,
        ai_service=None,
    ))

    chapter_selects = [
        s for s in statements if "FROM chapters" in s
    ]
    assert len(chapter_selects) == 3
    assert all("ORDER BY chapters.chapter_number" in s for s in chapter_selects)

    assert task.skipped_chapters == [
        {"chapter_number": 3, "reason": "content_filter", "scope": "characters"},
        {"chapter_number": 4, "reason": "content_filter", "scope": "relationships"},
    ]
    assert result["retry_results"]["profile_stats"] == {"profiles_still_thin_count": 2}


def test_retry_schedules_profile_sync_after_commit(monkeypatch):
    from unittest.mock import MagicMock

    events: list[str] = []
    svc, task, project, scheduled = _retry_fixture(
        monkeypatch, "t-retry-sync-ok", ["world_building"]
    )
    import app.services.book_import_service as bis

    def record_sync(user_id, project_id):
        events.append("sync")
        scheduled.append((user_id, project_id))

    monkeypatch.setattr(bis, "_schedule_profile_sync", record_sync)

    async def fake_generate_world(**kwargs):
        return 1

    monkeypatch.setattr(svc, "_generate_world_building_from_project", fake_generate_world)

    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.return_value = exec_result

    async def record_commit():
        events.append("commit")

    db.commit.side_effect = record_commit

    result = asyncio.run(svc.retry_failed_steps_stream(
        task_id=task.task_id,
        user_id=task.user_id,
        steps_to_retry=["world_building"],
        db=db,
        progress_callback=None,
        ai_service=None,
    ))

    assert result["success"] is True
    assert scheduled == [(task.user_id, project.id)]
    assert events == ["commit", "sync"]

    # 全部失败时不触发后台档案同步
    events.clear()
    scheduled.clear()
    svc2, task2, _project2, scheduled2 = _retry_fixture(
        monkeypatch, "t-retry-sync-fail", ["world_building"]
    )

    def record_sync_fail(user_id, project_id):
        events.append("sync")
        scheduled2.append((user_id, project_id))

    monkeypatch.setattr(bis, "_schedule_profile_sync", record_sync_fail)

    async def fake_generate_world_fail(**kwargs):
        raise RuntimeError("占位失败")

    monkeypatch.setattr(svc2, "_generate_world_building_from_project", fake_generate_world_fail)
    db2 = AsyncMock()
    db2.execute.return_value = exec_result

    async def record_commit_fail():
        events.append("commit")

    db2.commit.side_effect = record_commit_fail

    result2 = asyncio.run(svc2.retry_failed_steps_stream(
        task_id=task2.task_id,
        user_id=task2.user_id,
        steps_to_retry=["world_building"],
        db=db2,
        progress_callback=None,
        ai_service=None,
    ))

    assert result2["success"] is True
    assert [f["step_name"] for f in result2["still_failed"]] == ["world_building"]
    assert scheduled2 == []
    assert events == ["commit"]


def test_import_duplicate_chapter_titles_bind_one_to_one_outlines(tmp_path):
    """同名章节必须按序号 1 对 1 绑大纲，同时兼容旧 mock 的标题键 dict。"""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.database import Base
    from app.models.chapter import Chapter
    from app.models.outline import Outline
    from app.schemas.book_import import BookImportOutline

    async def run():
        db_path = tmp_path / "duplicate-outlines.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            Session = async_sessionmaker(bind=engine, expire_on_commit=False)
            svc = BookImportService()
            async with Session() as db:
                outlines_payload = [
                    BookImportOutline(title="番外", content=f"大纲{i}", order_index=i)
                    for i in (1, 2, 3)
                ]
                outline_map = await svc._import_outlines(
                    db=db,
                    project_id="proj-dup",
                    outlines=outlines_payload,
                    import_mode="append",
                )
                chapters_payload = [
                    BookImportChapter(
                        title="番外", content=f"正文{i}", chapter_number=i, outline_title="番外"
                    )
                    for i in (1, 2, 3)
                ]
                await svc._import_chapters(
                    db=db,
                    project_id="proj-dup",
                    chapters=chapters_payload,
                    outline_id_map=outline_map,
                    import_mode="append",
                )
                await db.commit()

                chapters = (
                    await db.execute(
                        select(Chapter)
                        .where(Chapter.project_id == "proj-dup")
                        .order_by(Chapter.chapter_number)
                    )
                ).scalars().all()
                outlines = (
                    await db.execute(
                        select(Outline)
                        .where(Outline.project_id == "proj-dup")
                        .order_by(Outline.order_index)
                    )
                ).scalars().all()
                assert len(chapters) == 3
                assert len(outlines) == 3
                assert len({c.outline_id for c in chapters}) == 3
                assert [c.outline_id for c in chapters] == [o.id for o in outlines]

                # 旧 mock 形态（仅标题键）仍需回退命中
                await svc._import_chapters(
                    db=db,
                    project_id="proj-legacy",
                    chapters=[
                        BookImportChapter(
                            title="番外", content="正文", chapter_number=1, outline_title="番外"
                        )
                    ],
                    outline_id_map={"番外": "oid-legacy"},
                    import_mode="append",
                )
                await db.commit()
                legacy = (
                    await db.execute(
                        select(Chapter).where(Chapter.project_id == "proj-legacy")
                    )
                ).scalars().one()
                assert legacy.outline_id == "oid-legacy"
        finally:
            await engine.dispose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Task 6: 分段短事务、锁边界、独立会话与预览释放
# ---------------------------------------------------------------------------


def _import_payload(*, import_mode: str = "overwrite"):
    from app.schemas.book_import import BookImportOutline

    return BookImportApplyRequest(
        project_suggestion=ProjectSuggestion(title="占位导入项目", target_words=100000),
        chapters=[
            BookImportChapter(title="第1章 开端", content="占位正文一", chapter_number=1, outline_title="第1章 开端"),
            BookImportChapter(title="第2章 续章", content="占位正文二", chapter_number=2, outline_title="第2章 续章"),
        ],
        outlines=[
            BookImportOutline(title="第1章 开端", content="占位大纲一", order_index=1),
            BookImportOutline(title="第2章 续章", content="占位大纲二", order_index=2),
        ],
        import_mode=import_mode,
    )


async def _make_import_env(tmp_path, name: str):
    import sqlite3

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.database import Base

    db_path = tmp_path / f"{name}.db"
    with sqlite3.connect(db_path) as warmup:
        warmup.execute("PRAGMA journal_mode=WAL")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    probe_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 0.05}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE TABLE probe_marker (id INTEGER PRIMARY KEY, v TEXT)"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    probe_factory = async_sessionmaker(bind=probe_engine, expire_on_commit=False)
    return engine, probe_engine, factory, probe_factory


def test_apply_import_stream_commits_phase_a_before_ai_steps(tmp_path, monkeypatch):
    """阶段 A 必须在 AI 步骤前提交：探针连接可见完整项目/章节/大纲且可立即写入。"""
    import sqlite3

    from sqlalchemy import select, text

    from app.models.chapter import Chapter
    from app.models.outline import Outline
    from app.models.project import Project
    from app.services import book_import_service as bis

    async def run():
        engine, probe_engine, _factory, probe_factory = await _make_import_env(tmp_path, "phase-a")
        monkeypatch.setattr(bis, "get_engine", AsyncMock(return_value=engine))
        monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *a, **kw: None)

        svc = BookImportService()
        task = _completed_task("t-phase-a")
        svc._tasks[task.task_id] = task
        observed: dict = {}

        async def fake_world(**kwargs):
            async with probe_factory() as probe:
                await probe.execute(text("INSERT INTO probe_marker (v) VALUES ('ai-step')"))
                await probe.commit()
                project = (await probe.execute(select(Project))).scalars().one()
                chapters = (await probe.execute(select(Chapter))).scalars().all()
                outlines = (await probe.execute(select(Outline))).scalars().all()
                observed["project_status"] = project.status
                observed["wizard_status"] = project.wizard_status
                observed["wizard_step"] = project.wizard_step
                observed["chapters"] = len(chapters)
                observed["outlines"] = len(outlines)
                observed["project_id"] = project.id
            return 1

        async def fake_characters(**kwargs):
            return 0

        async def fake_relationships(**kwargs):
            return {
                "extracted_relationships": 0,
                "created_types": 0,
                "created_characters": 0,
                "skipped_chapters": [],
            }

        async def fake_style(**kwargs):
            return {"skipped": True, "sample_chars": 0}

        monkeypatch.setattr(svc, "_generate_world_building_from_project", fake_world)
        monkeypatch.setattr(svc, "_generate_characters_and_organizations_from_project", fake_characters)
        monkeypatch.setattr(svc, "_extract_relationships_from_chapters", fake_relationships)
        monkeypatch.setattr(svc, "_extract_style_profile", fake_style)

        result = await svc.apply_import_stream(
            task_id=task.task_id,
            user_id=task.user_id,
            payload=_import_payload(),
            db=None,
            progress_callback=None,
            ai_service=None,
        )

        assert result.success is True
        assert observed == {
            "project_status": "writing",
            "wizard_status": "completed",
            "wizard_step": 3,
            "chapters": 2,
            "outlines": 2,
            "project_id": observed["project_id"],
        }
        assert task.imported_project_id == observed["project_id"]
        assert task.applied is True
        await engine.dispose()
        await probe_engine.dispose()

    asyncio.run(run())


def test_apply_import_stream_phase_b_crash_preserves_phase_a_data(tmp_path, monkeypatch):
    """阶段 B 未捕获异常/取消不得回滚阶段 A 已提交项目与章节。"""
    from sqlalchemy import func, select

    from app.models.chapter import Chapter
    from app.models.outline import Outline
    from app.models.project import Project
    from app.services import book_import_service as bis

    async def run():
        engine, probe_engine, factory, _probe_factory = await _make_import_env(tmp_path, "phase-b")
        monkeypatch.setattr(bis, "get_engine", AsyncMock(return_value=engine))
        monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *a, **kw: None)

        svc = BookImportService()
        task = _completed_task("t-phase-b")
        svc._tasks[task.task_id] = task

        async def fake_world(**kwargs):
            return 1

        async def crash_characters(**kwargs):
            raise asyncio.CancelledError("占位取消")

        monkeypatch.setattr(svc, "_generate_world_building_from_project", fake_world)
        monkeypatch.setattr(svc, "_generate_characters_and_organizations_from_project", crash_characters)

        with pytest.raises(asyncio.CancelledError):
            await svc.apply_import_stream(
                task_id=task.task_id,
                user_id=task.user_id,
                payload=_import_payload(),
                db=None,
                progress_callback=None,
                ai_service=None,
            )

        async with factory() as db:
            project = (await db.execute(select(Project))).scalars().one()
            assert project.wizard_status == "completed"
            assert project.status == "writing"
            chapters = (await db.execute(select(func.count(Chapter.id)))).scalar_one()
            outlines = (await db.execute(select(func.count(Outline.id)))).scalar_one()
            assert chapters == 2
            assert outlines == 2
        assert task.applied is True
        await engine.dispose()
        await probe_engine.dispose()

    asyncio.run(run())


def test_apply_import_stream_clears_preview_after_completion(monkeypatch):
    """终态清空 preview；阶段 A 失败时保留 preview 供重试。"""
    from types import SimpleNamespace

    from app.services import book_import_service as bis

    monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *a, **kw: None)

    async def fake_prepare(**kwargs):
        return SimpleNamespace(id="p-preview", character_count=5, current_words=0)

    async def fake_outlines(**kwargs):
        return {}

    async def fake_chapters(**kwargs):
        return (0, 0)

    async def fake_world(**kwargs):
        return 1

    async def fake_characters(**kwargs):
        return 0

    async def fake_relationships(**kwargs):
        return {
            "extracted_relationships": 0,
            "created_types": 0,
            "created_characters": 0,
            "skipped_chapters": [],
        }

    async def fake_style(**kwargs):
        return {"skipped": True, "sample_chars": 0}

    svc = BookImportService()
    task = _completed_task("t-preview-clear")
    task.preview = SimpleNamespace(warnings=[])
    svc._tasks[task.task_id] = task
    for name, fn in (
        ("_prepare_project", fake_prepare),
        ("_import_outlines", fake_outlines),
        ("_import_chapters", fake_chapters),
        ("_generate_world_building_from_project", fake_world),
        ("_generate_characters_and_organizations_from_project", fake_characters),
        ("_extract_relationships_from_chapters", fake_relationships),
        ("_extract_style_profile", fake_style),
    ):
        monkeypatch.setattr(svc, name, fn)

    asyncio.run(svc.apply_import_stream(
        task_id=task.task_id,
        user_id=task.user_id,
        payload=_import_payload(),
        db=AsyncMock(),
        progress_callback=None,
        ai_service=None,
    ))
    assert task.preview is None

    # 阶段 A 失败：preview 必须保留
    svc2 = BookImportService()
    task2 = _completed_task("t-preview-keep")
    task2.preview = SimpleNamespace(warnings=[])
    svc2._tasks[task2.task_id] = task2

    async def failing_prepare(**kwargs):
        raise ApiError(code="validation.import_target_project_missing")

    monkeypatch.setattr(svc2, "_prepare_project", failing_prepare)
    with pytest.raises(ApiError):
        asyncio.run(svc2.apply_import_stream(
            task_id=task2.task_id,
            user_id=task2.user_id,
            payload=_import_payload(),
            db=AsyncMock(),
            progress_callback=None,
            ai_service=None,
        ))
    assert task2.preview is not None


def test_apply_import_non_streaming_delegates_to_stream_core(monkeypatch):
    """非流式 apply_import 委托流式核心：含关系/文笔与角色下限 5，并保留世界抽取告警。"""
    from types import SimpleNamespace

    from app.services import book_import_service as bis

    monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *a, **kw: None)
    svc = BookImportService()
    task = _completed_task("t-delegate")
    svc._tasks[task.task_id] = task
    project = SimpleNamespace(id="p-delegate", current_words=0, character_count=0)
    calls: list[tuple[str, dict]] = []

    def record(name, ret):
        async def inner(*args, **kwargs):
            calls.append((name, kwargs))
            return ret
        return inner

    monkeypatch.setattr(svc, "_prepare_project", record("prepare", project))
    monkeypatch.setattr(svc, "_import_outlines", record("outlines", {}))
    monkeypatch.setattr(svc, "_import_chapters", record("chapters", (0, 0)))
    monkeypatch.setattr(svc, "_generate_world_building_from_project", record("world", 0))
    monkeypatch.setattr(
        svc, "_generate_characters_and_organizations_from_project", record("characters", 2)
    )
    monkeypatch.setattr(
        svc,
        "_extract_relationships_from_chapters",
        record(
            "relationships",
            {
                "extracted_relationships": 1,
                "created_types": 0,
                "created_characters": 0,
                "skipped_chapters": [],
            },
        ),
    )
    monkeypatch.setattr(svc, "_extract_style_profile", record("style", {"skipped": True}))

    response = asyncio.run(svc.apply_import(
        task_id=task.task_id,
        user_id=task.user_id,
        payload=_import_payload(import_mode="overwrite"),
        db=AsyncMock(),
    ))

    names = [name for name, _ in calls]
    assert names == ["prepare", "outlines", "chapters", "world", "characters", "relationships", "style"]
    char_call = next(kwargs for name, kwargs in calls if name == "characters")
    assert char_call["count"] >= 5
    assert [w.code for w in response.warnings] == ["import.warning.worldExtractionFailed"]


def test_relationship_extraction_holds_no_write_lock_across_batches(tmp_path, monkeypatch):
    """关系抽取先锁外 Map 后锁内 Reduce：批次 LLM 期间探针可写，Reduce 全程持锁。"""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from sqlalchemy import select, text

    from app.database import Base
    from app.models.character import Character
    from app.models.project import Project
    from app.services import book_import_service as bis
    from app.services.prompt_service import PromptService

    async def run():
        engine, probe_engine, factory, probe_factory = await _make_import_env(tmp_path, "rel-lock")
        project_id = "proj-rel-lock"
        user_id = "u-rel-lock"
        async with factory() as seed_db:
            seed_db.add(Project(id=project_id, user_id=user_id, title="占位项目", genre="通用"))
            seed_db.add(Character(id="ch-a", project_id=project_id, name="占位甲", role_type="supporting"))
            seed_db.add(Character(id="ch-b", project_id=project_id, name="占位乙", role_type="supporting"))
            await seed_db.commit()

        monkeypatch.setattr(bis, "get_engine", AsyncMock(return_value=engine))

        async def fake_get_template(name, user_id=None, db=None):
            return "占位模板 {title}|{genre}|{known_characters}|{chapters_text}|{content_language}"

        async def fake_generation_language(db, user_id, content_language=None):
            return "zh"

        monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
        monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

        lock_state = {"inside": False}
        real_lock = bis.db_write_lock

        @asynccontextmanager
        async def tracking_lock(uid):
            async with real_lock(uid):
                lock_state["inside"] = True
                try:
                    yield
                finally:
                    lock_state["inside"] = False

        monkeypatch.setattr(bis, "db_write_lock", tracking_lock)
        reduce_lock_checks: list[bool] = []
        probe_errors: list[str] = []
        batch_probe_writes: list[bool] = []

        async def tracked_resolve(*args, **kwargs):
            reduce_lock_checks.append(lock_state["inside"])
            return []

        monkeypatch.setattr(bis, "resolve_relationship_type_ids", tracked_resolve)

        svc = BookImportService()
        chapters = [
            BookImportChapter(title=f"第{i}章", content=f"占位甲与占位乙第{i}章互动。", chapter_number=i)
            for i in range(1, 7)
        ]

        async def fake_extract_batch(*, batch, skipped, **kwargs):
            assert lock_state["inside"] is False, "Map 批次 LLM 阶段不得持有写锁"
            async with probe_factory() as probe:
                try:
                    await probe.execute(text("INSERT INTO probe_marker (v) VALUES ('map')"))
                    await probe.commit()
                    batch_probe_writes.append(True)
                except Exception as exc:  # pragma: no cover - 失败时记录给断言
                    probe_errors.append(str(exc))
            return [
                {
                    "character_a": "占位甲",
                    "character_b": "占位乙",
                    "relationship_types": ["盟友"],
                    "description": "占位关系",
                }
            ]

        async def fake_build_ai(**kwargs):
            return SimpleNamespace(default_model="stub")

        monkeypatch.setattr(svc, "_extract_relationship_batch", fake_extract_batch)
        monkeypatch.setattr(svc, "_build_user_ai_service", fake_build_ai)

        async with factory() as session:
            project = await session.get(Project, project_id)
            result = await svc._extract_relationships_from_chapters(
                db=session,
                user_id=user_id,
                project=project,
                chapters=chapters,
                ai_service=None,
                content_language="zh",
                isolate_batch_sessions=True,
                use_write_lock=True,
            )

        assert probe_errors == []
        assert batch_probe_writes == [True, True]  # 6 章 → 2 批
        assert reduce_lock_checks and all(reduce_lock_checks), reduce_lock_checks
        assert result["extracted_relationships"] == 2
        async with factory() as check_db:
            rel_rows = (
                await check_db.execute(
                    select(bis.CharacterRelationship).where(
                        bis.CharacterRelationship.project_id == project_id
                    )
                )
            ).scalars().all()
            assert len(rel_rows) == 1
        await engine.dispose()
        await probe_engine.dispose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Task 7: 反向大纲单批降级、取消检查与告警
# ---------------------------------------------------------------------------


def _reverse_outline_stub_env(monkeypatch, svc, handler):
    import app.services.book_import_service as bis
    from app.services.prompt_service import PromptService
    from sqlalchemy.ext.asyncio import create_async_engine

    async def fake_get_engine(user_id):
        return fake_get_engine.engine

    fake_get_engine.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(bis, "get_engine", fake_get_engine)

    async def fake_get_template(name, user_id=None, db=None):
        return "占位大纲模板 {start_chapter}-{end_chapter}"

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    class _FakeAI:
        default_model = "stub-model"

        def __init__(self):
            self.calls: list[str] = []

        async def call_with_json_retry(self, *, prompt, **kwargs):
            self.calls.append(prompt)
            return handler(prompt, kwargs, self.calls)

    fake_ai = _FakeAI()

    async def fake_build_ai(**kwargs):
        return fake_ai

    monkeypatch.setattr(svc, "_build_user_ai_service", fake_build_ai)
    return fake_ai, fake_get_engine.engine


def test_reverse_outlines_single_batch_failure_preserves_other_ai_batches(monkeypatch):
    from app.services.book_import_service import BookImportWarning

    svc = BookImportService()
    task = _completed_task("t-reverse-degrade")
    task.extract_mode = "full"
    chapters = [
        BookImportChapter(title=f"第{i}章", content=f"占位正文{i}", chapter_number=i)
        for i in range(1, 11)
    ]

    def handler(prompt, kwargs, calls):
        if "6-10" in prompt:
            raise RuntimeError("占位批次失败")
        return [{"summary": f"AI大纲第{n}章"} for n in range(1, 6)]

    fake_ai, engine = _reverse_outline_stub_env(monkeypatch, svc, handler)

    async def run():
        try:
            warnings: list[BookImportWarning] = []
            outlines = await svc._generate_reverse_outlines(
                user_id=task.user_id,
                suggestion=ProjectSuggestion(title="占位项目", genre="通用"),
                chapters=chapters,
                task=task,
                warnings=warnings,
            )
            return outlines, warnings
        finally:
            await engine.dispose()

    outlines, warnings = asyncio.run(run())

    assert len(outlines) == 10
    assert all("AI大纲第" in outline.content for outline in outlines[:5])
    assert all("AI大纲第" not in outline.content for outline in outlines[5:])
    assert task.degraded_outline_batches == 1
    fallback_warnings = [
        w for w in warnings if w.code == "import.warning.reverseOutlineBatchFallback"
    ]
    assert len(fallback_warnings) == 1
    assert fallback_warnings[0].params == {"degraded": 1, "total": 2}
    assert fallback_warnings[0].level == "warning"


def test_reverse_outlines_stops_immediately_when_task_cancelled(monkeypatch):
    monkeypatch.setenv("BOOK_IMPORT_LLM_MAX_CONCURRENCY", "1")
    svc = BookImportService()
    task = _completed_task("t-reverse-cancel")
    task.extract_mode = "full"
    chapters = [
        BookImportChapter(title=f"第{i}章", content=f"占位正文{i}", chapter_number=i)
        for i in range(1, 21)
    ]

    def handler(prompt, kwargs, calls):
        task.cancelled = True
        return [{"summary": f"AI大纲第{len(calls)}批"} for _ in range(5)]

    fake_ai, engine = _reverse_outline_stub_env(monkeypatch, svc, handler)

    async def run():
        try:
            with pytest.raises(asyncio.CancelledError):
                await svc._generate_reverse_outlines(
                    user_id=task.user_id,
                    suggestion=ProjectSuggestion(title="占位项目", genre="通用"),
                    chapters=chapters,
                    task=task,
                )
        finally:
            await engine.dispose()

    asyncio.run(run())
    assert len(fake_ai.calls) == 1


# ---------------------------------------------------------------------------
# Task 8: 并发 Map-Reduce、文笔画像并行与统一 reasoning_effort=low
# ---------------------------------------------------------------------------


def test_relationship_extraction_concurrent_map_preserves_deterministic_reduce_order(
    tmp_path, monkeypatch
):
    """关系抽取并发 Map 乱序返回时，Reduce 仍按原始批次顺序确定性落库。"""
    import time
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.models.character import Character
    from app.models.project import Project
    from app.services import book_import_service as bis
    from app.services.prompt_service import PromptService

    async def run():
        engine, probe_engine, factory, _probe_factory = await _make_import_env(
            tmp_path, "rel-concurrent-map"
        )
        user_id = "u-rel-map"
        project_id = "proj-rel-map"
        async with factory() as seed_db:
            seed_db.add(Project(id=project_id, user_id=user_id, title="占位项目", genre="通用"))
            seed_db.add(Character(id="ch-a", project_id=project_id, name="占位甲", role_type="supporting"))
            seed_db.add(Character(id="ch-b", project_id=project_id, name="占位乙", role_type="supporting"))
            await seed_db.commit()

        monkeypatch.setattr(bis, "get_engine", AsyncMock(return_value=engine))
        monkeypatch.delenv("BOOK_IMPORT_LLM_MAX_CONCURRENCY", raising=False)

        async def fake_get_template(name, user_id=None, db=None):
            return "占位模板 {title}|{genre}|{known_characters}|{chapters_text}|{content_language}"

        async def fake_generation_language(db, user_id, content_language=None):
            return "zh"

        monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
        monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

        svc = BookImportService()

        async def fake_build_ai(**kwargs):
            return SimpleNamespace(default_model="stub")

        timings: dict[int, dict[str, float]] = {}

        async def fake_extract_batch(*, batch, skipped, **kwargs):
            first_no = batch[0].chapter_number
            t0 = time.perf_counter()
            if first_no == 1:
                await asyncio.sleep(0.08)
                items = [
                    {
                        "character_a": "占位新甲",
                        "character_b": "占位乙",
                        "relationship_types": ["盟友"],
                        "description": "第一批关系一",
                        "chapter_number": 1,
                    },
                    {
                        "character_a": "占位甲",
                        "character_b": "占位新乙",
                        "relationship_types": ["师徒"],
                        "description": "第一批关系二",
                        "chapter_number": 1,
                    },
                ]
            else:
                items = [
                    {
                        "character_a": "占位新甲",
                        "character_b": "占位乙",
                        "relationship_types": ["对手"],
                        "description": "第二批关系一",
                        "chapter_number": 6,
                    },
                    {
                        "character_a": "占位甲",
                        "character_b": "占位新乙",
                        "relationship_types": ["盟友"],
                        "description": "第二批关系二",
                        "chapter_number": 6,
                    },
                ]
            timings[first_no] = {"start": t0, "end": time.perf_counter()}
            return items

        monkeypatch.setattr(svc, "_extract_relationship_batch", fake_extract_batch)
        monkeypatch.setattr(svc, "_build_user_ai_service", fake_build_ai)

        chapters = [
            BookImportChapter(
                title=f"第{i}章",
                content=f"占位甲、占位乙、占位新甲与占位新乙在第{i}章互动。",
                chapter_number=i,
            )
            for i in range(1, 11)
        ]

        async with factory() as session:
            project = await session.get(Project, project_id)
            result = await svc._extract_relationships_from_chapters(
                db=session,
                user_id=user_id,
                project=project,
                chapters=chapters,
                ai_service=None,
                content_language="zh",
                isolate_batch_sessions=True,
                use_write_lock=True,
            )

        # 2 批并发且乱序返回：第 2 批先启动并先结束
        assert set(timings) == {1, 6}
        assert timings[6]["start"] < timings[1]["end"]
        assert timings[6]["end"] < timings[1]["end"]

        assert result["created_characters"] == 2
        assert result["extracted_relationships"] == 4

        async with factory() as check_db:
            chars = (
                await check_db.execute(
                    select(Character).where(Character.project_id == project_id)
                )
            ).scalars().all()
            assert sorted(c.name for c in chars) == ["占位乙", "占位新乙", "占位新甲", "占位甲"]

            rels = (
                await check_db.execute(
                    select(bis.CharacterRelationship).where(
                        bis.CharacterRelationship.project_id == project_id
                    )
                )
            ).scalars().all()
            assert len(rels) == 2
            by_pair: dict[frozenset, object] = {}
            char_name_by_id = {c.id: c.name for c in chars}
            for rel in rels:
                by_pair[
                    frozenset({char_name_by_id[rel.character_from_id], char_name_by_id[rel.character_to_id]})
                ] = rel

            rel1 = by_pair[frozenset({"占位新甲", "占位乙"})]
            assert rel1.description.index("第一批关系一") < rel1.description.index("第二批关系一")
            rel2 = by_pair[frozenset({"占位甲", "占位新乙"})]
            assert rel2.description.index("第一批关系二") < rel2.description.index("第二批关系二")

        await engine.dispose()
        await probe_engine.dispose()

    asyncio.run(run())


def test_reverse_outlines_concurrent_cancellation_stops_remaining_batches(monkeypatch):
    """并发 2 时取消任务后，后续批次不得再发起 LLM 调用且无残留协程。"""
    import asyncio as _asyncio
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.services import book_import_service as bis
    from app.services.prompt_service import PromptService

    monkeypatch.delenv("BOOK_IMPORT_LLM_MAX_CONCURRENCY", raising=False)
    svc = BookImportService()
    task = _completed_task("t-reverse-concurrent-cancel")
    task.extract_mode = "full"
    chapters = [
        BookImportChapter(title=f"第{i}章", content=f"占位正文{i}", chapter_number=i)
        for i in range(1, 21)
    ]

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def fake_get_engine(user_id):
        return engine

    async def fake_get_template(name, user_id=None, db=None):
        return "占位大纲模板 {start_chapter}-{end_chapter}"

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(bis, "get_engine", fake_get_engine)
    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    calls: list[str] = []
    state = {"active": 0, "completed": 0}

    class _FakeAI:
        default_model = "stub-model"

        async def call_with_json_retry(self, *, prompt, **kwargs):
            calls.append(prompt)
            state["active"] += 1
            try:
                await _asyncio.sleep(0.02)
                state["completed"] += 1
                if state["completed"] == 1:
                    task.cancelled = True
                return [{"summary": "占位大纲"} for _ in range(5)]
            finally:
                state["active"] -= 1

    async def fake_build_ai(**kwargs):
        return _FakeAI()

    monkeypatch.setattr(svc, "_build_user_ai_service", fake_build_ai)

    async def run():
        try:
            with pytest.raises(_asyncio.CancelledError):
                await svc._generate_reverse_outlines(
                    user_id=task.user_id,
                    suggestion=ProjectSuggestion(title="占位项目", genre="通用"),
                    chapters=chapters,
                    task=task,
                )
        finally:
            await engine.dispose()

    asyncio.run(run())

    assert 1 <= len(calls) <= 2
    assert state["active"] == 0


def test_style_profile_runs_in_parallel_with_world_and_characters(tmp_path, monkeypatch):
    """db=None 时文笔画像后台并行抽取，汇合后锁内落盘且进度码单调。"""
    import time

    from app.models.project import Project
    from app.services import book_import_service as bis

    async def run():
        engine, probe_engine, factory, _probe_factory = await _make_import_env(
            tmp_path, "style-parallel"
        )
        monkeypatch.setattr(bis, "get_engine", AsyncMock(return_value=engine))
        monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *a, **kw: None)

        svc = BookImportService()
        task = _completed_task("t-style-parallel")
        svc._tasks[task.task_id] = task

        world_started = asyncio.Event()
        timings: dict[str, float] = {}

        async def fake_world(**kwargs):
            timings["world_start"] = time.perf_counter()
            world_started.set()
            await asyncio.sleep(0.15)
            timings["world_end"] = time.perf_counter()
            return 1

        async def fake_characters(**kwargs):
            return 0

        async def fake_relationships(**kwargs):
            return {
                "extracted_relationships": 0,
                "created_types": 0,
                "created_characters": 0,
                "skipped_chapters": [],
            }

        async def fake_style(**kwargs):
            timings["style_start"] = time.perf_counter()
            await asyncio.wait_for(world_started.wait(), timeout=1.0)
            await asyncio.sleep(0.02)
            timings["style_end"] = time.perf_counter()
            return {
                "skipped": False,
                "prompt_content": "占位文笔画像",
                "description": "占位描述",
                "degraded": False,
                "confidence": 0.8,
                "profile_data": {"metrics": {}},
                "profile_version": 1,
                "anchor_ranges": [],
            }

        monkeypatch.setattr(svc, "_generate_world_building_from_project", fake_world)
        monkeypatch.setattr(svc, "_generate_characters_and_organizations_from_project", fake_characters)
        monkeypatch.setattr(svc, "_extract_relationships_from_chapters", fake_relationships)
        monkeypatch.setattr(svc, "_extract_style_profile", fake_style)

        calls: list[dict] = []
        result = await svc.apply_import_stream(
            task_id=task.task_id,
            user_id=task.user_id,
            payload=_import_payload(import_mode="overwrite"),
            db=None,
            progress_callback=_recording_retry_callback(calls),
            ai_service=None,
        )

        assert result.success is True
        # 文笔画像必须在世界观步骤尚未结束时已经启动（并发重叠区间）
        assert timings["world_start"] <= timings["style_start"] < timings["world_end"]

        coded = [c for c in calls if c["code"]]
        codes = [c["code"] for c in coded]
        assert "import.progress.styleProfileDone" in codes
        assert codes.index("import.progress.extractingStyleProfile") > codes.index(
            "import.progress.relationshipsDone"
        )
        assert codes[-1] == "import.progress.savedDb"
        progress_values = [c["progress"] for c in coded]
        assert progress_values == sorted(progress_values)

        async with factory() as check_db:
            from sqlalchemy import select as sa_select
            rows = (await check_db.execute(sa_select(Project))).scalars().all()
            assert len(rows) == 1
            assert rows[0].title

        await engine.dispose()
        await probe_engine.dispose()

    asyncio.run(run())


def test_structured_import_extractors_pass_low_reasoning_effort(tmp_path, monkeypatch):
    """反向项目信息、反向大纲、角色生成、关系抽取均显式传 reasoning_effort='low'。"""
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.database import Base
    from app.models.project import Project
    from app.services import book_import_service as bis
    from app.services.prompt_service import PromptService

    class _RecordingAI:
        default_model = "stub-model"

        def __init__(self, response):
            self.response = response
            self.calls: list[dict] = []

        async def call_with_json_retry(self, *, prompt, **kwargs):
            self.calls.append(kwargs)
            return self.response

    async def fake_get_template(name, user_id=None, db=None):
        return "占位模板"

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    async def run():
        mem_engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        async def fake_get_engine(user_id):
            return mem_engine

        monkeypatch.setattr(bis, "get_engine", fake_get_engine)

        svc = BookImportService()
        chapters = [
            BookImportChapter(title=f"第{i}章", content=f"占位正文{i}", chapter_number=i)
            for i in range(1, 4)
        ]

        # 1) 反向项目信息
        suggestion_ai = _RecordingAI(
            {
                "description": "占位简介",
                "theme": "占位主题",
                "genre": "通用",
                "narrative_perspective": "第三人称",
                "target_words": 100000,
            }
        )

        async def fake_build_ai(**kwargs):
            return suggestion_ai

        monkeypatch.setattr(svc, "_build_user_ai_service", fake_build_ai)
        await svc._generate_reverse_project_suggestion(
            user_id="user-low",
            suggestion=ProjectSuggestion(title="占位项目"),
            chapters=chapters,
            task=None,
        )
        assert suggestion_ai.calls
        assert suggestion_ai.calls[0].get("reasoning_effort") == "low"

        # 2) 反向大纲（并发 Map 每批一致）
        outline_ai = _RecordingAI([{"summary": "占位大纲"}])
        monkeypatch.setattr(svc, "_build_user_ai_service", AsyncMock(return_value=outline_ai))
        await svc._generate_reverse_outlines(
            user_id="user-low",
            suggestion=ProjectSuggestion(title="占位项目", genre="通用"),
            chapters=chapters,
            task=None,
        )
        assert outline_ai.calls
        assert all(call.get("reasoning_effort") == "low" for call in outline_ai.calls)
        await mem_engine.dispose()

        # 3) 角色生成主批次
        db_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'char-low.db'}")
        try:
            async with db_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            Session = async_sessionmaker(bind=db_engine, expire_on_commit=False)
            async with Session() as db:
                project = Project(
                    id="proj-char-low",
                    user_id="user-low",
                    title="占位项目",
                    genre="通用",
                )
                db.add(project)
                await db.commit()

                char_ai = _RecordingAI([])
                created = await svc._generate_characters_and_organizations_from_project(
                    db=db,
                    user_id="user-low",
                    project=project,
                    count=5,
                    ai_service=char_ai,
                    progress_callback=None,
                    progress_range=(0, 100),
                    content_language="zh",
                )
                assert created == 0
                assert char_ai.calls
                assert char_ai.calls[0].get("reasoning_effort") == "low"
        finally:
            await db_engine.dispose()

        # 4) 关系抽取批次
        rel_ai = _RecordingAI([])
        await svc._extract_relationship_batch(
            batch=[SimpleNamespace(chapter_number=1, title="第1章", content="占位正文")],
            template="占位模板",
            project=SimpleNamespace(title="占位项目", genre="通用"),
            ai_service=rel_ai,
            generation_language="zh",
            skipped=[],
        )
        assert rel_ai.calls
        assert rel_ai.calls[0].get("reasoning_effort") == "low"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Task 10: failed_steps 持久化、项目级恢复与内存任务 TTL 清理
# ---------------------------------------------------------------------------


def test_failed_steps_persisted_on_project_survives_task_cache_clear(tmp_path, monkeypatch):
    """导入失败步骤落库；清空内存任务后仍可按项目恢复并重试成功清空。"""
    from sqlalchemy import select

    from app.models.project import Project
    from app.services import book_import_service as bis

    async def run():
        engine, probe_engine, factory, _probe_factory = await _make_import_env(
            tmp_path, "persist-failed"
        )
        monkeypatch.setattr(bis, "get_engine", AsyncMock(return_value=engine))
        monkeypatch.setattr(bis, "_schedule_profile_sync", lambda *a, **kw: None)

        svc = BookImportService()
        task = _completed_task("t-persist-failed")
        svc._tasks[task.task_id] = task

        async def failing_world(**kwargs):
            raise RuntimeError("占位世界观失败")

        async def fake_characters(**kwargs):
            return 0

        async def fake_relationships(**kwargs):
            return {
                "extracted_relationships": 0,
                "created_types": 0,
                "created_characters": 0,
                "skipped_chapters": [],
            }

        async def fake_style(**kwargs):
            return {"skipped": True, "sample_chars": 0}

        monkeypatch.setattr(svc, "_generate_world_building_from_project", failing_world)
        monkeypatch.setattr(svc, "_generate_characters_and_organizations_from_project", fake_characters)
        monkeypatch.setattr(svc, "_extract_relationships_from_chapters", fake_relationships)
        monkeypatch.setattr(svc, "_extract_style_profile", fake_style)

        result = await svc.apply_import_stream(
            task_id=task.task_id,
            user_id=task.user_id,
            payload=_import_payload(import_mode="overwrite"),
            db=None,
            progress_callback=None,
            ai_service=None,
        )
        assert result.success is True
        assert [w.step_name for w in task.failed_steps] == ["world_building"]

        async with factory() as db:
            project = (await db.execute(select(Project))).scalars().one()
            project_id = project.id
            raw = project.import_failed_steps_json
            assert raw is not None
            assert "world_building" in raw

        # 模拟重启：清空内存任务缓存
        svc._tasks.clear()

        async with factory() as db:
            loaded = await svc.get_project_failed_steps(
                project_id=project_id, user_id=task.user_id, db=db
            )
        assert loaded["project_id"] == project_id
        assert [step.step_name for step in loaded["failed_steps"]] == ["world_building"]
        assert loaded["failed_steps"][0].error == "占位世界观失败"

        async def succeeding_world(**kwargs):
            return 1

        monkeypatch.setattr(svc, "_generate_world_building_from_project", succeeding_world)

        retry_result = await svc.retry_project_failed_steps_stream(
            project_id=project_id,
            user_id=task.user_id,
            steps_to_retry=["world_building"],
            db=None,
            progress_callback=None,
            ai_service=None,
        )
        assert retry_result["success"] is True
        assert retry_result["still_failed"] == []

        async with factory() as db:
            project = await db.get(Project, project_id)
            assert project.import_failed_steps_json is None

        await engine.dispose()
        await probe_engine.dispose()

    asyncio.run(run())


def test_completed_tasks_evicted_after_ttl():
    """仅清理已终态/已应用无失败且超过 TTL 的任务，有失败或未应用任务保留。"""
    from datetime import datetime, timedelta

    svc = BookImportService()
    old = datetime.utcnow() - timedelta(hours=2)

    done = _make_task("done-old", applied=True, status="completed")
    done.updated_at = old
    done_with_failure = _make_task("failed-old", applied=True, failed=True, status="completed")
    done_with_failure.updated_at = old
    unapplied = _make_task("unapplied-old", applied=False, status="completed")
    unapplied.updated_at = old

    svc._tasks = {
        t.task_id: t for t in (done, done_with_failure, unapplied)
    }

    evicted = svc._evict_expired_tasks_unlocked(ttl_seconds=3600)

    assert evicted == 1
    assert set(svc._tasks) == {"failed-old", "unapplied-old"}


def test_error_meta_isolates_sqlalchemy_integrity_error_code_from_api_error():
    """SQLAlchemy IntegrityError.code=='gkpj' 不得泄漏为前端 error_code，ApiError 仍正常透传。"""
    import sqlite3
    from sqlalchemy.exc import IntegrityError
    from app.core.errors import ApiError
    from app.services.book_import_service import (
        _extract_api_error_meta,
        _format_step_error_message,
    )

    orig = sqlite3.IntegrityError(
        "UNIQUE constraint failed: character_relationship_type_links.relationship_id, "
        "character_relationship_type_links.relationship_type_id"
    )
    sa_exc = IntegrityError(
        "INSERT INTO character_relationship_type_links VALUES (?, ?)",
        {"a": 1},
        orig,
    )
    assert sa_exc.code == "gkpj"

    err_code, err_params = _extract_api_error_meta(sa_exc)
    err_msg = _format_step_error_message(sa_exc)
    assert err_code is None
    assert err_params is None
    assert "UNIQUE constraint failed" in err_msg
    assert "[SQL:" not in err_msg
    assert "gkpj" not in err_msg

    api_exc = ApiError(
        code="ai.content_filtered",
        detail="内容被拦截",
        params={"chapter": 2},
    )
    api_code, api_params = _extract_api_error_meta(api_exc)
    assert api_code == "ai.content_filtered"
    assert api_params == {"chapter": 2}
    assert _format_step_error_message(api_exc) == "内容被拦截"


def test_extract_relationships_multi_batch_merge_preserves_all_types_under_autoflush_false(monkeypatch):
    """多批次关系抽取命中同一对角色时，autoflush=False 下不触发 UNIQUE 冲突且保留全部历史类型并集。"""
    from types import SimpleNamespace
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import Base
    from app.models.character import Character
    from app.models.project import Project
    from app.models.relationship import CharacterRelationship, RelationshipTypeLink, RelationshipType
    from app.services.prompt_service import PromptService

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, autoflush=False, expire_on_commit=False)

        async def fake_get_template(name, user_id=None, db=None):
            return "占位模板 {title} {genre} {known_characters} {chapters_text}"

        async def fake_generation_language(db, user_id, content_language=None):
            return "zh"

        import app.services.book_import_service as bis

        monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
        monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

        batch_outputs = [
            [
                {
                    "character_a": "占位角色甲",
                    "character_b": "占位角色乙",
                    "relationship_types": ["盟友", "同窗"],
                    "intimacy_level": 70,
                    "status": "active",
                    "description": "第一批共同行动",
                    "chapter_number": 1,
                }
            ],
            [
                {
                    "character_a": "占位角色乙",
                    "character_b": "占位角色甲",
                    "relationship_types": ["盟友", "搭档"],
                    "intimacy_level": 80,
                    "status": "active",
                    "description": "第二批再次联手",
                    "chapter_number": 2,
                }
            ],
        ]
        call_idx = {"i": 0}

        class _StubAI:
            async def call_with_json_retry(self, **kwargs):
                idx = call_idx["i"]
                call_idx["i"] += 1
                data = batch_outputs[idx] if idx < len(batch_outputs) else []
                validator = kwargs.get("validator")
                if validator:
                    validator(data)
                return data

        async with factory() as db:
            project = Project(id="proj-rel-merge", user_id="u-1", title="占位书", genre="占位")
            db.add(project)
            db.add(Character(id="c-1", project_id=project.id, name="占位角色甲", role_type="protagonist"))
            db.add(Character(id="c-2", project_id=project.id, name="占位角色乙", role_type="supporting"))
            await db.commit()

            # 造 12 个章节确保拆成 >=2 个批次，跨批次命中同一对角色进行增量合并
            chapters = [
                SimpleNamespace(
                    chapter_number=i,
                    title=f"第{i}章",
                    content=f"占位角色甲与占位角色乙在第{i}章共同行动。",
                )
                for i in range(1, 13)
            ]
            svc = BookImportService()
            result = await svc._extract_relationships_from_chapters(
                db=db,
                user_id="u-1",
                project=project,
                chapters=chapters,
                ai_service=_StubAI(),
                commit_writes=True,
            )

            assert result["extracted_relationships"] == 2
            rels = (
                await db.execute(
                    select(CharacterRelationship).where(CharacterRelationship.project_id == project.id)
                )
            ).scalars().all()
            assert len(rels) == 1
            links = (
                await db.execute(
                    select(RelationshipTypeLink.relationship_type_id).where(
                        RelationshipTypeLink.relationship_id == rels[0].id
                    )
                )
            ).scalars().all()
            type_names = set(
                (
                    await db.execute(
                        select(RelationshipType.name).where(RelationshipType.id.in_(links))
                    )
                ).scalars().all()
            )
            assert {"盟友", "同窗", "搭档"}.issubset(type_names)

        await engine.dispose()

    asyncio.run(run())
