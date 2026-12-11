"""Phase 1a platform slimdown regression tests."""

from app.schemas.chapter import BatchGenerateRequest, ChapterGenerateRequest
from app.services.prompt_service import PromptService


def test_system_templates_exclude_skills():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert not any(k.startswith("SKILL_") for k in keys)


def test_chapter_requests_ignore_legacy_skill_key():
    req = ChapterGenerateRequest(content_language="zh", skill_key="SKILL_STORY_LONG_WRITE")
    batch_req = BatchGenerateRequest(
        start_chapter_number=1,
        count=1,
        content_language="zh",
        skill_key="SKILL_STORY_LONG_WRITE",
    )
    assert not hasattr(req, "skill_key")
    assert not hasattr(batch_req, "skill_key")


def test_app_imports_cleanly_without_dead_modules():
    import app.main  # noqa: F401
    import app.database  # noqa: F401


def test_system_templates_exclude_inspiration():
    keys = [t["template_key"] for t in PromptService.get_all_system_templates()]
    assert not any(k.startswith("INSPIRATION_") for k in keys)


