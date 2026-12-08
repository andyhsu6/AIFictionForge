"""大纲元数据补全服务（outline_metadata_service）单元测试。

覆盖：
- missing_metadata_fields：空结构、占位值、完整结构、characters 空 name
- normalize_structure_metadata / normalize_characters：type 归一、去重、附加属性、占位值
- fill_missing_metadata：只补缺失键、已有值不被覆盖、失败计数、写回 JSON 可解析
- 并发安全（真实 SQLite）：双重提交串行化、AI 等待期人工修改/并发补全不被覆盖
- order_index 异常（DB 重复/缺失、AI 重复/未知）：告警且零跨大纲写入
"""
import asyncio
import json
import logging
from types import SimpleNamespace

from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.character import Character
from app.models.outline import Outline
from app.models.project import Project
from app.models.settings import Settings
from app.services.outline_metadata_service import (
    METADATA_FIELDS,
    fill_missing_metadata,
    missing_metadata_fields,
    normalize_characters,
    normalize_structure_metadata,
)


class _Result:
    """最小化 SQLAlchemy Result 替身。"""

    def __init__(self, scalar=None, items=None):
        self._scalar = scalar
        self._items = items or []

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        items = list(self._items)
        return SimpleNamespace(all=lambda: items)


class _FakeAIService:
    """按顺序吐出预设响应的假 AI 服务。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.prompts = []

    async def call_with_json_retry(self, **kwargs):
        self.prompts.append(kwargs.get("prompt", ""))
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _SignalingAIService:
    """在 AI 调用处挂起并可观测，用于制造真实并发窗口。"""

    def __init__(self, response):
        self._response = response
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.prompts = []

    async def call_with_json_retry(self, **kwargs):
        self.prompts.append(kwargs.get("prompt", ""))
        self.entered.set()
        await self.release.wait()
        return self._response


def _structure_json(structure):
    return None if structure is None else json.dumps(structure, ensure_ascii=False)


def _outline(order_index, structure=None, title=None, outline_id=None):
    return SimpleNamespace(
        id=outline_id or f"outline-{order_index}",
        order_index=order_index,
        title=title or f"第{order_index}章大纲",
        content=f"第{order_index}章概要",
        structure=_structure_json(structure),
    )


def _project():
    return SimpleNamespace(
        id="p1", user_id="u1", title="placeholder project", theme=None, genre=None,
        world_time_period=None, world_location=None, world_atmosphere=None, world_rules=None,
    )


# ---------------------------------------------------------------- missing_metadata_fields


def test_missing_all_fields_for_empty_structure():
    assert missing_metadata_fields({}) == list(METADATA_FIELDS)


def test_missing_fields_for_placeholder_values():
    structure = {
        "scenes": ["", "未设定"],
        "characters": [{"name": "", "type": "character"}],
        "key_points": ["未知"],
        "emotion": "待定",
        "goal": "无",
    }
    assert missing_metadata_fields(structure) == list(METADATA_FIELDS)


def test_complete_structure_has_no_missing_fields():
    structure = {
        "scenes": ["城门", "地牢"],
        "characters": [{"name": "甲", "type": "character"}],
        "key_points": ["甲夺取令牌"],
        "emotion": "戒备→信任",
        "goal": "主角获得线索",
    }
    assert missing_metadata_fields(structure) == []


def test_characters_with_empty_name_counts_as_missing():
    structure = {
        "scenes": ["城门"],
        "characters": [{"name": "   ", "type": "character"}, {"type": "organization"}],
        "key_points": ["甲登场"],
        "emotion": "紧张",
        "goal": "获得线索",
    }
    assert missing_metadata_fields(structure) == ["characters"]


def test_missing_fields_keep_fixed_order():
    structure = {"scenes": ["城门"], "characters": [{"name": "甲", "type": "character"}]}
    assert missing_metadata_fields(structure) == ["key_points", "emotion", "goal"]


def test_key_events_only_counts_as_having_key_points():
    """key_points / key_events 是同一内容的两套键名：只写 key_events 不算缺失。"""
    structure = {
        "scenes": ["城门"],
        "characters": [{"name": "甲", "type": "character"}],
        "key_events": ["甲登场"],
        "emotion": "紧张",
        "goal": "获得线索",
    }
    assert missing_metadata_fields(structure) == []


def test_key_points_placeholder_with_key_events_is_not_missing():
    structure = {
        "scenes": ["城门"],
        "characters": [{"name": "甲", "type": "character"}],
        "key_points": ["未设定"],
        "key_events": ["甲登场"],
        "emotion": "紧张",
        "goal": "获得线索",
    }
    assert missing_metadata_fields(structure) == []


def test_key_points_missing_when_both_keys_empty():
    structure = {
        "scenes": ["城门"],
        "characters": [{"name": "甲", "type": "character"}],
        "key_events": ["未知"],
        "emotion": "紧张",
        "goal": "获得线索",
    }
    assert missing_metadata_fields(structure) == ["key_points"]


# ------------------------------------------------------------- normalize_structure_metadata


def test_normalize_invalid_type_falls_back_to_character():
    normalized = normalize_structure_metadata(
        {"characters": [{"name": "张三", "type": "person"}, {"name": "青云宗", "type": "organization"}]}
    )
    assert normalized["characters"] == [
        {"name": "张三", "type": "character"},
        {"name": "青云宗", "type": "organization"},
    ]


def test_normalize_dedupes_and_cleans_placeholders():
    normalized = normalize_structure_metadata({
        "scenes": ["城门", "城门 ", "未设定", ""],
        "characters": [
            {"name": "张三", "type": "character"},
            {"name": "张三", "type": "character"},
            {"name": "", "type": "character"},
        ],
        "key_points": ["甲登场", "甲登场", "未知"],
        "emotion": "未知",
        "goal": "   ",
    })
    assert normalized["scenes"] == ["城门"]
    assert normalized["characters"] == [{"name": "张三", "type": "character"}]
    assert normalized["key_points"] == ["甲登场"]
    assert normalized["emotion"] == ""
    assert normalized["goal"] == ""


def test_normalize_accepts_key_events_fallback_and_non_dict_input():
    normalized = normalize_structure_metadata({"key_events": ["事件一"], "emotional_tone": "紧张"})
    assert normalized["key_points"] == ["事件一"]
    assert normalized["emotion"] == "紧张"
    # 非 dict 输入不抛错，全部按缺失处理
    assert normalize_structure_metadata(None)["scenes"] == []


# --------------------------------------------------------------------- normalize_characters


def test_normalize_characters_dedupes_case_insensitively_keeping_first_casing():
    assert normalize_characters([{"name": "RoleA"}, {"name": "rolea"}]) == [
        {"name": "RoleA", "type": "character"}
    ]


def test_normalize_characters_keeps_same_name_with_different_type():
    assert normalize_characters([
        {"name": "RoleA", "type": "character"},
        {"name": "RoleA", "type": "organization"},
    ]) == [
        {"name": "RoleA", "type": "character"},
        {"name": "RoleA", "type": "organization"},
    ]


def test_normalize_characters_preserves_extras_and_backfills_from_duplicate():
    assert normalize_characters([
        {"name": "RoleA", "desc": " 首见描述 ", "unknown": None},
        {"name": "RoleA", "desc": "ignored", "nick": "A", "empty": ""},
    ]) == [
        {"name": "RoleA", "type": "character", "desc": "首见描述", "nick": "A"},
    ]


def test_normalize_characters_normalizes_type_case_and_falls_back():
    assert normalize_characters([
        {"name": "GuildA", "type": "Organization"},
        {"name": "RoleB", "type": "person"},
    ]) == [
        {"name": "GuildA", "type": "organization"},
        {"name": "RoleB", "type": "character"},
    ]


def test_normalize_characters_drops_placeholders_and_infers_type_from_string():
    assert normalize_characters([{"name": "未设定"}, {"name": ""}, " 未知 ", None]) == []
    assert normalize_characters(["GuildA宗门"]) == [{"name": "GuildA宗门", "type": "organization"}]
    assert normalize_characters(["GuildA宗门"], infer_type_from_string=False) == [
        {"name": "GuildA宗门", "type": "character"}
    ]


def test_normalize_characters_scalar_and_fallback_name_key():
    assert normalize_characters({"name": "RoleA"}, allow_scalar=True) == [
        {"name": "RoleA", "type": "character"}
    ]
    assert normalize_characters(
        [{"character": "RoleA", "character_desc": "x"}],
        fallback_name_keys=("character",),
    ) == [{"name": "RoleA", "type": "character", "character_desc": "x"}]


# ------------------------------------------------------------------ fill_missing_metadata


def _build_db(project, outlines, *, re_read_batches=None):
    """构造 execute 替身：项目 → 大纲 → 用户偏好 → 角色 → 每批写回前的重读。"""
    from unittest.mock import AsyncMock

    results = [
        _Result(scalar=project),
        _Result(items=outlines),
        _Result(scalar=None),  # resolve_user_generation_language 读 Settings，无偏好
        _Result(items=[]),
    ]
    for items in (re_read_batches if re_read_batches is not None else [outlines]):
        results.append(_Result(items=items))

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=results)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.in_transaction = lambda: False
    return db


def _run_fill(db, ai_service, *, content_language="zh"):
    return asyncio.run(
        fill_missing_metadata(
            db,
            "p1",
            None,
            ai_service,
            provider=None,
            model="test-model",
            content_language=content_language,
        )
    )


def test_fill_missing_metadata_only_fills_missing_and_counts_failures():
    project = _project()

    partial = {"emotion": "紧张", "key_points": ["既有要点"]}
    complete = {
        "scenes": ["城门"],
        "characters": [{"name": "甲", "type": "character"}],
        "key_points": ["甲登场"],
        "emotion": "戒备→信任",
        "goal": "获得线索",
    }
    # 9 条待补（1 条部分缺失 + 8 条全空），外加 1 条已完整（应计入 skipped）
    outlines = [_outline(1, partial)] + [_outline(i) for i in range(2, 10)] + [
        _outline(10, complete)
    ]

    batch_one = [
        {
            "order_index": index,
            "scenes": [f"场景{index}"],
            "characters": [{"name": f"角色{index}", "type": "character"}],
            "key_points": [f"事件{index}"],
            "emotion": "平静",  # 已存在的 emotion 不得被覆盖
            "goal": f"目标{index}",
        }
        for index in range(1, 8)  # 故意漏掉 order_index=8，用于失败计数
    ]
    ai_service = _FakeAIService([batch_one, RuntimeError("上游失败")])

    db = _build_db(project, outlines)
    progress_calls = []

    async def _progress(message, current, total):
        progress_calls.append((message, current, total))

    summary = asyncio.run(
        fill_missing_metadata(
            db,
            "p1",
            None,
            ai_service,
            provider=None,
            model="test-model",
            content_language="zh",
            progress=_progress,
        )
    )

    assert summary == {"total": 10, "filled": 7, "skipped": 1, "failed": 2}
    # 两批 → 两次 AI 调用，提示词带字段定义与占位值禁令
    assert len(ai_service.prompts) == 2
    assert "禁止使用" in ai_service.prompts[0]
    assert "order_index=1" in ai_service.prompts[0]
    # 进度回调按批触发（8 + 1）
    assert [call[1:] for call in progress_calls] == [(8, 9), (9, 9)]

    # 部分缺失的大纲：补了新键，原有 emotion/key_points 未被覆盖
    merged = json.loads(outlines[0].structure)
    assert merged["emotion"] == "紧张"
    assert merged["key_points"] == ["既有要点"]
    assert merged["scenes"] == ["场景1"]
    assert merged["goal"] == "目标1"
    assert merged["characters"] == [{"name": "角色1", "type": "character"}]

    # 批次失败的大纲保持原样（空 structure 不写回）
    assert outlines[8].structure is None  # order_index=9，所在第二批失败
    # 已完整的大纲一字不动
    assert json.loads(outlines[9].structure) == complete


def test_fill_missing_metadata_returns_counts_without_ai_when_nothing_missing():
    project = SimpleNamespace(id="p1", user_id="u1", title="测试书")
    complete = {
        "scenes": ["城门"],
        "characters": [{"name": "甲", "type": "character"}],
        "key_points": ["甲登场"],
        "emotion": "紧张",
        "goal": "获得线索",
    }
    db = _build_db(project, [_outline(1, complete)])
    ai_service = _FakeAIService([])

    summary = asyncio.run(
        fill_missing_metadata(
            db, "p1", ["outline-1"], ai_service,
            provider=None, model=None, content_language=None,
        )
    )

    assert summary == {"total": 1, "filled": 0, "skipped": 1, "failed": 0}
    assert ai_service.prompts == []


# --------------------------------------------------------------- order_index 异常（替身 DB）


def test_db_duplicate_order_index_skips_ambiguous_and_fills_unique(caplog):
    """DB 重复 order_index：两条歧义项都不写，唯一项正常补全。"""
    ambiguous_a = _outline(1, outline_id="outline-1a")
    ambiguous_b = _outline(1, outline_id="outline-1b")
    unique = _outline(2)
    ai_service = _FakeAIService([[
        {"order_index": 1, "scenes": ["场景1"]},  # 歧义，绝不能落到任一条上
        {"order_index": 2, "scenes": ["场景2"]},
    ]])
    db = _build_db(_project(), [ambiguous_a, ambiguous_b, unique], re_read_batches=[[unique]])

    with caplog.at_level(logging.WARNING, logger="app.services.outline_metadata_service"):
        summary = _run_fill(db, ai_service)

    assert summary == {"total": 3, "filled": 1, "skipped": 0, "failed": 2}
    assert any("重复 order_index=1" in record.getMessage() for record in caplog.records)
    assert ambiguous_a.structure is None
    assert ambiguous_b.structure is None
    assert json.loads(unique.structure) == {"scenes": ["场景2"]}


def test_db_missing_order_index_skipped_without_ai(caplog):
    outline = _outline(None, outline_id="outline-none")
    ai_service = _FakeAIService([])
    db = _build_db(_project(), [outline])

    with caplog.at_level(logging.WARNING, logger="app.services.outline_metadata_service"):
        summary = _run_fill(db, ai_service)

    assert summary == {"total": 1, "filled": 0, "skipped": 0, "failed": 1}
    assert ai_service.prompts == []
    assert outline.structure is None
    assert any("缺失 order_index" in record.getMessage() for record in caplog.records)


def test_ai_duplicate_order_index_never_written(caplog):
    outlines = [_outline(1), _outline(2)]
    ai_service = _FakeAIService([[
        {"order_index": 1, "scenes": ["场景1"]},
        {"order_index": 1, "scenes": ["场景1-冲突"]},
        {"order_index": 2, "scenes": ["场景2"]},
    ]])
    db = _build_db(_project(), outlines)

    with caplog.at_level(logging.WARNING, logger="app.services.outline_metadata_service"):
        summary = _run_fill(db, ai_service)

    assert summary == {"total": 2, "filled": 1, "skipped": 0, "failed": 1}
    assert outlines[0].structure is None
    assert json.loads(outlines[1].structure) == {"scenes": ["场景2"]}
    assert any("重复 order_index" in record.getMessage() for record in caplog.records)


def test_ai_unknown_order_index_is_ignored(caplog):
    outline = _outline(1)
    ai_service = _FakeAIService([[{"order_index": 99, "scenes": ["场景1"]}]])
    db = _build_db(_project(), [outline])

    with caplog.at_level(logging.WARNING, logger="app.services.outline_metadata_service"):
        summary = _run_fill(db, ai_service)

    assert summary == {"total": 1, "filled": 0, "skipped": 0, "failed": 1}
    assert outline.structure is None
    assert any("未知 order_index" in record.getMessage() for record in caplog.records)


# ------------------------------------------------------- 并发安全（真实 SQLite + WAL）


async def _sqlite_env(db_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 10}
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _wal_mode(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[Project.__table__, Outline.__table__, Character.__table__, Settings.__table__],
        )
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


async def _seed(factory, rows):
    async with factory() as session:
        session.add(Project(id="p1", user_id="u1", title="placeholder project"))
        for outline_id, order_index, structure in rows:
            session.add(
                Outline(
                    id=outline_id,
                    project_id="p1",
                    title=f"第{order_index}章大纲",
                    content="章节概要",
                    structure=_structure_json(structure),
                    order_index=order_index,
                )
            )
        await session.commit()


async def _read_structure(factory, outline_id="outline-1"):
    async with factory() as session:
        outline = await session.get(Outline, outline_id)
        return None if not outline.structure else json.loads(outline.structure)


def test_double_submit_race_fills_all_fields_without_losing_any(tmp_path):
    """两次并发补全被项目锁串行化：先到的只填子集，后到的补齐剩余字段。"""

    async def scenario():
        engine, factory = await _sqlite_env(tmp_path / "double-submit.db")
        await _seed(factory, [("outline-1", 1, {})])
        first_ai = _SignalingAIService([
            {"order_index": 1, "scenes": ["场景1"], "emotion": "one"},
        ])
        second_ai = _FakeAIService([[
            {
                "order_index": 1,
                "characters": [{"name": "RoleA", "type": "character"}],
                "key_points": ["事件1"],
                "goal": "目标1",
                "emotion": "two",  # 冲突值：不得覆盖已写入的 emotion
            },
        ]])
        async with factory() as session_one, factory() as session_two:
            first = asyncio.create_task(
                fill_missing_metadata(
                    session_one, "p1", None, first_ai,
                    provider=None, model=None, content_language=None,
                )
            )
            await first_ai.entered.wait()  # 第一次调用已持有项目锁并挂起在 AI 调用
            second = asyncio.create_task(
                fill_missing_metadata(
                    session_two, "p1", None, second_ai,
                    provider=None, model=None, content_language=None,
                )
            )
            first_ai.release.set()
            summaries = await asyncio.gather(first, second)
        merged = await _read_structure(factory)
        await engine.dispose()
        return summaries, merged, second_ai

    summaries, merged, second_ai = asyncio.run(scenario())

    assert summaries[0] == {"total": 1, "filled": 1, "skipped": 0, "failed": 0}
    assert summaries[1] == {"total": 1, "filled": 1, "skipped": 0, "failed": 0}
    assert len(second_ai.prompts) == 1  # 串行化后才读到剩余缺失字段
    assert merged == {
        "scenes": ["场景1"],
        "characters": [{"name": "RoleA", "type": "character"}],
        "key_points": ["事件1"],
        "emotion": "one",
        "goal": "目标1",
    }


def test_manual_edit_during_ai_await_is_preserved(tmp_path):
    """AI 等待期间其他会话提交的人工修改必须保留，只补仍缺失字段。"""

    async def scenario():
        engine, factory = await _sqlite_env(tmp_path / "manual-edit.db")
        await _seed(factory, [("outline-1", 1, {})])
        ai_service = _SignalingAIService([{
            "order_index": 1,
            "scenes": ["场景1"],
            "characters": [{"name": "RoleA", "type": "character"}],
            "key_points": ["事件1"],
            "emotion": "ai-emotion",
            "goal": "目标1",
        }])
        async with factory() as session:
            task = asyncio.create_task(
                fill_missing_metadata(
                    session, "p1", None, ai_service,
                    provider=None, model=None, content_language=None,
                )
            )
            await ai_service.entered.wait()
            async with factory() as writer:
                await writer.execute(
                    update(Outline)
                    .where(Outline.id == "outline-1")
                    .values(structure=json.dumps({"emotion": "manual-emotion"}, ensure_ascii=False))
                )
                await writer.commit()
            ai_service.release.set()
            summary = await task
        merged = await _read_structure(factory)
        await engine.dispose()
        return summary, merged

    summary, merged = asyncio.run(scenario())

    assert summary == {"total": 1, "filled": 1, "skipped": 0, "failed": 0}
    assert merged["emotion"] == "manual-emotion"  # 人工值不被 AI 覆盖
    assert merged["scenes"] == ["场景1"]
    assert merged["characters"] == [{"name": "RoleA", "type": "character"}]
    assert merged["key_points"] == ["事件1"]
    assert merged["goal"] == "目标1"


def test_full_completion_during_ai_await_counts_as_skipped(tmp_path):
    """AI 等待期间其他会话已补全全部字段：本批按 skipped 计数且不覆盖。"""

    manual = {
        "scenes": ["人工场景"],
        "characters": [{"name": "RoleB", "type": "character"}],
        "key_points": ["人工事件"],
        "emotion": "人工情绪",
        "goal": "人工目标",
    }

    async def scenario():
        engine, factory = await _sqlite_env(tmp_path / "full-completion.db")
        await _seed(factory, [("outline-1", 1, {})])
        ai_service = _SignalingAIService([{
            "order_index": 1,
            "scenes": ["ai-scene"],
            "characters": [{"name": "RoleA", "type": "character"}],
            "key_points": ["ai-event"],
            "emotion": "ai-emotion",
            "goal": "ai-goal",
        }])
        async with factory() as session:
            task = asyncio.create_task(
                fill_missing_metadata(
                    session, "p1", None, ai_service,
                    provider=None, model=None, content_language=None,
                )
            )
            await ai_service.entered.wait()
            async with factory() as writer:
                await writer.execute(
                    update(Outline)
                    .where(Outline.id == "outline-1")
                    .values(structure=json.dumps(manual, ensure_ascii=False))
                )
                await writer.commit()
            ai_service.release.set()
            summary = await task
        merged = await _read_structure(factory)
        await engine.dispose()
        return summary, merged

    summary, merged = asyncio.run(scenario())

    assert summary == {"total": 1, "filled": 0, "skipped": 1, "failed": 0}
    assert merged == manual


def test_ai_order_index_coerces_numeric_string_and_whole_float_but_rejects_bool_and_fraction(caplog):
    """AI 返回的整数字符串/整数浮点应正常归属；bool/小数/非数字按非法忽略并告警。"""
    from app.services.outline_metadata_service import _index_response_items

    raw = [
        {"order_index": "1", "scenes": ["场景1"]},
        {"order_index": 2.0, "scenes": ["场景2"]},
        {"order_index": True, "scenes": ["布尔误判"]},
        {"order_index": 1.5, "scenes": ["小数误判"]},
        {"order_index": "abc", "scenes": ["非法串"]},
    ]
    with caplog.at_level("WARNING"):
        indexed = _index_response_items(raw, expected_indices={1, 2})

    assert set(indexed.keys()) == {1, 2}
    assert indexed[1]["scenes"] == ["场景1"]
    assert indexed[2]["scenes"] == ["场景2"]
    assert any("3" in rec.message and "order_index" in rec.message for rec in caplog.records)


def test_reread_skips_deleted_and_reordered_outlines_without_cross_write(tmp_path, caplog):
    """AI 等待期间大纲被删除或 order_index 漂移：重读跳过并告警，不发生跨大纲写入。"""
    from sqlalchemy import delete

    async def scenario():
        engine, factory = await _sqlite_env(tmp_path / "reread-guard.db")
        await _seed(factory, [("outline-1", 1, {}), ("outline-2", 2, {})])
        ai_service = _SignalingAIService([
            {"order_index": 1, "scenes": ["场景1"]},
            {"order_index": 2, "scenes": ["场景2"]},
        ])
        async with factory() as session:
            task = asyncio.create_task(
                fill_missing_metadata(
                    session, "p1", None, ai_service,
                    provider=None, model=None, content_language=None,
                )
            )
            await ai_service.entered.wait()
            async with factory() as writer:
                await writer.execute(delete(Outline).where(Outline.id == "outline-1"))
                await writer.execute(
                    update(Outline).where(Outline.id == "outline-2").values(order_index=99)
                )
                await writer.commit()
            ai_service.release.set()
            summary = await task
        remaining = await _read_structure(factory, "outline-2")
        await engine.dispose()
        return summary, remaining

    with caplog.at_level("WARNING"):
        summary, remaining = asyncio.run(scenario())

    assert summary == {"total": 2, "filled": 0, "skipped": 0, "failed": 2}
    assert remaining == {}
    assert any("未找到大纲" in rec.message for rec in caplog.records)
    assert any("order_index 变化" in rec.message for rec in caplog.records)
