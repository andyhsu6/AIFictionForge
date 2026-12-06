"""PR 1 测试：Prompt 信噪比治理、结构化分场大纲兼容与局部重写护栏。

严格使用中性占位数据，覆盖：
- Task 1: 语感锚点单点近因注入、无风格纯锚点守卫、无画像自由文本【核心文风】提取与超长截断
- Task 2: outline_plan_adapter 混合形态 scenes（旧版/Scheme-C）与条件 stop_boundary
- Task 3: partial_regenerate_stream（rewrite/continue）注入 <hard_limits> 且不泄漏锚点、build_partial_rewrite_prompt
"""

from __future__ import annotations

import logging

import pytest

from app.api.chapters import (
    STYLE_CORE_RULES_HEADER,
    _append_style_tail,
    _build_generation_system_prompt,
    extract_style_core_rules,
    strip_anchor_block,
)
from app.services.style_anchors import ANCHOR_HEADER


SAMPLE_STYLE_BODY = "叙述克制，偏重动作与环境描写，少用抽象情绪词。"
SAMPLE_ANCHOR_BLOCK = (
    f"{ANCHOR_HEADER}（只模仿语感，禁止复述内容）】\n"
    "样本一：雨落在青石阶上，灯影在水洼里晃了晃，他收伞推门。"
)
STYLE_WITH_ANCHORS = f"{SAMPLE_STYLE_BODY}\n\n{SAMPLE_ANCHOR_BLOCK}"


# ==================== Task 1: 锚点单点化 & 核心文风提取 ====================


def test_strip_anchor_block_removes_anchors_and_preserves_style_body():
    assert strip_anchor_block(STYLE_WITH_ANCHORS) == SAMPLE_STYLE_BODY
    assert strip_anchor_block(SAMPLE_STYLE_BODY) == SAMPLE_STYLE_BODY
    assert strip_anchor_block(SAMPLE_ANCHOR_BLOCK) == ""
    assert strip_anchor_block("") == ""
    assert strip_anchor_block(None) == ""


def test_build_generation_system_prompt_omits_anchors_and_guards_anchor_only_style():
    # 同时有风格与锚点：System Prompt 保留风格正文，不重复包含 ANCHOR_HEADER
    sys_prompt = _build_generation_system_prompt(STYLE_WITH_ANCHORS, None)
    assert sys_prompt is not None
    assert "【🎨 本书写作风格要求 - 最高优先级】" in sys_prompt
    assert SAMPLE_STYLE_BODY in sys_prompt
    assert ANCHOR_HEADER not in sys_prompt

    # 无风格仅锚点：不得输出空的【🎨 本书写作风格要求 - 最高优先级】块
    anchor_only_sys = _build_generation_system_prompt(SAMPLE_ANCHOR_BLOCK, None)
    assert anchor_only_sys is None


def test_append_style_tail_places_single_anchor_before_length_guidance():
    tail = _append_style_tail("正文要求", STYLE_WITH_ANCHORS, target_chars=3000)
    assert tail.count(ANCHOR_HEADER) == 1
    assert "【篇幅引导】" in tail
    assert tail.index(ANCHOR_HEADER) < tail.index("【篇幅引导】")


def test_extract_style_core_rules_missing_valid_and_overflow(caplog):
    # 缺失【核心文风】：静默返回空串
    assert extract_style_core_rules(SAMPLE_STYLE_BODY) == ""
    assert extract_style_core_rules(None) == ""

    # 正常提取：只取【核心文风】到下一【…】小节之前
    free_style = (
        "风格总览：偏写实。\n"
        f"{STYLE_CORE_RULES_HEADER}\n"
        "1. 多用短句与具体动作。\n"
        "2. 禁止现代网络流行语。\n"
        "【禁用示例】\n"
        "不要写空洞总结句。\n\n"
        f"{SAMPLE_ANCHOR_BLOCK}"
    )
    extracted = extract_style_core_rules(free_style)
    assert "多用短句与具体动作" in extracted
    assert "禁止现代网络流行语" in extracted
    assert "不要写空洞总结句" not in extracted
    assert ANCHOR_HEADER not in extracted

    # 超过 150 字上限：确定性截断并记录 WARNING 日志
    long_rules = "短句推进情节，拒绝套话堆砌。" * 20  # 280 字
    overflow_style = f"{STYLE_CORE_RULES_HEADER}\n{long_rules}\n【其他】\n说明"
    with caplog.at_level(logging.WARNING):
        truncated = extract_style_core_rules(overflow_style, max_chars=150)
    assert len(truncated) <= 150
    assert truncated == long_rules[:150].rstrip()
    assert any("核心文风" in rec.message for rec in caplog.records)


def test_append_style_tail_injects_core_rules_before_anchor_for_free_text_style():
    free_style = (
        "总体定位：冷峻悬疑。\n"
        f"{STYLE_CORE_RULES_HEADER}\n"
        "保持短句节奏，用客观细节传递压迫感。\n\n"
        f"{SAMPLE_ANCHOR_BLOCK}"
    )
    tail = _append_style_tail("章节指令", free_style, target_chars=2500)
    assert "【核心文风（近因提醒）】" in tail
    assert "保持短句节奏，用客观细节传递压迫感。" in tail
    assert tail.count(ANCHOR_HEADER) == 1
    assert tail.index("【核心文风（近因提醒）】") < tail.index(ANCHOR_HEADER) < tail.index("【篇幅引导】")


def test_append_style_tail_does_not_duplicate_core_rules_when_profile_block_present():
    profile_style = (
        "【文笔画像】\n"
        "平均句长：18.5 字；对话占比：32%；长句占比：12%。\n"
        f"{STYLE_CORE_RULES_HEADER}\n"
        "这条自由文本核心文风不应在有结构化画像尾块时重复拼接。\n\n"
        f"{SAMPLE_ANCHOR_BLOCK}"
    )
    tail = _append_style_tail("章节指令", profile_style, target_chars=3000)
    assert "【核心文风（近因提醒）】" not in tail
    assert tail.count(ANCHOR_HEADER) == 1


# ==================== Task 2: outline_plan_adapter 结构化分场与收束边界 ====================


def test_outline_plan_adapter_mixed_scenes_and_conditional_stop_boundary():
    from app.services.outline_plan_adapter import (
        DEFAULT_LABELS,
        PLAN_KEYS,
        from_expansion_plan,
        from_structure,
        render_plan_text,
    )

    assert "stop_boundary" in PLAN_KEYS
    assert DEFAULT_LABELS["stop_boundary"] == "【收束边界】"

    # stop_boundary 缺失或占位值时，不写入 plan 字典键（保护既有 dict 等值断言）
    plain_plan = from_structure({"summary": "简述", "stop_boundary": "未设定"})
    assert "stop_boundary" not in plain_plan
    assert "【收束边界】" not in render_plan_text(plain_plan)

    # 混合形态 scenes：旧版纯字符串 + 旧版 dict + Scheme-C 结构化 dict + 全占位 dict
    structured_scene = {
        "location_time": "北城码头·子夜",
        "cast_and_stance": ["甲（戒备试探）", "乙（隐瞒来意）"],
        "scene_goal": "确认密信真伪",
        "beats": ["暗号核对", "反问试探", "交出半截印信"],
        "guardrails": ["不得提前揭穿幕后主使", "不发生正面死斗"],
        "exit_state": "甲暂信一半并约定次日碰头",
    }
    legacy_scene = {
        "location": "茶馆二楼",
        "characters": ["丙", "丁"],
        "purpose": "打听商队动向",
    }
    placeholder_scene = {
        "location_time": "未设定",
        "scene_goal": "无",
        "beats": ["待定"],
    }

    plan = from_expansion_plan(
        {
            "key_events": ["码头密会"],
            "scenes": [
                "雨夜长街独行",
                legacy_scene,
                structured_scene,
                placeholder_scene,
                "未设定",
            ],
            "stop_boundary": "停在甲转身登船之前，禁止抢写次日会面",
        },
        summary="夜探码头核验线索",
    )

    assert plan["stop_boundary"] == "停在甲转身登船之前，禁止抢写次日会面"

    rendered = render_plan_text(plan)
    assert "雨夜长街独行" in rendered
    assert "茶馆二楼（丙、丁）：打听商队动向" in rendered
    assert "北城码头·子夜" in rendered
    assert "甲（戒备试探）" in rendered
    assert "确认密信真伪" in rendered
    assert "暗号核对" in rendered
    assert "不得提前揭穿幕后主使" in rendered
    assert "甲暂信一半并约定次日碰头" in rendered
    assert "【收束边界】\n停在甲转身登船之前，禁止抢写次日会面" in rendered
    # 占位场景不应产生空列表项
    assert "\n- \n" not in rendered
    assert not rendered.endswith("- ")


# ==================== Task 3: 局部重写 / 续写 <hard_limits> 护栏与纯函数构建器 ====================


def test_append_partial_tail_blocks_injects_hard_limits_and_omits_empty():
    from app.api.chapters import _append_partial_tail_blocks

    world_rules = "【基础设定】\n低魔写实世界。\n【硬红线】\n禁止出现跨时代热武器或系统面板。\n【补充】\n略"
    free_style = f"总览：克制。\n{STYLE_CORE_RULES_HEADER}\n短句叙事，多用动作细节。"

    with_limits = _append_partial_tail_blocks(
        "局部重写正文",
        world_rules=world_rules,
        style_content=free_style,
    )
    assert '<hard_limits priority="P0">' in with_limits
    assert "禁止出现跨时代热武器或系统面板。" in with_limits
    assert "【核心文风（近因提醒）】" in with_limits
    assert with_limits.index("<hard_limits") < with_limits.index("【核心文风（近因提醒）】")
    assert "【篇幅引导】" not in with_limits

    # 无 world_rules 或无【硬红线】时不得输出空 <hard_limits> 标签
    without_limits = _append_partial_tail_blocks(
        "局部重写正文",
        world_rules="普通世界观说明，无硬红线小节。",
        style_content=None,
    )
    assert "<hard_limits" not in without_limits
    assert without_limits == "局部重写正文"


def test_build_partial_rewrite_prompt_formats_template_and_applies_guardrails():
    from app.api.chapters import build_partial_rewrite_prompt
    from app.services.prompt_service import PromptService

    world_rules = "【硬红线】\n禁止角色凭空瞬移。"
    prompt = build_partial_rewrite_prompt(
        template=PromptService.PARTIAL_REGENERATE,
        context_before="他推开木门，屋内灯火昏暗。",
        selected_text="桌案上放着一封未拆的信。",
        context_after="门外传来脚步声。",
        user_instructions="加强紧张氛围",
        length_requirement="保持与原文相近的字数（约12字）",
        style_content=SAMPLE_STYLE_BODY,
        world_rules=world_rules,
        content_language="zh",
    )
    assert "桌案上放着一封未拆的信。" in prompt
    assert "加强紧张氛围" in prompt
    assert '<hard_limits priority="P0">' in prompt
    assert "禁止角色凭空瞬移。" in prompt
    assert ANCHOR_HEADER not in prompt
    assert "【篇幅引导】" not in prompt


def test_partial_regenerate_stream_rewrite_and_continue_inject_hard_limits_without_anchors(
    monkeypatch,
):
    import asyncio
    import os
    import uuid

    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.api.chapters as chapters_module
    from app.api.settings import get_user_ai_service
    from app.core.errors import register_exception_handlers
    from app.database import Base, get_db
    from app.models.chapter import Chapter
    from app.models.project import Project
    from app.models.writing_style import WritingStyle
    from app.services.style_anchors import (
        create_project_style_anchors,
        load_style_anchor_fragments,
    )

    class _RecordingPartialAI:
        default_model = "test-model"

        def __init__(self):
            self.prompts: list[str] = []

        async def resolve_output_budget(self, *, target_chars, prompt_chars, model=None):
            return 8192, {"cap": 8192}

        async def generate_text_stream(self, *, prompt, **kwargs):
            self.prompts.append(prompt)
            yield "他放轻脚步，借着廊下阴影看清了院中来人的衣角，随后缓缓收回视线，将门闩重新扣紧。"

    db_path = f"/tmp/test_pr1_partial_guardrails_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        anchor_text = (
            "雪落在瓦檐上，巷口灯笼在风里微微晃动。"
            "他停下脚步，抖落肩头积雪，推开半掩的木门。"
        ) * 4
        ch2_text = (
            "雨声渐渐停了，院中石阶泛着湿冷的光。"
            "他走到窗边，指尖搭在木棂上，凝神听着外头的动静。"
        ) * 3

        async with session_factory() as session:
            session.add(
                Project(
                    id="proj-pr1-partial",
                    user_id="user-pr1-partial",
                    title="占位测试项目",
                    current_words=0,
                    outline_mode="one-to-many",
                    world_rules="【硬红线】\n禁止出现现代电子设备或超自然瞬移。",
                )
            )
            session.add(
                Chapter(
                    id="ch-pr1-1",
                    project_id="proj-pr1-partial",
                    chapter_number=1,
                    title="第1章",
                    content=anchor_text,
                    word_count=len(anchor_text),
                    status="completed",
                )
            )
            session.add(
                Chapter(
                    id="ch-pr1-2",
                    project_id="proj-pr1-partial",
                    chapter_number=2,
                    title="第2章",
                    content=ch2_text,
                    word_count=len(ch2_text),
                    status="completed",
                )
            )
            session.add(
                WritingStyle(
                    id=101,
                    user_id=None,
                    name="测试风格",
                    style_type="preset",
                    prompt_content=SAMPLE_STYLE_BODY,
                )
            )
            await session.commit()
            created = await create_project_style_anchors(
                session,
                project_id="proj-pr1-partial",
                ranges=[{"chapter": 1, "start": 0, "end": len(anchor_text)}],
            )
            await session.commit()
            assert created > 0
            project = await session.get(Project, "proj-pr1-partial")
            assert await load_style_anchor_fragments(
                session, project=project, before_chapter_number=2
            )
        return ch2_text

    ch2_text = asyncio.run(_setup())

    fake_ai = _RecordingPartialAI()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(chapters_module.router)

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_user_ai_service] = lambda: fake_ai

    @app.middleware("http")
    async def _fake_auth(request: Request, call_next):
        request.state.user_id = "user-pr1-partial"
        return await call_next(request)

    try:
        client = TestClient(app, raise_server_exceptions=False)
        selected = "他走到窗边，指尖搭在木棂上，凝神听着外头的动静。"
        start_pos = ch2_text.index(selected)
        end_pos = start_pos + len(selected)

        # 1) rewrite 模式
        resp_rewrite = client.post(
            "/chapters/ch-pr1-2/partial-regenerate-stream",
            json={
                "mode": "rewrite",
                "selected_text": selected,
                "start_position": start_pos,
                "end_position": end_pos,
                "user_instructions": "增强听觉细节",
                "style_id": 101,
            },
        )
        assert resp_rewrite.status_code == 200
        assert len(fake_ai.prompts) == 1
        rewrite_prompt = fake_ai.prompts[0]
        assert '<hard_limits priority="P0">' in rewrite_prompt
        assert "禁止出现现代电子设备或超自然瞬移。" in rewrite_prompt
        assert ANCHOR_HEADER not in rewrite_prompt
        assert "雪落在瓦檐上" not in rewrite_prompt

        # 2) continue 模式
        resp_continue = client.post(
            "/chapters/ch-pr1-2/partial-regenerate-stream",
            json={
                "mode": "continue",
                "selected_text": selected,
                "start_position": start_pos,
                "end_position": end_pos,
                "user_instructions": "自然承接门外动静",
                "target_word_count": 500,
                "style_id": 101,
            },
        )
        assert resp_continue.status_code == 200
        assert len(fake_ai.prompts) >= 2
        continue_prompt = fake_ai.prompts[1]
        assert '<hard_limits priority="P0">' in continue_prompt
        assert "禁止出现现代电子设备或超自然瞬移。" in continue_prompt
        assert ANCHOR_HEADER not in continue_prompt
        assert "雪落在瓦檐上" not in continue_prompt
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.dispose())
        if os.path.exists(db_path):
            os.remove(db_path)


