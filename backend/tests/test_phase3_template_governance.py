"""Phase 3 Task 2：模板分层、占位符校验、漂移状态与 Diff/Import 测试。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db

import app.models  # noqa: E402,F401  确保全部模型注册到 Base.metadata

from app.api import prompt_templates as prompt_templates_api
from app.core.content_hash import calculate_content_hash
from app.core.errors import register_exception_handlers
from app.models.prompt_template import PromptTemplate
from app.services.prompt_service import PromptService

USER_ID = "user-phase3-governance"

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Harness:
    def __init__(self, app: FastAPI, session_factory):
        self.app = app
        self.session_factory = session_factory

    def client(self) -> AsyncClient:
        return AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        )


@pytest.fixture
async def harness(tmp_path):
    db_path = tmp_path / "phase3_governance.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(prompt_templates_api.router, prefix="/api")
    app.dependency_overrides[get_db] = override_get_db

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user_id = USER_ID
        return await call_next(request)

    try:
        yield Harness(app, session_factory)
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def _info(key: str) -> dict:
    info = PromptService.get_system_template_info(key)
    assert info is not None
    return info


def _flatten(categories: list[dict]) -> dict[str, dict]:
    return {
        template["template_key"]: template
        for category in categories
        for template in category["templates"]
    }


def test_system_templates_tier_and_output_contract():
    infos = {t["template_key"]: t for t in PromptService.get_all_system_templates()}
    assert len(infos) == 22

    core = {key for key, info in infos.items() if info["tier"] == "core"}
    assert core == {
        "CHAPTER_GENERATION",
        "CHAPTER_REGENERATION_SYSTEM",
        "PARTIAL_REGENERATE",
        "PARTIAL_CONTINUE",
        "PLOT_ANALYSIS",
        "OUTLINE_CREATE",
        "OUTLINE_CONTINUE",
    }
    assert {
        key for key, info in infos.items() if info["output_contract"] == "json"
    } == {"PLOT_ANALYSIS", "OUTLINE_CREATE", "OUTLINE_CONTINUE"}
    for key, info in infos.items():
        if info["tier"] == "contract":
            assert info["output_contract"] is None, key


def test_extract_placeholders_ignores_escaped_json_braces_and_catches_syntax_error():
    plot_placeholders = PromptService.extract_template_placeholders(
        _info("PLOT_ANALYSIS")["content"]
    )
    assert "chapter_number" in plot_placeholders
    assert "existing_foreshadows" in plot_placeholders
    # 只应提取到合法标识符，JSON 示例里的键名/标点不应混入
    assert all(name.isidentifier() for name in plot_placeholders)

    for info in PromptService.get_all_system_templates():
        result = PromptService.validate_template_placeholders(
            info["template_key"], info["content"]
        )
        assert result["valid"] is True, (info["template_key"], result)

    broken = PromptService.validate_template_placeholders(
        "PLOT_ANALYSIS", "{broken"
    )
    assert broken["valid"] is False
    assert broken["syntax_error"]


def test_required_set_derivation_matches_default_content():
    chapter = _info("CHAPTER_GENERATION")["content"]

    missing = PromptService.validate_template_placeholders(
        "CHAPTER_GENERATION", chapter.replace("{chapter_outline}", "")
    )
    assert missing["valid"] is False
    assert missing["missing_required"] == ["chapter_outline"]

    optional_removed = PromptService.validate_template_placeholders(
        "CHAPTER_GENERATION", chapter.replace("{reference_knowledge_block}", "")
    )
    assert optional_removed["valid"] is True

    outline_continue = _info("OUTLINE_CONTINUE")["content"]
    outline_missing = PromptService.validate_template_placeholders(
        "OUTLINE_CONTINUE", outline_continue.replace("{recent_outlines}", "")
    )
    assert outline_missing["missing_required"] == ["recent_outlines"]

    # 非 format 模板：正文花括号是字面量，只校验语法
    non_formatted = _info("CHAPTER_REGENERATION_SYSTEM")["content"]
    assert PromptService.validate_template_placeholders(
        "CHAPTER_REGENERATION_SYSTEM", non_formatted + "\n{literal}"
    )["valid"] is True
    assert PromptService.validate_template_placeholders(
        "CHAPTER_REGENERATION_SYSTEM", non_formatted + "\n{broken"
    )["syntax_error"]

    unknown = PromptService.validate_template_placeholders(
        "CHAPTER_GENERATION", chapter + "\n{bogus}"
    )
    assert unknown["valid"] is False
    assert unknown["unknown_placeholders"] == ["bogus"]

    allowed_optional = PromptService.validate_template_placeholders(
        "CHAPTER_GENERATION", chapter + "\n{previous_chapter_content}"
    )
    assert allowed_optional["valid"] is True


async def _set_base_hash(session_factory, key: str, value: str | None) -> None:
    async with session_factory() as db:
        row = (
            await db.execute(
                select(PromptTemplate).where(PromptTemplate.template_key == key)
            )
        ).scalar_one()
        row.base_content_hash = value
        await db.commit()


async def test_drift_states_diff_and_validation_errors(harness):
    chapter = _info("CHAPTER_GENERATION")["content"]
    system_hash = calculate_content_hash(chapter)

    async with harness.client() as client:
        categories = (await client.get("/api/prompt-templates/categories")).json()
        templates = _flatten(categories)
        assert len(templates) == 22
        assert all(not item["is_drifted"] for item in templates.values())

        # 保存自定义版：自动写入基座哈希且不漂移
        saved = await client.post(
            "/api/prompt-templates",
            json={
                "template_key": "CHAPTER_GENERATION",
                "template_name": "章节创作",
                "template_content": chapter + "\n补充：保持节奏。",
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["base_content_hash"] == system_hash
        assert saved.json()["is_drifted"] is False
        assert saved.json()["required_placeholders"]

        # 模拟系统基座更新：base 与当前系统哈希不一致
        await _set_base_hash(
            harness.session_factory, "CHAPTER_GENERATION", "deadbeefdeadbeef"
        )
        templates = _flatten(
            (await client.get("/api/prompt-templates/categories")).json()
        )
        item = templates["CHAPTER_GENERATION"]
        assert item["is_drifted"] is True
        assert item["base_hash_missing"] is False

        diff = (await client.get("/api/prompt-templates/CHAPTER_GENERATION/diff")).json()
        assert diff["is_drifted"] is True
        assert diff["system_content"] == chapter
        assert "补充：保持节奏。" in diff["user_content"]
        assert diff["output_contract"] == "prose"

        # 存量自定义行（无基座记录）
        await _set_base_hash(harness.session_factory, "CHAPTER_GENERATION", None)
        templates = _flatten(
            (await client.get("/api/prompt-templates/categories")).json()
        )
        item = templates["CHAPTER_GENERATION"]
        assert item["is_drifted"] is True
        assert item["base_hash_missing"] is True

        # 仅改元数据不得清除漂移
        updated = await client.put(
            "/api/prompt-templates/CHAPTER_GENERATION",
            json={"template_name": "章节创作（改名）"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["base_hash_missing"] is True
        templates = _flatten(
            (await client.get("/api/prompt-templates/categories")).json()
        )
        assert templates["CHAPTER_GENERATION"]["base_hash_missing"] is True

        # 变量校验错误码
        missing = await client.post(
            "/api/prompt-templates",
            json={
                "template_key": "CHAPTER_GENERATION",
                "template_name": "章节创作",
                "template_content": chapter.replace("{chapter_outline}", ""),
            },
        )
        assert missing.status_code == 400
        assert missing.json()["code"] == "validation.prompt_template_missing_variables"

        unknown = await client.post(
            "/api/prompt-templates",
            json={
                "template_key": "CHAPTER_GENERATION",
                "template_name": "章节创作",
                "template_content": chapter + "\n{bogus}",
            },
        )
        assert unknown.status_code == 400
        assert unknown.json()["code"] == "validation.prompt_template_unknown_variables"

        broken = await client.post(
            "/api/prompt-templates",
            json={
                "template_key": "CHAPTER_GENERATION",
                "template_name": "章节创作",
                "template_content": "{broken",
            },
        )
        assert broken.status_code == 400
        assert broken.json()["code"] == "validation.prompt_template_syntax_error"


async def test_import_skips_invalid_templates_and_reports_them(harness):
    chapter = _info("CHAPTER_GENERATION")["content"]
    world_building = _info("WORLD_BUILDING")["content"]

    payload = {
        "templates": [
            {
                "template_key": "WORLD_BUILDING",
                "template_name": "世界构建",
                "template_content": world_building + "\n补充：保持克制。",
                "is_customized": True,
            },
            {
                "template_key": "CHAPTER_GENERATION",
                "template_name": "章节创作",
                "template_content": chapter.replace("{chapter_outline}", ""),
                "is_customized": True,
            },
        ],
        "export_time": datetime.now().isoformat(),
        "version": "2.0",
    }

    async with harness.client() as client:
        response = await client.post("/api/prompt-templates/import", json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["rejected_templates"]) == 1
        assert body["rejected_templates"][0]["template_key"] == "CHAPTER_GENERATION"
        assert body["statistics"]["rejected"] == 1

        categories = _flatten(
            (await client.get("/api/prompt-templates/categories")).json()
        )
        imported = categories["WORLD_BUILDING"]
        assert imported["base_content_hash"] == calculate_content_hash(world_building)
        assert imported["is_drifted"] is False

    async with harness.session_factory() as db:
        rows = (
            await db.execute(
                select(PromptTemplate).where(
                    PromptTemplate.template_key == "CHAPTER_GENERATION"
                )
            )
        ).scalars().all()
        assert rows == []
