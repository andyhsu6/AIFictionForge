"""issue #242 P0：拆书导入世界设定抽取校验与模板（无网络、无 AI）。"""
import asyncio
from types import SimpleNamespace

import pytest

import app.services.book_import_service as bis
from app.services.book_import_service import (
    BookImportService,
    _clean_extracted_world_values,
    _render_existing_world,
)
from app.services.import_validators import (
    WORLD_EXTRACTION_NOT_MENTIONED,
    sanitize_characters_batch,
    sanitize_relationships,
    sanitize_world_building_extraction,
    validate_world_building_extraction,
)
from app.services.prompt_service import PromptService


CHAPTER_TEXT = (
    "占位城由占位议会统治。占位战争结束为元年，城市开始重建。"
    "夜色下的占位城常年弥漫着铁锈味。占位议会规定，所有外来者必须登记。"
)


def _chapters():
    return [SimpleNamespace(chapter_number=1, content=CHAPTER_TEXT)]


def _valid_payload():
    return {
        "time_period": "占位纪元第七年，以占位战争结束为元年，占位议会开始重建占位城，社会秩序仍未稳定。",
        "location": "占位城（原文地名）位于占位平原，由占位议会管辖，城墙分内外两层，夜间封锁外城。",
        "atmosphere": "夜色下的占位城常年弥漫铁锈味，压抑而冷硬，占位议会控制夜间通行，居民情绪紧绷。",
        "rules": "占位议会规定所有外来者必须登记；违反者将被占位卫队驱逐出占位城，城内禁止私斗。",
        "evidence": {
            "time_period": [{"chapter": 1, "quote": "占位战争结束为元年"}],
            "location": [{"chapter": 1, "quote": "占位城由占位议会统治"}],
            "atmosphere": [{"chapter": 1, "quote": "夜色下的占位城常年弥漫着铁锈味"}],
            "rules": [{"chapter": 1, "quote": "所有外来者必须登记"}],
        },
    }


def test_valid_extraction_passes():
    validate_world_building_extraction(_valid_payload(), _chapters())


def test_quote_must_appear_verbatim_in_chapter():
    payload = _valid_payload()
    payload["evidence"]["location"][0]["quote"] = "占位城外有一片黑森林"
    with pytest.raises(ValueError, match="逐字找到"):
        validate_world_building_extraction(payload, _chapters())


def test_missing_evidence_is_rejected():
    payload = _valid_payload()
    payload["evidence"].pop("rules")
    with pytest.raises(ValueError, match="缺少 evidence"):
        validate_world_building_extraction(payload, _chapters())


def test_generic_label_is_rejected():
    payload = _valid_payload()
    payload["atmosphere"] = "一个充满冒险与未知的世界，读者会感到紧张。"
    with pytest.raises(ValueError, match="空泛标签"):
        validate_world_building_extraction(payload, _chapters())


def test_not_mentioned_field_is_exempt_from_evidence():
    payload = _valid_payload()
    payload["atmosphere"] = WORLD_EXTRACTION_NOT_MENTIONED
    payload["evidence"].pop("atmosphere")
    validate_world_building_extraction(payload, _chapters())


def test_unknown_chapter_number_is_rejected():
    payload = _valid_payload()
    payload["evidence"]["rules"][0]["chapter"] = 99
    with pytest.raises(ValueError, match="不在本次导入章节范围内"):
        validate_world_building_extraction(payload, _chapters())


def test_extraction_template_formats_and_is_registered():
    prompt = PromptService.format_prompt(
        PromptService.WORLD_BUILDING_EXTRACTION,
        title="占位书名",
        genre="占位类型",
        theme="占位主题",
        description="占位简介",
        full_book_context="【第1章 占位】占位正文",
        existing_world="",
    )
    assert "占位书名" in prompt
    assert "原文未提及" in prompt
    assert '"evidence"' in prompt


def test_extraction_template_is_listed_in_metadata():
    definitions = PromptService.get_all_system_templates()
    keys = {item.get("template_key") for item in definitions}
    assert "WORLD_BUILDING_EXTRACTION" in keys


def test_render_existing_world_skips_empty_fields():
    project = SimpleNamespace(
        world_time_period="占位纪元第七年",
        world_location="",
        world_atmosphere=None,
        world_rules="占位议会规定",
    )
    rendered = _render_existing_world(project)
    assert "占位纪元第七年" in rendered
    assert "占位议会规定" in rendered
    assert "地理位置" not in rendered


def test_not_mentioned_marker_is_not_persisted():
    cleaned = _clean_extracted_world_values(
        {
            "time_period": "占位纪元第七年，占位议会统治占位城。",
            "location": WORLD_EXTRACTION_NOT_MENTIONED,
            "atmosphere": "",
            "rules": None,
        }
    )
    assert set(cleaned) == {"world_time_period"}


def test_embedded_not_mentioned_does_not_bypass_evidence():
    payload = _valid_payload()
    payload["rules"] = (
        "占位议会规定所有外来者必须登记，原文未提及之外的情况不得编造，以上内容刻意写长以通过长度检查。"
    )
    payload["evidence"].pop("rules")
    with pytest.raises(ValueError, match="不得在段落中夹带"):
        validate_world_building_extraction(payload, _chapters())


def test_normalize_strips_trailing_not_mentioned_clause_and_passes():
    payload = _valid_payload()
    payload["time_period"] = (
        "占位城所在的当代都市现代社会，城市公共交通与写字楼通勤体系高度发达，具体年份原文未提及。"
    )
    payload["location"] = WORLD_EXTRACTION_NOT_MENTIONED
    payload["atmosphere"] = WORLD_EXTRACTION_NOT_MENTIONED
    payload["rules"] = WORLD_EXTRACTION_NOT_MENTIONED
    payload["evidence"] = {
        "time_period": [
            {"chapter": 1, "quote": "清晨闹钟还没响，地铁站挤满上班族"}
        ]
    }
    chapters = [
        SimpleNamespace(
            chapter_number=1,
            content="清晨闹钟还没响，地铁站挤满上班族，占位城开启新一天。",
        )
    ]

    validate_world_building_extraction(payload, chapters)

    assert "原文未提及" not in payload["time_period"]
    assert "当代都市" in payload["time_period"]


def test_normalize_only_not_mentioned_variant_collapses_to_marker():
    payload = {
        "time_period": "具体年代原文未提及。",
        "location": WORLD_EXTRACTION_NOT_MENTIONED,
        "atmosphere": WORLD_EXTRACTION_NOT_MENTIONED,
        "rules": WORLD_EXTRACTION_NOT_MENTIONED,
        "evidence": {},
    }

    validate_world_building_extraction(payload, _chapters())

    assert payload["time_period"] == WORLD_EXTRACTION_NOT_MENTIONED


def test_normalize_still_rejects_missing_evidence_after_strip():
    payload = _valid_payload()
    payload["time_period"] = (
        "占位城所在的当代都市现代社会，城市公共交通与写字楼通勤体系高度发达，具体年份原文未提及。"
    )
    payload["evidence"] = {}

    with pytest.raises(ValueError, match="缺少 evidence"):
        validate_world_building_extraction(payload, _chapters())


def test_world_building_extraction_uses_low_reasoning_and_no_hardcoded_max_tokens(monkeypatch):
    async def fake_get_template(name, user_id=None, db=None):
        return PromptService.WORLD_BUILDING_EXTRACTION

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    calls: list[dict] = []
    payload = _valid_payload()

    class _FakeAI:
        default_model = "stub-model"

        async def resolve_full_book_budget_chars(self, model_name=None):
            return 200000

        async def call_with_json_retry(self, **kwargs):
            calls.append(kwargs)
            validator = kwargs.get("validator")
            if validator:
                validator(payload)
            return payload

    project = SimpleNamespace(
        title="占位书名",
        genre="占位类型",
        theme="占位主题",
        description="占位简介",
        world_time_period="",
        world_location="",
        world_atmosphere="",
        world_rules="",
        ai_world_profile_snapshot=None,
        world_facts=None,
    )

    chapters = [
        SimpleNamespace(
            chapter_number=1,
            title="第1章 占位",
            content=CHAPTER_TEXT,
            summary=None,
        )
    ]

    async def run():
        return await BookImportService()._generate_world_building_from_project(
            db=None,
            user_id="user-1",
            project=project,
            ai_service=_FakeAI(),
            chapters=chapters,
            extraction_mode=True,
        )

    updated = asyncio.run(run())

    assert updated == 1
    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs.get("reasoning_effort") == "low"
    assert "max_tokens" not in kwargs
    assert kwargs.get("validator_max_retries") == 0


def test_world_building_sanitization_drops_single_bad_quote_and_keeps_field(monkeypatch):
    """单条引文改写/未命中时仅丢弃该条引文，保留同字段其他有效引文与其余字段，不触发二次无原文修复。"""
    async def fake_get_template(name, user_id=None, db=None):
        return PromptService.WORLD_BUILDING_EXTRACTION

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    chapters = [
        SimpleNamespace(chapter_number=1, title="第1章 占位", content=CHAPTER_TEXT, summary=None),
        SimpleNamespace(chapter_number=2, title="第2章 占位", content="占位城重建已满七年，街面商铺陆续重开。", summary=None),
    ]
    payload = _valid_payload()
    payload["evidence"]["time_period"].extend([
        {"chapter": 2, "quote": "占位城重建已满七年"},
        {"chapter": 2, "quote": "这是一句模型自己拼凑改写的引文"},
    ])
    calls: list[dict] = []

    class _FakeAI:
        default_model = "stub-model"

        async def resolve_full_book_budget_chars(self, model_name=None):
            return 200000

        async def call_with_json_retry(self, **kwargs):
            calls.append(kwargs)
            validator = kwargs.get("validator")
            if validator:
                validator(payload)
            return payload

    project = SimpleNamespace(
        title="占位书名",
        genre="占位类型",
        theme="占位主题",
        description="占位简介",
        world_time_period="",
        world_location="",
        world_atmosphere="",
        world_rules="",
        ai_world_profile_snapshot=None,
        world_facts=None,
    )

    async def run():
        return await BookImportService()._generate_world_building_from_project(
            db=None,
            user_id="user-1",
            project=project,
            ai_service=_FakeAI(),
            chapters=chapters,
            extraction_mode=True,
            raise_on_error=True,
        )

    updated = asyncio.run(run())

    assert updated == 1
    assert len(calls) == 1
    assert "占位纪元第七年" in project.world_time_period
    assert "占位城" in project.world_location
    assert "铁锈味" in project.world_atmosphere
    assert "必须登记" in project.world_rules
    assert len(payload["evidence"]["time_period"]) == 2


def test_world_building_sanitization_remaps_cross_chapter_and_normalizes_quotes():
    chapters = [
        SimpleNamespace(chapter_number=1, title="第1章", content="占位开篇铺垫段落。"),
        SimpleNamespace(chapter_number=2, title="第2章", content="占位第二章正文。"),
        SimpleNamespace(chapter_number=3, title="第3章", content="占位议会宣布：“所有外来者必须登记。”"),
    ]
    payload = {
        "time_period": WORLD_EXTRACTION_NOT_MENTIONED,
        "location": WORLD_EXTRACTION_NOT_MENTIONED,
        "atmosphere": WORLD_EXTRACTION_NOT_MENTIONED,
        "rules": "占位议会规定所有外来者必须登记，未登记者不得进入占位城核心区。",
        "evidence": {
            "rules": [{"chapter": 2, "quote": '占位议会宣布: "所有外来者必须登记。"'}],
        },
    }
    stats = sanitize_world_building_extraction(payload, chapters)
    assert stats["kept_fields"] == ["rules"]
    assert stats["chapter_remapped"] == 1
    assert payload["evidence"]["rules"][0]["chapter"] == 3


def test_world_building_sanitization_degrades_single_invalid_field_without_killing_others():
    payload = _valid_payload()
    payload["time_period"] = "过短"
    payload["evidence"]["time_period"] = [{"chapter": 1, "quote": "完全不存在的幻觉引文"}]
    stats = sanitize_world_building_extraction(payload, _chapters())
    assert payload["time_period"] == WORLD_EXTRACTION_NOT_MENTIONED
    assert "time_period" in stats["degraded_fields"]
    assert set(stats["kept_fields"]) == {"location", "atmosphere", "rules"}


def test_world_building_sanitization_raises_when_all_candidate_fields_fail(monkeypatch):
    async def fake_get_template(name, user_id=None, db=None):
        return PromptService.WORLD_BUILDING_EXTRACTION

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    payload = _valid_payload()
    for field in ("time_period", "location", "atmosphere", "rules"):
        payload["evidence"][field] = [{"chapter": 1, "quote": "全书绝对不存在的编造引文内容"}]

    class _FakeAI:
        default_model = "stub-model"

        async def resolve_full_book_budget_chars(self, model_name=None):
            return 200000

        async def call_with_json_retry(self, **kwargs):
            return payload

    project = SimpleNamespace(
        title="占位书名", genre="占位类型", theme="占位主题", description="占位简介",
        world_time_period="", world_location="", world_atmosphere="", world_rules="",
        ai_world_profile_snapshot=None, world_facts=None,
    )

    async def run():
        return await BookImportService()._generate_world_building_from_project(
            db=None, user_id="user-1", project=project, ai_service=_FakeAI(),
            chapters=[SimpleNamespace(chapter_number=1, title="第1章", content=CHAPTER_TEXT, summary=None)],
            extraction_mode=True, raise_on_error=True,
        )

    with pytest.raises(ValueError, match="均未通过原文引文校验"):
        asyncio.run(run())


def test_sanitize_characters_and_relationships_drop_only_malformed_items():
    chars = sanitize_characters_batch([
        {"name": "占位角色甲", "role_type": "invalid_enum", "age": "二十岁", "is_organization": False},
        {"name": "", "role_type": "supporting"},
        "not-a-dict",
        {"name": "占位组织乙", "is_organization": True, "power_level": 999},
    ])
    assert len(chars) == 2
    assert chars[0]["name"] == "占位角色甲" and chars[0]["role_type"] == "supporting" and chars[0]["age"] is None
    assert chars[1]["name"] == "占位组织乙" and chars[1]["power_level"] == 100

    rels = sanitize_relationships([
        {"character_a": "占位角色甲", "character_b": "占位角色乙", "relationship_types": ["盟友"], "intimacy_level": 150, "status": "weird"},
        {"character_a": "占位角色甲", "character_b": "占位角色甲", "relationship_types": ["自己"]},
        {"character_a": "占位角色甲", "character_b": "占位角色丙", "relationship_types": []},
    ])
    assert len(rels) == 1
    assert rels[0]["intimacy_level"] == 100 and rels[0]["status"] == "active"


def _watermark_extraction_stub(monkeypatch, *, budget_chars: int):
    async def fake_get_template(name, user_id=None, db=None):
        return PromptService.WORLD_BUILDING_EXTRACTION

    async def fake_generation_language(db, user_id, content_language=None):
        return "zh"

    monkeypatch.setattr(PromptService, "get_template", staticmethod(fake_get_template))
    monkeypatch.setattr(bis, "resolve_user_generation_language", fake_generation_language)

    payload = _valid_payload()
    calls: list[dict] = []

    class _FakeAI:
        default_model = "stub-model"

        async def resolve_full_book_budget_chars(self, model_name=None):
            return budget_chars

        async def call_with_json_retry(self, **kwargs):
            calls.append(kwargs)
            validator = kwargs.get("validator")
            if validator:
                validator(payload)
            return payload

    return _FakeAI(), calls


def _watermark_project():
    return SimpleNamespace(
        title="占位书名",
        genre="占位类型",
        theme="占位主题",
        description="占位简介",
        world_time_period="",
        world_location="",
        world_atmosphere="",
        world_rules="",
        ai_world_profile_snapshot=None,
        world_facts=None,
        world_profile_synced_through_chapter=0,
    )


def _watermark_chapters():
    return [
        SimpleNamespace(chapter_number=1, title="第1章 占位", content=CHAPTER_TEXT, summary=None),
        SimpleNamespace(chapter_number=2, title="第2章 占位", content="占位第二段正文。", summary=None),
        SimpleNamespace(chapter_number=3, title="第3章 占位", content="占位第三段正文。", summary=None),
    ]


def test_world_extraction_advances_world_watermark_when_full_book_untruncated(monkeypatch):
    ai, _calls = _watermark_extraction_stub(monkeypatch, budget_chars=200000)
    project = _watermark_project()

    async def run():
        return await BookImportService()._generate_world_building_from_project(
            db=None,
            user_id="user-1",
            project=project,
            ai_service=ai,
            chapters=_watermark_chapters(),
            extraction_mode=True,
            advance_watermark_if_full=True,
        )

    updated = asyncio.run(run())

    assert updated == 1
    assert project.world_profile_synced_through_chapter == 3


def test_world_extraction_keeps_watermark_zero_when_budget_truncated(monkeypatch):
    ai, _calls = _watermark_extraction_stub(monkeypatch, budget_chars=20)
    project = _watermark_project()

    async def run():
        return await BookImportService()._generate_world_building_from_project(
            db=None,
            user_id="user-1",
            project=project,
            ai_service=ai,
            chapters=_watermark_chapters(),
            extraction_mode=True,
            advance_watermark_if_full=True,
        )

    updated = asyncio.run(run())

    assert updated == 1
    assert project.world_profile_synced_through_chapter == 0
