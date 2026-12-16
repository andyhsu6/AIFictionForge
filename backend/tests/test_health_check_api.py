"""写作体检 + 白话调教 API 集成测试（issue #400）。

覆盖设计稿 v7 的硬约束：
1. `quick` 零 LLM：未配置模型可用、冷启动不假警、未启用题材规则给黄灯而非假绿灯、
   受限 20k 预算下预算比例类告警不参与灯色、`quick` 条目不得携带后端硬编码文案。
2. `tune/apply` 零 LLM：额外禁词写对象形态（配置页读回不丢词）、幂等去重、
   `【硬红线】` 精准拼接与 `【】` 清洗、超 100 字前置硬拒绝且其它提案照常落库、
   文风四条件不满足时拒绝、锁内重读不走陈旧快照。
3. `triggers` 零 LLM：仅统计 `status=completed` 且 UTC `created_at` 24h 内，
   `failed` 不计入。
4. `deep` / `tune/plan` 解析耗尽返回 `ai.health_check_parse_failed`（502），不抛 500。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: E402,F401  确保全部模型注册到 Base.metadata
from app.api import health_check as health_check_api
from app.api.settings import get_user_ai_service
from app.core.errors import register_exception_handlers
from app.database import Base, get_db
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.lexicon import Lexicon, LexiconBanRule, LexiconTerm, ProjectLexiconConfig
from app.models.memory import PlotAnalysis
from app.models.outline import Outline
from app.models.project import Project
from app.models.project_default_style import ProjectDefaultStyle
from app.models.project_prompt_overlay import ProjectPromptOverlay
from app.models.relationship import (
    CharacterRelationship,
    RelationshipType,
    RelationshipTypeLink,
)
from app.models.regeneration_task import RegenerationTask
from app.models.writing_style import WritingStyle
from app.schemas.health_check import (
    EvidenceChapterRef,
    EvidenceInspectorLink,
    EvidenceTermChapterRef,
    EvidenceTermRef,
    HealthCheckEvidence,
    HealthCheckItem,
    QUICK_ITEM_CODES,
    REQUIRED_EVIDENCE_FIELDS,
)
from app.services.chapter_context_service import extract_world_hard_limits
from app.services.health_check_service import _deep_validator, _overall_status
from app.services.lexicon_service import invalidate_lexicon_caches

USER_ID = "user-health-check"
PROJECT_ID = "proj-health-check"
CJK = re.compile(r"[\u4e00-\u9fff]")


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Harness:
    def __init__(self, app: FastAPI, session_factory):
        self.app = app
        self.session_factory = session_factory

    def client(self) -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")


class StubAIService:
    """替代 get_user_ai_service：可配「返回 payload」或「抛异常」。"""

    def __init__(self, payload: Optional[Any] = None, error: Optional[Exception] = None):
        self.payload = payload
        self.error = error
        self.calls = 0
        self.call_kwargs: list[dict[str, Any]] = []

    async def call_with_json_retry(self, **kwargs: Any):
        self.calls += 1
        self.call_kwargs.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return self.payload


AIServiceHolder: dict[str, StubAIService] = {}


@pytest.fixture
async def harness(tmp_path):
    db_path = tmp_path / "health_check.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(health_check_api.router, prefix="/api")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_user_ai_service] = lambda: AIServiceHolder["ai"]

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user_id = request.headers.get("x-test-user", USER_ID)
        request.state.is_admin = False
        return await call_next(request)

    AIServiceHolder["ai"] = StubAIService()
    invalidate_lexicon_caches()
    try:
        yield Harness(app, session_factory)
    finally:
        app.dependency_overrides.clear()
        invalidate_lexicon_caches()
        await engine.dispose()


async def _seed_project(
    session_factory,
    *,
    genre: str = "",
    world_rules: Optional[str] = None,
    world_time_period: Optional[str] = None,
    world_location: Optional[str] = None,
    world_atmosphere: Optional[str] = None,
    chapters: Optional[list[tuple[int, str]]] = None,
    extra_chapters: Optional[list[tuple[int, str]]] = None,
) -> None:
    async with session_factory() as db:
        db.add(
            Project(
                id=PROJECT_ID,
                user_id=USER_ID,
                title="占位项目",
                genre=genre,
                world_rules=world_rules,
                world_time_period=world_time_period,
                world_location=world_location,
                world_atmosphere=world_atmosphere,
            )
        )
        for number, content in (chapters or []) + (extra_chapters or []):
            db.add(
                Chapter(
                    project_id=PROJECT_ID,
                    chapter_number=number,
                    title=f"占位章节{number}",
                    content=content,
                    word_count=len(content),
                )
            )
        await db.commit()


def _base_url(path: str) -> str:
    return f"/api/projects/{PROJECT_ID}/health-check/{path}"


async def _quick(client: AsyncClient) -> dict[str, Any]:
    resp = await client.post(_base_url("quick"))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _codes(payload: dict[str, Any]) -> list[str]:
    return [item["code"] for item in payload["items"]]


def _find(payload: dict[str, Any], code: str) -> Optional[dict[str, Any]]:
    for item in payload["items"]:
        if item["code"] == code:
            return item
    return None


# ---------------------------------------------------------------------------
# 1. quick：零 LLM / 冷启动 / 防假绿灯 / 零硬编码
# ---------------------------------------------------------------------------


async def test_quick_cold_start_without_chapters_and_model(harness):
    """零章节冷启动：200、cold_start、不调用 inspector、响应无 CJK。"""
    await _seed_project(harness.session_factory, chapters=[])
    async with harness.client() as client:
        resp = await client.post(_base_url("quick"))
    assert resp.status_code == 200, resp.text
    assert not CJK.search(resp.text), "零 LLM 体检响应不得含后端硬编码中文"
    payload = resp.json()
    assert payload["mode"] == "cold_start"
    assert payload["stats"]["total_chapters"] == 0
    # 冷启动不得伪装成「透视链路不可用」，也不得抛 inspector_chapter_required
    assert "prompt.inspect_unavailable" not in _codes(payload)
    assert payload["overall_status"] in ("yellow", "red")


async def test_quick_items_carry_no_backend_copy(harness):
    """quick 条目只允许 code + params；title/detail 必须为空。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文内容。")])
    async with harness.client() as client:
        payload = await _quick(client)
    for item in payload["items"]:
        assert item["source"] == "quick"
        assert item.get("title") is None
        assert item.get("detail") is None
        assert isinstance(item["params"], dict)


async def test_quick_yellow_when_genre_rules_not_applied(harness):
    """未命中题材规则且无额外禁词：黄灯，不得给「0 命中」假绿灯。"""
    await _seed_project(
        harness.session_factory, genre="不存在的题材占位", chapters=[(1, "占位正文内容。")]
    )
    async with harness.client() as client:
        payload = await _quick(client)
    assert "lexicon.rules_not_enabled" in _codes(payload)
    assert _find(payload, "lexicon.rules_not_enabled")["severity"] == "yellow"
    assert "lexicon.genre_hits" not in _codes(payload)


async def test_quick_red_on_extra_forbidden_term_hit(harness):
    """额外禁词命中 → 红灯，且 top_terms 带词与章号。"""
    await _seed_project(
        harness.session_factory,
        genre="不存在的题材占位",
        chapters=[(1, "占位违和词在这里出现。")],
    )
    async with harness.session_factory() as db:
        db.add(
            ProjectLexiconConfig(
                project_id=PROJECT_ID,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=[
                    {
                        "term": "占位违和词",
                        "match_mode": "literal",
                        "category": "",
                        "min_occurrences": 1,
                        "note": "",
                        "exemptions": [],
                        "enabled": True,
                    }
                ],
                exempt_terms=[],
                script_mode="zh-Hans",
                enable_style_warnings=True,
            )
        )
        await db.commit()
    invalidate_lexicon_caches()

    async with harness.client() as client:
        payload = await _quick(client)
    hit = _find(payload, "lexicon.genre_hits")
    assert hit is not None and hit["severity"] == "red"
    assert hit["params"]["total"] >= 1
    assert hit["evidence"]["terms"][0]["term"] == "占位违和词"
    assert hit["evidence"]["chapters"][0]["chapter_number"] == 1
    assert payload["overall_status"] == "red"


async def test_quick_ban_zone_over_limit_is_red(harness):
    """禁区正文超 100 字 → 红灯（源码语义是静默截断，体检必须显式暴露）。"""
    await _seed_project(
        harness.session_factory,
        world_rules="【硬红线】" + ("占位禁区条目。" * 20) + "\n【其他规则】占位。",
        chapters=[],
    )
    async with harness.client() as client:
        payload = await _quick(client)
    item = _find(payload, "ban_zone.over_limit")
    assert item is not None and item["severity"] == "red"
    assert item["params"]["used"] > 100
    assert payload["stats"]["ban_zone_used"] > 100


async def test_quick_ignores_budget_ratio_codes(harness):
    """受限 20k 预算下，预算比例类告警不得进入体检结论。

    为了让断言不流于自证：同一 fixture 直接调一次 `inspect_prompt`，先证明
    `full_book_budget_usage` 在 20k 预算下**确实会触发**（9 章时全书块约 19,775 字，
    上一章作为衔接锚点被排除后仍 > 19,000 = 20k×0.95），再断言体检结果里没有它。
    """
    from app.schemas.prompt_inspector import PromptInspectRequest
    from app.services.prompt_inspector_service import inspect_prompt

    await _seed_project(
        harness.session_factory,
        genre="不存在的题材占位",
        chapters=[(number, "占位正文内容。" * 400) for number in range(1, 10)],
    )
    async with harness.client() as client:
        payload = await _quick(client)

    async with harness.session_factory() as db:
        # 全书块只注入「当前章之前」的章节，所以必须取最后一章才能撑出 19k+
        chapter = (
            await db.execute(select(Chapter).order_by(Chapter.chapter_number.desc()))
        ).scalars().first()
        raw = await inspect_prompt(
            db,
            user_id=USER_ID,
            req=PromptInspectRequest(
                scene="chapter_generation",
                project_id=PROJECT_ID,
                chapter_id=chapter.id,
                full_book_budget_chars=20000,
            ),
        )

    assert any(item.code == "full_book_budget_usage" for item in raw.anomalies), (
        "fixture 必须先能在受限预算下触发该告警，否则本用例无意义"
    )
    codes = _codes(payload)
    assert "prompt.inspect_unavailable" not in codes, "透视链路不可用时不得静默降级"
    assert "prompt.full_book_budget_usage" not in codes
    assert "prompt.over_budget_block" not in codes


# ---------------------------------------------------------------------------
# 2. tune/apply：写入形态 / 幂等 / 红线合并 / 硬拒绝 / 文风门禁
# ---------------------------------------------------------------------------


async def _apply(client: AsyncClient, proposals: list[dict[str, Any]]) -> dict[str, Any]:
    resp = await client.post(_base_url("tune/apply"), json={"proposals": proposals})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_apply_writes_extra_term_as_object_and_config_page_keeps_it(harness):
    """额外禁词必须写对象形态：配置页 hydrate→save 一轮后词条不丢。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "lexicon_forbidden",
                    "payload": {"entries": [{"term": "占位套话"}]},
                }
            ],
        )
    assert result["applied_count"] == 1
    assert "lexicons" in result["affected_resources"]

    async with harness.session_factory() as db:
        config = (
            await db.execute(
                select(ProjectLexiconConfig).where(
                    ProjectLexiconConfig.project_id == PROJECT_ID
                )
            )
        ).scalar_one()
        entries = config.extra_forbidden_terms

    assert isinstance(entries, list) and len(entries) == 1
    entry = entries[0]
    assert isinstance(entry, dict)
    for field in (
        "term",
        "match_mode",
        "category",
        "min_occurrences",
        "note",
        "exemptions",
        "enabled",
    ):
        assert field in entry, f"缺少规范字段 {field}"
    # 模拟前端 ProjectLexiconPanel：hydrate 取 item.term，保存按 term 重建
    hydrated = "\n".join(item["term"] for item in entries)
    assert hydrated == "占位套话"


async def test_apply_is_idempotent_on_repeat(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    body = [
        {
            "target_bucket": "lexicon_forbidden",
            "payload": {"entries": [{"term": "占位套话"}]},
        }
    ]
    async with harness.client() as client:
        first = await _apply(client, body)
        second = await _apply(client, body)
    assert first["applied_count"] == 1
    assert second["applied_count"] == 0
    assert second["results"][0]["status"] == "rejected"
    assert second["results"][0]["code"] == "reject.already_exists"


async def test_apply_ban_zone_merges_in_first_section_and_sanitizes(harness):
    """拼到首个小节末尾（下一个 【 之前），清洗 【】 且不破坏后续小节。"""
    await _seed_project(
        harness.session_factory,
        world_rules="【世界观】占位甲\n【硬红线】旧红线。\n【其他规则】占位乙",
        chapters=[],
    )
    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "writing_ban_zone",
                    "payload": {"entries": ["新红线【不要】这样写"]},
                }
            ],
        )
    assert result["applied_count"] == 1

    async with harness.session_factory() as db:
        project = (
            await db.execute(select(Project).where(Project.id == PROJECT_ID))
        ).scalar_one()
        merged = project.world_rules or ""

    assert "【" not in merged.split("【硬红线】", 1)[1].split("【其他规则】", 1)[0]
    assert "「不要」" in merged
    body = extract_world_hard_limits(merged)
    assert "旧红线。" in body and "新红线" in body
    # 后续小节与世界观小节原样保留
    assert merged.count("【其他规则】占位乙") == 1
    assert "【世界观】占位甲" in merged
    # 红线正文完整读回（未被 【 截断）
    assert body.endswith("新红线「不要」这样写")


async def test_apply_rejects_over_limit_ban_zone_but_applies_others(harness):
    """超 100 字红线提案前置硬拒绝，其它提案照常落库。"""
    await _seed_project(
        harness.session_factory,
        world_rules="【硬红线】" + ("占位红线。" * 20),
        chapters=[(1, "占位正文。")],
    )
    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "writing_ban_zone",
                    "payload": {"entries": ["再来一条占位红线。"]},
                },
                {
                    "target_bucket": "lexicon_forbidden",
                    "payload": {"entries": [{"term": "占位套话"}]},
                },
            ],
        )
    assert result["applied_count"] == 1
    rejected = [item for item in result["results"] if item["status"] == "rejected"]
    assert len(rejected) == 1
    assert rejected[0]["target_bucket"] == "writing_ban_zone"
    assert rejected[0]["code"] == "reject.ban_zone_over_limit"


async def test_apply_writing_rule_dedupes_same_scope_and_content(harness):
    await _seed_project(harness.session_factory, chapters=[])
    body = [
        {
            "target_bucket": "writing_rule",
            "payload": {
                "scope": "chapter_generation",
                "title": "占位规范",
                "content": "占位规范正文。",
            },
        }
    ]
    async with harness.client() as client:
        first = await _apply(client, body)
        second = await _apply(client, body)
    assert first["applied_count"] == 1
    assert second["applied_count"] == 0
    async with harness.session_factory() as db:
        total = (
            await db.execute(
                select(func.count(ProjectPromptOverlay.id)).where(
                    ProjectPromptOverlay.project_id == PROJECT_ID
                )
            )
        ).scalar_one()
    assert total == 1


async def test_apply_style_written_only_when_four_conditions_hold(harness):
    """有 profile_json（或画像行）时禁止追加文风，返回门禁拒绝码。"""
    await _seed_project(harness.session_factory, chapters=[])
    async with harness.session_factory() as db:
        style = WritingStyle(
            user_id=USER_ID,
            name="占位文风",
            style_type="custom",
            prompt_content="占位文风原文。",
            profile_json=json.dumps({"version": 1}),
        )
        db.add(style)
        await db.flush()
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=style.id))
        await db.commit()

    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "writing_style",
                    "payload": {"append_text": "占位追加句。"},
                }
            ],
        )
    assert result["applied_count"] == 0
    assert result["results"][0]["code"] == "reject.style_gate.profiled"


async def test_apply_style_appends_for_exclusive_custom_style(harness):
    await _seed_project(harness.session_factory, chapters=[])
    async with harness.session_factory() as db:
        style = WritingStyle(
            user_id=USER_ID,
            name="占位文风",
            style_type="custom",
            prompt_content="占位文风原文。",
            profile_json=None,
            preset_id=None,
        )
        db.add(style)
        await db.flush()
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=style.id))
        await db.commit()
        style_id = style.id

    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "writing_style",
                    "payload": {"append_text": "占位追加句。"},
                }
            ],
        )
    assert result["applied_count"] == 1
    async with harness.session_factory() as db:
        style = (
            await db.execute(select(WritingStyle).where(WritingStyle.id == style_id))
        ).scalar_one()
    assert style.prompt_content.startswith("占位文风原文。")
    assert "占位追加句。" in style.prompt_content


# ---------------------------------------------------------------------------
# 2b. 回归：历史裸字符串不丢词 / 批内去重 / 补建红线小节 / 总长拒绝 / 文风门禁
# ---------------------------------------------------------------------------


async def test_apply_preserves_legacy_bare_string_terms(harness):
    """回归：库里已有的裸字符串禁词必须被**转换**而不是被丢弃。

    旧 PUT 允许 `List[Any]`，扫描器也接受裸字符串；若 apply 只保留 dict 项，
    作者已有的禁词会在采纳一条新词后被静默删除（该词从此不再拦截）。
    """
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.session_factory() as db:
        db.add(
            ProjectLexiconConfig(
                project_id=PROJECT_ID,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=["旧裸字符串禁词"],
                exempt_terms=[],
                script_mode="zh-Hans",
                enable_style_warnings=True,
            )
        )
        await db.commit()
    invalidate_lexicon_caches()

    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "lexicon_forbidden",
                    "payload": {"entries": [{"term": "新词"}]},
                }
            ],
        )
    assert result["applied_count"] == 1

    async with harness.session_factory() as db:
        config = (
            await db.execute(
                select(ProjectLexiconConfig).where(
                    ProjectLexiconConfig.project_id == PROJECT_ID
                )
            )
        ).scalar_one()
        terms = [entry.get("term") if isinstance(entry, dict) else entry for entry in config.extra_forbidden_terms]

    assert "旧裸字符串禁词" in terms, "旧裸字符串禁词被静默删除"
    assert "新词" in terms
    assert all(isinstance(entry, dict) for entry in config.extra_forbidden_terms)


async def test_apply_dedupes_within_single_payload(harness):
    """同一次提交内的重复条目只写一条。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "lexicon_forbidden",
                    "payload": {"entries": [{"term": "占位重复词"}, {"term": "占位重复词"}]},
                },
                {
                    "target_bucket": "writing_ban_zone",
                    "payload": {"entries": ["占位禁区甲", "占位禁区甲"]},
                },
            ],
        )
    assert result["applied_count"] == 2

    async with harness.session_factory() as db:
        config = (
            await db.execute(
                select(ProjectLexiconConfig).where(
                    ProjectLexiconConfig.project_id == PROJECT_ID
                )
            )
        ).scalar_one()
        project = (
            await db.execute(select(Project).where(Project.id == PROJECT_ID))
        ).scalar_one()
    assert len(config.extra_forbidden_terms) == 1
    assert (project.world_rules or "").count("占位禁区甲") == 1


async def test_apply_creates_ban_zone_section_when_missing(harness):
    """原文没有 `【硬红线】` 时在末尾补建，且不覆写既有世界观小节。"""
    await _seed_project(
        harness.session_factory,
        world_rules="【世界观】占位甲\n【力量体系】占位乙",
        chapters=[],
    )
    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "writing_ban_zone",
                    "payload": {"entries": ["补建后的第一条禁区"]},
                }
            ],
        )
    assert result["applied_count"] == 1

    async with harness.session_factory() as db:
        project = (
            await db.execute(select(Project).where(Project.id == PROJECT_ID))
        ).scalar_one()
        merged = project.world_rules or ""

    assert merged.startswith("【世界观】占位甲")
    assert "【力量体系】占位乙" in merged
    assert merged.rstrip().endswith("补建后的第一条禁区")
    assert extract_world_hard_limits(merged) == "补建后的第一条禁区"


async def test_apply_rejects_when_world_rules_exceed_frontend_limit(harness):
    """红线区没超 100 字，但 world_rules 总长会超 1000 字 → 同样前置拒绝。"""
    filler = "占位规则。" * 190  # ≈ 950 字，追加后总长会越过 1000 字上限
    await _seed_project(
        harness.session_factory,
        world_rules=f"【其他规则】{filler}\n【硬红线】短禁区",
        chapters=[],
    )
    async with harness.client() as client:
        result = await _apply(
            client,
            [
                {
                    "target_bucket": "writing_ban_zone",
                    "payload": {"entries": ["占" * 60]},
                }
            ],
        )
    assert result["applied_count"] == 0
    assert result["results"][0]["code"] == "reject.world_rules_too_long"

    async with harness.session_factory() as db:
        project = (
            await db.execute(select(Project).where(Project.id == PROJECT_ID))
        ).scalar_one()
    assert "占" * 60 not in (project.world_rules or "")


async def test_apply_style_gate_reports_each_reason(harness):
    """文风门禁的三种拒绝码：未绑定 / 系统预设 / 画像行。"""
    await _seed_project(harness.session_factory, chapters=[])
    proposal = [
        {
            "target_bucket": "writing_style",
            "payload": {"append_text": "占位追加句。"},
        }
    ]

    # 1) 未绑定
    async with harness.client() as client:
        unbound = await _apply(client, proposal)
    assert unbound["results"][0]["code"] == "reject.style_gate.unbound"

    # 2) 系统预设（user_id 为空）
    async with harness.session_factory() as db:
        preset = WritingStyle(
            user_id=None,
            name="占位预设文风",
            style_type="preset",
            prompt_content="占位预设原文。",
            profile_json=None,
        )
        db.add(preset)
        await db.flush()
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=preset.id))
        await db.commit()
    async with harness.client() as client:
        preset_result = await _apply(client, proposal)
    assert preset_result["results"][0]["code"] == "reject.style_gate.preset"

    # 3) 画像行（preset_id 带 profile: 前缀，即便 profile_json 为空也不许写）
    async with harness.session_factory() as db:
        from sqlalchemy import delete

        await db.execute(
            delete(ProjectDefaultStyle).where(
                ProjectDefaultStyle.project_id == PROJECT_ID
            )
        )
        profile_row = WritingStyle(
            user_id=USER_ID,
            name="占位画像行",
            style_type="profile",
            preset_id=f"profile:{PROJECT_ID}",
            prompt_content="占位画像原文。",
            profile_json=None,
        )
        db.add(profile_row)
        await db.flush()
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=profile_row.id))
        await db.commit()
    async with harness.client() as client:
        row_result = await _apply(client, proposal)
    assert row_result["results"][0]["code"] == "reject.style_gate.profile_row"


async def test_zero_llm_endpoints_never_touch_ai_service(harness):
    """零 LLM 硬约束：quick / apply / triggers 不得产生任何 AI 调用。"""
    await _seed_project(
        harness.session_factory,
        genre="不存在的题材占位",
        chapters=[(1, "占位正文内容。占位违和词。")],
    )
    stub = StubAIService(payload={}, error=AssertionError("零 LLM 端点不应调用 AI"))
    AIServiceHolder["ai"] = stub

    async with harness.client() as client:
        assert (await client.post(_base_url("quick"))).status_code == 200
        assert (
            await _apply(
                client,
                [
                    {
                        "target_bucket": "writing_ban_zone",
                        "payload": {"entries": ["占位禁区"]},
                    }
                ],
            )
        )["applied_count"] == 1
        assert (await client.get(_base_url("triggers"))).status_code == 200
        assert (
            await client.post(
                _base_url("cleanup"),
                json={"action": "compact_world_facts", "dry_run": True},
            )
        ).status_code == 200
        assert (
            await client.post(
                _base_url("cleanup"),
                json={"action": "dedup_symmetric_relationships", "dry_run": True},
            )
        ).status_code == 200

    assert stub.calls == 0, "quick / apply / triggers / cleanup 出现了 AI 调用"


# ---------------------------------------------------------------------------
# 3. triggers：仅 completed + UTC created_at 24h 内
# ---------------------------------------------------------------------------


async def _seed_regeneration_tasks(session_factory, rows: list[tuple[str, str, datetime, Optional[str]]]) -> None:
    async with session_factory() as db:
        chapter = (await db.execute(select(Chapter).limit(1))).scalars().first()
        chapter_id = chapter.id if chapter else "chapter-placeholder"
        for index, (status, custom, created_at, completed_at) in enumerate(rows):
            db.add(
                RegenerationTask(
                    id=f"task-{index}",
                    chapter_id=chapter_id,
                    user_id=USER_ID,
                    project_id=PROJECT_ID,
                    modification_instructions="占位指令",
                    custom_instructions=custom,
                    status=status,
                    created_at=created_at,
                    completed_at=completed_at,
                )
            )
        await db.commit()


async def test_triggers_counts_only_completed_within_utc_window(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await _seed_regeneration_tasks(
        harness.session_factory,
        [
            ("completed", "占位意见一", now - timedelta(hours=1), now - timedelta(hours=1)),
            ("completed", "占位意见二", now - timedelta(hours=2), now - timedelta(hours=2)),
            ("failed", "占位失败", now - timedelta(hours=1), now - timedelta(hours=1)),
            ("completed", "占位过期", now - timedelta(hours=30), now - timedelta(hours=30)),
        ],
    )
    async with harness.client() as client:
        resp = await client.get(_base_url("triggers"))
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    trigger = next(
        (item for item in payload["triggers"] if item["key"] == "consecutive_rewrites"),
        None,
    )
    assert trigger is not None
    assert trigger["params"]["total"] == 2, "失败行与 24h 外行都不得计入"
    assert trigger["params"]["attempts"] == 2
    assert trigger["params"]["instructions"][0].startswith("占位意见")


async def test_triggers_no_consecutive_when_all_failed(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await _seed_regeneration_tasks(
        harness.session_factory,
        [
            ("failed", "占位失败一", now - timedelta(hours=1), now - timedelta(hours=1)),
            ("failed", "占位失败二", now - timedelta(hours=1), now - timedelta(hours=1)),
            ("failed", "占位失败三", now - timedelta(hours=2), now - timedelta(hours=2)),
        ],
    )
    async with harness.client() as client:
        payload = (await client.get(_base_url("triggers"))).json()
    assert all(item["key"] != "consecutive_rewrites" for item in payload["triggers"])


async def test_triggers_milestone_and_priority_order(harness):
    await _seed_project(
        harness.session_factory,
        chapters=[(number, f"占位正文{number}。") for number in range(1, 7)],
    )
    async with harness.client() as client:
        payload = (await client.get(_base_url("triggers"))).json()
    milestone = next(
        (item for item in payload["triggers"] if item["key"] == "milestone_chapters"),
        None,
    )
    assert milestone is not None
    assert milestone["params"]["written"] == 6
    assert milestone["fingerprint"] == "milestone:1"
    priorities = [item["priority"] for item in payload["triggers"]]
    assert priorities == sorted(priorities)


# ---------------------------------------------------------------------------
# 4. deep / tune-plan：解析失败走注册错误码（502），绝不 500
# ---------------------------------------------------------------------------


async def test_deep_parse_failure_returns_registered_502(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    AIServiceHolder["ai"] = StubAIService(error=ValueError("JSON 解析失败: 占位"))
    async with harness.client() as client:
        resp = await client.post(_base_url("deep"), json={"ui_language": "zh"})
    assert resp.status_code == 502, resp.text
    body = resp.json()
    assert body["code"] == "ai.health_check_parse_failed"


async def test_deep_success_only_carries_model_text(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    AIServiceHolder["ai"] = StubAIService(
        payload={
            "items": [
                {
                    "code": "style_rule_conflict",
                    "severity": "yellow",
                    "title": "Rules conflict",
                    "detail": "Style wants long sentences, rule wants short ones.",
                }
            ],
            "checked_scopes": ["style", "overlays"],
        }
    )
    async with harness.client() as client:
        resp = await client.post(_base_url("deep"), json={"ui_language": "en"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["items"][0]["source"] == "deep_ai"
    assert payload["items"][0]["code"] == "deep.style_rule_conflict"
    assert payload["items"][0]["title"] == "Rules conflict"
    assert payload["checked_scopes"] == ["style", "overlays"]


async def test_deep_maps_each_valid_scope_to_action_path(harness):
    """四种合法 scope 按白名单映射到直达路径；大小写与首尾空格需规范化。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    AIServiceHolder["ai"] = StubAIService(
        payload={
            "items": [
                {
                    "code": "style_rule_conflict",
                    "severity": "yellow",
                    "title": "World rule conflict",
                    "scope": "world_rules",
                },
                {
                    "code": "vague_instruction",
                    "severity": "red",
                    "title": "Style too vague",
                    "scope": " Style ",
                },
                {
                    "code": "other",
                    "severity": "yellow",
                    "title": "Overlay conflict",
                    "scope": "overlays",
                },
                {
                    "code": "other",
                    "severity": "yellow",
                    "title": "Lexicon conflict",
                    "scope": "lexicon",
                },
            ],
            "checked_scopes": ["style", "world_rules", "overlays", "lexicon"],
        }
    )
    async with harness.client() as client:
        resp = await client.post(_base_url("deep"), json={"ui_language": "en"})
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [(item["action_code"], item["action_path"]) for item in items] == [
        ("actions.open_world_setting", "world-setting"),
        ("actions.open_writing_styles", "writing-styles"),
        (
            "actions.open_writing_rules",
            f"/prompt-templates?tab=overlays&projectId={PROJECT_ID}",
        ),
        ("actions.open_lexicon_config", "lexicon-config"),
    ]


async def test_deep_unknown_or_missing_scope_falls_back_to_none(harness):
    """未知/非字符串/缺失 scope 一律优雅回退 None，不触发重试或 502。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    stub = StubAIService(
        payload={
            "items": [
                {
                    "code": "other",
                    "severity": "yellow",
                    "title": "Unknown scope",
                    "scope": "system_prompt",
                },
                {
                    "code": "other",
                    "severity": "yellow",
                    "title": "List scope",
                    "scope": ["style"],
                },
                {
                    "code": "other",
                    "severity": "yellow",
                    "title": "Null scope",
                    "scope": None,
                },
                {
                    "code": "other",
                    "severity": "yellow",
                    "title": "Missing scope",
                },
            ],
            "checked_scopes": ["style"],
        }
    )
    AIServiceHolder["ai"] = stub
    async with harness.client() as client:
        resp = await client.post(_base_url("deep"), json={"ui_language": "en"})
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 4
    assert all(
        item["action_code"] is None and item["action_path"] is None for item in items
    )
    assert stub.calls == 1


def test_deep_validator_never_rejects_illegal_scope():
    """校验器不得碰 scope：非法/缺失 scope 不能触发解析重试。"""
    _deep_validator(
        {
            "items": [
                {"severity": "yellow", "title": "占位标题", "scope": "system_prompt"},
                {"severity": "yellow", "title": "占位标题", "scope": ["style"]},
                {"severity": "yellow", "title": "占位标题", "scope": None},
                {"severity": "red", "title": "占位标题"},
            ]
        }
    )


async def test_tune_plan_parse_failure_returns_registered_502(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    AIServiceHolder["ai"] = StubAIService(error=ValueError("JSON 调用失败"))
    async with harness.client() as client:
        resp = await client.post(
            _base_url("tune/plan"), json={"feedback": "少用套话", "ui_language": "zh"}
        )
    assert resp.status_code == 502, resp.text
    assert resp.json()["code"] == "ai.health_check_parse_failed"


async def test_tune_plan_downgrades_shared_style_proposal(harness):
    """文风条件不满足时，plan 阶段就应降级为写作规范并标注原因。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    # 「多书共用」= 同一个 style_id 被两个项目同时绑定为默认文风
    async with harness.session_factory() as db:
        style = WritingStyle(
            user_id=USER_ID,
            name="占位共用文风",
            style_type="custom",
            prompt_content="占位文风原文。",
            profile_json=None,
        )
        db.add(style)
        await db.flush()
        db.add(Project(id="proj-other", user_id=USER_ID, title="占位他书"))
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=style.id))
        db.add(ProjectDefaultStyle(project_id="proj-other", style_id=style.id))
        await db.commit()

    AIServiceHolder["ai"] = StubAIService(
        payload={
            "proposals": [
                {
                    "target_bucket": "writing_style",
                    "title": "占位提案",
                    "summary": "占位说明",
                    "payload": {"append_text": "占位追加句。"},
                    "before_preview": "",
                    "after_preview": "",
                }
            ],
            "unmapped_note": "",
        }
    )
    async with harness.client() as client:
        resp = await client.post(
            _base_url("tune/plan"), json={"feedback": "节奏更短促", "ui_language": "zh"}
        )
    assert resp.status_code == 200, resp.text
    proposal = resp.json()["proposals"][0]
    assert proposal["target_bucket"] == "writing_rule"
    assert proposal["downgraded_from"] == "writing_style"
    assert proposal["safety_note_code"].startswith("safety.style_downgraded.")


async def test_deep_and_tune_plan_pass_low_reasoning_effort(harness):
    """深度体检与调优方案均应显式请求低推理档位以缩短等待。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    stub = StubAIService(
        payload={
            "items": [],
            "checked_scopes": [],
            "proposals": [],
            "unmapped_note": "",
        }
    )
    AIServiceHolder["ai"] = stub
    async with harness.client() as client:
        deep_resp = await client.post(_base_url("deep"), json={"ui_language": "zh"})
        plan_resp = await client.post(
            _base_url("tune/plan"), json={"feedback": "少用套话", "ui_language": "zh"}
        )
    assert deep_resp.status_code == 200, deep_resp.text
    assert plan_resp.status_code == 200, plan_resp.text
    assert len(stub.call_kwargs) == 2
    assert stub.call_kwargs[0].get("reasoning_effort") == "low"
    assert stub.call_kwargs[1].get("reasoning_effort") == "low"


# ---------------------------------------------------------------------------
# 5. 路由注册与鉴权
# ---------------------------------------------------------------------------


def test_router_exposes_all_endpoints():
    paths = {route.path for route in health_check_api.router.routes}
    assert paths == {
        "/projects/{project_id}/health-check/quick",
        "/projects/{project_id}/health-check/deep",
        "/projects/{project_id}/health-check/tune/plan",
        "/projects/{project_id}/health-check/tune/apply",
        "/projects/{project_id}/health-check/triggers",
        "/projects/{project_id}/health-check/cleanup",
    }


async def test_quick_rejects_foreign_project(harness):
    await _seed_project(harness.session_factory, chapters=[])
    async with harness.client() as client:
        resp = await client.post(
            "/api/projects/proj-other/health-check/quick",
            headers={"x-test-user": USER_ID},
        )
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# 6. 可行动契约（issue #404 / #407）：逐 code 证据 + 动作 + 灯色
# ---------------------------------------------------------------------------


def _full_evidence() -> HealthCheckEvidence:
    return HealthCheckEvidence(
        chapters=[
            EvidenceChapterRef(
                chapter_id="chapter-1",
                chapter_number=1,
                title="占位章节",
                hit_count=1,
                samples=["占位词"],
            )
        ],
        more_chapters=1,
        terms=[
            EvidenceTermRef(
                term="占位词",
                count=1,
                chapters=[
                    EvidenceTermChapterRef(chapter_id="chapter-1", chapter_number=1)
                ],
                more_chapters=1,
            )
        ],
        more_terms=1,
        chapter_id="chapter-1",
        chapter_number=1,
        names=["占位角色"],
        more_names=1,
        block_keys=["characters"],
        pairs=[("characters", "outline")],
        inspector=EvidenceInspectorLink(project_id="proj", chapter_id="chapter-1"),
        ban_zone_lines=["占位禁区条目"],
        excess_chars=1,
        world_fields=["world_time_period"],
        genre="占位题材",
        missing_target="outline",
        reason="inspector_error",
    )


def _severity_for(code: str) -> str:
    if code.startswith("prompt.") or code in (
        "setup.style_is_preset",
        "style.profile_stale",
        "characters.missing_traits",
        "world_facts.bloated",
    ):
        return "info"
    if code == "characters.ok":
        return "green"
    return "red"


_EMPTY_EVIDENCE_FIELD: dict[str, Any] = {
    "chapters": [],
    "terms": [],
    "names": [],
    "block_keys": [],
    "pairs": [],
    "ban_zone_lines": [],
    "chapter_id": None,
    "chapter_number": None,
    "inspector": None,
    "excess_chars": None,
    "world_fields": [],
    "missing_target": None,
    "reason": None,
}


def _build_item(code: str, evidence: Optional[HealthCheckEvidence]) -> HealthCheckItem:
    severity = _severity_for(code)
    actionable = severity in ("red", "yellow")
    return HealthCheckItem(
        code=code,
        severity=severity,
        evidence=evidence,
        action_code="actions.open_outline" if actionable else None,
        action_path="outline" if actionable else None,
    )


@pytest.mark.parametrize("code", sorted(QUICK_ITEM_CODES))
def test_registered_quick_code_accepts_required_evidence(code):
    item = _build_item(code, _full_evidence())
    assert item.code == code


@pytest.mark.parametrize("code", sorted(QUICK_ITEM_CODES))
def test_registered_quick_code_rejects_each_missing_required_field(code):
    if not REQUIRED_EVIDENCE_FIELDS[code]:
        pytest.skip("green 条目不要求证据")
    for field in REQUIRED_EVIDENCE_FIELDS[code]:
        broken = _full_evidence().model_copy(
            update={field: _EMPTY_EVIDENCE_FIELD[field]}
        )
        with pytest.raises(ValidationError):
            _build_item(code, broken)


def test_evidence_chapter_ref_accepts_char_count_and_rejects_both_empty():
    ok = EvidenceChapterRef(chapter_id="c1", chapter_number=1, char_count=20000)
    assert ok.char_count == 20000
    assert ok.hit_count == 0
    with pytest.raises(ValidationError):
        EvidenceChapterRef(
            chapter_id="c1",
            chapter_number=1,
            hit_count=0,
            char_count=None,
        )


def test_contract_rejects_red_without_evidence():
    with pytest.raises(ValidationError):
        _build_item("ban_zone.over_limit", None)


def test_contract_rejects_yellow_without_action():
    evidence = HealthCheckEvidence(
        chapters=[
            EvidenceChapterRef(chapter_id="chapter-1", chapter_number=1, hit_count=1)
        ]
    )
    with pytest.raises(ValidationError):
        HealthCheckItem(
            code="lexicon.style_warnings",
            severity="yellow",
            evidence=evidence,
        )


def test_contract_rejects_info_without_evidence():
    with pytest.raises(ValidationError):
        HealthCheckItem(code="prompt.duplicate_content", severity="info")
    # info 允许没有动作，但必须有证据。
    item = HealthCheckItem(
        code="prompt.inspect_unavailable",
        severity="info",
        evidence=HealthCheckEvidence(
            reason="inspector_error", chapter_id="chapter-1"
        ),
    )
    assert item.action_path is None


def test_contract_rejects_unregistered_quick_code():
    with pytest.raises(ValidationError):
        HealthCheckItem(
            code="lexicon.unknown",
            severity="yellow",
            evidence=HealthCheckEvidence(missing_target="lexicon_rules"),
            action_code="actions.open_lexicon_config",
            action_path="lexicon-config",
        )


def test_overall_status_ignores_info_and_green():
    info = HealthCheckItem(
        code="prompt.inspect_unavailable",
        severity="info",
        evidence=HealthCheckEvidence(
            reason="inspector_error", chapter_id="chapter-1"
        ),
    )
    green = HealthCheckItem(code="characters.ok", severity="green")
    assert _overall_status([info, green]) == "green"

    yellow = HealthCheckItem(
        code="setup.outline_missing",
        severity="yellow",
        evidence=HealthCheckEvidence(missing_target="outline"),
        action_code="actions.open_outline",
        action_path="outline",
    )
    assert _overall_status([info, yellow]) == "yellow"


async def _seed_extra_forbidden_term(session_factory, term: str) -> None:
    async with session_factory() as db:
        db.add(
            ProjectLexiconConfig(
                project_id=PROJECT_ID,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=[
                    {
                        "term": term,
                        "match_mode": "literal",
                        "category": "",
                        "min_occurrences": 1,
                        "note": "",
                        "exemptions": [],
                        "enabled": True,
                    }
                ],
                exempt_terms=[],
                script_mode="zh-Hans",
                enable_style_warnings=True,
            )
        )
        await db.commit()
    invalidate_lexicon_caches()


async def test_quick_items_sorted_by_severity(harness):
    await _seed_project(
        harness.session_factory,
        genre="不存在的题材占位",
        chapters=[(1, "占位违和词在这里出现。")],
    )
    await _seed_extra_forbidden_term(harness.session_factory, "占位违和词")

    async with harness.client() as client:
        payload = await _quick(client)

    ranks = {"red": 0, "yellow": 1, "info": 2, "green": 3}
    order = [ranks[item["severity"]] for item in payload["items"]]
    assert order == sorted(order)
    assert payload["items"][0]["severity"] == "red"


async def test_quick_200_chapters_bounds_evidence(harness):
    chapters = [
        (number, f"占位违和词出现在第{number}章。")
        for number in range(1, 201)
    ]
    await _seed_project(
        harness.session_factory,
        genre="不存在的题材占位",
        chapters=chapters,
    )
    await _seed_extra_forbidden_term(harness.session_factory, "占位违和词")

    async with harness.client() as client:
        payload = await _quick(client)

    hit = _find(payload, "lexicon.genre_hits")
    assert hit is not None
    evidence = hit["evidence"]
    assert len(evidence["chapters"]) == 5
    assert evidence["more_chapters"] == 195
    assert all(len(chapter["samples"]) <= 3 for chapter in evidence["chapters"])
    assert len(evidence["terms"]) == 1
    term = evidence["terms"][0]
    assert term["term"] == "占位违和词"
    assert len(term["chapters"]) == 5
    assert term["more_chapters"] == 195
    assert evidence["more_terms"] == 0


async def test_quick_style_warnings_and_script_mixed_carry_chapter_samples(harness):
    await _seed_project(
        harness.session_factory,
        genre="宫斗",
        chapters=[(1, "占位套话在剑影中回荡，国破山河。")],
    )
    async with harness.session_factory() as db:
        db.add(
            Lexicon(
                id="lex-fixture-warn",
                user_id=USER_ID,
                lexicon_key="custom:fixture-warn",
                lexicon_type="domain",
                name="占位警示词库",
                term_count=1,
                content_hash="fixture",
            )
        )
        await db.flush()
        db.add(
            LexiconTerm(
                lexicon_id="lex-fixture-warn",
                term="占位套话",
                term_norm="占位套话",
            )
        )
        db.add(
            LexiconBanRule(
                id="rule-fixture-warn",
                user_id=USER_ID,
                rule_key="custom:fixture-warn",
                name="占位警示规则",
                match_genres=["宫斗"],
                ban_refs=[
                    {"lexicon_key": "custom:fixture-warn", "mode": "warning_only"}
                ],
                is_active=True,
            )
        )
        db.add(
            ProjectLexiconConfig(
                project_id=PROJECT_ID,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=[],
                exempt_terms=[],
                script_mode="zh-Hant",
                enable_style_warnings=True,
            )
        )
        await db.commit()
    invalidate_lexicon_caches()

    async with harness.client() as client:
        payload = await _quick(client)

    # 纯简繁命中章不得被算进违和词章数。
    assert "lexicon.genre_hits" not in _codes(payload)

    warnings_item = _find(payload, "lexicon.style_warnings")
    assert warnings_item is not None
    warning_chapters = warnings_item["evidence"]["chapters"]
    assert warning_chapters
    assert warning_chapters[0]["samples"]

    script_item = _find(payload, "lexicon.script_mixed")
    assert script_item is not None
    script_chapters = script_item["evidence"]["chapters"]
    assert script_chapters
    assert script_chapters[0]["samples"]


# ---------------------------------------------------------------------------
# 7. 构造分支覆盖：setup / 禁区临界 / 出场人物 / prompt 映射
# ---------------------------------------------------------------------------


from pathlib import Path

from app.schemas.prompt_inspector import PromptAnomaly, PromptInspectResponse


async def test_quick_setup_items_carry_locator_and_action(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])

    async with harness.client() as client:
        payload = await _quick(client)

    expected = {
        "setup.world_missing": "world_setting",
        "setup.ban_zone_missing": "ban_zone",
        "setup.style_missing": "writing_style",
        "setup.characters_missing": "characters",
        "setup.outline_missing": "outline",
    }
    for code, target in expected.items():
        item = _find(payload, code)
        assert item is not None, code
        assert item["severity"] == "yellow"
        assert item["evidence"]["missing_target"] == target
        assert item["action_code"] and item["action_path"]


async def test_quick_ban_zone_near_limit_carries_lines(harness):
    body = "占位禁区条目。" * 13  # 91 chars：>85 且 <=100
    await _seed_project(
        harness.session_factory,
        world_rules=f"【硬红线】{body}\n【其他规则】占位。",
        chapters=[],
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "ban_zone.near_limit")
    assert item is not None and item["severity"] == "yellow"
    assert item["evidence"]["ban_zone_lines"]
    assert all(len(line) <= 61 for line in item["evidence"]["ban_zone_lines"])


async def test_quick_health_check_emits_world_fields_truncated_yellow(harness):
    """三字段超 300 字注入上限 → 黄灯并点名超限字段；全部不超时不出现。"""
    await _seed_project(
        harness.session_factory,
        world_time_period="占" * 350,
        world_location="占" * 100,
        world_atmosphere="占" * 320,
        chapters=[],
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "world_fields.truncated")
    assert item is not None and item["severity"] == "yellow"
    assert item["params"]["total"] == 2
    assert item["params"]["max_chars"] == 350
    assert item["params"]["limit"] == 300
    assert item["evidence"]["world_fields"] == ["world_time_period", "world_atmosphere"]
    assert item["evidence"]["excess_chars"] == 50
    assert item["action_code"] == "actions.open_world_setting"
    assert item["action_path"] == "world-setting"

    async with harness.session_factory() as db:
        project = (
            await db.execute(select(Project).where(Project.id == PROJECT_ID))
        ).scalar_one()
        project.world_time_period = "占" * 300
        project.world_atmosphere = "占" * 200
        await db.commit()

    async with harness.client() as client:
        payload_ok = await _quick(client)

    assert _find(payload_ok, "world_fields.truncated") is None


async def test_quick_character_focus_missing_links_to_chapter_plan(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.focus_missing")
    assert item is not None and item["severity"] == "yellow"
    assert item["evidence"]["chapter_id"]
    assert item["evidence"]["chapter_number"] == 1
    assert item["action_path"].startswith("chapters?chapterId=")
    assert "open=plan" in item["action_path"]


async def test_quick_character_not_in_library_carries_names(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.session_factory() as db:
        chapter = (
            await db.execute(select(Chapter).where(Chapter.project_id == PROJECT_ID))
        ).scalar_one()
        chapter.expansion_plan = json.dumps(
            {"character_focus": ["占位角色甲", "占位角色乙"]},
            ensure_ascii=False,
        )
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.not_in_library")
    assert item is not None and item["severity"] == "yellow"
    assert item["evidence"]["names"] == ["占位角色甲", "占位角色乙"]
    assert item["evidence"]["chapter_id"]
    assert item["params"]["names"]


async def _seed_character_window(
    session_factory,
    *,
    written_numbers: list[int],
    unwritten_numbers: Optional[list[int]] = None,
    focus: Optional[dict[int, list[str]]] = None,
    character_names: tuple[str, ...] = ("占位角色甲",),
) -> None:
    """写入指定已写/未写章并按章号注入 1-N 角色聚焦与角色库。"""
    await _seed_project(
        session_factory,
        chapters=[(number, "占位正文。") for number in written_numbers]
        + [(number, "") for number in (unwritten_numbers or [])],
    )
    async with session_factory() as db:
        rows = (
            await db.execute(select(Chapter).where(Chapter.project_id == PROJECT_ID))
        ).scalars().all()
        for row in rows:
            names = (focus or {}).get(int(row.chapter_number))
            if names is not None:
                row.expansion_plan = json.dumps(
                    {"character_focus": names}, ensure_ascii=False
                )
        for name in character_names:
            db.add(Character(project_id=PROJECT_ID, name=name))
        await db.commit()


async def test_character_window_ignores_early_written_missing_focus(harness):
    await _seed_character_window(
        harness.session_factory,
        written_numbers=list(range(1, 11)),
        focus={number: ["占位角色甲"] for number in range(2, 11)},
    )

    async with harness.client() as client:
        payload = await _quick(client)

    assert _find(payload, "characters.focus_missing") is None
    item = _find(payload, "characters.ok")
    assert item is not None and item["severity"] == "green"
    assert item["params"]["chapter_number"] == 10
    assert item["params"]["matched"] == 1
    assert item["params"]["total"] == 1


async def test_character_window_catches_recent_written_missing_focus(harness):
    await _seed_character_window(
        harness.session_factory,
        written_numbers=list(range(1, 11)),
        focus={number: ["占位角色甲"] for number in range(1, 11) if number != 8},
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.focus_missing")
    assert item is not None and item["severity"] == "yellow"
    assert item["params"]["chapter_number"] == 8
    assert item["evidence"]["chapter_number"] == 8
    assert "open=plan" in item["action_path"]


async def test_character_window_prioritizes_unwritten_and_ignores_early_written(harness):
    await _seed_character_window(
        harness.session_factory,
        written_numbers=list(range(1, 11)),
        unwritten_numbers=[11],
        focus={
            number: ["占位角色甲"]
            for number in range(1, 11)
            if number not in (1, 9)
        },
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.focus_missing")
    assert item is not None and item["severity"] == "yellow"
    assert item["params"]["chapter_number"] == 11
    assert item["evidence"]["chapter_number"] == 11


async def test_character_window_all_unmatched_vs_partial_matched(harness):
    await _seed_character_window(
        harness.session_factory,
        written_numbers=list(range(1, 11)),
        unwritten_numbers=[11],
        focus={
            **{number: ["占位角色甲"] for number in range(1, 10)},
            10: ["新角色乙", "新角色丙"],
            11: ["新角色甲", "新角色乙"],
        },
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.not_in_library")
    assert item is not None and item["severity"] == "yellow"
    assert item["params"]["chapter_number"] == 11
    assert item["evidence"]["chapter_number"] == 11
    assert item["evidence"]["names"] == ["新角色甲", "新角色乙", "新角色丙"]
    assert item["evidence"]["more_names"] == 0
    assert item["params"]["names"] == "新角色甲、新角色乙、新角色丙"

    async with harness.session_factory() as db:
        rows = (
            await db.execute(
                select(Chapter).where(
                    Chapter.project_id == PROJECT_ID,
                    Chapter.chapter_number.in_([10, 11]),
                )
            )
        ).scalars().all()
        for row in rows:
            row.expansion_plan = json.dumps(
                {
                    "character_focus": (
                        ["占位角色甲", "新角色丙"]
                        if int(row.chapter_number) == 10
                        else ["占位角色甲", "新角色乙"]
                    )
                },
                ensure_ascii=False,
            )
        await db.commit()

    async with harness.client() as client:
        payload_ok = await _quick(client)

    assert _find(payload_ok, "characters.not_in_library") is None
    assert _find(payload_ok, "characters.focus_missing") is None
    ok_item = _find(payload_ok, "characters.ok")
    assert ok_item is not None and ok_item["severity"] == "green"
    assert ok_item["params"]["chapter_number"] == 10
    assert ok_item["params"]["matched"] == 1
    assert ok_item["params"]["total"] == 2


async def test_character_window_one_to_one_batch_outline_lookup(harness):
    await _seed_project(
        harness.session_factory,
        chapters=[(number, "占位正文。") for number in range(1, 7)]
        + [(7, "")],
    )
    async with harness.session_factory() as db:
        project = await db.get(Project, PROJECT_ID)
        project.outline_mode = "one-to-one"
        db.add(Character(project_id=PROJECT_ID, name="占位角色甲"))
        # 重复 order_index=2：契约只要求不抛 MultipleResultsFound，
        # 具体命中行由 uuid 字典序决定，故两行结构保持一致。
        db.add(
            Outline(
                project_id=PROJECT_ID,
                title="占位大纲2甲",
                order_index=2,
                structure=json.dumps({"characters": ["占位角色甲"]}, ensure_ascii=False),
            )
        )
        db.add(
            Outline(
                project_id=PROJECT_ID,
                title="占位大纲2乙",
                order_index=2,
                structure=json.dumps({"characters": ["占位角色甲"]}, ensure_ascii=False),
            )
        )
        for number in (3, 4, 5):
            db.add(
                Outline(
                    project_id=PROJECT_ID,
                    title=f"占位大纲{number}",
                    order_index=number,
                    structure=json.dumps(
                        {"characters": ["占位角色甲"]}, ensure_ascii=False
                    ),
                )
            )
        # order_index=6 的全未命中行与通过 outline_id 绑定的命中行同时存在。
        db.add(
            Outline(
                project_id=PROJECT_ID,
                title="占位大纲6",
                order_index=6,
                structure=json.dumps({"characters": ["占位角色乙"]}, ensure_ascii=False),
            )
        )
        bound = Outline(
            project_id=PROJECT_ID,
            title="占位绑定大纲",
            order_index=60,
            structure=json.dumps({"characters": ["占位角色甲"]}, ensure_ascii=False),
        )
        db.add(bound)
        await db.flush()
        chapter_six = (
            await db.execute(
                select(Chapter).where(
                    Chapter.project_id == PROJECT_ID, Chapter.chapter_number == 6
                )
            )
        ).scalar_one()
        chapter_six.outline_id = bound.id
        db.add(
            Outline(
                project_id=PROJECT_ID,
                title="占位大纲7",
                order_index=7,
                structure=json.dumps({"characters": ["占位角色甲"]}, ensure_ascii=False),
            )
        )
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    assert _find(payload, "characters.not_in_library") is None
    assert _find(payload, "characters.focus_missing") is None
    item = _find(payload, "characters.ok")
    assert item is not None and item["severity"] == "green"
    assert item["params"]["chapter_number"] == 6
    assert item["params"]["matched"] == 1
    assert item["params"]["total"] == 1


async def test_character_window_ignores_foreign_outline_id(harness):
    """跨项目 `outline_id` 不得命中他项目大纲结构（窗口查询必须带 project_id 过滤）。"""
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.session_factory() as db:
        project = await db.get(Project, PROJECT_ID)
        project.outline_mode = "one-to-one"
        db.add(
            Project(
                id="proj-placeholder-foreign",
                user_id=USER_ID,
                title="占位他项目",
            )
        )
        db.add(Character(project_id=PROJECT_ID, name="占位角色甲"))
        foreign = Outline(
            project_id="proj-placeholder-foreign",
            title="占位他项目大纲",
            order_index=1,
            structure=json.dumps({"characters": ["占位角色甲"]}, ensure_ascii=False),
        )
        db.add(foreign)
        await db.flush()
        chapter = (
            await db.execute(select(Chapter).where(Chapter.project_id == PROJECT_ID))
        ).scalar_one()
        chapter.outline_id = foreign.id
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    assert _find(payload, "characters.not_in_library") is None
    item = _find(payload, "characters.focus_missing")
    assert item is not None and item["params"]["chapter_number"] == 1


async def test_character_window_ok_falls_back_to_earliest_unwritten(harness):
    """冷启动无正文时，`characters.ok` 代表章回退到最早待写章且 matched/total 精确。"""
    await _seed_character_window(
        harness.session_factory,
        written_numbers=[],
        unwritten_numbers=[1, 2],
        focus={1: ["占位角色甲", "占位角色乙"], 2: ["占位角色甲"]},
    )

    async with harness.client() as client:
        payload = await _quick(client)

    assert _find(payload, "characters.focus_missing") is None
    assert _find(payload, "characters.not_in_library") is None
    item = _find(payload, "characters.ok")
    assert item is not None and item["severity"] == "green"
    assert item["params"]["chapter_number"] == 1
    assert item["params"]["matched"] == 1
    assert item["params"]["total"] == 2


async def test_character_window_not_in_library_caps_names_and_reports_more(harness):
    """跨章聚合缺失名：主章优先、去重、前 5 个 + `more_names`。"""
    await _seed_character_window(
        harness.session_factory,
        written_numbers=[1],
        unwritten_numbers=[2],
        focus={
            2: ["占位新角甲", "占位新角乙", "占位新角丙", "占位新角丁"],
            1: ["占位新角戊", "占位新角己", "占位新角庚", "占位新角辛"],
        },
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.not_in_library")
    assert item is not None and item["severity"] == "yellow"
    assert item["params"]["chapter_number"] == 2
    assert item["evidence"]["names"] == [
        "占位新角甲",
        "占位新角乙",
        "占位新角丙",
        "占位新角丁",
        "占位新角戊",
    ]
    assert item["evidence"]["more_names"] == 3
    assert item["params"]["names"] == "占位新角甲、占位新角乙、占位新角丙、占位新角丁、占位新角戊"


async def test_quick_prompt_anomalies_become_info_with_pairs_and_inspector(
    harness, monkeypatch
):
    from app.services import health_check_service as service

    fake = PromptInspectResponse(
        scene="chapter_generation",
        system_prompt="",
        user_prompt="",
        blocks=[],
        anomalies=[
            PromptAnomaly(
                code="duplicate_content",
                severity="warning",
                block_keys=["characters", "outline"],
            ),
            PromptAnomaly(
                code="source_not_injected",
                severity="info",
                block_keys=["memories"],
            ),
        ],
        system_chars=0,
        user_chars=0,
        total_chars=0,
        total_estimated_tokens=0,
        full_book_budget_chars=20_000,
        budget_source="request",
    )

    async def fake_inspect(*args, **kwargs):
        return fake

    monkeypatch.setattr(service, "inspect_prompt", fake_inspect)
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])

    async with harness.client() as client:
        payload = await _quick(client)

    duplicate = _find(payload, "prompt.duplicate_content")
    assert duplicate is not None and duplicate["severity"] == "info"
    assert duplicate["evidence"]["pairs"] == [["characters", "outline"]]
    assert duplicate["evidence"]["block_keys"] == ["characters", "outline"]
    assert duplicate["evidence"]["inspector"]["project_id"] == PROJECT_ID
    assert duplicate["action_path"].startswith("/prompt-templates?")
    assert "autoRun=1" in duplicate["action_path"]

    missing = _find(payload, "prompt.source_not_injected")
    assert missing is not None and missing["severity"] == "info"
    assert missing["evidence"]["block_keys"] == ["memories"]
    assert missing["action_path"].startswith("/prompt-templates?")


async def test_inspector_unavailable_adds_note(harness, monkeypatch):
    from app.services import health_check_service as service

    async def boom(*args, **kwargs):
        raise RuntimeError("placeholder inspector failure")

    monkeypatch.setattr(service, "inspect_prompt", boom)
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "prompt.inspect_unavailable")
    assert item is not None and item["severity"] == "info"
    assert item["evidence"]["reason"] == "inspector_error"
    assert item["evidence"]["chapter_id"]
    assert "inspector_unavailable" in payload["notes"]


def _locale_lookup(data: dict[str, Any], code: str) -> Any:
    current: Any = data
    for part in code.split("."):
        current = current[part]
    return current


def test_quick_item_codes_and_blocks_have_zh_en_i18n():
    root = Path(__file__).resolve().parents[2]
    locales = {
        lang: json.loads(
            (root / "frontend" / "src" / "locales" / lang / "healthCheck.json").read_text()
        )
        for lang in ("zh", "en")
    }
    prompt_templates = json.loads(
        (root / "frontend" / "src" / "locales" / "zh" / "promptTemplates.json").read_text()
    )

    for code in QUICK_ITEM_CODES:
        for lang, data in locales.items():
            assert _locale_lookup(data, f"items.{code}.title"), f"{lang}:{code}"

    block_keys = set(locales["zh"]["blocks"]) - {"unknown"}
    assert block_keys == set(locales["en"]["blocks"]) - {"unknown"}
    assert block_keys == set(prompt_templates["inspector"]["blocks"])
    assert "unknown" in locales["zh"]["blocks"]
    assert "unknown" in locales["en"]["blocks"]


# ---------------------------------------------------------------------------
# 8. 异常超长章节与通用预设文风（issue #413）
# ---------------------------------------------------------------------------


async def _replace_chapters(
    session_factory,
    rows: list[tuple[int, str, Optional[int]]],
) -> list[int]:
    """重建章节行并返回建库顺序的 id；第三列为可选的陈旧 ``word_count``。"""
    from sqlalchemy import delete

    async with session_factory() as db:
        await db.execute(delete(Chapter))
        ids: list[int] = []
        for number, content, word_count in rows:
            chapter = Chapter(
                project_id=PROJECT_ID,
                chapter_number=number,
                title=f"占位章节{number}",
                content=content,
                word_count=len(content) if word_count is None else word_count,
            )
            db.add(chapter)
            await db.flush()
            ids.append(chapter.id)
        await db.commit()
    return ids


async def _bind_style(session_factory, **style_fields: Any) -> None:
    """替换唯一绑定文风（先清空旧绑定与旧行，避免唯一约束干扰）。"""
    from sqlalchemy import delete

    async with session_factory() as db:
        await db.execute(delete(ProjectDefaultStyle))
        await db.execute(delete(WritingStyle))
        style = WritingStyle(name="占位文风", prompt_content="占位文风原文。", **style_fields)
        db.add(style)
        await db.flush()
        db.add(ProjectDefaultStyle(project_id=PROJECT_ID, style_id=style.id))
        await db.commit()


async def _seed_all_clear_project(session_factory) -> None:
    """除「通用预设文风」外全部达标的项目：用于验证 info 条目不影响总览灯色。"""
    await _seed_project(
        session_factory,
        world_rules="【硬红线】占位禁区条目。",
        chapters=[(1, "占位正文。")],
    )
    async with session_factory() as db:
        project = await db.get(Project, PROJECT_ID)
        project.world_time_period = "占位时代"
        project.world_location = "占位地点"
        project.world_atmosphere = "占位氛围"
        chapter = (
            await db.execute(select(Chapter).where(Chapter.project_id == PROJECT_ID))
        ).scalar_one()
        chapter.expansion_plan = json.dumps(
            {"character_focus": ["占位角色甲"]},
            ensure_ascii=False,
        )
        db.add(Character(project_id=PROJECT_ID, name="占位角色甲"))
        db.add(Outline(project_id=PROJECT_ID, title="占位大纲", order_index=1))
        db.add(
            ProjectLexiconConfig(
                project_id=PROJECT_ID,
                enabled_rule_keys=None,
                disabled_ban_refs=[],
                extra_ban_refs=[],
                extra_forbidden_terms=["占位违和词"],
                exempt_terms=[],
                script_mode="zh-Hans",
                enable_style_warnings=True,
            )
        )
        await db.commit()


async def test_quick_oversized_thresholds_and_bounds(harness):
    await _seed_project(harness.session_factory)

    cases = [
        (12_000, None),
        (12_001, ("yellow", 12_000)),
        (50_000, ("yellow", 12_000)),
        (50_001, ("red", 50_000)),
    ]
    async with harness.client() as client:
        for chars, expected in cases:
            await _replace_chapters(
                harness.session_factory, [(1, "文" * chars, None)]
            )
            payload = await _quick(client)
            item = _find(payload, "chapters.oversized")
            if expected is None:
                assert item is None, f"{chars} 字不应触发"
                continue
            severity, threshold = expected
            assert item is not None, f"{chars} 字应触发"
            assert item["severity"] == severity
            assert item["params"]["threshold"] == threshold
            assert item["params"]["max_chars"] == chars
            assert item["params"]["total"] == 1
            evidence_chapters = item["evidence"]["chapters"]
            assert len(evidence_chapters) == 1
            assert evidence_chapters[0]["char_count"] == chars
            assert evidence_chapters[0]["hit_count"] == 0

        # 章 1 与章 6 等长：验证 (char_count 降序, chapter_number 升序) 的次级排序键。
        ids = await _replace_chapters(
            harness.session_factory,
            [
                (1, "文" * 26_000, None),
                (2, "文" * 28_000, None),
                (3, "文" * 24_000, None),
                (4, "文" * 27_000, None),
                (5, "文" * 25_000, None),
                (6, "文" * 26_000, None),
                (7, "文" * 23_000, None),
                (8, "文" * 22_000, None),
            ],
        )
        payload = await _quick(client)

    item = _find(payload, "chapters.oversized")
    assert item is not None and item["severity"] == "yellow"
    assert item["params"]["total"] == 8
    assert item["params"]["max_chars"] == 28_000
    evidence_chapters = item["evidence"]["chapters"]
    assert len(evidence_chapters) == 5
    assert item["evidence"]["more_chapters"] == 3
    char_counts = [entry["char_count"] for entry in evidence_chapters]
    assert char_counts == sorted(char_counts, reverse=True)
    assert char_counts == [28_000, 27_000, 26_000, 26_000, 25_000]
    assert [entry["chapter_number"] for entry in evidence_chapters] == [2, 4, 1, 6, 5]
    assert item["action_code"] == "actions.open_oversized_chapters"
    assert item["action_path"] == f"chapters?chapterId={ids[1]}&open=split"


async def test_quick_oversized_uses_live_content_length_not_stale_word_count(harness):
    await _seed_project(harness.session_factory)
    ids = await _replace_chapters(
        harness.session_factory,
        [(1, "", 80_000), (2, "字" * 60_000, 100)],
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "chapters.oversized")
    assert item is not None and item["severity"] == "red"
    assert item["params"]["total"] == 1
    evidence_chapters = item["evidence"]["chapters"]
    assert len(evidence_chapters) == 1
    assert evidence_chapters[0]["chapter_number"] == 2
    assert evidence_chapters[0]["char_count"] == 60_000
    assert item["action_path"] == f"chapters?chapterId={ids[1]}&open=split"


async def test_quick_style_is_preset_info_and_exclusions(harness):
    from sqlalchemy import delete

    await _seed_all_clear_project(harness.session_factory)
    await _bind_style(
        harness.session_factory,
        user_id=None,
        style_type="preset",
        preset_id=None,
        profile_json=None,
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "setup.style_is_preset")
    assert item is not None
    assert item["severity"] == "info"
    assert item["evidence"]["missing_target"] == "custom_writing_style"
    assert item["action_code"] == "actions.open_writing_styles"
    assert item["action_path"] == "writing-styles"
    assert payload["overall_status"] == "green"

    # 自定义文风：不再提示。
    await _bind_style(
        harness.session_factory,
        user_id=USER_ID,
        style_type="custom",
        preset_id=None,
        profile_json=None,
    )
    async with harness.client() as client:
        assert _find(await _quick(client), "setup.style_is_preset") is None

    # 画像行（preset_id 前缀）：不再提示。
    await _bind_style(
        harness.session_factory,
        user_id=USER_ID,
        style_type="custom",
        preset_id=f"profile:{PROJECT_ID}",
        profile_json=None,
    )
    async with harness.client() as client:
        assert _find(await _quick(client), "setup.style_is_preset") is None

    # 带 profile_json 的预设文风：已有本书画像，不再提示。
    await _bind_style(
        harness.session_factory,
        user_id=None,
        style_type="preset",
        preset_id=None,
        profile_json=json.dumps({"version": 1}),
    )
    async with harness.client() as client:
        assert _find(await _quick(client), "setup.style_is_preset") is None

    # 存在至少 1 条启用中的 overlay：已有本项目规范，不再提示。
    await _bind_style(
        harness.session_factory,
        user_id=None,
        style_type="preset",
        preset_id=None,
        profile_json=None,
    )
    async with harness.session_factory() as db:
        db.add(
            ProjectPromptOverlay(
                project_id=PROJECT_ID,
                user_id=USER_ID,
                scope="chapter_generation",
                title="占位规则",
                content="占位规则正文。",
                is_active=True,
                sort_order=0,
            )
        )
        await db.commit()
    async with harness.client() as client:
        assert _find(await _quick(client), "setup.style_is_preset") is None

    # 冷启动无正文：不提示。
    async with harness.session_factory() as db:
        await db.execute(delete(Chapter))
        await db.commit()
    async with harness.client() as client:
        payload = await _quick(client)
    assert payload["mode"] == "cold_start"
    assert _find(payload, "setup.style_is_preset") is None


# ---------------------------------------------------------------------------
# 9. 剧情分析覆盖率与画像陈旧快速体检（Batch 1）
# ---------------------------------------------------------------------------


async def test_analysis_coverage_lagging_triggers_by_ratio_and_tail_5(harness):
    from sqlalchemy import delete

    await _seed_project(harness.session_factory)
    ids8 = await _replace_chapters(
        harness.session_factory, [(n, "占位正文。", None) for n in range(1, 9)]
    )
    async with harness.session_factory() as db:
        for chapter_id in ids8[:4]:
            db.add(PlotAnalysis(project_id=PROJECT_ID, chapter_id=str(chapter_id)))
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "analysis.coverage_lagging")
    assert item is not None
    assert item["severity"] == "yellow"
    assert item["params"] == {"analyzed": 4, "written": 8, "missing": 4}
    assert item["action_code"] == "actions.open_chapters_analysis"
    assert item["action_path"] == "chapters"
    assert payload["stats"]["analyzed_chapters"] == 4
    evidence_chapters = item["evidence"]["chapters"]
    assert [entry["chapter_number"] for entry in evidence_chapters] == [8, 7, 6, 5]

    # 最近 5 章全未分析：即使比例低于 25% 也要触发。
    ids20 = await _replace_chapters(
        harness.session_factory, [(n, "占位正文。", None) for n in range(1, 21)]
    )
    async with harness.session_factory() as db:
        await db.execute(delete(PlotAnalysis))
        for chapter_id in ids20[:15]:
            db.add(PlotAnalysis(project_id=PROJECT_ID, chapter_id=str(chapter_id)))
        await db.commit()
    async with harness.client() as client:
        payload = await _quick(client)
    item = _find(payload, "analysis.coverage_lagging")
    assert item is not None
    assert item["params"] == {"analyzed": 15, "written": 20, "missing": 5}
    assert payload["stats"]["analyzed_chapters"] == 15
    assert [
        entry["chapter_number"] for entry in item["evidence"]["chapters"]
    ] == [20, 19, 18, 17, 16]

    # 已写不足 5 章：不触发。
    await _replace_chapters(
        harness.session_factory, [(n, "占位正文。", None) for n in range(1, 5)]
    )
    async with harness.session_factory() as db:
        await db.execute(delete(PlotAnalysis))
        await db.commit()
    async with harness.client() as client:
        payload = await _quick(client)
    assert _find(payload, "analysis.coverage_lagging") is None
    assert payload["stats"]["analyzed_chapters"] == 0


async def test_analysis_coverage_ignores_deleted_or_empty_chapter_analysis(harness):
    from sqlalchemy import delete

    await _seed_project(harness.session_factory)
    ids = await _replace_chapters(
        harness.session_factory,
        [(n, "占位正文。", None) for n in range(1, 7)] + [(7, "", None)],
    )
    async with harness.session_factory() as db:
        await db.execute(delete(PlotAnalysis))
        db.add(PlotAnalysis(project_id=PROJECT_ID, chapter_id=str(ids[6])))
        db.add(PlotAnalysis(project_id=PROJECT_ID, chapter_id="ghost-chapter"))
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    assert payload["stats"]["analyzed_chapters"] == 0
    item = _find(payload, "analysis.coverage_lagging")
    assert item is not None and item["severity"] == "yellow"
    assert [
        entry["chapter_number"] for entry in item["evidence"]["chapters"]
    ] == [6, 5, 4, 3, 2]
    assert item["evidence"]["more_chapters"] == 1


async def _seed_twenty_five_clear_chapters(session_factory) -> None:
    ids = await _replace_chapters(
        session_factory, [(n, "占位正文。", None) for n in range(1, 26)]
    )
    async with session_factory() as db:
        for chapter_id in ids:
            chapter = await db.get(Chapter, str(chapter_id))
            chapter.expansion_plan = json.dumps(
                {"character_focus": ["占位角色甲"]},
                ensure_ascii=False,
            )
            db.add(PlotAnalysis(project_id=PROJECT_ID, chapter_id=str(chapter_id)))
        await db.commit()


async def test_style_profile_stale_triggers_and_stays_info(harness):
    await _seed_all_clear_project(harness.session_factory)
    await _seed_twenty_five_clear_chapters(harness.session_factory)
    await _bind_style(
        harness.session_factory,
        user_id=USER_ID,
        style_type="custom",
        preset_id=f"profile:{PROJECT_ID}",
        profile_json=json.dumps({"evidence_chapters": [1, 3, 5]}),
    )

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "style.profile_stale")
    assert item is not None
    assert item["severity"] == "info"
    assert item["evidence"]["missing_target"] == "stale_style_profile"
    assert item["params"] == {
        "sampled_max_chapter": 5,
        "max_written_chapter": 25,
        "written_chapters": 25,
    }
    assert item["action_code"] == "actions.open_writing_styles"
    assert item["action_path"] == "writing-styles"
    assert payload["overall_status"] == "green"

    # 采样滞后不足 10 章：不再提示。
    await _bind_style(
        harness.session_factory,
        user_id=USER_ID,
        style_type="custom",
        preset_id=f"profile:{PROJECT_ID}",
        profile_json=json.dumps({"evidence_chapters": [1, 10, 18]}),
    )
    async with harness.client() as client:
        payload = await _quick(client)
    assert _find(payload, "style.profile_stale") is None


async def test_style_profile_stale_ignores_malformed_profile_json(harness):
    await _seed_project(
        harness.session_factory,
        chapters=[(n, "占位正文。") for n in range(1, 13)],
    )
    malformed_values = [
        "not-json",
        "[1, 2]",
        "null",
        json.dumps({"evidence_chapters": 123}),
        json.dumps({"evidence_chapters": ["1", 0, -3, True, False]}),
        json.dumps({}),
    ]
    async with harness.client() as client:
        for raw in malformed_values:
            await _bind_style(
                harness.session_factory,
                user_id=USER_ID,
                style_type="custom",
                preset_id=f"profile:{PROJECT_ID}",
                profile_json=raw,
            )
            payload = await _quick(client)
            assert _find(payload, "style.profile_stale") is None, raw


# ---------------------------------------------------------------------------
# 9. 快速体检零 Token 章头 / 导入噪声 / 角色缺特征标签（PR 2）
# ---------------------------------------------------------------------------


async def test_quick_embedded_heading_emits_yellow_and_split_link(harness):
    await _seed_project(harness.session_factory)
    content = (
        "甲" * 300
        + "\n\n#第30章拉链\n\n"
        + "乙" * 250
        + "\n\n11.面包\n\n"
        + "丙" * 50
    )
    ids = await _replace_chapters(harness.session_factory, [(1, content, None)])
    ch_id = ids[0]

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "chapters.embedded_heading")
    assert item is not None
    assert item["severity"] == "yellow"
    assert item["title"] is None
    assert item["detail"] is None
    assert item["action_code"] == "actions.open_split_chapter"
    assert item["action_path"] == f"chapters?chapterId={ch_id}&open=split"
    assert item["evidence"]["chapters"][0]["hit_count"] == 2

    # 章首第 0 行残留不触发 embedded_heading。
    await _replace_chapters(
        harness.session_factory, [(1, "#第1章开端\n\n" + "甲" * 300, None)]
    )
    async with harness.client() as client:
        payload = await _quick(client)
    assert _find(payload, "chapters.embedded_heading") is None


async def test_quick_import_noise_detects_forum_header_and_duplicate_paragraph(harness):
    await _seed_project(harness.session_factory)
    forum_content = (
        "发表于：2026-01-01\n\n占位正文。\n\n作者：匿名\n发表于：2026-01-02"
    )
    ids = await _replace_chapters(harness.session_factory, [(1, forum_content, None)])
    ch_id = ids[0]

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "chapters.import_noise")
    assert item is not None
    assert item["severity"] == "yellow"
    assert item["action_code"] == "actions.open_chapter_editor"
    assert item["action_path"] == f"chapters?chapterId={ch_id}"
    assert item["evidence"]["chapters"][0]["hit_count"] >= 1
    assert item["evidence"]["chapters"][0]["samples"]

    dup = "甲" * 45
    ids2 = await _replace_chapters(
        harness.session_factory, [(1, dup + "\n\n" + dup, None)]
    )
    ch_id2 = ids2[0]
    async with harness.client() as client:
        payload2 = await _quick(client)

    item2 = _find(payload2, "chapters.import_noise")
    assert item2 is not None
    assert item2["severity"] == "yellow"
    assert item2["action_path"] == f"chapters?chapterId={ch_id2}"
    assert item2["evidence"]["chapters"][0]["hit_count"] == 1
    assert item2["evidence"]["chapters"][0]["samples"][0] == dup[:20] + "…"


async def test_quick_missing_traits_info_handles_json_empty_and_keeps_green(harness):
    await _seed_all_clear_project(harness.session_factory)
    await _bind_style(
        harness.session_factory,
        user_id=USER_ID,
        style_type="custom",
        preset_id=None,
        profile_json=None,
    )
    async with harness.session_factory() as db:
        chapter = (
            await db.execute(select(Chapter).where(Chapter.project_id == PROJECT_ID))
        ).scalar_one()
        chapter.content = "占位正文。占位配角丙出现了。"
        db.add(
            Character(
                project_id=PROJECT_ID,
                name="占位主角乙",
                role_type="protagonist",
                traits="[]",
            )
        )
        db.add(
            Character(
                project_id=PROJECT_ID,
                name="占位主角己",
                role_type="protagonist",
                traits=None,
            )
        )
        db.add(
            Character(
                project_id=PROJECT_ID,
                name="占位配角丙",
                role_type="supporting",
                traits="null",
            )
        )
        db.add(
            Character(
                project_id=PROJECT_ID,
                name="占位配角丁",
                role_type="supporting",
                traits="null",
            )
        )
        db.add(
            Character(
                project_id=PROJECT_ID,
                name="占位组织戊",
                role_type="antagonist",
                is_organization=True,
                traits="[]",
            )
        )
        db.add(
            Character(
                project_id=PROJECT_ID,
                name="占位配角庚",
                role_type="supporting",
                traits='["果断"]',
            )
        )
        db.add(
            PlotAnalysis(
                project_id=PROJECT_ID,
                chapter_id=chapter.id,
                character_states=json.dumps(
                    [{"character_name": "占位配角丁"}], ensure_ascii=False
                ),
            )
        )
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "characters.missing_traits")
    assert item is not None
    assert item["severity"] == "info"
    assert payload["overall_status"] == "green"
    assert item["action_code"] == "actions.open_characters"
    assert item["action_path"] == "characters"
    names = item["evidence"]["names"]
    for expected in ("占位主角乙", "占位主角己", "占位配角丙", "占位配角丁"):
        assert expected in names
    assert "占位组织戊" not in names
    assert "占位配角庚" not in names
    assert "占位角色甲" not in names


# ---------------------------------------------------------------------------
# 7. 零 LLM 存量结构巡检（世界观流水账 / 对称重复关系 / 设定事实膨胀）
# ---------------------------------------------------------------------------


async def test_quick_world_plot_log_detected_emits_yellow_with_world_fields(harness):
    await _seed_project(
        harness.session_factory,
        world_time_period="第1章：主角抵达城市并遇到旧友。",
        world_location="占位地点，临海城市中心商务区。",
        world_atmosphere="以第10章为分界点，此后进入新阶段。",
        world_rules="第2章紧接上章，主角立下新规。",
        chapters=[(1, "占位正文。")],
    )
    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "world.plot_log_detected")
    assert item is not None
    assert item["severity"] == "yellow"
    assert item["evidence"]["world_fields"] == [
        "world_time_period",
        "world_rules",
    ]
    assert item["cleanup_action"] is None
    assert item["params"]["total"] == 2
    assert item["action_code"] == "actions.open_world_setting"
    assert item["action_path"] == "world-setting"


async def test_quick_symmetric_duplicates_isolates_asymmetric_and_manual(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    ids = {
        "a": "aaaaaaaa-0000-0000-0000-000000000001",
        "b": "aaaaaaaa-0000-0000-0000-000000000002",
        "c": "aaaaaaaa-0000-0000-0000-000000000003",
        "d": "aaaaaaaa-0000-0000-0000-000000000004",
        "e": "aaaaaaaa-0000-0000-0000-000000000005",
        "f": "aaaaaaaa-0000-0000-0000-000000000006",
        "g": "aaaaaaaa-0000-0000-0000-000000000007",
        "h": "aaaaaaaa-0000-0000-0000-000000000008",
        "i": "aaaaaaaa-0000-0000-0000-000000000009",
        "j": "aaaaaaaa-0000-0000-0000-000000000010",
    }
    names = ["占位甲", "占位乙", "占位丙", "占位丁", "占位戊", "占位己", "占位庚", "占位辛", "占位壬", "占位癸"]
    orphan_id = "deadbeef-0000-0000-0000-000000000099"
    async with harness.session_factory() as db:
        for key, name in zip(ids, names):
            db.add(Character(id=ids[key], project_id=PROJECT_ID, name=name))
        rels = [
            # A,B：2 对称 + 1 非对称
            ("rel-ab-1", ids["a"], ids["b"], "朋友", "ai"),
            ("rel-ab-2", ids["b"], ids["a"], "好友", "imported"),
            ("rel-ab-3", ids["a"], ids["b"], "师徒", "imported"),
            # C,D：legacy relationship_name-only
            ("rel-cd-1", ids["c"], ids["d"], "朋友", "ai"),
            ("rel-cd-2", ids["d"], ids["c"], "好友", "ai"),
            # E：自环忽略
            ("rel-ee-1", ids["e"], ids["e"], "朋友", "ai"),
            ("rel-ee-2", ids["e"], ids["e"], "好友", "ai"),
            # F,G：全 manual 组不告警
            ("rel-fg-1", ids["f"], ids["g"], "朋友", "manual"),
            ("rel-fg-2", ids["g"], ids["f"], "朋友", "manual"),
            # H,I：2 manual + 1 ai -> 计 redundant=1
            ("rel-hi-1", ids["h"], ids["i"], "朋友", "manual"),
            ("rel-hi-2", ids["h"], ids["i"], "好友", "manual"),
            ("rel-hi-3", ids["i"], ids["h"], "朋友", "ai"),
            # J + 孤儿 character_id
            ("rel-jo-1", ids["j"], orphan_id, "朋友", "ai"),
            ("rel-jo-2", orphan_id, ids["j"], "好友", "ai"),
        ]
        for rel_id, from_id, to_id, rel_name, source in rels:
            db.add(
                CharacterRelationship(
                    id=rel_id,
                    project_id=PROJECT_ID,
                    character_from_id=from_id,
                    character_to_id=to_id,
                    relationship_name=rel_name,
                    source=source,
                )
            )
        await db.commit()

    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "relationships.symmetric_duplicates")
    assert item is not None
    assert item["severity"] == "yellow"
    assert item["params"]["pairs"] == 4
    assert item["params"]["redundant"] == 4
    assert item["cleanup_action"] == "dedup_symmetric_relationships"
    assert item["action_code"] == "actions.open_characters"
    assert item["action_path"] == "characters"
    assert len(item["evidence"]["names"]) == 5
    assert item["evidence"]["more_names"] == 3


def _fact_entries(field: str, count: int) -> list[dict[str, Any]]:
    return [
        {
            "field": field,
            "text": f"占位设定条目{index}。",
            "evidence": [{"chapter": 1, "quote": "占位引文"}],
            "source": "original",
        }
        for index in range(count)
    ]


async def test_quick_world_facts_bloated_emits_info_only_when_compactable(harness):
    await _seed_all_clear_project(harness.session_factory)
    await _bind_style(
        harness.session_factory,
        user_id=USER_ID,
        style_type="custom",
        preset_id=None,
        profile_json=None,
    )

    async def _set_facts(facts: list[dict[str, Any]]) -> None:
        async with harness.session_factory() as db:
            project = await db.get(Project, PROJECT_ID)
            project.world_facts = json.dumps(facts, ensure_ascii=False)
            await db.commit()

    await _set_facts(_fact_entries("world_rules", 85))
    async with harness.client() as client:
        payload = await _quick(client)

    item = _find(payload, "world_facts.bloated")
    assert item is not None
    assert item["severity"] == "info"
    assert item["params"]["total"] == 85
    assert item["params"]["per_field_limit"] == 80
    assert item["params"]["limit"] == 320
    assert item["params"]["after_compact"] == 80
    assert item["cleanup_action"] == "compact_world_facts"
    assert "world_rules" in item["evidence"]["world_fields"]
    assert payload["overall_status"] == "green"

    await _set_facts(_fact_entries("world_rules", 80))
    async with harness.client() as client:
        payload80 = await _quick(client)
    assert _find(payload80, "world_facts.bloated") is None

    await _set_facts(_fact_entries("dirty_field", 330))
    async with harness.client() as client:
        resp = await client.post(_base_url("quick"))
    assert resp.status_code == 200, resp.text
    dirty_item = _find(resp.json(), "world_facts.bloated")
    assert dirty_item is not None
    assert set(dirty_item["evidence"]["world_fields"]) == {
        "world_time_period",
        "world_location",
        "world_atmosphere",
        "world_rules",
    }


async def _post_cleanup(
    client: AsyncClient,
    action: str,
    *,
    dry_run: bool = True,
    project_id: str = PROJECT_ID,
    headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    resp = await client.post(
        f"/api/projects/{project_id}/health-check/cleanup",
        json={"action": action, "dry_run": dry_run},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_cleanup_dedup_symmetric_dry_run_execute_and_idempotent(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.session_factory() as db:
        db.add_all(
            [
                Character(id="c-a", project_id=PROJECT_ID, name="占位甲"),
                Character(id="c-b", project_id=PROJECT_ID, name="占位乙"),
            ]
        )
        rt_friend = RelationshipType(
            project_id=PROJECT_ID, name="朋友", category="social"
        )
        rt_buddy = RelationshipType(
            project_id=PROJECT_ID, name="好友", category="social"
        )
        rt_master = RelationshipType(
            project_id=PROJECT_ID, name="师徒", category="social"
        )
        db.add_all([rt_friend, rt_buddy, rt_master])
        await db.flush()
        db.add_all(
            [
                CharacterRelationship(
                    id="rel-sym-1",
                    project_id=PROJECT_ID,
                    character_from_id="c-a",
                    character_to_id="c-b",
                    relationship_type_id=rt_friend.id,
                    relationship_name="朋友",
                    source="ai",
                    intimacy_level=60,
                    description="共同经历。",
                ),
                CharacterRelationship(
                    id="rel-sym-2",
                    project_id=PROJECT_ID,
                    character_from_id="c-b",
                    character_to_id="c-a",
                    relationship_type_id=rt_buddy.id,
                    relationship_name="好友",
                    source="imported",
                    intimacy_level=40,
                    description="日常往来。",
                ),
                CharacterRelationship(
                    id="rel-asym",
                    project_id=PROJECT_ID,
                    character_from_id="c-a",
                    character_to_id="c-b",
                    relationship_type_id=rt_master.id,
                    relationship_name="师徒",
                    source="imported",
                    intimacy_level=30,
                    description="半师半友。",
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                RelationshipTypeLink(
                    relationship_id="rel-sym-1",
                    relationship_type_id=rt_friend.id,
                ),
                RelationshipTypeLink(
                    relationship_id="rel-sym-2",
                    relationship_type_id=rt_buddy.id,
                ),
                RelationshipTypeLink(
                    relationship_id="rel-asym",
                    relationship_type_id=rt_master.id,
                ),
            ]
        )
        await db.commit()

    async with harness.client() as client:
        dry = await _post_cleanup(
            client, "dedup_symmetric_relationships", dry_run=True
        )
        assert dry["changed"] is True
        assert dry["before_count"] == 2
        assert dry["after_count"] == 1
        assert dry["removed_count"] == 1
        assert dry["affected_resources"] == ["relationships"]

        async with harness.session_factory() as db:
            all_rels = (
                await db.execute(
                    select(CharacterRelationship).where(
                        CharacterRelationship.project_id == PROJECT_ID
                    )
                )
            ).scalars().all()
            assert len(all_rels) == 3
            assert len((await db.execute(select(RelationshipTypeLink))).scalars().all()) == 3

        executed = await _post_cleanup(
            client, "dedup_symmetric_relationships", dry_run=False
        )
        assert executed["changed"] is True
        assert executed["before_count"] == 2
        assert executed["after_count"] == 1
        assert executed["removed_count"] == 1
        assert executed["affected_resources"] == ["relationships"]

        async with harness.session_factory() as db:
            remaining_ids = set(
                (
                    await db.execute(
                        select(CharacterRelationship.id).where(
                            CharacterRelationship.project_id == PROJECT_ID
                        )
                    )
                ).scalars().all()
            )
            assert remaining_ids == {"rel-sym-1", "rel-asym"}
            links = (
                await db.execute(select(RelationshipTypeLink))
            ).scalars().all()
            assert all(link.relationship_id in remaining_ids for link in links)
            assert {link.relationship_id for link in links} == remaining_ids

            primary_types = set(
                (
                    await db.execute(
                        select(RelationshipType.name)
                        .join(
                            RelationshipTypeLink,
                            RelationshipType.id
                            == RelationshipTypeLink.relationship_type_id,
                        )
                        .where(RelationshipTypeLink.relationship_id == "rel-sym-1")
                    )
                ).scalars().all()
            )
            assert primary_types == {"朋友", "好友"}
            asym = await db.get(CharacterRelationship, "rel-asym")
            assert asym is not None and asym.relationship_name == "师徒"
            asym_types = set(
                (
                    await db.execute(
                        select(RelationshipType.name)
                        .join(
                            RelationshipTypeLink,
                            RelationshipType.id
                            == RelationshipTypeLink.relationship_type_id,
                        )
                        .where(RelationshipTypeLink.relationship_id == "rel-asym")
                    )
                ).scalars().all()
            )
            assert asym_types == {"师徒"}

        quick_payload = await _quick(client)
        assert _find(quick_payload, "relationships.symmetric_duplicates") is None

        second = await _post_cleanup(
            client, "dedup_symmetric_relationships", dry_run=False
        )
        assert second["changed"] is False
        assert second["removed_count"] == 0
        assert second["affected_resources"] == []


async def _seed_manual_project(
    session_factory,
    project_id: str,
    rel_specs: list[tuple[str, str, str, str, str, Optional[int], Optional[str]]],
) -> None:
    async with session_factory() as db:
        db.add(Project(id=project_id, user_id=USER_ID, title="占位项目"))
        db.add_all(
            [
                Character(id=f"{project_id}-c1", project_id=project_id, name="占位甲"),
                Character(id=f"{project_id}-c2", project_id=project_id, name="占位乙"),
            ]
        )
        await db.flush()
        for rel_id, from_id, to_id, rel_name, source, intimacy, desc in rel_specs:
            db.add(
                CharacterRelationship(
                    id=f"{project_id}-{rel_id}",
                    project_id=project_id,
                    character_from_id=from_id,
                    character_to_id=to_id,
                    relationship_name=rel_name,
                    source=source,
                    intimacy_level=intimacy,
                    description=desc,
                )
            )
        await db.commit()


async def test_cleanup_dedup_protects_manual_relationship_and_fields(harness):
    async with harness.client() as client:
        pid_one = "proj-manual-one"
        await _seed_manual_project(
            harness.session_factory,
            pid_one,
            [
                (
                    "man",
                    f"{pid_one}-c1",
                    f"{pid_one}-c2",
                    "朋友",
                    "manual",
                    77,
                    "手动描述行",
                ),
                (
                    "ai",
                    f"{pid_one}-c2",
                    f"{pid_one}-c1",
                    "好友",
                    "ai",
                    20,
                    "AI描述行",
                ),
            ],
        )
        result_one = await _post_cleanup(
            client,
            "dedup_symmetric_relationships",
            dry_run=False,
            project_id=pid_one,
        )
        assert result_one["before_count"] == 2
        assert result_one["after_count"] == 1
        assert result_one["removed_count"] == 1

        async with harness.session_factory() as db:
            remaining = (
                await db.execute(
                    select(CharacterRelationship).where(
                        CharacterRelationship.project_id == pid_one
                    )
                )
            ).scalars().all()
            assert len(remaining) == 1
            manual_rel = remaining[0]
            assert manual_rel.id == f"{pid_one}-man"
            assert manual_rel.relationship_name == "朋友"
            assert manual_rel.intimacy_level == 77
            assert manual_rel.description == "手动描述行"
            link_names = set(
                (
                    await db.execute(
                        select(RelationshipType.name)
                        .join(
                            RelationshipTypeLink,
                            RelationshipType.id
                            == RelationshipTypeLink.relationship_type_id,
                        )
                        .where(
                            RelationshipTypeLink.relationship_id == manual_rel.id
                        )
                    )
                ).scalars().all()
            )
            assert link_names == {"朋友", "好友"}

        pid_two = "proj-manual-two"
        await _seed_manual_project(
            harness.session_factory,
            pid_two,
            [
                (
                    "man1",
                    f"{pid_two}-c1",
                    f"{pid_two}-c2",
                    "朋友",
                    "manual",
                    50,
                    None,
                ),
                (
                    "man2",
                    f"{pid_two}-c1",
                    f"{pid_two}-c2",
                    "好友",
                    "manual",
                    50,
                    None,
                ),
                (
                    "ai",
                    f"{pid_two}-c2",
                    f"{pid_two}-c1",
                    "朋友",
                    "ai",
                    50,
                    None,
                ),
            ],
        )
        result_two = await _post_cleanup(
            client,
            "dedup_symmetric_relationships",
            dry_run=False,
            project_id=pid_two,
        )
        assert result_two["before_count"] == 3
        assert result_two["after_count"] == 2
        assert result_two["removed_count"] == 1
        async with harness.session_factory() as db:
            rows_two = (
                await db.execute(
                    select(CharacterRelationship).where(
                        CharacterRelationship.project_id == pid_two
                    )
                )
            ).scalars().all()
            assert len(rows_two) == 2
            assert {row.source for row in rows_two} == {"manual"}

        pid_three = "proj-manual-only"
        await _seed_manual_project(
            harness.session_factory,
            pid_three,
            [
                (
                    "man1",
                    f"{pid_three}-c1",
                    f"{pid_three}-c2",
                    "朋友",
                    "manual",
                    50,
                    None,
                ),
                (
                    "man2",
                    f"{pid_three}-c1",
                    f"{pid_three}-c2",
                    "好友",
                    "manual",
                    50,
                    None,
                ),
            ],
        )
        result_three = await _post_cleanup(
            client,
            "dedup_symmetric_relationships",
            dry_run=False,
            project_id=pid_three,
        )
        assert result_three["changed"] is False
        assert result_three["removed_count"] == 0
        assert result_three["affected_resources"] == []
        async with harness.session_factory() as db:
            rows_three = (
                await db.execute(
                    select(CharacterRelationship).where(
                        CharacterRelationship.project_id == pid_three
                    )
                )
            ).scalars().all()
            assert len(rows_three) == 2


async def test_cleanup_compact_world_facts_dry_run_execute_and_idempotent(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])

    async def _set_facts(facts: list[dict[str, Any]]) -> None:
        async with harness.session_factory() as db:
            project = await db.get(Project, PROJECT_ID)
            project.world_facts = json.dumps(facts, ensure_ascii=False)
            await db.commit()

    async def _stored_facts() -> list[dict[str, Any]]:
        async with harness.session_factory() as db:
            project = await db.get(Project, PROJECT_ID)
            return json.loads(project.world_facts or "[]")

    await _set_facts(_fact_entries("world_rules", 95))
    async with harness.client() as client:
        dry = await _post_cleanup(
            client, "compact_world_facts", dry_run=True
        )
        assert dry["changed"] is True
        assert dry["before_count"] == 95
        assert dry["after_count"] == 80
        assert dry["removed_count"] == 15
        assert dry["affected_resources"] == ["projects"]
        assert len(await _stored_facts()) == 95

        executed = await _post_cleanup(
            client, "compact_world_facts", dry_run=False
        )
        assert executed["changed"] is True
        assert executed["before_count"] == 95
        assert executed["after_count"] == 80
        assert executed["removed_count"] == 15
        assert len(await _stored_facts()) == 80

        second = await _post_cleanup(
            client, "compact_world_facts", dry_run=False
        )
        assert second["changed"] is False
        assert second["removed_count"] == 0
        assert second["affected_resources"] == []

        whole_paragraph = [
            {
                "field": "world_rules",
                "text": "第一句。第二句。第三句。",
                "evidence": [{"chapter": 1, "quote": "占位引文"}],
                "source": "original",
            }
        ]
        await _set_facts(whole_paragraph)
        no_shrink = await _post_cleanup(
            client, "compact_world_facts", dry_run=False
        )
        assert no_shrink["changed"] is False
        assert no_shrink["before_count"] == 1
        assert no_shrink["after_count"] == 1
        assert no_shrink["removed_count"] == 0
        assert no_shrink["affected_resources"] == []
        stored = await _stored_facts()
        assert len(stored) == 1
        assert stored[0]["text"] == "第一句。第二句。第三句。"


async def test_cleanup_rejects_foreign_project(harness):
    await _seed_project(harness.session_factory, chapters=[(1, "占位正文。")])
    async with harness.client() as client:
        resp = await client.post(
            _base_url("cleanup"),
            json={"action": "compact_world_facts", "dry_run": True},
            headers={"x-test-user": "other-user"},
        )
    assert resp.status_code == 404, resp.text
