"""Task 6：单章/全书零 token 扫描聚合与 API 接线集成测试。

覆盖 Review Focus #4 的两条红线：
1. 多章聚合必须按 ``MatchHit`` 条目计数（+1 per hit），严禁累加
   ``hit.occurrences``；
2. 空题材/未知题材绝不套用武侠禁词。

同时验证 ``chapters.py`` / ``memories.py`` 仅把项目级 ``CompiledScanner`` 与
``script_mode`` 透传给 ``PlotAnalyzer``，且任何词库条目都不进入 LLM Prompt。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

from cfl.ac_automaton import normalize_text_1to1
from cfl.scanner import CompiledScanner

from app.core.errors import ApiError
from app.database import Base
from app.models.chapter import Chapter
from app.models.lexicon import Lexicon, LexiconBanRule, LexiconTerm, ProjectLexiconConfig
from app.models.project import Project
from app.models.settings import Settings
from app.services.lexicon_service import (
    invalidate_lexicon_caches,
    resolve_project_scanner,
    scan_project_chapters,
    scan_single_chapter,
)
from app.services.plot_analyzer import PlotAnalyzer
from app.api import memories as memories_api


BACKEND_DIR = Path(__file__).resolve().parents[1]

USER_ID = "user-lexicon-chapter"


@asynccontextmanager
async def _db(tmp_path: Path, name: str = "lexicon_chapter.db"):
    """独立临时 SQLite 库与会话，退出时释放引擎。"""

    db_path = tmp_path / name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with Session() as session:
            yield session
    finally:
        await engine.dispose()


def _make_project(genre: str, project_id: str = "proj-lexicon-chapter") -> Project:
    return Project(
        id=project_id,
        user_id=USER_ID,
        title="占位项目",
        genre=genre,
    )


def _make_chapter(
    chapter_id: str,
    project_id: str,
    number: int,
    content: str,
    title: str = "",
) -> Chapter:
    return Chapter(
        id=chapter_id,
        project_id=project_id,
        chapter_number=number,
        title=title or f"第{number}章",
        content=content,
        word_count=len(content),
    )


# ---------------------------------------------------------------------------
# 1. Review Focus #4：全书聚合按命中条目计数，绝不累加 occurrences
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_whole_book_scan_counts_hit_entries_not_sum_occurrences(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"

    async with _db(tmp_path) as db:
        project = _make_project("武侠")
        db.add(project)
        await db.commit()

        ch1 = _make_chapter(
            "chap-1",
            project.id,
            1,
            "他运转神识探查，又以神识扫过，最后收回神识。",
        )
        ch2 = _make_chapter(
            "chap-2",
            project.id,
            2,
            "他一剑斩出，内力激荡。",
        )

        result = await scan_project_chapters(
            USER_ID,
            project,
            [ch2, ch1],  # 乱序传入，验证按章号升序聚合
            db,
            override_dir=empty_override,
        )

    assert result["total_chapters"] == 2
    assert result["flagged_chapters"] == 1
    # 单章出现 3 次「神识」会展开成 3 条 MatchHit；绝不是 3 × 3 = 9。
    assert result["total_hard_hits"] == 3
    assert result["total_hard_hits"] != 9
    assert result["total_script_hits"] == 0

    assert result["top_terms"][0]["term"] == "神识"
    assert result["top_terms"][0]["count"] == 3
    assert result["top_terms"][0]["chapters"] == [1]

    # 每章摘要按章号升序，且 sample_hits 为序列化硬禁词。
    assert [item["chapter_number"] for item in result["chapters"]] == [1, 2]
    first_chapter = result["chapters"][0]
    assert first_chapter["hard_hit_count"] == 3
    assert len(first_chapter["sample_hits"]) == 3
    assert first_chapter["sample_hits"][0]["term"] == "神识"
    assert result["chapters"][1]["hard_hit_count"] == 0


# ---------------------------------------------------------------------------
# 2. Review Focus #4：空题材不误杀
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_blank_genre_never_applies_wuxia_bans(tmp_path):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"

    async with _db(tmp_path) as db:
        project = _make_project("")
        db.add(project)
        await db.commit()

        chapter = _make_chapter(
            "chap-blank",
            project.id,
            1,
            "他拿出手机看了眼灵气浓度。",
        )
        result = await scan_single_chapter(
            USER_ID, project, chapter, db, override_dir=empty_override
        )

    assert result["hard_hits"] == []
    assert result["applied_rules"] == []
    assert result["effective_ban_refs"] == {}


# ---------------------------------------------------------------------------
# 3. 项目豁免、简繁模式、snippet 与 custom:* sources 还原
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_single_chapter_scan_respects_project_exemptions_and_script_mode(
    tmp_path,
):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    custom_term = "占位独门秘术"

    async with _db(tmp_path) as db:
        project = _make_project("武侠")
        db.add(project)
        await db.flush()

        lexicon = Lexicon(
            id="lex-custom",
            user_id=USER_ID,
            lexicon_key="custom:test-lexicon",
            lexicon_type="domain",
            name="占位自建词库",
            term_count=1,
            content_hash="placeholder",
        )
        db.add(lexicon)
        await db.flush()
        db.add(
            LexiconTerm(
                lexicon_id=lexicon.id,
                term=custom_term,
                term_norm=normalize_text_1to1(custom_term),
                category="占位分类",
                note="占位替换建议",
            )
        )
        db.add(
            LexiconBanRule(
                id="rule-custom",
                user_id=USER_ID,
                rule_key="custom:test-rule",
                name="占位自建规则",
                ban_refs=[
                    {"lexicon_key": "custom:test-lexicon", "mode": "hard_ban"}
                ],
                is_active=True,
            )
        )
        db.add(
            ProjectLexiconConfig(
                project_id=project.id,
                enabled_rule_keys=["rule:wuxia", "custom:test-rule"],
                exempt_terms=["神识"],
                script_mode="zh-Hant",
            )
        )
        await db.commit()

        chapter = _make_chapter(
            "chap-exempt",
            project.id,
            1,
            "他放出神识，催动占位独门秘术，手中长剑泛着气机。",
        )
        result = await scan_single_chapter(
            USER_ID, project, chapter, db, override_dir=empty_override
        )

    assert result["script_mode"] == "zh-Hant"

    hard_terms = {hit["term"] for hit in result["hard_hits"]}
    # 项目级 exempt_terms 必须放行「神识」。
    assert "神识" not in hard_terms

    custom_hit = next(
        hit for hit in result["hard_hits"] if hit["term"] == custom_term
    )
    # custom:* 词库的内部 cfl 前缀绝不能泄漏给前端。
    assert custom_hit["sources"] == ["custom:test-lexicon"]
    assert custom_hit["snippet"]
    assert custom_term in custom_hit["snippet"]

    serialized = json.dumps(result, ensure_ascii=False)
    assert "lexicon:__custom__:" not in serialized
    assert all(
        not key.startswith("lexicon:__custom__:")
        for key in result["effective_ban_refs"]
    )
    assert all(
        not key.startswith("lexicon:__custom__:")
        for key in result["allowed_lexicon_keys"]
    )

    # 纯简体正文在 zh-Hant 模式下应被检出为简繁混写。
    script_chars = {hit["char"] for hit in result["script_hits"]}
    assert "剑" in script_chars
    assert "气" in script_chars


# ---------------------------------------------------------------------------
# 4. PlotAnalyzer 接线：硬禁词合流、Prompt 零词库、调用点透传
# ---------------------------------------------------------------------------


def _canned_analysis() -> dict:
    return {
        "plot_stage": "发展",
        "conflict": {"level": 3, "types": ["人与人"]},
        "emotional_arc": {
            "primary_emotion": "紧张",
            "intensity": 5,
            "start": 0.3,
            "middle": 0.7,
            "end": 0.5,
        },
        "hooks": [],
        "foreshadows": [],
        "plot_points": [],
        "character_states": [],
        "organization_states": [],
        "scenes": [],
        "pacing": "moderate",
        "dialogue_ratio": 0.3,
        "description_ratio": 0.3,
        "scores": {"overall": 8, "pacing": 8, "engagement": 8, "coherence": 8},
        "suggestions": [],
        "editorial_issues": [],
        "style_warnings": [],
    }


@pytest.mark.anyio
async def test_plot_analyzer_receives_project_scanner_and_prompt_contains_no_lexicon_terms(
    tmp_path,
):
    invalidate_lexicon_caches()
    empty_override = tmp_path / "no_override"
    captured: dict = {}

    class _FakeAIService:
        def _clean_json_response(self, text: str) -> str:
            return text

        async def generate_text_stream(self, **kwargs):
            captured["prompt"] = kwargs.get("prompt", "")
            yield json.dumps(_canned_analysis(), ensure_ascii=False)

    async with _db(tmp_path) as db:
        project = _make_project("武侠")
        db.add(project)
        await db.commit()

        scanner, script_mode, _meta = await resolve_project_scanner(
            USER_ID, project, db, override_dir=empty_override
        )

    assert isinstance(scanner, CompiledScanner)
    assert script_mode == "zh-Hans"

    analyzer = PlotAnalyzer(_FakeAIService())
    result = await analyzer.analyze_chapter(
        chapter_number=1,
        title="第一章",
        content="他运转神识探查四周。",
        word_count=10,
        genre="武侠",
        script_mode=script_mode,
        static_scanner=scanner,
        max_retries=1,
    )

    assert result is not None
    issues = result.get("editorial_issues") or []
    assert any(
        issue.get("term") == "神识" and issue.get("source") == "static_checker"
        for issue in issues
    )

    prompt = captured["prompt"]
    # 词库条目/内部键绝不能进入 Prompt；这里选取正文中不存在的词库词条做哨兵。
    assert "lexicon:" not in prompt
    assert "hard_ban" not in prompt
    assert "元婴" not in prompt
    assert "筑基" not in prompt
    assert "金丹" not in prompt

    # 调用点静态核验：chapters.py / memories.py 必须显式透传扫描器与模式。
    for relative in ("app/api/chapters.py", "app/api/memories.py"):
        source = (BACKEND_DIR / relative).read_text(encoding="utf-8")
        assert "resolve_project_scanner" in source
        assert "static_scanner=static_scanner" in source
        assert "script_mode=script_mode" in source


@pytest.mark.anyio
async def test_memories_route_passes_project_scanner_to_plot_analyzer(
    tmp_path, monkeypatch
):
    invalidate_lexicon_caches()
    captured: dict = {}

    async def fake_analyze_chapter(self, **kwargs):
        captured.update(kwargs)
        return None  # 触发路由的失败分支，避免执行后续落库/向量写入

    def fake_create_user_ai_service(**kwargs):
        return SimpleNamespace(
            user_id=kwargs.get("user_id"),
            db_session=kwargs.get("db_session"),
        )

    monkeypatch.setattr(PlotAnalyzer, "analyze_chapter", fake_analyze_chapter)
    monkeypatch.setattr(
        memories_api, "create_user_ai_service", fake_create_user_ai_service
    )

    async with _db(tmp_path) as db:
        project = _make_project("武侠", project_id="proj-memories-wire")
        chapter = _make_chapter(
            "chap-memories-wire",
            project.id,
            1,
            "他运转神识探查四周。",
        )
        settings = Settings(
            id="settings-memories-wire",
            user_id=USER_ID,
            api_provider="openai",
            api_key="test-key",
            api_base_url="http://example.invalid/v1",
            llm_model="test-model",
        )
        db.add_all([project, chapter, settings])
        await db.commit()

        request = SimpleNamespace(state=SimpleNamespace(user_id=USER_ID))
        with pytest.raises(ApiError):
            await memories_api.analyze_chapter(
                project_id=project.id,
                chapter_id=chapter.id,
                request=request,
                db=db,
            )

    static_scanner = captured.get("static_scanner")
    assert isinstance(static_scanner, CompiledScanner)
    assert static_scanner.genre == "武侠"
    assert captured.get("script_mode") == "zh-Hans"
