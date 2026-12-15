"""写作风格解析回归：两级查找（显式 style_id → 项目默认风格）。

覆盖分卷画像下线后的解析契约：
- 显式 `style_id` 优先于项目默认风格；
- 显式传入他人私有或不存在的 `style_id` 时直接返回空串，即便
  `use_project_default=True` 也不越权读取、不静默回退项目默认；
- `style_id=None` 时按 `use_project_default` 回退项目默认（全局预设或本人全书画像）；
- 4 条正文生成链路仍走统一解析 helper。

全部用临时 SQLite + ``asyncio.run``，不触达真实 AI / embedding / 网络。
"""
import asyncio
import inspect
import os
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.api.chapters as chapters_module
from app.api.chapters import (
    _resolve_project_style_content,
    _run_chapter_generation_bg,
    generate_chapter_content_stream,
    generate_single_chapter_for_batch,
    regenerate_chapter_stream,
)
from app.api.writing_styles import set_default_style
from app.core.errors import ApiError
from app.database import Base
from app.models.project import Project
from app.models.project_default_style import ProjectDefaultStyle
from app.models.writing_style import WritingStyle
from app.schemas.writing_style import SetDefaultStyleRequest
from app.services.style_profile import PROFILE_STYLE_TYPE, profile_preset_id

USER_ID = "user-1"
PROJECT_ID = "project-a"
OTHER_USER_ID = "user-2"


def _run(scenario) -> None:
    """为每个测试建立独立临时 SQLite，跑异步场景后清理。"""

    async def _main() -> None:
        db_path = f"/tmp/test_style_resolution_{uuid.uuid4().hex}.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
            async with session_factory() as session:
                await scenario(session)
        finally:
            await engine.dispose()
            if os.path.exists(db_path):
                os.remove(db_path)

    asyncio.run(_main())


async def _seed_project(db, *, default_style_id=None):
    project = Project(
        id=PROJECT_ID, user_id=USER_ID, title="占位项目", current_words=0
    )
    db.add(project)
    if default_style_id is not None:
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=default_style_id))
    await db.commit()
    return project


def test_resolve_style_content_prefers_explicit_over_default():
    async def scenario(db):
        preset = WritingStyle(
            id=1,
            user_id=None,
            name="预设一",
            style_type="preset",
            preset_id="natural",
            prompt_content="预设风格内容",
            order_index=1,
        )
        custom = WritingStyle(
            id=2,
            user_id=USER_ID,
            name="自定义风格",
            style_type="custom",
            preset_id=None,
            prompt_content="自定义风格内容",
            order_index=2,
        )
        db.add_all([preset, custom])
        await db.commit()
        project = await _seed_project(db, default_style_id=preset.id)

        content = await _resolve_project_style_content(
            db, project, 3, custom.id, USER_ID, use_project_default=True
        )
        assert content == "自定义风格内容"

        # 项目默认风格仍可用于未显式指定风格时的回退
        content = await _resolve_project_style_content(
            db, project, 3, None, USER_ID, use_project_default=True
        )
        assert content == "预设风格内容"

    _run(scenario)


def test_resolve_style_content_rejects_other_users_style():
    async def scenario(db):
        default_preset = WritingStyle(
            id=1,
            user_id=None,
            name="预设一",
            style_type="preset",
            preset_id="natural",
            prompt_content="预设风格内容",
            order_index=1,
        )
        other_private = WritingStyle(
            id=2,
            user_id=OTHER_USER_ID,
            name="他人私有风格",
            style_type="custom",
            preset_id=None,
            prompt_content="他人私有内容",
            order_index=0,
        )
        db.add_all([default_preset, other_private])
        await db.commit()
        project = await _seed_project(db, default_style_id=default_preset.id)

        # 他人私有风格：拒绝且不回退项目默认
        content = await _resolve_project_style_content(
            db, project, 3, other_private.id, USER_ID, use_project_default=True
        )
        assert content == ""

        # 不存在的风格：拒绝且不回退项目默认
        content = await _resolve_project_style_content(
            db, project, 3, 9999, USER_ID, use_project_default=True
        )
        assert content == ""

    _run(scenario)


def test_resolve_style_content_falls_back_to_project_default():
    async def scenario(db):
        preset = WritingStyle(
            id=1,
            user_id=None,
            name="预设一",
            style_type="preset",
            preset_id="natural",
            prompt_content="预设风格内容",
            order_index=1,
        )
        profile = WritingStyle(
            id=2,
            user_id=USER_ID,
            name="全书画像",
            style_type=PROFILE_STYLE_TYPE,
            preset_id=profile_preset_id(PROJECT_ID),
            prompt_content="全书画像内容",
            profile_json='{"version": 1}',
            order_index=0,
        )
        db.add_all([preset, profile])
        await db.commit()
        project = await _seed_project(db, default_style_id=preset.id)

        # 全局预设作为默认风格
        content = await _resolve_project_style_content(
            db, project, 3, None, USER_ID, use_project_default=True
        )
        assert content == "预设风格内容"

        # use_project_default=False 时不回退
        content = await _resolve_project_style_content(
            db, project, 3, None, USER_ID
        )
        assert content == ""

        # 本人全书画像作为默认风格
        default_row = (
            await db.execute(
                select(ProjectDefaultStyle).where(
                    ProjectDefaultStyle.project_id == PROJECT_ID
                )
            )
        ).scalar_one()
        assert default_row is not None
        default_row.style_id = profile.id
        await db.commit()
        content = await _resolve_project_style_content(
            db, project, 3, None, USER_ID, use_project_default=True
        )
        assert content == "全书画像内容"

        # project 缺失时不回退
        content = await _resolve_project_style_content(
            db, None, 3, None, USER_ID, use_project_default=True
        )
        assert content == ""

    _run(scenario)


def test_resolve_style_content_ignores_legacy_volume_default():
    """历史库残留分卷画像行被绑为默认时，不得对全部章节生效。"""

    async def scenario(db):
        legacy_id = 3
        legacy = WritingStyle(
            id=legacy_id,
            user_id=USER_ID,
            name="历史卷画像",
            style_type=PROFILE_STYLE_TYPE,
            preset_id=f"{profile_preset_id(PROJECT_ID)}:v1",
            prompt_content="历史卷画像内容",
            profile_json='{"volume": {"index": 1, "start_chapter": 1, "end_chapter": 10}}',
            order_index=0,
        )
        db.add(legacy)
        await db.commit()
        project = await _seed_project(db, default_style_id=legacy_id)

        content = await _resolve_project_style_content(
            db, project, 5, None, USER_ID, use_project_default=True
        )
        assert content == ""

    _run(scenario)


def _make_request(user_id: str = USER_ID) -> Request:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    request.state.user_id = user_id
    return request


def test_set_default_rejects_legacy_volume_profile():
    """历史分卷画像行不能设为项目默认风格；全书画像仍允许。"""

    async def scenario(db):
        full_profile = WritingStyle(
            id=1,
            user_id=USER_ID,
            name="全书画像",
            style_type=PROFILE_STYLE_TYPE,
            preset_id=profile_preset_id(PROJECT_ID),
            prompt_content="全书画像内容",
            order_index=0,
        )
        legacy = WritingStyle(
            id=2,
            user_id=USER_ID,
            name="历史卷画像",
            style_type=PROFILE_STYLE_TYPE,
            preset_id=f"{profile_preset_id(PROJECT_ID)}:v1",
            prompt_content="历史卷画像内容",
            order_index=0,
        )
        db.add_all([full_profile, legacy])
        await db.commit()
        await _seed_project(db)

        with pytest.raises(ApiError):
            await set_default_style(
                2,
                request_data=SetDefaultStyleRequest(project_id=PROJECT_ID),
                request=_make_request(),
                db=db,
            )

        result = await set_default_style(
            1,
            request_data=SetDefaultStyleRequest(project_id=PROJECT_ID),
            request=_make_request(),
            db=db,
        )
        assert result["style_id"] == 1

    _run(scenario)


def test_generation_paths_still_use_style_resolver():
    """静态护栏：4 条生成路径都走统一的风格解析 helper。"""
    for func in (
        generate_chapter_content_stream,
        _run_chapter_generation_bg,
        generate_single_chapter_for_batch,
        regenerate_chapter_stream,
    ):
        assert "_resolve_project_style_content(" in inspect.getsource(func), func.__name__

    partial = getattr(chapters_module, "partial_regenerate_stream", None)
    if partial is not None:
        assert "_resolve_project_style_content" not in inspect.getsource(partial)
