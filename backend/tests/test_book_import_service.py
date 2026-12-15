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

    async def _generation(*args, **kwargs):
        return (generated_world, 0)

    monkeypatch.setattr(svc, "_prepare_project", _prepare)
    monkeypatch.setattr(svc, "_import_outlines", _outlines)
    monkeypatch.setattr(svc, "_import_chapters", _chapters)
    monkeypatch.setattr(svc, "_run_post_import_wizard_generation", _generation)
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
