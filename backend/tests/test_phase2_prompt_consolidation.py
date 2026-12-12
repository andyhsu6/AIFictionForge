"""Phase 2：底座模板收口、共享护栏与统一上下文组装器的契约测试。

本文件刻意只依赖 app.services.*（不 import app.api.chapters / app.api.outlines），
以便进入 CI 精选子集：那两个模块在模块级 import memory_service，会加载 ONNX
embedding 模型（仓库内无模型，CI 直接 collection error）。
"""
from app.services.prompt_guardrails import (
    CONTINUITY_GUARDRAILS,
    PLANNING_GUARDRAILS,
    PROSE_OUTPUT_HYGIENE_GUARDRAILS,
    PROSE_STYLE_AND_RULE_GUARDRAILS,
    compose_guardrails,
)
from app.services.prompt_service import PromptService


# ---------------------------------------------------------------------------
# 1. 共享护栏单一真源
# ---------------------------------------------------------------------------


def test_guardrails_single_source_covers_core_rules():
    assert "称谓" in PROSE_STYLE_AND_RULE_GUARDRAILS
    assert "原句照抄" in PROSE_STYLE_AND_RULE_GUARDRAILS
    # 同时覆盖 world_rules 与未来 reference_knowledge
    assert "参考资料" in PROSE_STYLE_AND_RULE_GUARDRAILS
    assert "震惊体" in PROSE_STYLE_AND_RULE_GUARDRAILS
    assert "章节标题" in PROSE_OUTPUT_HYGIENE_GUARDRAILS
    assert "时间倒流" in CONTINUITY_GUARDRAILS
    assert "接上回" in CONTINUITY_GUARDRAILS
    assert "原句照抄" in PLANNING_GUARDRAILS


def test_compose_guardrails_skips_empty_sections():
    assert compose_guardrails("A", "", "  ", "B") == "A\n\nB"
    assert compose_guardrails() == ""
    assert compose_guardrails("", None) == ""


def test_rewrite_continue_and_outline_templates_include_shared_guardrails():
    assert PROSE_STYLE_AND_RULE_GUARDRAILS in PromptService.PARTIAL_REGENERATE
    assert PROSE_STYLE_AND_RULE_GUARDRAILS in PromptService.PARTIAL_CONTINUE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_CREATE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_CONTINUE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_EXPAND_SINGLE
    assert PLANNING_GUARDRAILS in PromptService.OUTLINE_EXPAND_MULTI
    # 重写链路保留"自然文学化改写 / 不粗暴删光"这一对条件约束
    assert "自然文学化改写" in PromptService.CHAPTER_REGENERATION_SYSTEM
    assert "粗暴删光" in PromptService.CHAPTER_REGENERATION_SYSTEM
