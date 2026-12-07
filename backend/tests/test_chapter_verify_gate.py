"""ChapterVerifyGate L1 单元与临时 SQLite 集成测试。

测试文本全部为中性占位内容（AGENTS.md 脱敏硬约束），不出现任何真实书名、
角色名或小说原文；扫描报告均为本地构造的 ``cfl`` 数据结构。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("ONNX_EMBEDDING_OFFLINE", "1")

import app.database  # noqa: E402,F401  固定模型导入顺序
from cfl.models import MatchHit, ScanReport, ScriptHit

import app.api.chapters as chapters_module  # noqa: E402
from app.api.chapters import (  # noqa: E402
    _run_chapter_generation_bg,
    generate_single_chapter_for_batch,
)
from app.database import Base
from app.models.chapter import Chapter
from app.models.character import Character
from app.models.project import Project
from app.models.relationship import Organization
from app.models.writing_style import WritingStyle
from app.services import chapter_verify_gate as gate
from app.services.chapter_verify_gate import (
    GateReport,
    GateThresholds,
    PatchTarget,
    evaluate_chapter_l1,
    run_chapter_verify_gate_l1,
)
from app.services.style_profile import profile_preset_id


USER_ID = "user-verify-gate"
BACKEND_DIR = Path(__file__).resolve().parents[1]
# 中性填充句（12 字），不含任何套话/结构标记/题材专名。
_PIECE = "他沿着河岸慢慢走了一步。"
_SHARED = "远处的钟声在夜色里缓缓回荡"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def _db(tmp_path: Path, name: str = "verify_gate.db"):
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


def _make_project(project_id: str, genre: str = "") -> Project:
    return Project(id=project_id, user_id=USER_ID, title="占位项目", genre=genre)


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


def _hard_hit(term: str, content: str, sources: tuple[str, ...] = ()) -> MatchHit:
    start = content.index(term)
    return MatchHit(
        term=term,
        matched_text=term,
        start=start,
        end=start + len(term),
        channel="hard_ban",
        sources=sources,
    )


class _StubScanner:
    """记录调用并返回空报告的扫描器替身。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def scan_text(self, text: str, *, label: str = "") -> ScanReport:
        self.calls.append((text, label))
        return ScanReport()


def _patch_scanner(monkeypatch, scanner: _StubScanner) -> None:
    async def _fake_resolve(user_id, project, db, **_kwargs):
        return scanner, "zh-Hans", {}

    monkeypatch.setattr(gate, "resolve_project_scanner", _fake_resolve)


# ---------------------------------------------------------------------------
# 1. 偏移映射、来源优先级、空正文
# ---------------------------------------------------------------------------


def test_offsets_map_to_paragraphs_and_sources_sorted_by_priority():
    content = (
        f"第一段：{_SHARED}，不禁令人心惊。\n\n"
        "第二段：他翻开占位禁词丙的记录，不禁令人心惊。\n\n"
        "第三段：他写下了一个学字，不禁令人心惊。\n\n"
        "第四段：收尾不需要占位内容，不禁令人心惊。"
    )
    scan_report = ScanReport(
        hits=[
            _hard_hit(
                "占位禁词丙",
                content,
                sources=("lexicon:__custom__:placeholder-pack",),
            )
        ],
        script_hits=[
            ScriptHit(
                char="学",
                suggested="學",
                index=content.index("学"),
                mode="zh-Hant",
            )
        ],
    )
    report = evaluate_chapter_l1(
        content,
        scan_report=scan_report,
        recent_chapters=[
            {
                "chapter_number": 1,
                "content": f"前章写道：{_SHARED}，随后散去。",
            }
        ],
    )

    assert report.available is True
    assert report.level == "L1"
    assert report.passed is False
    assert report.hard_hit_count == 1
    assert report.script_hit_count == 1
    assert report.repetition_hit_count == 1
    assert report.cliche_alert_count == 1

    assert [target.source for target in report.patch_targets] == [
        "lexicon",
        "script",
        "repetition",
        "cliche_quota",
    ]
    assert [target.paragraph_index for target in report.patch_targets] == [1, 2, 0, 0]
    assert report.patch_targets[0].severity == "high"
    assert report.patch_targets[3].severity == "medium"

    lexicon_target = report.patch_targets[0]
    assert "占位禁词丙" in lexicon_target.reason
    # 内部 cfl 前缀已还原，且不会把整张词表拼进提示。
    assert "custom:placeholder-pack" in lexicon_target.reason
    assert "lexicon:__custom__:" not in lexicon_target.reason
    assert report.patch_targets[1].matched_text == "学"
    assert report.patch_targets[2].source_chapters == [1]


def test_scan_report_dict_form_and_paragraph_end_offsets():
    content = "段落甲占位文字。\r\n\r\n\r\n段落乙占位文字。"
    end_of_first = content.index("\r")
    report_dict = {
        "hard_hits": [
            {
                "term": "占位词甲",
                "matched_text": "占位词甲",
                "start": end_of_first,  # 正好落在第一段末尾
                "end": end_of_first,
                "sources": ["lexicon:__custom__:pack-x"],
            },
            {
                "term": "占位词乙",
                "matched_text": "占位词乙",
                "start": content.rindex("文字"),
                "end": content.rindex("文字") + 2,
                "sources": [],
            },
        ],
        "script_hits": [],
    }

    report = evaluate_chapter_l1(content, scan_report=report_dict)

    assert report.hard_hit_count == 2
    assert [target.paragraph_index for target in report.patch_targets] == [0, 1]
    assert "custom:pack-x" in report.patch_targets[0].reason
    assert "lexicon:" not in report.patch_targets[1].reason


def test_blank_content_and_clean_content_pass_with_no_targets():
    blank = evaluate_chapter_l1("  \n\r\n   ")
    assert blank.available is True
    assert blank.passed is True
    assert blank.level == "L1"
    assert blank.patch_targets == []
    assert (
        blank.hard_hit_count,
        blank.script_hit_count,
        blank.cliche_alert_count,
        blank.repetition_hit_count,
    ) == (0, 0, 0, 0)

    clean = evaluate_chapter_l1("普通中性占位文本，没有任何附注。", scan_report=ScanReport())
    assert clean.passed is True
    assert clean.patch_targets == []


def test_gate_thresholds_defaults():
    cfg = GateThresholds()
    assert cfg.cliche_min_count == 4
    assert cfg.cliche_min_per_10k == 8.0
    assert cfg.structural_marker_min_count == 3
    assert cfg.structural_marker_min_per_10k == 6.0
    assert cfg.em_dash_min_count == 8
    assert cfg.em_dash_min_per_10k == 20.0
    assert cfg.recent_chapter_window == 10


def test_source_priority_exported_with_contract_l2_before_cliche():
    assert "SOURCE_PRIORITY" in gate.__all__
    assert gate.SOURCE_PRIORITY["contract_l2"] < gate.SOURCE_PRIORITY["cliche_quota"]
    assert gate.SOURCE_PRIORITY == {
        "lexicon": 0,
        "script": 1,
        "repetition": 2,
        "contract_l2": 3,
        "cliche_quota": 4,
    }
    assert gate._SOURCE_PRIORITY == gate.SOURCE_PRIORITY


def test_patch_target_to_dict_copies_source_chapters():
    target = PatchTarget(
        paragraph_index=0,
        source="repetition",
        severity="high",
        reason="占位原因",
        fix_hint="占位建议",
        matched_text="占位片段",
        source_chapters=[1, 2],
    )
    payload = target.to_dict()
    payload["source_chapters"].append(3)
    assert target.source_chapters == [1, 2]


# ---------------------------------------------------------------------------
# 2. 双阈值（套话 / 结构标记）
# ---------------------------------------------------------------------------


def test_short_chapter_two_occurrences_do_not_raise_alert():
    content = _PIECE * 40 + "顿时他停下脚步，又顿时回过头来。"
    assert content.count("顿时") == 2

    report = evaluate_chapter_l1(content)

    assert report.cliche_alert_count == 0
    assert report.passed is True


def test_long_chapter_scattered_phrase_below_density_does_not_raise_alert():
    content = "".join(_PIECE * 208 + "顿时。" for _ in range(4))
    assert content.count("顿时") == 4
    effective_chars = len("".join(content.split()))
    assert 4 / effective_chars * 10000.0 < 8.0

    report = evaluate_chapter_l1(content)

    assert report.cliche_alert_count == 0
    assert report.patch_targets == []


def test_clustered_cliche_hits_both_thresholds_and_locates_paragraph():
    paragraph_zero = _PIECE * 20
    clustered = "他忽然回过神来，回想片刻，又回过神来，紧接着回过神来，最后再回过神来。"
    content = "\n\n".join([paragraph_zero, clustered, _PIECE * 20])

    report = evaluate_chapter_l1(content)

    assert report.cliche_alert_count == 1
    assert report.passed is False
    assert len(report.patch_targets) == 1
    target = report.patch_targets[0]
    assert target.source == "cliche_quota"
    assert target.severity == "medium"
    assert target.matched_text == "回过神来"
    assert target.paragraph_index == 1
    assert "回过神来" in target.reason


def test_structural_marker_thresholds_are_independent():
    content = "他瞳孔一缩。她瞳孔一缩。众人瞳孔一缩。"
    report = evaluate_chapter_l1(content)
    assert report.cliche_alert_count == 1
    assert [target.matched_text for target in report.patch_targets] == ["瞳孔一缩"]

    below = evaluate_chapter_l1("他瞳孔一缩。她瞳孔一缩。")
    assert below.cliche_alert_count == 0


def test_em_dash_five_times_in_3500_chars_passes_while_eight_triggers_alert():
    # 约 3,500 字中性正文出现 5 次「——」不应触发 cliche_quota
    base_paragraph = _PIECE * 58  # 696 字
    five_dash_content = "\n\n".join(
        f"{base_paragraph}他说到一半——又停住了。" for _ in range(5)
    )
    effective_five = len("".join(five_dash_content.split()))
    assert 3400 <= effective_five <= 3700
    assert five_dash_content.count("——") == 5

    five_report = evaluate_chapter_l1(five_dash_content)
    assert five_report.cliche_alert_count == 0
    assert five_report.passed is True

    # 约 3,500 字中性正文出现 8 次「——」（密度 >= 20/万字）应触发 medium 级别 cliche_quota
    base_eight = _PIECE * 36  # 432 字
    eight_dash_content = "\n\n".join(
        f"{base_eight}他说到一半——又停住了。" for _ in range(8)
    )
    effective_eight = len("".join(eight_dash_content.split()))
    assert 3400 <= effective_eight <= 3700
    assert eight_dash_content.count("——") == 8
    assert 8 / effective_eight * 10000.0 >= 20.0

    eight_report = evaluate_chapter_l1(eight_dash_content)
    assert eight_report.cliche_alert_count == 1
    assert eight_report.passed is False
    assert len(eight_report.patch_targets) == 1
    assert eight_report.patch_targets[0].source == "cliche_quota"
    assert eight_report.patch_targets[0].severity == "medium"
    assert eight_report.patch_targets[0].matched_text == "——"


def test_em_dash_calibration_preserves_text_structural_marker_thresholds():
    # 其余文字类 STRUCTURAL_AI_MARKERS（如「顿了顿」）3 次且密度 >= 6/万字仍正常报警
    filler = _PIECE * 90  # 1,080 字，3 段共约 3,270 字，3/3270*10000 ≈ 9.2 >= 6.0
    content = "\n\n".join(f"{filler}他顿了顿，继续往前。" for _ in range(3))
    effective = len("".join(content.split()))
    assert 3 / effective * 10000.0 >= 6.0

    report = evaluate_chapter_l1(content)
    assert report.cliche_alert_count == 1
    assert report.passed is False
    assert report.patch_targets[0].source == "cliche_quota"
    assert report.patch_targets[0].severity == "medium"
    assert report.patch_targets[0].matched_text == "顿了顿"


def test_overlapping_phrase_is_counted_once_in_structural_group():
    content = "他深吸一口气。她又深吸一口气。他再次深吸一口气。最后深吸一口气。"

    report = evaluate_chapter_l1(content)

    assert report.cliche_alert_count == 1
    assert len(report.patch_targets) == 1
    assert report.patch_targets[0].matched_text == "深吸一口气"


# ---------------------------------------------------------------------------
# 3. 作者语感词豁免
# ---------------------------------------------------------------------------


def test_author_exempt_terms_suppress_cliche_alert():
    content = "他若有所思，随后若有所思，接着若有所思，最后若有所思。"

    flagged = evaluate_chapter_l1(content)
    assert flagged.cliche_alert_count == 1

    exempted = evaluate_chapter_l1(content, author_exempt_terms=["若有所思", "占位无关词"])
    assert exempted.cliche_alert_count == 0
    assert exempted.passed is True


# ---------------------------------------------------------------------------
# 4. 跨章复读
# ---------------------------------------------------------------------------


def test_cross_chapter_repetition_merged_into_patch_targets():
    content = f"开场段落。\n\n{_SHARED}。\n\n收尾段落。"
    recent = [
        {"chapter_number": 2, "content": f"上章：{_SHARED}，然后安静。"},
        {"chapter_number": 1, "content": f"上上章：{_SHARED}，也安静。"},
    ]

    report = evaluate_chapter_l1(content, recent_chapters=recent)

    assert report.repetition_hit_count == 1
    repetition_targets = [
        target for target in report.patch_targets if target.source == "repetition"
    ]
    assert len(repetition_targets) == 1
    target = repetition_targets[0]
    assert target.paragraph_index == 1
    assert target.severity == "high"
    assert set(target.source_chapters) == {1, 2}
    assert target.to_dict()["source_chapters"] == target.source_chapters

    masked = evaluate_chapter_l1(
        content, recent_chapters=recent, exempt_entities=[_SHARED]
    )
    assert masked.repetition_hit_count == 0


# ---------------------------------------------------------------------------
# 5. 真实临时 SQLite 集成
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_run_gate_collects_recent_chapters_and_exempt_entities(
    tmp_path, monkeypatch
):
    async with _db(tmp_path) as db:
        project = _make_project("proj-gate-collect")
        db.add(project)
        await db.flush()

        current = _make_chapter(
            "chap-current", project.id, 4, "当前章节的中性占位正文。"
        )
        old_chapters = [
            _make_chapter(f"chap-old-{number}", project.id, number, "旧章节占位正文。")
            for number in (1, 2, 3)
        ]
        whitespace_chapter = _make_chapter("chap-blank", project.id, 2, "   ")
        future_chapter = _make_chapter("chap-future", project.id, 5, "未来章节占位正文。")
        db.add_all([current, *old_chapters, whitespace_chapter, future_chapter])

        hero = Character(
            id="char-hero",
            project_id=project.id,
            name="占位角色甲",
            aliases=json.dumps(["别名甲", "别名乙"], ensure_ascii=False),
        )
        hero_two = Character(
            id="char-hero-two",
            project_id=project.id,
            name="占位角色乙",
            aliases="别名丙、别名丁",
        )
        org_character = Character(
            id="char-org",
            project_id=project.id,
            name="占位组织甲",
            is_organization=True,
        )
        db.add_all([hero, hero_two, org_character])
        await db.flush()
        db.add(
            Organization(
                id="org-placeholder",
                character_id=org_character.id,
                project_id=project.id,
                location="占位地点甲",
            )
        )
        await db.commit()

        captured: dict = {}

        def _fake_evaluate(content, **kwargs):
            captured["content"] = content
            captured.update(kwargs)
            return GateReport(available=True, passed=True, level="L1")

        scanner = _StubScanner()
        monkeypatch.setattr(gate, "evaluate_chapter_l1", _fake_evaluate)
        _patch_scanner(monkeypatch, scanner)

        result = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=project,
            chapter=current,
            content=current.content,
        )
        first_numbers = [
            item["chapter_number"] for item in captured["recent_chapters"]
        ]
        narrowed = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=project,
            chapter=current,
            content=current.content,
            thresholds=GateThresholds(recent_chapter_window=2),
        )
        narrowed_numbers = [
            item["chapter_number"] for item in captured["recent_chapters"]
        ]

    assert result["available"] is True
    assert narrowed["available"] is True
    assert first_numbers == [3, 2, 1]  # 空内容章被过滤，未来章与当前章被排除
    assert narrowed_numbers == [3, 2]  # 窗口按配置收窄到 2 章
    assert result["passed"] is True
    assert scanner.calls and scanner.calls[0][0] == current.content
    assert captured["content"] == current.content

    entities = set(captured["exempt_entities"])
    assert {
        "占位角色甲",
        "别名甲",
        "别名乙",
        "占位角色乙",
        "别名丙",
        "别名丁",
        "占位组织甲",
        "占位地点甲",
    } <= entities
    assert captured["author_exempt_terms"] == []


@pytest.mark.anyio
async def test_run_gate_uses_style_content_and_persisted_signature_words(
    tmp_path, monkeypatch
):
    content = "他若有所思，随后若有所思，接着若有所思，最后若有所思。"
    scanner = _StubScanner()

    async with _db(tmp_path) as db:
        project = _make_project("proj-gate-style")
        chapter = _make_chapter("chap-style", project.id, 1, content)
        db.add_all([project, chapter])
        await db.commit()

        _patch_scanner(monkeypatch, scanner)

        baseline = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=project,
            chapter=chapter,
            content=content,
        )
        assert baseline["cliche_alert_count"] == 1
        assert baseline["passed"] is False

        style_content = (
            "## 整体印象\n占位画像描述\n\n"
            "作者高频语感词：若有所思、缓缓\n"
        )
        with_style = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=project,
            chapter=chapter,
            content=content,
            style_content=style_content,
        )
        assert with_style["cliche_alert_count"] == 0
        assert with_style["passed"] is True

        db.add(
            WritingStyle(
                user_id=USER_ID,
                name="占位画像",
                style_type="profile",
                preset_id=profile_preset_id(project.id),
                prompt_content="占位提示词内容",
                profile_json=json.dumps(
                    {"fingerprint": {"signature_words": ["若有所思"]}},
                    ensure_ascii=False,
                ),
            )
        )
        await db.commit()

        from_profile = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=project,
            chapter=chapter,
            content=content,
        )

    assert from_profile["cliche_alert_count"] == 0
    assert from_profile["passed"] is True


@pytest.mark.anyio
async def test_run_gate_degrades_safely_when_scanner_raises(tmp_path, monkeypatch):
    async with _db(tmp_path) as db:
        project = _make_project("proj-gate-degrade")
        chapter = _make_chapter("chap-degrade", project.id, 1, "中性占位正文。")
        db.add_all([project, chapter])
        await db.commit()

        async def _boom(user_id, project, db, **_kwargs):
            raise RuntimeError("敏感正文片段不应泄露到报告")

        monkeypatch.setattr(gate, "resolve_project_scanner", _boom)
        degraded = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=project,
            chapter=chapter,
            content=chapter.content,
        )

        no_db = await run_chapter_verify_gate_l1(
            None,
            user_id=USER_ID,
            project=project,
            chapter=chapter,
            content=chapter.content,
        )

    assert degraded["available"] is False
    assert degraded["passed"] is True
    assert degraded["patch_targets"] == []
    assert degraded["error"] == "RuntimeError"
    assert "敏感正文片段" not in degraded["error"]

    assert no_db["available"] is False
    assert no_db["passed"] is True
    assert no_db["patch_targets"] == []


@pytest.mark.anyio
async def test_gate_is_genre_agnostic_across_multiple_genres(tmp_path, monkeypatch):
    chinese_clustered = "他不禁停下脚步。她不禁回头看了一眼。众人不禁沉默。最后他不禁叹了口气。"
    english_content = "The quiet river bends beneath a pale moon while the old bell rings twice."
    scanner = _StubScanner()
    _patch_scanner(monkeypatch, scanner)

    reports: dict[str, dict] = {}
    async with _db(tmp_path) as db:
        for genre in ("", "科幻", "历史"):
            project_id = f"proj-gate-genre-{genre or 'blank'}"
            project = _make_project(project_id, genre=genre)
            chapter = _make_chapter(
                f"chap-{project_id}", project_id, 1, chinese_clustered
            )
            db.add_all([project, chapter])
            await db.commit()
            reports[genre] = await run_chapter_verify_gate_l1(
                db,
                user_id=USER_ID,
                project=project,
                chapter=chapter,
                content=chinese_clustered,
            )

        english_project = _make_project("proj-gate-genre-en", genre="")
        english_chapter = _make_chapter(
            "chap-en", english_project.id, 1, english_content
        )
        db.add_all([english_project, english_chapter])
        await db.commit()
        english_report = await run_chapter_verify_gate_l1(
            db,
            user_id=USER_ID,
            project=english_project,
            chapter=english_chapter,
            content=english_content,
        )

    signatures = {
        (
            report["passed"],
            report["hard_hit_count"],
            report["script_hit_count"],
            report["cliche_alert_count"],
            report["repetition_hit_count"],
        )
        for report in reports.values()
    }
    assert len(signatures) == 1
    assert signatures.pop()[3] == 1  # 同一正文在不同题材下结果完全一致

    assert english_report["cliche_alert_count"] == 0
    assert english_report["repetition_hit_count"] == 0
    assert english_report["patch_targets"] == []

    # 零硬编码守卫：门禁与复读检测模块均不得出现任何题材名。
    for rel_path in (
        "app/services/chapter_verify_gate.py",
        "app/services/repetition_detector.py",
    ):
        source = (BACKEND_DIR / rel_path).read_text(encoding="utf-8")
        for genre_token in ("武侠", "科幻", "历史", "玄幻", "都市", "仙侠"):
            assert genre_token not in source


def test_cross_group_substring_phrase_is_not_double_reported():
    # 「眼中闪过一丝」包含「闪过一丝」，统一长词优先掩码后只告警一次
    content = (
        "他眼中闪过一丝疑惑。她眼中闪过一丝惊讶。"
        "众人眼中闪过一丝迟疑。对方眼中闪过一丝冷意。"
    )
    report = evaluate_chapter_l1(content)
    assert report.cliche_alert_count == 1
    assert len(report.patch_targets) == 1
    assert report.patch_targets[0].matched_text == "眼中闪过一丝"


# ---------------------------------------------------------------------------
# 6. 生成路径接入：后台生成 / 批量生成（只读、非阻塞、写锁外）
# ---------------------------------------------------------------------------

# 生成正文包含与第 1 章相同的 13 字片段，触发真实的跨章复读命中。
_GENERATED_CHUNKS = [_PIECE, _SHARED, "。"]
# 降级路径仍应完成落库：正文含中性占位，不含任何敏感原文。
_EXPECTED_CONTENT_MARKER = _PIECE


class _RecordingAIService:
    """AI 调用边界桩：记录 prompt，绝不触达真实模型或网络。"""

    default_model = "placeholder-model"

    def __init__(self, chunks=None):
        self.chunks = list(chunks or _GENERATED_CHUNKS)
        self.prompts: list[str] = []
        self.stream_kwargs: list[dict] = []

    async def resolve_full_book_budget_chars(self, model=None) -> int:
        return 600000

    async def generate_text_stream(self, *, prompt, **kwargs):
        self.prompts.append(prompt)
        self.stream_kwargs.append(kwargs)
        for chunk in self.chunks:
            yield chunk


class _RecordingTracker:
    """后台任务进度追踪桩：记录 set_result / error。"""

    def __init__(self):
        self.results: list[dict] = []
        self.errors: list[tuple] = []

    async def loading(self, *args, **kwargs):
        return None

    async def preparing(self, *args, **kwargs):
        return None

    async def generating(self, *args, **kwargs):
        return None

    async def generating_chunk(self, *args, **kwargs):
        return None

    async def saving(self, *args, **kwargs):
        return None

    async def analyzing(self, *args, **kwargs):
        return None

    async def complete(self, *args, **kwargs):
        return None

    async def set_result(self, result, *args, **kwargs):
        self.results.append(result)

    async def check_cancelled(self):
        return False

    async def error(self, *args, **kwargs):
        self.errors.append((args, kwargs))


async def _seed_generation_project(db, project_id: str):
    """播种 1 个项目和 2 章：第 1 章含共享片段，第 2 章为空。"""
    project = _make_project(project_id)
    project.outline_mode = "one-to-many"
    chapter_one = _make_chapter(
        f"{project_id}-ch1",
        project_id,
        1,
        f"开场占位段落。\n\n{_SHARED}，随后安静下来。",
    )
    chapter_two = _make_chapter(f"{project_id}-ch2", project_id, 2, "")
    db.add_all([project, chapter_one, chapter_two])
    await db.commit()
    return project, chapter_one, chapter_two


async def _fetch_chapter(db, chapter_id: str) -> Chapter:
    return (
        await db.execute(select(Chapter).where(Chapter.id == chapter_id))
    ).scalar_one()


@pytest.fixture
def generation_stubs(monkeypatch):
    """后台/批量生成所需的外围桩：扫描器、分析管线、伏笔自动标记。"""
    scanner = _StubScanner()
    _patch_scanner(monkeypatch, scanner)

    async def _noop_analysis(**kwargs):
        return True

    monkeypatch.setattr(
        chapters_module, "analyze_chapter_background", _noop_analysis
    )

    async def _noop_plant(**kwargs):
        return {"planted_count": 0}

    monkeypatch.setattr(
        chapters_module.foreshadow_service,
        "auto_plant_pending_foreshadows",
        _noop_plant,
    )
    return scanner


@pytest.mark.anyio
async def test_background_generation_emits_gate_report_and_warns(
    tmp_path, monkeypatch, generation_stubs, caplog
):
    async with _db(tmp_path, "bg_gate.db") as db:
        _project, _chapter_one, chapter_two = await _seed_generation_project(
            db, "proj-bg-gate"
        )
        tracker = _RecordingTracker()
        with caplog.at_level(logging.WARNING, logger="app.api.chapters"):
            await _run_chapter_generation_bg(
                task_input={
                    "chapter_id": chapter_two.id,
                    "target_word_count": 10,
                },
                db=db,
                ai_service=_RecordingAIService(),
                tracker=tracker,
                user_id=USER_ID,
                task_id="task-bg-gate",
            )
        saved = await _fetch_chapter(db, chapter_two.id)

    assert tracker.errors == []
    assert len(tracker.results) == 1
    gate_report = tracker.results[0]["gate_report"]
    assert gate_report["available"] is True
    assert gate_report["passed"] is False
    assert gate_report["repetition_hit_count"] >= 1
    assert gate_report["patch_targets"]
    assert "elapsed_ms" in gate_report
    assert _EXPECTED_CONTENT_MARKER in saved.content

    warnings = [
        record.getMessage()
        for record in caplog.records
        if "章节门禁 L1 未通过" in record.getMessage()
    ]
    assert warnings, "未通过的门禁必须输出精简 WARNING"
    assert all(_SHARED not in message for message in warnings)


@pytest.mark.anyio
async def test_batch_generation_returns_gate_report_outside_write_lock(
    tmp_path, monkeypatch, generation_stubs
):
    real_gate = chapters_module.run_chapter_verify_gate_l1
    observed: dict = {}

    async def _spy(*args, **kwargs):
        observed["locked"] = lock.locked()
        return await real_gate(*args, **kwargs)

    monkeypatch.setattr(chapters_module, "run_chapter_verify_gate_l1", _spy)

    async with _db(tmp_path, "batch_gate.db") as db:
        _project, _chapter_one, chapter_two = await _seed_generation_project(
            db, "proj-batch-gate"
        )
        lock = asyncio.Lock()
        result = await generate_single_chapter_for_batch(
            db_session=db,
            chapter=chapter_two,
            user_id=USER_ID,
            style_id=None,
            target_word_count=10,
            ai_service=_RecordingAIService(),
            write_lock=lock,
        )
        saved = await _fetch_chapter(db, chapter_two.id)

    assert observed["locked"] is False, "门禁必须在写锁之外执行"
    assert {"summary", "style_check", "gate_report"} <= set(result)
    gate_report = result["gate_report"]
    assert gate_report["passed"] is False
    assert gate_report["patch_targets"]
    assert "elapsed_ms" in gate_report
    assert _EXPECTED_CONTENT_MARKER in saved.content


@pytest.mark.anyio
async def test_generation_gate_failure_degrades_without_breaking_save(
    tmp_path, monkeypatch, generation_stubs
):
    async def _boom(*args, **kwargs):
        raise RuntimeError("敏感正文片段不应泄露")

    monkeypatch.setattr(chapters_module, "run_chapter_verify_gate_l1", _boom)

    async with _db(tmp_path, "bg_degrade.db") as db:
        _project, _chapter_one, chapter_two = await _seed_generation_project(
            db, "proj-degrade-bg"
        )
        tracker = _RecordingTracker()
        await _run_chapter_generation_bg(
            task_input={"chapter_id": chapter_two.id, "target_word_count": 10},
            db=db,
            ai_service=_RecordingAIService(),
            tracker=tracker,
            user_id=USER_ID,
            task_id="task-bg-degrade",
        )
        saved_bg = await _fetch_chapter(db, chapter_two.id)

    assert tracker.errors == []
    assert len(tracker.results) == 1
    background_report = tracker.results[0]["gate_report"]
    assert background_report["available"] is False
    assert background_report["passed"] is True
    assert background_report["patch_targets"] == []
    assert background_report["error"] == "RuntimeError"
    assert "敏感正文片段" not in background_report["error"]
    assert _EXPECTED_CONTENT_MARKER in saved_bg.content

    async with _db(tmp_path, "batch_degrade.db") as db:
        _project, _chapter_one, chapter_two = await _seed_generation_project(
            db, "proj-degrade-batch"
        )
        result = await generate_single_chapter_for_batch(
            db_session=db,
            chapter=chapter_two,
            user_id=USER_ID,
            style_id=None,
            target_word_count=10,
            ai_service=_RecordingAIService(),
            write_lock=asyncio.Lock(),
        )
        saved_batch = await _fetch_chapter(db, chapter_two.id)

    batch_report = result["gate_report"]
    assert batch_report["available"] is False
    assert batch_report["passed"] is True
    assert batch_report["patch_targets"] == []
    assert batch_report["error"] == "RuntimeError"
    assert _EXPECTED_CONTENT_MARKER in saved_batch.content
