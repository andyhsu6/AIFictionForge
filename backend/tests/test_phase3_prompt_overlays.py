"""Phase 3：提示词管理重构的 schema 与级联清理测试（Task 1）。

覆盖：
1. `prompt_templates.base_content_hash` 列存在；
2. `project_prompt_overlays` 表字段与 `(project_id, scope, sort_order)` 索引；
3. `delete_project_children` 的差异化清理：覆盖导入保留、项目删除清空并计数。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from app.database import Base
from app.models.project import Project
from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.models.prompt_template import PromptTemplate
from app.services.cascade_cleanup import delete_project_children

USER_ID = "user-phase3-1"
PROJECT_ID = "proj-phase3-1"


@asynccontextmanager
async def _db(tmp_path):
    db_path = tmp_path / "phase3_overlays.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


def test_prompt_template_has_base_content_hash_column():
    assert "base_content_hash" in PromptTemplate.__table__.columns


def test_project_prompt_overlay_table_columns_and_index():
    columns = ProjectPromptOverlay.__table__.columns
    for name in (
        "id",
        "project_id",
        "user_id",
        "scope",
        "title",
        "content",
        "is_active",
        "sort_order",
        "created_at",
        "updated_at",
    ):
        assert name in columns, name

    index_names = {index.name for index in ProjectPromptOverlay.__table__.indexes}
    assert "idx_overlay_project_scope" in index_names


@pytest.mark.anyio
async def test_delete_project_children_respects_overwrite_import(tmp_path):
    async with _db(tmp_path) as db:
        db.add(Project(id=PROJECT_ID, user_id=USER_ID, title="占位项目"))
        for index in range(2):
            db.add(
                ProjectPromptOverlay(
                    project_id=PROJECT_ID,
                    user_id=USER_ID,
                    scope="chapter_generation",
                    title=f"占位规则{index}",
                    content=f"占位内容{index}",
                    is_active=True,
                    sort_order=index,
                )
            )
        await db.commit()

        # 覆盖导入：项目仍存活，项目级规则必须保留且计数为 0
        counts = await delete_project_children(
            db, PROJECT_ID, include_default_styles=False
        )
        await db.commit()
        assert counts["project_prompt_overlays"] == 0
        kept = (
            await db.execute(
                select(func.count())
                .select_from(ProjectPromptOverlay)
                .where(ProjectPromptOverlay.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert kept == 2

        # 项目删除：显式清理全部项目级规则并计数
        counts = await delete_project_children(
            db, PROJECT_ID, include_default_styles=True
        )
        await db.commit()
        assert counts["project_prompt_overlays"] == 2
        left = (
            await db.execute(
                select(func.count())
                .select_from(ProjectPromptOverlay)
                .where(ProjectPromptOverlay.project_id == PROJECT_ID)
            )
        ).scalar_one()
        assert left == 0
