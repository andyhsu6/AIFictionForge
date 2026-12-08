"""批量补全大纲结构化元数据。

大纲的 `structure` 列（Text JSON）承载 scenes/characters/key_points/emotion/goal
五个结构化字段。AI 生成或手工导入后常出现空值、空列表或"未设定/未知/待定"这类
占位值，导致下游（章节生成、上下文注入、agent 工具）拿不到可用信息。本服务按批
（BATCH_SIZE 条/次）向 AI 请求**仅缺失字段**，合并写回，已有非空值一律不覆盖。

设计约束：
- 只补缺失，不重写已有内容（避免二次生成把用户手工修改冲掉）；
- 单批失败只累加 failed 计数，不中断整个任务；
- 不新增数据库列：写回仍是 `structure` 的 JSON 文本。
"""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)
from weakref import WeakValueDictionary

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_write_lock import db_write_lock
from app.core.errors import ApiError
from app.logger import get_logger
from app.services.language_resolver import (
    append_language_instruction,
    resolve_user_generation_language,
)

if TYPE_CHECKING:
    from app.models.character import Character
    from app.models.outline import Outline
    from app.models.project import Project

logger = get_logger(__name__)

# 视为"未填写"的占位值（比较前统一 strip + casefold）
PLACEHOLDER_VALUES = {"", "未设定", "未知", "待定", "无", "none", "n/a"}

# 检查顺序固定，返回值顺序随之固定（测试与调用方都依赖）
METADATA_FIELDS: Tuple[str, ...] = ("scenes", "characters", "key_points", "emotion", "goal")

BATCH_SIZE = 8
MAX_EXISTING_CHARACTERS = 30

_ORG_KEYWORDS = (
    "宗", "门", "派", "阁", "会", "帮", "盟", "国", "军", "司", "院", "族", "府",
    "殿", "教", "堂", "队", "集团", "组织", "势力",
)

ProgressCallback = Callable[[str, int, int], Awaitable[None]]

# 同一项目的补全任务串行化（weakref 自驱逐）：避免双重提交时两次任务
# 各自读到旧快照、互相覆盖产出。
_project_backfill_locks: "WeakValueDictionary[str, asyncio.Lock]" = WeakValueDictionary()


@asynccontextmanager
async def _project_backfill_lock(project_id: str) -> AsyncIterator[asyncio.Lock]:
    lock = _project_backfill_locks.get(project_id)
    if lock is None:
        lock = asyncio.Lock()
        _project_backfill_locks[project_id] = lock
    async with lock:
        yield lock


async def _reset_clean_read_transaction(db: AsyncSession) -> None:
    """结束只读 SQLAlchemy 事务，让 SQLite WAL 能看到其他会话刚提交的写入。

    严格用 `is True` 判断，避免把 AsyncMock（测试替身）当成真实事务而误调 rollback。
    """
    in_tx = getattr(db, "in_transaction", None)
    if not callable(in_tx) or in_tx() is not True:
        return
    if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
        return
    await db.rollback()



def _is_placeholder_text(value: Any) -> bool:
    """字符串是否为占位值（None 也算）。"""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return value.strip().casefold() in PLACEHOLDER_VALUES


def _is_missing_value(value: Any) -> bool:
    """单个字段值是否等同于"未填写"：None/空串/占位值/空列表/仅占位值的列表。"""
    if value is None:
        return True
    if isinstance(value, str):
        return _is_placeholder_text(value)
    if isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, dict):
                if not _is_placeholder_text(item.get("name")):
                    return False
            elif not _is_placeholder_text(item if isinstance(item, str) else str(item)):
                return False
        return True
    if isinstance(value, dict):
        return not value
    return not value


def _character_name(entry: Any) -> str:
    """取角色条目名称：dict 取 name，字符串条目自身即名称。"""
    if isinstance(entry, dict):
        raw = entry.get("name")
    else:
        raw = entry
    return str(raw or "").strip()


def _has_named_character(value: Any) -> bool:
    """characters 是否含至少一个有名有姓的条目（空 name 一律过滤）。"""
    if not isinstance(value, (list, tuple)):
        return False
    for entry in value:
        name = _character_name(entry)
        if name and not _is_placeholder_text(name):
            return True
    return False


def missing_metadata_fields(structure: dict) -> list[str]:
    """返回缺失的结构化字段名（固定顺序 scenes→characters→key_points→emotion→goal）。

    `key_points` 与 `key_events` 是同一份内容的两套键名：只要其中任一有非占位值
    就算已填写，否则只写了 `key_events` 的 structure 会被判缺失、补全任务重复生成。
    """
    if not isinstance(structure, dict):
        return list(METADATA_FIELDS)

    missing: List[str] = []
    for field in METADATA_FIELDS:
        value = structure.get(field)
        if field == "characters":
            if not _has_named_character(value):
                missing.append(field)
        elif field == "key_points":
            if _is_missing_value(value) and _is_missing_value(structure.get("key_events")):
                missing.append(field)
        elif _is_missing_value(value):
            missing.append(field)
    return missing


def _normalize_text_list(value: Any) -> List[str]:
    """字符串列表规范化：去空、去占位值、去重（保序）。"""
    if isinstance(value, str):
        candidates: Sequence[Any] = [value]
    elif isinstance(value, (list, tuple)):
        candidates = value
    else:
        return []

    normalized: List[str] = []
    seen = set()
    for item in candidates:
        text = str(item).strip() if not isinstance(item, dict) else ""
        if not text or _is_placeholder_text(text):
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(text)
    return normalized


def _is_empty_extra_value(value: Any) -> bool:
    """角色条目附加属性是否等同于空值（None/占位文本/空容器）。"""
    if value is None:
        return True
    if isinstance(value, str):
        return _is_placeholder_text(value)
    if isinstance(value, (list, tuple, set, dict)):
        return _is_missing_value(value)
    return False


def normalize_characters(
    value: Any,
    *,
    infer_type_from_string: bool = True,
    allow_scalar: bool = False,
    fallback_name_keys: Tuple[str, ...] = (),
) -> List[Dict[str, Any]]:
    """characters 规范化：type 仅允许 character/organization，按 (name, type) 去重。

    - `allow_scalar`：单条对象/字符串也接受；
    - `fallback_name_keys`：`name` 缺失时依次尝试的名称键（不参与附加属性）；
    - `infer_type_from_string`：字符串条目按组织关键词推断 organization。
    """
    if allow_scalar and value is not None and not isinstance(value, (list, tuple)):
        entries: Sequence[Any] = [value]
    elif isinstance(value, (list, tuple)):
        entries = value
    else:
        return []

    normalized: List[Dict[str, Any]] = []
    stored_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in entries:
        extra: Dict[str, Any] = {}
        used_name_key: Optional[str] = None
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            if not name or _is_placeholder_text(name):
                name = ""
                for key in fallback_name_keys:
                    candidate = str(entry.get(key) or "").strip()
                    if candidate and not _is_placeholder_text(candidate):
                        name = candidate
                        used_name_key = key
                        break
            if not name or _is_placeholder_text(name):
                continue

            entity_type = str(entry.get("type") or "character").strip().lower()
            if entity_type not in ("character", "organization"):
                entity_type = "character"

            for key, item in entry.items():
                if key in ("name", "type") or key == used_name_key:
                    continue
                if _is_empty_extra_value(item):
                    continue
                extra[key] = item.strip() if isinstance(item, str) else item
        else:
            name = str(entry or "").strip()
            if not name or _is_placeholder_text(name):
                continue
            if infer_type_from_string and any(k in name for k in _ORG_KEYWORDS):
                entity_type = "organization"
            else:
                entity_type = "character"

        dedup_key = (name.casefold(), entity_type)
        stored = stored_by_key.get(dedup_key)
        if stored is not None:
            # 首次出现的 name 大小写与属性优先，后续重复只回填首次缺失的属性
            for key, item in extra.items():
                stored.setdefault(key, item)
            continue

        item_out: Dict[str, Any] = {"name": name, "type": entity_type}
        item_out.update(extra)
        stored_by_key[dedup_key] = item_out
        normalized.append(item_out)
    return normalized


def _normalize_scalar(value: Any) -> str:
    """单值字段规范化：占位值归空串。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if _is_placeholder_text(text) else text


def normalize_structure_metadata(raw: dict) -> dict:
    """规范化 AI 返回的元数据字段，输出恒含五个键（缺/无效值为空串或空列表）。"""
    if not isinstance(raw, dict):
        raw = {}

    key_points_source = raw.get("key_points")
    if key_points_source is None:
        key_points_source = raw.get("key_events")

    return {
        "scenes": _normalize_text_list(raw.get("scenes")),
        "characters": normalize_characters(raw.get("characters")),
        "key_points": _normalize_text_list(key_points_source),
        "emotion": _normalize_scalar(raw.get("emotion") if raw.get("emotion") is not None else raw.get("emotional_tone")),
        "goal": _normalize_scalar(raw.get("goal") if raw.get("goal") is not None else raw.get("narrative_goal")),
    }


def _load_structure(raw_structure: Any) -> dict:
    """把 Outline.structure 解析成 dict；损坏/非对象内容按空结构处理。"""
    if isinstance(raw_structure, dict):
        return dict(raw_structure)
    if not isinstance(raw_structure, str) or not raw_structure.strip():
        return {}
    try:
        parsed = json.loads(raw_structure)
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.warning("大纲 structure JSON 解析失败，按空结构补全")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _build_characters_info(characters: Sequence[Any]) -> str:
    """项目已有角色/组织清单，供 AI 对齐人名。"""
    if not characters:
        return "暂无已有角色"

    lines = []
    for char in characters:
        kind = "组织" if getattr(char, "is_organization", False) else "角色"
        lines.append(f"- {char.name}（{kind}）")
    return "\n".join(lines)


def _build_batch_prompt(
    project: Any,
    characters: Sequence[Any],
    batch: Sequence[Tuple[Any, dict]],
    language: str,
) -> str:
    """构造单批补全提示词：只要求返回缺失字段的 JSON 数组。"""
    chapter_lines = []
    for outline, structure in batch:
        missing = missing_metadata_fields(structure)
        overview = (outline.content or "").strip()
        if len(overview) > 300:
            overview = overview[:300] + "…"
        chapter_lines.append(
            f"- order_index={outline.order_index}《{outline.title}》缺失字段：{'、'.join(missing)}\n"
            f"  章节概要：{overview or '（无）'}"
        )

    prompt = f"""你在为一部小说批量补全章节大纲的结构化元数据。

【项目信息】
书名：{project.title}
主题：{project.theme or '未提供'}
类型：{project.genre or '未提供'}
时间背景：{project.world_time_period or '未提供'}
地理位置：{project.world_location or '未提供'}
氛围基调：{project.world_atmosphere or '未提供'}
世界规则：{project.world_rules or '未提供'}

【已有角色与组织】
{_build_characters_info(characters)}

【字段定义】
- key_points：本章必须发生的关键事件，可验证（谁做了什么、导致什么结果）
- scenes：具体地点与场景功能（该场景承担什么叙事作用）
- characters：出场角色与组织；type 为 "character" 表示个人，"organization" 表示组织/势力/门派/帮派等，必须区分，不要把组织当作角色
- emotion：本章情绪起点→终点（如"戒备→信任"）
- goal：本章结束时主角/读者状态发生的变化

【待补全章节】
{chr(10).join(chapter_lines)}

【输出格式】
只返回一个 JSON 数组，每项形如：
[{{"order_index": 1, "scenes": ["场景1"], "characters": [{{"name": "角色名", "type": "character"}}], "key_points": ["关键事件1"], "emotion": "起点→终点", "goal": "状态变化"}}]
每项只包含该章缺失的字段；已有非空值的字段不要返回，更不要改写。
characters 中角色名优先使用【已有角色与组织】里的现成名称。

【禁止】
禁止使用"未设定""未知""待定"等占位值填充任何字段；无法确定某字段时，省略该字段。"""

    return append_language_instruction(prompt, language)


def _coerce_order_index(raw_value: Any) -> Optional[int]:
    """把 AI 返回的 order_index 规整为整数：接受 int、整数值 float 与整数字符串，拒绝 bool/非整数。"""
    if raw_value is None or isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        return raw_value
    if isinstance(raw_value, float):
        return int(raw_value) if raw_value.is_integer() else None
    if isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _index_response_items(
    raw: Any, expected_indices: Optional[set[int]] = None
) -> Dict[int, dict]:
    """把 AI 返回（数组，或包着数组的对象）按 order_index 建索引。

    无法安全归属的项一律丢弃并告警：非 dict、order_index 缺失/无法解析为整数、未知
    order_index、重复 order_index（歧义项绝不写回，避免跨大纲误写）。
    """
    items = raw
    if isinstance(raw, dict):
        items = next((value for value in raw.values() if isinstance(value, list)), None)
    if not isinstance(items, list):
        return {}

    indexed: Dict[int, dict] = {}
    duplicate_indices: set[int] = set()
    unknown_indices: set[int] = set()
    invalid_count = 0
    for item in items:
        if not isinstance(item, dict):
            invalid_count += 1
            continue
        order_index = _coerce_order_index(item.get("order_index"))
        if order_index is None:
            invalid_count += 1
            continue
        if expected_indices is not None and order_index not in expected_indices:
            unknown_indices.add(order_index)
            continue
        if order_index in indexed:
            duplicate_indices.add(order_index)
            indexed.pop(order_index, None)
            continue
        if order_index in duplicate_indices:
            continue
        indexed[order_index] = item

    if duplicate_indices:
        logger.warning(
            "大纲元数据补全检测到 AI 返回重复 order_index=%s，跳过歧义项避免跨大纲写入",
            sorted(duplicate_indices),
        )
    if unknown_indices:
        logger.warning(
            "大纲元数据补全忽略 AI 返回的未知 order_index=%s",
            sorted(unknown_indices),
        )
    if invalid_count:
        logger.warning("大纲元数据补全忽略 %s 条缺少有效 order_index 的 AI 返回项", invalid_count)
    return indexed


def _merge_metadata(structure: dict, item: dict) -> bool:
    """把 AI 返回项合并进 structure：只写仍缺失的键，返回是否有实际写入。"""
    normalized = normalize_structure_metadata(item)
    updated = False
    for field in missing_metadata_fields(structure):
        value = normalized.get(field)
        if _is_missing_value(value):
            continue
        structure[field] = value
        updated = True
    return updated


def _snapshot_outline(outline: Outline) -> SimpleNamespace:
    """把 ORM 行拍平成纯数据快照：后续 rollback/commit 使其过期也不会触发隐式 IO。"""
    return SimpleNamespace(
        id=outline.id,
        order_index=outline.order_index,
        title=outline.title,
        content=outline.content,
    )


async def fill_missing_metadata(
    db: AsyncSession,
    project_id: str,
    outline_ids: Optional[Sequence[str]],
    ai_service: Any,
    *,
    provider: Optional[str],
    model: Optional[str],
    content_language: Any,
    progress: Optional[ProgressCallback] = None,
) -> dict:
    """批量补全项目大纲的缺失元数据。

    并发约定：
    - 同一项目同一时刻只跑一个补全任务（`_project_backfill_lock`）；
    - AI 调用期间**不持有** `db_write_lock`；
    - 写回前在 `db_write_lock` 内重读并按最新内容只补仍缺失的字段，因此 AI 等待
      期间的人工修改或并发补全不会被覆盖；歧义（order_index 重复/缺失/未知）项
      一律跳过并告警，避免跨大纲误写。

    Args:
        db: 数据库会话（每批 commit）。
        project_id: 项目 ID，用于定位大纲、项目上下文与已有角色。
        outline_ids: 指定大纲 ID；为空时处理该项目全部大纲。
        ai_service: 需提供 `call_with_json_retry`。
        provider/model: 透传给 AI 服务。
        content_language: 生成语言覆盖值（"auto"/"zh"/"en"/None）。
        progress: 可选回调 `async (message, current, total)`。

    Returns:
        {"total": n, "filled": n, "skipped": n, "failed": n}
        total = skipped（已完整）+ filled（补全成功）+ failed（未补全/歧义/批次失败）。
    """
    async with _project_backfill_lock(project_id):
        from app.models.character import Character
        from app.models.outline import Outline
        from app.models.project import Project

        await _reset_clean_read_transaction(db)

        project_result = await db.execute(select(Project).where(Project.id == project_id))
        project = project_result.scalar_one_or_none()
        if not project:
            raise ApiError(code="not_found.project")

        query = select(Outline).where(Outline.project_id == project_id)
        if outline_ids:
            query = query.where(Outline.id.in_(list(outline_ids)))
        query = query.order_by(Outline.order_index)
        outline_result = await db.execute(query)
        outlines = list(outline_result.scalars().all())

        total = len(outlines)
        order_counts = Counter(
            outline.order_index
            for outline in outlines
            if outline.order_index is not None and not isinstance(outline.order_index, bool)
        )
        duplicate_order_indices = {idx for idx, count in order_counts.items() if count > 1}
        for dup_idx in sorted(duplicate_order_indices):
            dup_ids = [outline.id for outline in outlines if outline.order_index == dup_idx]
            logger.warning(
                "大纲元数据补全检测到数据库重复 order_index=%s（project_id=%s, outline_ids=%s），跳过歧义项避免跨大纲写入",
                dup_idx,
                project_id,
                dup_ids,
            )

        skipped = 0
        failed = 0
        targets: List[Tuple[SimpleNamespace, dict]] = []
        for outline in outlines:
            structure = _load_structure(outline.structure)
            if not missing_metadata_fields(structure):
                skipped += 1
                continue
            if outline.order_index is None or isinstance(outline.order_index, bool):
                logger.warning(
                    "大纲元数据补全跳过缺失 order_index 的大纲（project_id=%s, outline_id=%s）",
                    project_id,
                    outline.id,
                )
                failed += 1
                continue
            if outline.order_index in duplicate_order_indices:
                failed += 1
                continue
            targets.append((_snapshot_outline(outline), structure))

        filled = 0
        if not targets:
            return {"total": total, "filled": filled, "skipped": skipped, "failed": failed}

        project_snap = SimpleNamespace(
            id=project.id,
            user_id=getattr(project, "user_id", None),
            title=getattr(project, "title", ""),
            theme=getattr(project, "theme", None),
            genre=getattr(project, "genre", None),
            world_time_period=getattr(project, "world_time_period", None),
            world_location=getattr(project, "world_location", None),
            world_atmosphere=getattr(project, "world_atmosphere", None),
            world_rules=getattr(project, "world_rules", None),
        )
        lock_user_id = str(getattr(project_snap, "user_id", None) or project_id)

        language = await resolve_user_generation_language(
            db, project_snap.user_id, content_language
        )

        characters_result = await db.execute(
            select(Character)
            .where(Character.project_id == project_id)
            .order_by(Character.name)
            .limit(MAX_EXISTING_CHARACTERS)
        )
        character_snaps = [
            SimpleNamespace(name=char.name, is_organization=getattr(char, "is_organization", False))
            for char in characters_result.scalars().all()
        ]

        for batch_start in range(0, len(targets), BATCH_SIZE):
            batch = targets[batch_start:batch_start + BATCH_SIZE]
            prompt = _build_batch_prompt(project_snap, character_snaps, batch, language)

            try:
                raw_response = await ai_service.call_with_json_retry(
                    prompt=prompt,
                    max_retries=2,
                    provider=provider,
                    model=model,
                    expected_type="array",
                )
            except Exception as exc:  # 单批失败不打断整个任务
                logger.warning(f"大纲元数据补全批次失败（{len(batch)} 条）: {exc}")
                raw_response = None

            if raw_response is None:
                failed += len(batch)
            else:
                expected_indices = {snap.order_index for snap, _ in batch}
                indexed = _index_response_items(raw_response, expected_indices=expected_indices)
                batch_filled = 0
                batch_skipped = 0
                batch_failed = 0
                async with db_write_lock(lock_user_id):
                    await _reset_clean_read_transaction(db)
                    batch_ids = [snap.id for snap, _ in batch]
                    fresh_result = await db.execute(
                        select(Outline)
                        .where(Outline.project_id == project_id, Outline.id.in_(batch_ids))
                        .execution_options(populate_existing=True)
                    )
                    fresh_by_id = {row.id: row for row in fresh_result.scalars().all()}
                    for snap, _ in batch:
                        fresh_outline = fresh_by_id.get(snap.id)
                        if fresh_outline is None:
                            logger.warning(
                                "大纲元数据补全重读未找到大纲（project_id=%s, outline_id=%s），按失败计",
                                project_id,
                                snap.id,
                            )
                            batch_failed += 1
                            continue
                        if fresh_outline.order_index != snap.order_index:
                            logger.warning(
                                "大纲元数据补全检测到 order_index 变化（project_id=%s, outline_id=%s, expected=%s, actual=%s），按失败计",
                                project_id,
                                snap.id,
                                snap.order_index,
                                fresh_outline.order_index,
                            )
                            batch_failed += 1
                            continue
                        latest_structure = _load_structure(fresh_outline.structure)
                        if not missing_metadata_fields(latest_structure):
                            # AI 等待期间已被其他会话补全：保留其内容，不覆盖
                            batch_skipped += 1
                            continue
                        item = indexed.get(snap.order_index)
                        if item is not None and _merge_metadata(latest_structure, item):
                            fresh_outline.structure = json.dumps(latest_structure, ensure_ascii=False)
                            batch_filled += 1
                        else:
                            batch_failed += 1
                    if batch_filled > 0:
                        try:
                            await db.commit()
                        except Exception as exc:
                            logger.warning(
                                f"大纲元数据写回失败，本批按失败计（{batch_filled} 条）: {exc}"
                            )
                            await db.rollback()
                            batch_failed += batch_filled
                            batch_filled = 0
                filled += batch_filled
                skipped += batch_skipped
                failed += batch_failed

            if progress is not None:
                processed = min(batch_start + len(batch), len(targets))
                try:
                    await progress(
                        f"已处理 {processed}/{len(targets)} 条大纲元数据",
                        processed,
                        len(targets),
                    )
                except Exception as exc:  # 进度回调异常不影响任务结果
                    logger.warning(f"大纲元数据进度回调失败: {exc}")

    return {"total": total, "filled": filled, "skipped": skipped, "failed": failed}
