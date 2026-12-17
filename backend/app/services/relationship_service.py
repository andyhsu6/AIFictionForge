"""角色关系多类型与项目级关系类型的共享 helper。"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models.character import Character
from app.models.relationship import (
    CharacterRelationship,
    RelationshipType,
    RelationshipTypeLink,
)


SYSTEM_CATEGORIES = {"family", "social", "hostile", "professional"}
MAX_RELATIONSHIP_TYPE_NAME = 50
MAX_PROJECT_TYPES_PER_IMPORT = 50
MAX_IMPORTED_CHARACTERS_PER_IMPORT = 30

# 非规范称谓 → 规范关系类型名（仅收录语义明确等同的别名，避免过度映射）。
# 规范名选型：恋人（模板家族关系清单中的首选）、丈夫/妻子、父亲/母亲、哥哥/弟弟。
RELATIONSHIP_TYPE_SYNONYMS: dict[str, str] = {
    "情侣": "恋人",
    "男友": "恋人",
    "女友": "恋人",
    "爱人": "恋人",
    "对象": "恋人",
    "老公": "丈夫",
    "老婆": "妻子",
    "爹": "父亲",
    "爸": "父亲",
    "爸爸": "父亲",
    "娘": "母亲",
    "妈": "母亲",
    "妈妈": "母亲",
    "闺女": "女儿",
    "兄长": "哥哥",
    "小弟": "弟弟",
}

# 层级包含规则：具体类型 → 其上位泛称；两者同时出现时保留具体类型、折叠泛称。
# 仅收录 血亲 ⊃ 核心直系/手足关系，泛称如 家人/亲属 语义更宽（含姻亲），不做折叠。
RELATIONSHIP_TYPE_CONTAINED_BY: dict[str, str] = {
    "父子": "血亲",
    "父女": "血亲",
    "母子": "血亲",
    "母女": "血亲",
    "兄弟姐妹": "血亲",
    "姐弟": "血亲",
    "兄妹": "血亲",
    "兄弟": "血亲",
    "姐妹": "血亲",
    "祖孙": "血亲",
}

SYMMETRIC_RELATIONSHIP_TYPES: frozenset[str] = frozenset({
    "朋友", "好友", "熟人", "同学", "同事",
    "夫妻", "恋人", "盟友", "对手", "宿敌",
    "亲戚", "搭档", "同伴", "伙伴", "邻居", "仇敌",
})


def is_symmetric_relationship_type(name: Any) -> bool:
    """判断关系类型是否语义对称（归一化并映射同义词后查表）。"""
    cleaned = normalize_relationship_type_name(name)
    if not cleaned:
        return False
    canonical = RELATIONSHIP_TYPE_SYNONYMS.get(cleaned, cleaned)
    return canonical in SYMMETRIC_RELATIONSHIP_TYPES


def normalize_relationship_type_set(type_names: Iterable[Any]) -> list[str]:
    """把关系类型集合归并为最小集：同义词折叠 → 层级冗余折叠 → 去重。

    输入按出现顺序保留；仅当两个名称语义完全等同（同义词映射）或存在
    明确的包含关系（具体 ⊂ 泛称）时才移除冗余项，其余类型原样保留。
    """
    names: list[str] = []
    for raw in type_names or ():
        name = normalize_relationship_type_name(raw)
        if not name:
            continue
        names.append(RELATIONSHIP_TYPE_SYNONYMS.get(name, name))

    result: list[str] = []
    covered: set[str] = set()
    for name in dict.fromkeys(names):
        if name in covered:
            continue
        supertype = RELATIONSHIP_TYPE_CONTAINED_BY.get(name)
        if supertype and supertype in result:
            result.remove(supertype)
        if supertype:
            covered.add(supertype)
        result.append(name)
    return result


def normalize_relationship_type_name(raw: Any) -> Optional[str]:
    """归一化关系类型名：空白清理、长度限制、过滤无效值。"""
    if raw is None:
        return None
    name = str(raw).strip()
    if not name:
        return None
    if len(name) > MAX_RELATIONSHIP_TYPE_NAME:
        name = name[:MAX_RELATIONSHIP_TYPE_NAME].strip()
    return name or None


def is_probably_proper_noun_type(name: str) -> bool:
    """判断类型名是否包含明显专名特征，应降级为描述而非进入类型池。"""
    if not name:
        return True
    generic_prefixes = ("宗门", "门派", "家族", "师门", "帮派", "国家", "皇族", "世家")
    if name.startswith(generic_prefixes):
        return False
    # 门派/家族/地名/组织名 + 称谓后缀，通常是一次性专名
    org_markers = ("宗", "门", "派", "族", "家", "国", "城", "山", "殿", "阁", "府")
    role_suffixes = ("弟子", "主人", "少主", "少掌门", "公子", "小姐", "少爷", "家主", "长老", "掌门", "公主", "皇子")
    if any(m in name for m in org_markers) and any(s in name for s in role_suffixes):
        return True
    # 生物/神兽/妖类专名 + 契约/血脉/主人等组合，例如“九尾狐契约”“龙族血脉”
    if any(part in name for part in ("狐", "龙", "凤", "麒麟", "妖", "魔", "兽", "鬼", "神")) and any(
        part in name for part in ("契约", "血脉", "主人", "坐骑", "灵宠", "宠物")
    ):
        return True
    if any(part in name for part in ("记名弟子", "亲传弟子", "少掌门", "少主", "大小姐", "三少爷")):
        return False
    return False


async def resolve_relationship_type_ids(
    db: AsyncSession,
    project_id: str,
    names: Optional[Iterable[Any]],
    source: str = "manual",
    category: str = "custom",
    max_auto_types: Optional[int] = None,
) -> list[int]:
    """把关系类型名解析为 ID；系统或项目内已有同名则复用，否则新建项目级类型。

    max_auto_types: 若提供，则当"待新建"项目级类型数达到该上限后停止自动注册
    （已有类型与系统类型不受影响），用于限制批量导入时类型池膨胀。
    """
    if not names:
        return []
    normalized_names: list[str] = []
    for raw in names:
        name = normalize_relationship_type_name(raw)
        if name and name not in normalized_names:
            normalized_names.append(name)
    if not normalized_names:
        return []

    rows = (
        await db.execute(
            select(RelationshipType).where(
                (RelationshipType.project_id == project_id)
                | (RelationshipType.project_id.is_(None))
            ).where(RelationshipType.name.in_(normalized_names))
        )
    ).scalars().all()
    existing = {r.name: r.id for r in rows}

    # 项目已注册的类型总数（含新建计数），供自动注册上限使用
    project_type_count = 0
    if max_auto_types is not None:
        project_type_count = (
            await db.execute(
                select(func.count(RelationshipType.id)).where(
                    RelationshipType.project_id == project_id
                )
            )
        ).scalar_one()

    ids: list[int] = []
    for name in normalized_names:
        if name in existing:
            ids.append(existing[name])
            continue
        if max_auto_types is not None and project_type_count >= max_auto_types:
            # 达到自动注册上限：跳过新建，不再为本次未命中类型注册
            continue
        rt = RelationshipType(
            project_id=project_id,
            name=name,
            category=category if category in SYSTEM_CATEGORIES or category == "custom" else "custom",
            source=source,
            is_system=False,
        )
        db.add(rt)
        await db.flush()
        ids.append(rt.id)
        existing[name] = rt.id
        project_type_count += 1
    return ids


async def ensure_relationship_types_in_project(
    db: AsyncSession,
    project_id: str,
    type_ids: Optional[Iterable[int]],
) -> None:
    """校验关系类型 ID 均为系统预置（project_id 为 NULL）或属于该项目。

    系统预置类型可跨项目复用；项目级类型只能被同项目关系引用。
    """
    ids = list(dict.fromkeys(int(x) for x in (type_ids or [])))
    if not ids:
        return
    found = set(
        (
            await db.execute(
                select(RelationshipType.id).where(
                    RelationshipType.id.in_(ids),
                    (RelationshipType.project_id == project_id)
                    | (RelationshipType.project_id.is_(None)),
                )
            )
        ).scalars().all()
    )
    if found != set(ids):
        raise ApiError(code="validation.relationship_type_not_in_project")


async def sync_relationship_links(
    db: AsyncSession,
    relationship: CharacterRelationship,
    type_ids: Optional[Iterable[int]],
    *,
    merge: bool = False,
) -> None:
    """同步关系与类型的多对多关联，并把第一个类型写回旧缓存列。

    merge=True 时只做增量并集（不删除已有类型链接），适用于多批次关系抽取合并；
    写后主动 flush，确保 autoflush=False 的单事务 Reduce 循环内后续 SELECT 可见，
    避免重复插入撞 (relationship_id, relationship_type_id) 唯一约束。
    """
    # 调用方可能把 relationship_type_id=None 一并塞进来（新关系尚未解析出类型时），
    # 直接 int(None) 会抛 TypeError 并中断整轮抽取（issue #180）。
    unique_ids = list(dict.fromkeys(int(x) for x in (type_ids or []) if x is not None))
    existing = (
        await db.execute(
            select(RelationshipTypeLink.relationship_type_id).where(
                RelationshipTypeLink.relationship_id == relationship.id
            )
        )
    ).scalars().all()
    current = set(existing)
    target = current | set(unique_ids) if merge else set(unique_ids)

    mutated = False
    for type_id in target - current:
        db.add(RelationshipTypeLink(relationship_id=relationship.id, relationship_type_id=type_id))
        mutated = True
    if not merge:
        for type_id in current - target:
            link = (
                await db.execute(
                    select(RelationshipTypeLink).where(
                        RelationshipTypeLink.relationship_id == relationship.id,
                        RelationshipTypeLink.relationship_type_id == type_id,
                    )
                )
            ).scalar_one_or_none()
            if link:
                await db.delete(link)
                mutated = True

    if mutated:
        await db.flush()
    if merge:
        if relationship.relationship_type_id is None and unique_ids:
            relationship.relationship_type_id = unique_ids[0]
    else:
        relationship.relationship_type_id = unique_ids[0] if unique_ids else None


async def find_existing_relationship(
    db: AsyncSession,
    project_id: str,
    character_a_id: str,
    character_b_id: str,
) -> Optional[CharacterRelationship]:
    """按角色对（无视方向）查找已存在的关系记录，用于生成路径去重。

    同一条角色关系无论以 A→B 还是 B→A 写入，都应命中同一条记录，
    避免 AI 生成方向不稳定时产生对称重复。
    """
    if not character_a_id or not character_b_id:
        return None
    row = (
        await db.execute(
            select(CharacterRelationship).where(
                CharacterRelationship.project_id == project_id,
                CharacterRelationship.character_from_id.in_([character_a_id, character_b_id]),
                CharacterRelationship.character_to_id.in_([character_a_id, character_b_id]),
            ).limit(1)
        )
    ).scalar_one_or_none()
    return row


async def relationship_display_names(
    db: AsyncSession,
    relationship: CharacterRelationship,
) -> list[str]:
    """返回关系关联的类型名列表（旧缓存列未命中时兜底）。"""
    if relationship.id:
        rows = (
            await db.execute(
                select(RelationshipType.name)
                .join(RelationshipTypeLink, RelationshipTypeLink.relationship_type_id == RelationshipType.id)
                .where(RelationshipTypeLink.relationship_id == relationship.id)
                .order_by(RelationshipType.id)
            )
        ).scalars().all()
        if rows:
            return list(rows)
    if relationship.relationship_type_id:
        rt = (
            await db.execute(
                select(RelationshipType).where(RelationshipType.id == relationship.relationship_type_id)
            )
        ).scalar_one_or_none()
        if rt:
            return [rt.name]
    return []


async def relationship_display_names_batch(
    db: AsyncSession,
    relationships: Sequence[CharacterRelationship],
) -> dict[str, list[str]]:
    """批量取关系类型名（最多 2 次 SQL），替代逐条 relationship_display_names 的 N+1。

    返回 {relationship_id: [类型名, ...]}；未命中类型的关系不出现在结果里。
    """
    rel_ids = [r.id for r in relationships if r.id]
    if not rel_ids:
        return {}

    names: dict[str, list[str]] = {}
    rows = (
        await db.execute(
            select(RelationshipTypeLink.relationship_id, RelationshipType.name)
            .join(RelationshipType, RelationshipType.id == RelationshipTypeLink.relationship_type_id)
            .where(RelationshipTypeLink.relationship_id.in_(rel_ids))
            .order_by(RelationshipTypeLink.relationship_id, RelationshipType.id)
        )
    ).all()
    for rel_id, name in rows:
        names.setdefault(rel_id, []).append(name)

    # legacy 兜底：仅有旧缓存列 relationship_type_id 的关系，一次性查回
    legacy_ids = {
        r.relationship_type_id
        for r in relationships
        if r.id not in names and r.relationship_type_id is not None
    }
    if legacy_ids:
        id_to_name = dict(
            (
                await db.execute(
                    select(RelationshipType.id, RelationshipType.name).where(
                        RelationshipType.id.in_(legacy_ids)
                    )
                )
            ).all()
        )
        for r in relationships:
            if r.id not in names and r.relationship_type_id in id_to_name:
                names[r.id] = [id_to_name[r.relationship_type_id]]
    return names


_CHAPTER_NOTE_RE = re.compile(r"^\[第\s*(\d+)\s*章\]\s*")


def extract_latest_relationship_note(
    description: Optional[str],
    *,
    target_chapter: Optional[int] = None,
    max_chars: int = 60,
) -> str:
    """从关系 description 里取「最新且不晚于目标章」的一行动态摘要。

    `character_state_update_service` 按章号顺序把 `[第N章] ...` 追加到 description 末尾，
    因此这里不能取首行；同时必须过滤 `N >= target_chapter` 的未来章记录，避免剧透。
    """
    lines = [line.strip() for line in (description or "").splitlines() if line.strip()]
    if not lines:
        return ""

    candidates: list[tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        match = _CHAPTER_NOTE_RE.match(line)
        if match:
            chapter = int(match.group(1))
            if target_chapter is not None and chapter >= target_chapter:
                continue
            candidates.append((chapter, idx, line))
        else:
            candidates.append((-1, idx, line))

    if not candidates:
        return ""
    _, _, note = max(candidates, key=lambda item: (item[0], item[1]))
    if max_chars and len(note) > max_chars:
        note = note[:max_chars]
    return note


def _parse_positive_chapter_number(raw: Any) -> Optional[int]:
    """把章号安全转为正整数；bool、非数字、<=0 一律返回 None。"""
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def merge_chapter_note(existing_text: Optional[str], chapter_number: Any, note_text: str) -> str:
    """幂等合并 `[第N章] ...` 笔记：同章覆盖、按章号升序排列、保留非章号总述。"""
    existing_norm = (existing_text or "").strip()
    raw_note = str(note_text or "").strip()
    if not raw_note:
        return existing_norm

    body = _CHAPTER_NOTE_RE.sub("", raw_note)
    clean_body = " ".join(part.strip() for part in body.splitlines() if part.strip())
    if not clean_body:
        return existing_norm

    chapter_map: dict[int, str] = {}
    non_chapter_lines: list[str] = []
    for line in (existing_text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _CHAPTER_NOTE_RE.match(stripped)
        if match:
            ch = int(match.group(1))
            line_body = stripped[match.end():].strip()
            chapter_map[ch] = f"[第{ch}章] {line_body}".strip()
        else:
            non_chapter_lines.append(stripped)

    target_ch = _parse_positive_chapter_number(chapter_number)
    if target_ch is not None:
        chapter_map[target_ch] = f"[第{target_ch}章] {clean_body}"
        ordered = [chapter_map[k] for k in sorted(chapter_map)]
        return "\n".join(non_chapter_lines + ordered)

    if chapter_number in (None, "", 0) or isinstance(chapter_number, bool):
        label = "?"
    else:
        label = str(chapter_number).strip()
    fallback_line = f"[第{label}章] {clean_body}"
    if fallback_line not in non_chapter_lines:
        non_chapter_lines.append(fallback_line)
    ordered = [chapter_map[k] for k in sorted(chapter_map)]
    return "\n".join(non_chapter_lines + ordered)


def has_chapter_note(text: Optional[str], chapter_number: int) -> bool:
    """判断文本中是否已存在指定章号的 `[第N章]` 笔记。"""
    if isinstance(chapter_number, bool) or chapter_number is None:
        return False
    try:
        target = int(chapter_number)
    except (TypeError, ValueError):
        return False
    if target <= 0:
        return False
    for line in (text or "").splitlines():
        match = _CHAPTER_NOTE_RE.match(line.strip())
        if match and int(match.group(1)) == target:
            return True
    return False


def strip_chapter_notes(
    text: Optional[str],
    *,
    target_chapter: Optional[int] = None,
    after_chapter: Optional[int] = None,
) -> tuple[str, list[int]]:
    """剔除指定章或被删尾段之后的笔记，返回 (规范化文本, 剩余升序章号列表)。"""
    non_chapter_lines: list[str] = []
    chapter_map: dict[int, str] = {}
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _CHAPTER_NOTE_RE.match(stripped)
        if not match:
            non_chapter_lines.append(stripped)
            continue
        ch = int(match.group(1))
        if target_chapter is not None and ch == target_chapter:
            continue
        if after_chapter is not None and ch > after_chapter:
            continue
        line_body = stripped[match.end():].strip()
        chapter_map[ch] = f"[第{ch}章] {line_body}".strip()
    remaining_chapters = sorted(chapter_map.keys())
    return (
        "\n".join(non_chapter_lines + [chapter_map[k] for k in remaining_chapters]),
        remaining_chapters,
    )


async def load_and_format_character_relationships(
    db: AsyncSession,
    *,
    project_id: str,
    character_ids: Sequence[str],
    char_name_map: Optional[dict[str, str]] = None,
    target_chapter: Optional[int] = None,
    max_per_character: int = 5,
    max_description_chars: int = 60,
) -> dict[str, list[str]]:
    """批量装配「角色 id → 关系行文本」，供章节生成/正文分析/大纲续写共用。

    规则：
    1. 只取 status='active'（past/broken 已结束的关系不再污染提示词）；
    2. 角色对按无向去重，同一对关系只出现一次；
    3. 排序：本章同场角色对优先 → 有近期动态优先 → 更新时间倒序，再按上限截断；
    4. 文本优先呈现最新有效动态（受 target_chapter 截止），relationship_name 与
       类型名都为空时直接呈现动态，绝不输出「未知关系」空壳；
    5. 绝不输出 intimacy_level 之类数值化设定。
    """
    ids = [cid for cid in dict.fromkeys(character_ids or ()) if cid]
    if not ids:
        return {}

    rows = (
        await db.execute(
            select(CharacterRelationship).where(
                CharacterRelationship.project_id == project_id,
                CharacterRelationship.status == "active",
                or_(
                    CharacterRelationship.character_from_id.in_(ids),
                    CharacterRelationship.character_to_id.in_(ids),
                ),
            )
        )
    ).scalars().all()
    if not rows:
        return {}

    name_map: dict[str, str] = dict(char_name_map or {})
    missing_ids = {
        cid
        for r in rows
        for cid in (r.character_from_id, r.character_to_id)
        if cid and cid not in name_map
    }
    if missing_ids:
        for cid, name in (
            await db.execute(select(Character.id, Character.name).where(Character.id.in_(missing_ids)))
        ).all():
            name_map[cid] = name

    type_names = await relationship_display_names_batch(db, rows)
    same_chapter_ids = set(ids)

    notes: dict[str, str] = {}
    for r in rows:
        notes[r.id] = extract_latest_relationship_note(
            r.description, target_chapter=target_chapter, max_chars=max_description_chars
        )

    grouped: dict[str, list[tuple]] = {cid: [] for cid in ids}
    for r in rows:
        for own_id, other_id in (
            (r.character_from_id, r.character_to_id),
            (r.character_to_id, r.character_from_id),
        ):
            if own_id not in grouped:
                continue
            note = notes.get(r.id, "")
            label = (r.relationship_name or "").strip() or "、".join(type_names.get(r.id, []))
            if not label and not note:
                continue
            updated = r.updated_at or r.created_at
            grouped[own_id].append(
                (
                    0 if other_id in same_chapter_ids else 1,
                    0 if note else 1,
                    -updated.timestamp() if updated else 0.0,
                    other_id,
                    label,
                    note,
                )
            )

    result: dict[str, list[str]] = {}
    for char_id, entries in grouped.items():
        if not entries:
            continue
        # 同一对关系可能双向各一条，按对端去重后取排序最靠前的一条
        entries.sort(key=lambda item: item[:4])
        seen_other: set[str] = set()
        lines: list[str] = []
        for _same, _has_note, _ts, other_id, label, note in entries:
            if other_id in seen_other:
                continue
            seen_other.add(other_id)
            other_name = name_map.get(other_id) or "未命名角色"
            if label and note:
                lines.append(f"与{other_name}：{label}（{note}）")
            else:
                lines.append(f"与{other_name}：{label or note}")
            if len(lines) >= max_per_character:
                break
        if lines:
            result[char_id] = lines
    return result


async def relationship_display_name(
    db: AsyncSession,
    relationship: CharacterRelationship,
    custom_label: Optional[str] = None,
) -> str:
    """生成展示名：自定义名（类型1、类型2）或类型并集。"""
    names = await relationship_display_names(db, relationship)
    label = (custom_label or relationship.relationship_name or "").strip()
    if names and label:
        return f"{label}（{'、'.join(names)}）"
    if names:
        return "、".join(names)
    return label or "未知关系"


async def ensure_relationship_type_not_in_use(
    db: AsyncSession,
    project_id: str,
    relationship_type_id: int,
) -> bool:
    """删除项目类型前检查是否仍被关系引用。返回 True 表示仍在使用。"""
    row = (
        await db.execute(
            select(RelationshipTypeLink.id)
            .join(
                CharacterRelationship,
                CharacterRelationship.id == RelationshipTypeLink.relationship_id,
            )
            .where(RelationshipTypeLink.relationship_type_id == relationship_type_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if row:
        return True
    rel = (
        await db.execute(
            select(CharacterRelationship.id).where(
                CharacterRelationship.project_id == project_id,
                CharacterRelationship.relationship_type_id == relationship_type_id,
            ).limit(1)
        )
    ).scalar_one_or_none()
    return bool(rel)
