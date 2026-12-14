"""章节审校升级纯单测（不触碰 ONNX / 向量库）。

覆盖：
1. ``PLOT_ANALYSIS`` 硬审模板与元数据完整性；
2. 模板双向向后兼容（旧调用方不传新占位符、旧自定义模板仍可渲染）；
3. ``_parse_analysis_response`` 的规范化、去重同步与确定性分数上限校准；
4. 超 8000 字长章按完整正文做 cfl 扫描 + 三通道合流；
5. 空/未知题材不误杀、``style_warnings`` 非破坏性隔离、外部 ``static_scanner`` 复用；
6. 世界规则防照抄注入、4 个生成模板、重写模板与 ``get_chapter_regeneration_prompt``；
7. 共享 ``build_previous_chapters_summary``（真实内存 SQLite）。

脱敏约束：所有样本仅使用虚构/中性代称，不含任何真实书目、角色或原文。
"""
import json

import pytest

# 契约要求：先完整初始化 app.database，再导入 plot_analyzer，规避历史循环导入。
import app.database  # noqa: F401,E402
from app.services.plot_analyzer import PlotAnalyzer  # noqa: E402
from app.services.prompt_service import PromptService  # noqa: E402
from app.services.chapter_context_service import (  # noqa: E402
    _build_world_context,
    build_previous_chapters_summary,
)
from app.services.constraint_checker import get_compiled_scanner  # noqa: E402


# ---------------------------------------------------------------------------
# 测试替身与构造工具
# ---------------------------------------------------------------------------


class _FakeAI:
    """最小 AI 服务替身：``_clean_json_response`` 原样返回，流式产出预置 JSON。"""

    def __init__(self, payload):
        self._payload = payload
        self.calls = []

    def _clean_json_response(self, text: str) -> str:
        return text

    async def generate_text_stream(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self._payload, str):
            yield self._payload
        else:
            yield json.dumps(self._payload, ensure_ascii=False)


def _canned_result(**overrides):
    """满足 PlotAnalyzer 下游字段访问的最小分析结果。"""
    result = {
        "plot_stage": "发展",
        "conflict": {"level": 5, "types": ["人与人"]},
        "emotional_arc": {"primary_emotion": "紧张", "intensity": 5},
        "hooks": [],
        "foreshadows": [],
        "plot_points": [],
        "character_states": [],
        "organization_states": [],
        "scenes": [],
        "pacing": "moderate",
        "dialogue_ratio": 0.4,
        "description_ratio": 0.3,
        "scores": {
            "overall": 8.5,
            "pacing": 8.5,
            "engagement": 8.5,
            "coherence": 8.5,
        },
        "suggestions": [],
        "editorial_issues": [],
    }
    result.update(overrides)
    return result


def _make_analyzer(payload):
    return PlotAnalyzer(_FakeAI(payload))


def _ai_value(result, category=None, term=None):
    for issue in result.get("editorial_issues", []):
        if category is not None and issue.get("category") != category:
            continue
        if term is not None and issue.get("term") != term:
            continue
        return issue
    return None


# ---------------------------------------------------------------------------
# 1. 模板与元数据完整性
# ---------------------------------------------------------------------------


def test_plot_analysis_template_contains_hard_audit_dimensions():
    template = PromptService.PLOT_ANALYSIS

    # 五大硬审维度关键词
    for keyword in (
        "人设语气",
        "OOC",
        "战力与势力失衡",
        "照抄设定词",
        "非必要数字化",
        "前情杜撰",
        "时间线",
        "装逼打脸",
        "高频套话",
    ):
        assert keyword in template, f"PLOT_ANALYSIS 缺少硬审维度关键词: {keyword}"

    # 新增上下文占位符与硬审输出字段
    for placeholder in ("{world_context}", "{previous_context}", "editorial_issues"):
        assert placeholder in template, f"PLOT_ANALYSIS 缺少占位/字段: {placeholder}"


def test_plot_analysis_metadata_lists_all_eight_parameters():
    templates = {item["template_key"]: item for item in PromptService.get_all_system_templates()}
    assert "PLOT_ANALYSIS" in templates, "系统模板元数据缺少 PLOT_ANALYSIS"

    parameters = templates["PLOT_ANALYSIS"]["parameters"]
    expected = [
        "chapter_number",
        "title",
        "content",
        "word_count",
        "existing_foreshadows",
        "characters_info",
        "world_context",
        "previous_context",
    ]
    assert parameters == expected


# ---------------------------------------------------------------------------
# 2. 模板双向向后兼容
# ---------------------------------------------------------------------------


def test_format_prompt_backfills_new_placeholders_for_legacy_callers():
    # 旧调用方不传 world_context / previous_context 也不应抛 ValueError
    rendered = PromptService.format_prompt(
        PromptService.PLOT_ANALYSIS,
        chapter_number=1,
        title="第一章",
        content="旧调用方正文内容",
        word_count=10,
        existing_foreshadows="（暂无已埋入的伏笔）",
        characters_info="（暂无角色信息）",
    )
    assert "（暂无世界观设定）" in rendered
    assert "（暂无前文摘要）" in rendered
    assert "旧调用方正文内容" in rendered


@pytest.mark.anyio
async def test_legacy_custom_template_without_new_placeholders_still_analyzes(monkeypatch):
    old_template = (
        "第{chapter_number}章《{title}》 {word_count}字\n"
        "{content}\n{existing_foreshadows}\n{characters_info}"
    )

    async def _fake_get_template(cls, template_key, user_id, db):
        return old_template

    monkeypatch.setattr(PromptService, "get_template", classmethod(_fake_get_template))

    ai = _FakeAI(_canned_result())
    analyzer = PlotAnalyzer(ai)
    result = await analyzer.analyze_chapter(
        chapter_number=2,
        title="第二章",
        content="旧模板正文内容",
        word_count=7,
        user_id="user-legacy",
        db=object(),  # get_template 已被替换，db 只需真值即可触发自定义路径
        world_context="规则",
        previous_context="前文",
        max_retries=1,
    )

    assert result is not None
    assert ai.calls, "应至少调用一次 generate_text_stream"
    prompt = ai.calls[0]["prompt"]
    assert "旧模板正文内容" in prompt
    # 旧模板不含新占位符，因此新增上下文不该被强行渲染进去
    assert "规则" not in prompt
    assert "前文" not in prompt


# ---------------------------------------------------------------------------
# 3. _parse_analysis_response 规范化 / 去重同步 / 分数校准
# ---------------------------------------------------------------------------


def test_parse_truncates_issues_maps_severity_and_cleans_suggestions():
    issues = [
        "非字典元素",  # 非法：非 dict
        {"category": "空项"},  # 非法：reason/fix_direction/excerpt 全空
    ]
    for index in range(12):
        issues.append(
            {
                "category": f"类别{index}",
                "severity": "严重" if index == 0 else "高",
                "reason": f"确凿问题{index}",
            }
        )

    payload = {
        "hooks": [],
        "plot_points": [],
        "scores": {"coherence": 8.5, "overall": 8.5},
        "editorial_issues": issues,
        "suggestions": [
            {"suggestion": "【节奏】略拖沓"},
            "直接字符串建议",
            {"content": "  "},  # 空内容应被过滤
            123,  # 非字符串应被过滤
        ],
    }

    analyzer = _make_analyzer(payload)
    result = analyzer._parse_analysis_response(json.dumps(payload, ensure_ascii=False))

    assert result is not None
    normalized = result["editorial_issues"]
    assert len(normalized) == 8, "editorial_issues 应截断至最多 8 条"
    assert all(isinstance(item, dict) and item.get("reason") for item in normalized)
    # 中文严重度映射
    assert normalized[0]["severity"] == "critical"  # “严重”
    assert normalized[1]["severity"] == "high"  # “高”
    # suggestions 全为纯字符串，dict 元素被清洗
    assert all(isinstance(item, str) for item in result["suggestions"])
    assert "【节奏】略拖沓" in result["suggestions"]
    assert "直接字符串建议" in result["suggestions"]


def test_finalize_syncs_hard_issues_without_duplication_and_caps_scores():
    # 未被 suggestions 覆盖的 high 问题 → 自动带【类别】前缀补入
    result = {
        "editorial_issues": [
            {"category": "人设", "severity": "high", "reason": "角色语气不符"}
        ],
        "suggestions": [],
        "scores": {"coherence": 8.5, "overall": 8.5},
    }
    analyzer = _make_analyzer(_canned_result())
    analyzer._finalize_editorial_audit(result)
    assert "【人设】角色语气不符" in result["suggestions"]
    # high 上限校准
    assert result["scores"]["coherence"] <= 6.8
    assert result["scores"]["overall"] <= 7.2

    # 已覆盖的同问题不重复追加（幂等）
    covered = {
        "editorial_issues": [
            {"category": "人设", "severity": "high", "reason": "角色语气不符"}
        ],
        "suggestions": ["【人设】角色语气不符"],
        "scores": {"coherence": 8.5, "overall": 8.5},
    }
    analyzer._finalize_editorial_audit(covered)
    analyzer._finalize_editorial_audit(covered)
    assert covered["suggestions"] == ["【人设】角色语气不符"]

    # critical 上限更严格
    critical = {
        "editorial_issues": [
            {"category": "战力", "severity": "critical", "reason": "战力越阶"}
        ],
        "suggestions": [],
        "scores": {"coherence": 8.5, "overall": 8.5},
    }
    analyzer._finalize_editorial_audit(critical)
    assert critical["scores"]["coherence"] <= 5.5
    assert critical["scores"]["overall"] <= 6.0

    # 原本低分不会被抬高
    low = {
        "editorial_issues": [
            {"category": "人设", "severity": "high", "reason": "低分章节问题"}
        ],
        "suggestions": [],
        "scores": {"coherence": 3.5, "overall": 3.5},
    }
    analyzer._finalize_editorial_audit(low)
    assert low["scores"]["coherence"] == 3.5
    assert low["scores"]["overall"] == 3.5


# ---------------------------------------------------------------------------
# 4. 超 8000 字长章全文 cfl 扫描 + 三通道合流
# ---------------------------------------------------------------------------


def _build_long_clean_chapter():
    unit = "他沿着青石铺就的山道缓步前行，两旁古木参天，溪水潺潺，远处隐约传来钟声。"
    prefix = (unit * 400)[:8000]
    assert "神识" not in prefix and "劍" not in prefix
    # 补足到 8500 字后再出现违禁样本，确保严格落在 8200 字之后
    content = prefix + ("。" * 500)
    tail = "他忽觉神识微动，另一道神识扫来。壁间刻着一个劍字。"
    content = content + tail
    assert len(content) > 8500
    assert content.find("神识") > 8200
    assert content.find("劍") > 8200
    return content


@pytest.mark.anyio
async def test_long_chapter_scans_full_body_and_merges_three_channels():
    content = _build_long_clean_chapter()

    ai = _FakeAI(_canned_result())
    analyzer = PlotAnalyzer(ai)
    result = await analyzer.analyze_chapter(
        chapter_number=2,
        title="第二章",
        content=content,
        word_count=len(content),
        genre="武侠",
        max_retries=1,
    )

    assert result is not None
    # 新契约（#414）：正文不再截断，8500 字整章完整送入 AI（单段、无分段头）
    prompt = ai.calls[0]["prompt"]
    assert "神识" in prompt
    assert "劍" in prompt
    assert "[本章超长" not in prompt

    forbidden = _ai_value(result, category="跨题材禁词")
    assert forbidden is not None
    assert forbidden["source"] == "static_checker"
    assert forbidden["severity"] == "high"
    assert forbidden["term"] == "神识"
    assert forbidden["count"] == 2

    script_mix = _ai_value(result, category="简繁混写")
    assert script_mix is not None
    assert script_mix["source"] == "static_checker"
    assert script_mix["severity"] == "high"

    suggestions = result["suggestions"]
    # 违禁词的替换建议（带词库 note）写入 suggestions
    assert any("改用感知" in suggestion for suggestion in suggestions)
    # 简繁混写的“劍→剑”写入 suggestions
    assert any("劍" in suggestion and "剑" in suggestion for suggestion in suggestions)

    # 高分被 high 级硬审问题压限
    assert result["scores"]["coherence"] <= 6.8
    assert result["scores"]["overall"] <= 7.2

    summary = analyzer.generate_analysis_summary(result)
    assert "【硬审问题】" in summary


# ---------------------------------------------------------------------------
# 5. 空/未知题材不误杀 + warnings 隔离 + 外部 scanner 注入
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("genre", ["", "未知冷门题材"])
async def test_unmatched_genre_does_not_flag_cross_genre_terms(genre):
    ai = _FakeAI(_canned_result())
    analyzer = PlotAnalyzer(ai)
    result = await analyzer.analyze_chapter(
        chapter_number=1,
        title="第一章",
        content="他凝神内视，神识扫过四周山野。",
        word_count=14,
        genre=genre,
        max_retries=1,
    )

    assert result is not None
    assert _ai_value(result, category="跨题材禁词") is None
    assert result["editorial_issues"] == []


@pytest.mark.anyio
async def test_style_warnings_are_observational_only():
    ai = _FakeAI(_canned_result())
    analyzer = PlotAnalyzer(ai)
    result = await analyzer.analyze_chapter(
        chapter_number=1,
        title="第一章",
        content="甲某淡淡道，乙某淡淡道，丙某也淡淡道，山道渐暗。",
        word_count=22,
        genre="武侠",
        max_retries=1,
    )

    assert result is not None
    assert result["style_warnings"], "连续三次「淡淡道」应进入风格预警观察通道"
    # 观察通道不污染硬审与建议，也不触发扣分
    assert result["editorial_issues"] == []
    assert result["suggestions"] == []
    assert result["scores"]["overall"] == 8.5
    assert result["scores"]["coherence"] == 8.5

    summary = analyzer.generate_analysis_summary(result)
    assert "【风格预警（仅供改写参考，严禁机械删除）】" in summary


@pytest.mark.anyio
async def test_custom_static_scanner_is_reused_for_extra_forbidden_terms():
    scanner = get_compiled_scanner(
        genre="",
        extra_forbidden_terms=["自定义违禁词"],
        script_mode="off",
    )

    ai = _FakeAI(_canned_result())
    analyzer = PlotAnalyzer(ai)
    result = await analyzer.analyze_chapter(
        chapter_number=1,
        title="第一章",
        content="他试着说出自定义违禁词，四下寂静。",
        word_count=16,
        genre="未知冷门题材",
        static_scanner=scanner,
        max_retries=1,
    )

    assert result is not None
    custom = _ai_value(result, term="自定义违禁词")
    assert custom is not None, "外部 static_scanner 应被 analyze_chapter 直接复用"
    assert custom["source"] == "static_checker"
    assert custom["severity"] == "high"


# ---------------------------------------------------------------------------
# 6. 世界规则防照抄注入、生成/重写模板
# ---------------------------------------------------------------------------


def test_build_world_context_injects_guardrails_not_wuxia_bias():
    project = type(
        "P",
        (),
        {
            "world_rules": "【硬红线】力量上限不可突破，严禁跨题材词。",
            "world_atmosphere": None,
            "world_location": None,
            "world_time_period": None,
        },
    )()

    context = _build_world_context(project)
    assert context is not None
    assert "所有武学、异象" not in context, "不应残留武侠偏置措辞"
    assert "硬边界" in context, "应保留硬边界锚点"
    assert "隐性护栏" in context
    assert "原句照抄" in context
    assert "境界标签" not in context, "无题材信息时不应追加境界数字化约束"
    assert "【硬红线】力量上限不可突破，严禁跨题材词。" in context

    cultivation_project = type(
        "P2",
        (),
        {
            "genre": "仙侠",
            "world_rules": "【硬红线】力量上限不可突破，严禁跨题材词。",
            "world_atmosphere": None,
            "world_location": None,
            "world_time_period": None,
        },
    )()
    cultivation_context = _build_world_context(cultivation_project)
    assert cultivation_context is not None
    assert "非剧情必需" in cultivation_context, "修炼题材应保留去数字化约束"


def test_generation_and_regeneration_templates_carry_anti_copy_constraints():
    generation_templates = [
        PromptService.CHAPTER_GENERATION,
    ]
    for template in generation_templates:
        assert "贴合" in template, "生成模板应要求语气/身份贴合"
        assert "照抄" in template, "生成模板应含反照抄约束"
        assert "震惊体" in template, "生成模板应含反震惊体约束"

    for template in (
        PromptService.CHAPTER_REGENERATION_SYSTEM,
        PromptService.PARTIAL_REGENERATE,
    ):
        assert "自然文学化改写" in template
        assert "粗暴删光" in template


@pytest.mark.anyio
async def test_regeneration_prompt_renders_world_rules_and_previous_context():
    project_context = {
        "project_title": "测试项目",
        "genre": "武侠",
        "world_rules": "【硬红线】严禁跨题材词。",
        "previous_context": "上一章：甲某在青石镇登场。",
    }

    prompt = await PromptService.get_chapter_regeneration_prompt(
        chapter_number=2,
        title="第二章",
        word_count=100,
        content="原始正文内容",
        modification_instructions="请优化节奏",
        project_context=project_context,
        style_content="",
        target_word_count=1000,
    )
    assert "【硬红线】严禁跨题材词。" in prompt
    assert "上一章：甲某在青石镇登场。" in prompt

    # world_rules 为空时不渲染空区块
    empty_rules_prompt = await PromptService.get_chapter_regeneration_prompt(
        chapter_number=2,
        title="第二章",
        word_count=100,
        content="原始正文内容",
        modification_instructions="请优化节奏",
        project_context={"project_title": "测试项目", "genre": "武侠", "world_rules": ""},
        style_content="",
        target_word_count=1000,
    )
    assert "## 🛡️ 世界观规则与隐性护栏" not in empty_rules_prompt


# ---------------------------------------------------------------------------
# 7. 共享 build_previous_chapters_summary（真实内存 SQLite）
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_build_previous_chapters_summary_sources_order_and_budget():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.database import Base
    from app.models.chapter import Chapter
    from app.models.memory import StoryMemory
    from app.models.project import Project

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with session_factory() as db:
            project_id = "proj-summary"
            db.add(Project(id=project_id, user_id="user-summary", title="测试项目"))
            for number in range(1, 7):
                content = "" if number == 4 else f"第{number}章正文内容。"
                db.add(
                    Chapter(
                        id=f"chap-{number}",
                        project_id=project_id,
                        chapter_number=number,
                        title=f"标题{number}",
                        content=content,
                        summary="第四章摘要" if number == 4 else None,
                    )
                )
            # 第 3 章优先命中 StoryMemory(chapter_summary)
            db.add(
                StoryMemory(
                    id="memory-3",
                    project_id=project_id,
                    chapter_id="chap-3",
                    memory_type="chapter_summary",
                    content="第三章记忆摘要",
                    story_timeline=3,
                )
            )
            await db.commit()

            # 第 1 章之前无前文
            assert await build_previous_chapters_summary(db, project_id, 1) == ""

            context_4 = await build_previous_chapters_summary(db, project_id, 4)
            assert "第1章《标题1》" in context_4
            assert "第2章《标题2》" in context_4
            # 摘要来源优先级：StoryMemory > 正文派生
            assert "第三章记忆摘要" in context_4
            assert "第3章正文内容" not in context_4
            # 升序输出
            assert context_4.index("第1章") < context_4.index("第2章") < context_4.index("第3章")

            # 无 memory 时回退正文派生；正文为空时回退 Chapter.summary
            context_all = await build_previous_chapters_summary(
                db, project_id, 7, max_chapters=6
            )
            assert "第四章摘要" in context_all
            assert "第5章《标题5》" in context_all
            assert "第6章《标题6》" in context_all

            # max_chapters 只取最近 N 章
            recent = await build_previous_chapters_summary(
                db, project_id, 7, max_chapters=2
            )
            assert "第5章" in recent and "第6章" in recent
            assert "第4章" not in recent and "第1章" not in recent

            # max_chars 优先保留最近章节，且总长不超过上限
            bounded = await build_previous_chapters_summary(
                db, project_id, 7, max_chapters=5, max_chars=60
            )
            assert len(bounded) <= 60
            assert "第6章" in bounded
            assert "第1章" not in bounded
    finally:
        await engine.dispose()
