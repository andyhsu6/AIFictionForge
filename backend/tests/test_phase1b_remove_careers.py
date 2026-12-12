"""Phase 1b 回归守卫：后端 Careers（职业体系）模块已整块退役。

本文件钉死两条最小契约：
1. `Character` ORM 模型不再声明 `main_career_id` / `main_career_stage` / `sub_careers`
   三个遗留职业列（物理列仍保留在本地 SQLite 中以保持非破坏性，但不再映射）；
2. `CharacterCreate` / `CharacterUpdate` 静默忽略旧版前端或旧导出 JSON 传入的
   遗留职业字段，而不是抛出 422 校验错误。
"""

from app.models.character import Character
from app.schemas.character import CharacterCreate, CharacterUpdate


def test_character_model_has_no_career_columns():
    cols = set(Character.__table__.columns.keys())
    assert "main_career_id" not in cols
    assert "main_career_stage" not in cols
    assert "sub_careers" not in cols


def test_character_schemas_ignore_legacy_career_fields():
    create_req = CharacterCreate(
        project_id="p1",
        name="角色甲",
        main_career_id="legacy-id",
        main_career_stage=3,
        sub_careers="[]",
    )
    update_req = CharacterUpdate(
        name="角色甲",
        main_career_id="legacy-id",
        main_career_stage=3,
        sub_careers="[]",
    )
    assert not hasattr(create_req, "main_career_id")
    assert not hasattr(update_req, "main_career_id")
