"""Task 7B：``/api/lexicon-rules`` 与项目级词库配置/体检 API 集成测试。

覆盖：
1. 词库引用保护与 ``force`` 删除后的零残留（Review Focus #5）；
2. 词条 CoW 编辑、重置与导出；
3. 规则 DAG 校验（未知词库 / ``rule:*`` 引用）与本地零 token 试测；
4. 导入预览 → 分页查询 → 提交入库；
5. 项目配置读写、「本书豁免」闭环与单章/全书扫描（不求和 occurrences）；
6. 上游同步管理员门禁与项目配置部分 PUT 不清空未传字段；
7. ``app.main.app`` 已挂载全部词库相关路由。

测试数据全部为中性占位（AGENTS.md 脱敏硬约束）。
"""
from __future__ import annotations


import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db

import app.models  # noqa: E402,F401  确保全部模型注册到 Base.metadata

from app.api import lexicons as lexicons_api
from app.api import lexicon_rules as lexicon_rules_api
from app.api import project_lexicons as project_lexicons_api
from app.core.errors import register_exception_handlers
from app.models.chapter import Chapter
from app.models.lexicon import LexiconTerm, ProjectLexiconConfig
from app.models.project import Project
from app.services.lexicon_service import invalidate_lexicon_caches

USER_ID = "user-lexicon-api"
PROJECT_ID = "proj-lexicon-api"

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
    db_path = tmp_path / "lexicon_api.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(lexicons_api.router, prefix="/api")
    app.include_router(lexicon_rules_api.router, prefix="/api")
    app.include_router(project_lexicons_api.router, prefix="/api")
    app.dependency_overrides[get_db] = override_get_db

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user_id = request.headers.get("x-test-user", USER_ID)
        request.state.is_admin = (
            request.headers.get("x-test-admin", "0") == "1"
        )
        return await call_next(request)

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
    genre: str = "武侠",
    chapters: list[tuple[int, str]] | None = None,
) -> None:
    async with session_factory() as db:
        db.add(
            Project(
                id=PROJECT_ID,
                user_id=USER_ID,
                title="占位项目",
                genre=genre,
            )
        )
        for number, content in chapters or []:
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


async def _create_lexicon(client: AsyncClient, lexicon_key: str = "custom:court") -> None:
    resp = await client.post(
        "/api/lexicons",
        json={"lexicon_key": lexicon_key, "name": "占位词库"},
    )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 1. 引用保护 + force 删除零残留（Review Focus #5）
# ---------------------------------------------------------------------------


async def test_lexicon_and_rule_crud_and_delete_referenced_guard(harness):
    async with harness.client() as client:
        await _create_lexicon(client)

        resp = await client.post(
            "/api/lexicons/custom:court/terms",
            json={
                "terms": [
                    {"term": "占位词甲"},
                    {"term": "占位词乙"},
                    {"term": "占位词甲"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["added_count"] == 2
        assert resp.json()["skipped_count"] == 1

        resp = await client.post(
            "/api/lexicon-rules",
            json={
                "rule_key": "custom:rule_test",
                "name": "占位规则",
                "ban_refs": [
                    {"lexicon_key": "custom:court", "mode": "warning_only"}
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["is_builtin"] is False
        assert resp.json()["source"] == "custom"

        resp = await client.delete("/api/lexicons/custom:court")
        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["code"] == "conflict.lexicon_referenced"
        assert "custom:rule_test" in body["params"]["referenced_by"]

        resp = await client.delete("/api/lexicons/custom:court?force=true")
        assert resp.status_code == 200, resp.text
        assert resp.json()["deleted"] is True
        assert "custom:rule_test" in resp.json()["stripped_rules"]

        resp = await client.get("/api/lexicon-rules/custom:rule_test")
        assert resp.status_code == 200, resp.text
        assert resp.json()["ban_refs"] == []

    async with harness.session_factory() as db:
        term_total = (
            await db.execute(select(func.count()).select_from(LexiconTerm))
        ).scalar_one()
        assert term_total == 0


# ---------------------------------------------------------------------------
# 2. 词条 CoW 编辑 / 重置 / 导出
# ---------------------------------------------------------------------------


async def test_lexicon_term_edit_delete_cow_and_reset_and_export(harness):
    async with harness.client() as client:
        resp = await client.get(
            "/api/lexicons/lexicon:xianxia/terms",
            params={"q": "灵气"},
        )
        assert resp.status_code == 200, resp.text
        page = resp.json()
        assert page["total"] >= 1
        assert page["items"]

        term_id = page["items"][0]["id"]
        resp = await client.put(
            f"/api/lexicons/lexicon:xianxia/terms/{term_id}",
            json={"note": "占位备注"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["note"] == "占位备注"

        resp = await client.post("/api/lexicons/lexicon:xianxia/reset")
        assert resp.status_code == 200, resp.text
        assert resp.json()["reset"] is True

        resp = await client.get(
            "/api/lexicons/lexicon:xianxia/export", params={"format": "json"}
        )
        assert resp.status_code == 200
        assert resp.json()["entries"]

        resp = await client.get(
            "/api/lexicons/lexicon:xianxia/export", params={"format": "txt"}
        )
        assert resp.status_code == 200
        assert resp.text.strip()

        resp = await client.get(
            "/api/lexicons/lexicon:xianxia/export", params={"format": "rime"}
        )
        assert resp.status_code == 200
        assert resp.text.startswith("# Rime dictionary")


# ---------------------------------------------------------------------------
# 3. 规则 DAG 校验 + 本地试测
# ---------------------------------------------------------------------------


async def test_rule_dag_validation_and_local_test_endpoint(harness):
    async with harness.client() as client:
        resp = await client.post(
            "/api/lexicon-rules",
            json={
                "rule_key": "custom:bad_unknown",
                "name": "未知词库规则",
                "ban_refs": [{"lexicon_key": "lexicon:missing", "mode": "hard_ban"}],
            },
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "validation.lexicon_dag_invalid"

        resp = await client.post(
            "/api/lexicon-rules",
            json={
                "rule_key": "custom:bad_rule_ref",
                "name": "引用规则键",
                "ban_refs": [{"lexicon_key": "rule:wuxia", "mode": "hard_ban"}],
            },
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "validation.lexicon_dag_invalid"

        resp = await client.post(
            "/api/lexicon-rules/test",
            json={"text": "他运起神识，拔出劍来。", "genre": "武侠"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert any(hit["term"] == "神识" for hit in body["hard_hits"])
        assert body["script_hits"], "简繁混写应产生 script_hits"
        assert "elapsed_ms" in body


# ---------------------------------------------------------------------------
# 4. 导入预览 → 查询 → 提交
# ---------------------------------------------------------------------------


async def test_import_preview_query_commit_flow_via_http(harness):
    async with harness.client() as client:
        await _create_lexicon(client)

        resp = await client.post(
            "/api/lexicons/import/preview",
            files={
                "file": (
                    "terms.txt",
                    "占位词甲\n占位词乙\n".encode("utf-8"),
                    "text/plain",
                )
            },
        )
        assert resp.status_code == 200, resp.text
        token = resp.json()["import_token"]
        assert token

        resp = await client.get(
            f"/api/lexicons/import/preview/{token}",
            params={"bucket": "kept", "page": 1, "page_size": 10},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["import_token"] == token

        resp = await client.post(
            "/api/lexicons/custom:court/import/commit",
            json={"import_token": token},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["lexicon_key"] == "custom:court"
        assert resp.json()["added_count"] >= 1


# ---------------------------------------------------------------------------
# 5. 项目配置 / 豁免 / 单章与全书扫描
# ---------------------------------------------------------------------------


async def test_project_config_exempt_and_chapter_and_whole_book_scan(harness):
    await _seed_project(
        harness.session_factory,
        chapters=[
            (1, "他神识一扫，元婴初成，元婴稳固。"),
            (2, "元婴运转不息。"),
        ],
    )

    async with harness.session_factory() as db:
        chapter_ids = (
            await db.execute(
                select(Chapter.id)
                .where(Chapter.project_id == PROJECT_ID)
                .order_by(Chapter.chapter_number)
            )
        ).scalars().all()
    chapter_one_id = chapter_ids[0]

    async with harness.client() as client:
        resp = await client.get(f"/api/projects/{PROJECT_ID}/lexicon-config")
        assert resp.status_code == 200, resp.text
        config = resp.json()
        assert config["project_id"] == PROJECT_ID
        assert config["script_mode"] == "zh-Hans"
        assert config["resolved"]["hard_ban_term_count"] > 0

        resp = await client.put(
            f"/api/projects/{PROJECT_ID}/lexicon-config",
            json={
                "enabled_rule_keys": ["rule:wuxia"],
                "script_mode": "zh-Hans",
                "enable_style_warnings": True,
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["enabled_rule_keys"] == ["rule:wuxia"]
        assert "rule:wuxia" in resp.json()["resolved"]["applied_rules"]

        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/chapters/{chapter_one_id}/lexicon-scan"
        )
        assert resp.status_code == 200, resp.text
        chapter_scan = resp.json()
        assert any(hit["term"] == "神识" for hit in chapter_scan["hard_hits"])
        assert chapter_scan["chapter_id"] == chapter_one_id

        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/lexicon-exempt",
            json={"term": "神识"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["added"] is True
        assert "神识" in resp.json()["exempt_terms"]

        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/lexicon-exempt",
            json={"term": "神识"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["added"] is False

        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/chapters/{chapter_one_id}/lexicon-scan"
        )
        assert resp.status_code == 200, resp.text
        assert not any(
            hit["term"] == "神识" for hit in resp.json()["hard_hits"]
        )

        resp = await client.post(f"/api/projects/{PROJECT_ID}/lexicon-scan")
        assert resp.status_code == 200, resp.text
        whole = resp.json()
        assert whole["total_chapters"] == 2
        # 「元婴」在第 1 章出现两次（两个命中 span，occurrences=2），第 2 章一次；
        # 聚合按命中条目计数：2 + 1 = 3，若误将 occurrences 求和则为 5。
        assert whole["total_hard_hits"] == 3
        assert whole["top_terms"]
        assert whole["top_terms"][0]["term"] == "元婴"
        # 词频按命中条目 +1 统计（第 1 章 2 条 + 第 2 章 1 条 = 3），
        # 而非 occurrences 求和（第 1 章 2+2 与第 2 章 1 = 5）。
        assert whole["top_terms"][0]["count"] == 3


# ---------------------------------------------------------------------------
# 6. 回归：上游同步管理员门禁 / 项目配置部分 PUT 不清空
# ---------------------------------------------------------------------------


async def test_upstream_sync_requires_admin(harness):
    """非管理员调用上游同步应返回 403，且不得触发实际同步。"""

    async with harness.client() as client:
        resp = await client.post(
            "/api/lexicons/upstream/sync", json={"targets": "all"}
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "auth.admin_required"


async def test_project_config_partial_put_preserves_other_fields(harness):
    """extra_ban_refs 缺失 mode 应归一化；仅改 script_mode 不得清空其余字段。"""

    await _seed_project(harness.session_factory)

    async with harness.client() as client:
        resp = await client.put(
            f"/api/projects/{PROJECT_ID}/lexicon-config",
            json={
                "extra_ban_refs": [{"lexicon_key": "lexicon:xianxia"}],
                "exempt_terms": ["占位豁免"],
            },
        )
        assert resp.status_code == 200, resp.text
        config = resp.json()
        assert config["extra_ban_refs"] == [
            {"lexicon_key": "lexicon:xianxia", "mode": "hard_ban"}
        ]
        assert config["exempt_terms"] == ["占位豁免"]

        # 仅更新 script_mode：未传字段应保持原值而非被静默清空。
        resp = await client.put(
            f"/api/projects/{PROJECT_ID}/lexicon-config",
            json={"script_mode": "zh-Hant"},
        )
        assert resp.status_code == 200, resp.text
        config = resp.json()
        assert config["script_mode"] == "zh-Hant"
        assert config["extra_ban_refs"] == [
            {"lexicon_key": "lexicon:xianxia", "mode": "hard_ban"}
        ]
        assert config["exempt_terms"] == ["占位豁免"]

        # 重新 GET 复核已持久化，而非仅响应体回显。
        resp = await client.get(f"/api/projects/{PROJECT_ID}/lexicon-config")
        assert resp.status_code == 200, resp.text
        config = resp.json()
        assert config["script_mode"] == "zh-Hant"
        assert config["extra_ban_refs"] == [
            {"lexicon_key": "lexicon:xianxia", "mode": "hard_ban"}
        ]
        assert config["exempt_terms"] == ["占位豁免"]


# ---------------------------------------------------------------------------
# 7. 主应用挂载
# ---------------------------------------------------------------------------


async def test_main_app_mounts_all_lexicon_routes():
    from app.main import app as main_app

    paths = {getattr(route, "path", "") for route in main_app.routes}
    required = {
        "/api/lexicons",
        "/api/lexicons/{lexicon_key}",
        "/api/lexicon-rules",
        "/api/lexicon-rules/test",
        "/api/lexicon-rules/{rule_key}",
        "/api/projects/{project_id}/lexicon-config",
        "/api/projects/{project_id}/lexicon-exempt",
        "/api/projects/{project_id}/lexicon-exempt-batch",
        "/api/projects/{project_id}/chapters/{chapter_id}/lexicon-scan",
        "/api/projects/{project_id}/lexicon-scan",
    }
    missing = required - paths
    assert not missing, f"未挂载路由: {sorted(missing)}"


async def test_batch_exempt_endpoint_deduplicates_and_preserves_existing(harness):
    """批量豁免：去重、去空白、保留既有词，空白幂等且空数组 422。"""

    await _seed_project(harness.session_factory)

    async with harness.client() as client:
        resp = await client.put(
            f"/api/projects/{PROJECT_ID}/lexicon-config",
            json={"exempt_terms": ["既有词"]},
        )
        assert resp.status_code == 200, resp.text

        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/lexicon-exempt-batch",
            json={"terms": ["既有词", " 新词A ", "新词A", "   ", "新词B"]},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["project_id"] == PROJECT_ID
        assert body["added_count"] == 2
        assert body["skipped_count"] == 3
        assert body["exempt_terms"] == ["既有词", "新词A", "新词B"]

        # 全空白输入幂等返回，不新增词条。
        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/lexicon-exempt-batch",
            json={"terms": ["  "]},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["added_count"] == 0
        assert body["skipped_count"] == 1
        assert body["exempt_terms"] == ["既有词", "新词A", "新词B"]

        # 空数组违反 min_length=1。
        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/lexicon-exempt-batch",
            json={"terms": []},
        )
        assert resp.status_code == 422, resp.text


async def test_batch_exempt_whitespace_only_without_config_writes_nothing(harness):
    """从未建过配置行时，全空白批量豁免不得落脏行。"""

    await _seed_project(harness.session_factory)

    async with harness.client() as client:
        resp = await client.post(
            f"/api/projects/{PROJECT_ID}/lexicon-exempt-batch",
            json={"terms": ["   ", ""]},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["added_count"] == 0
        assert body["skipped_count"] == 2
        assert body["exempt_terms"] == []

    async with harness.session_factory() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(ProjectLexiconConfig)
                .where(ProjectLexiconConfig.project_id == PROJECT_ID)
            )
        ).scalar_one()
    assert count == 0
