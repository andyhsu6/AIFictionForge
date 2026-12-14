"""词库核心薄适配服务。

本模块把只读的 ``cfl`` 协议原语（本地内置快照 + 运行时热更新层）与用户级
SQLite 覆盖层、项目级配置合并成可分页检索、可编译扫描的运行时视图：

* Layer 1 内置离线快照 ``DEFAULT_LEXICON_ROOT``；
* Layer 2 运行时热更新目录 ``settings.lexicon_upstream_dir``；
* Layer 3 用户 DB 覆盖/自建（``lexicons`` / ``lexicon_terms`` /
  ``lexicon_ban_rules``）；
* Layer 4 项目级覆盖（``project_lexicon_configs``）。

核心约束：

1. ``cfl.resolver.resolve_rules`` 强制 ``ban_refs`` / ``allow_refs`` 的
   ``lexicon_key`` 以 ``"lexicon:"`` 开头，因此 ``custom:*`` 词库通过
   :data:`_CUSTOM_CFL_PREFIX` 做双向透明桥接。
2. SQLite 未开启 ``PRAGMA foreign_keys=ON``，删除 ``Lexicon`` 时必须显式先删
   ``lexicon_terms`` 再删 ``lexicons``，避免孤儿词条。
3. 所有基础资产均按显式目录加载，绝不依赖 ``cfl`` 的隐式默认路径。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional, Sequence

from cfl.ac_automaton import normalize_text_1to1
from cfl.models import (
    BanRef,
    BanRule,
    LexiconEntry,
    LexiconPack,
    MatchHit,
    ScalePattern,
    ScanReport,
)
from cfl.resolver import (
    LexiconRegistry,
    load_lexicon_file,
    load_rule_file,
    resolve_rules,
)
from cfl.scanner import CompiledScanner
from cfl.script_purity import ScriptPurityMaps, load_script_purity_maps
from cfl.segmenter import Segmenter
from sqlalchemy import delete, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.logger import get_logger
from app.models.chapter import Chapter
from app.models.lexicon import (
    Lexicon,
    LexiconBanRule,
    LexiconTerm,
    ProjectLexiconConfig,
)
from app.models.project import Project
from app.services.constraint_checker import (
    DEFAULT_BOUNDARY_DICT_PATH,
    DEFAULT_LEXICON_ROOT,
    load_segmenter_from_candidates,
)

logger = get_logger(__name__)

__all__ = [
    "to_cfl_lexicon_key",
    "from_cfl_lexicon_key",
    "compute_lexicon_content_hash",
    "validate_custom_lexicon_key",
    "validate_custom_rule_key",
    "validate_ban_rule_dag",
    "load_base_registry",
    "load_effective_script_maps",
    "load_effective_segmenter",
    "get_base_asset_sources",
    "invalidate_lexicon_caches",
    "build_user_registry",
    "resolve_project_scanner",
    "serialize_scan_report",
    "scan_single_chapter",
    "scan_project_chapters",
    "ensure_user_lexicon_cow",
    "reset_user_lexicon",
    "ensure_user_rule_cow",
    "reset_user_rule",
    "search_lexicon_terms",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

_CUSTOM_PREFIX = "custom:"
_CUSTOM_CFL_PREFIX = "lexicon:__custom__:"

_VALID_BAN_MODES = ("hard_ban", "warning_only")
_VALID_MATCH_MODES = ("literal", "regex")
_VALID_SCRIPT_MODES = ("zh-Hans", "zh-Hant", "off")

_LRU_MAX = 64
_CACHE_MAX = 16

_CUSTOM_KEY_RE = re.compile(r"^custom:[a-z0-9_:\-]+$")

# 基础注册表缓存：(base_dir, override_dir) -> (fingerprint, registry, sources)
# 有界 LRU，防止长期运行热更新目录无界增长。
_BASE_REGISTRY_CACHE: "OrderedDict[tuple[str, str], tuple[str, LexiconRegistry, dict[str, str]]]" = (
    OrderedDict()
)
# 脚本纯度映射缓存：(path, content_sha256) -> ScriptPurityMaps
_SCRIPT_MAPS_CACHE: "OrderedDict[tuple[str, str], ScriptPurityMaps]" = OrderedDict()
# 项目级扫描器 LRU 缓存：cache_key -> (scanner, script_mode, resolved_meta)
_SCANNER_CACHE: "OrderedDict[tuple[Any, ...], tuple[CompiledScanner, str, dict[str, Any]]]" = OrderedDict()


def _cache_get(cache: "OrderedDict[Any, Any]", key: Any) -> Any:
    value = cache.get(key)
    if value is not None:
        cache.move_to_end(key)
    return value


def _cache_put(
    cache: "OrderedDict[Any, Any]", key: Any, value: Any, max_size: int
) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


# ---------------------------------------------------------------------------
# 键映射与校验
# ---------------------------------------------------------------------------


def to_cfl_lexicon_key(key: str) -> str:
    """把本模块词库键转换为 ``cfl`` 兼容键（仅 ``custom:*`` 需要桥接）。"""

    if isinstance(key, str) and key.startswith(_CUSTOM_PREFIX):
        return _CUSTOM_CFL_PREFIX + key[len(_CUSTOM_PREFIX):]
    return key


def from_cfl_lexicon_key(key: str) -> str:
    """把 ``cfl`` 兼容键还原为本模块对外词库键。"""

    if isinstance(key, str) and key.startswith(_CUSTOM_CFL_PREFIX):
        return _CUSTOM_PREFIX + key[len(_CUSTOM_CFL_PREFIX):]
    return key


def _validate_custom_key(key: str, label: str) -> None:
    if not isinstance(key, str):
        raise ValueError(f"{label} 必须是字符串，收到 {type(key)!r}")
    if not _CUSTOM_KEY_RE.match(key):
        raise ValueError(
            f"{label} 非法：{key!r}；必须形如 'custom:<slug>'，"
            "slug 仅允许 [a-z0-9_:-]，且不含空白或路径字符"
        )
    if len(key) > 100:
        raise ValueError(f"{label} 过长（{len(key)} > 100）：{key!r}")


def validate_custom_lexicon_key(key: str) -> None:
    """校验自定义词库键 ``custom:<slug>``，不合法抛 :class:`ValueError`。"""

    _validate_custom_key(key, "自定义词库键")


def validate_custom_rule_key(key: str) -> None:
    """校验自定义规则键 ``custom:<slug>``，不合法抛 :class:`ValueError`。"""

    _validate_custom_key(key, "自定义规则键")


def _extract_ref_key(item: Any) -> str:
    if isinstance(item, BanRef):
        return item.lexicon_key
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return item.get("lexicon_key", "")
    raise ValueError(f"非法引用 {item!r}；期望 BanRef / dict / str")


def _extract_ref_mode(item: Any) -> str:
    if isinstance(item, BanRef):
        return item.mode
    if isinstance(item, str):
        return "hard_ban"
    if isinstance(item, dict):
        return item.get("mode", "hard_ban")
    raise ValueError(f"非法引用 {item!r}；期望 BanRef / dict / str")


def _check_ref(
    key: str,
    rule_key: str,
    known_lexicon_keys: set[str],
    domain_lexicon_keys: Optional[set[str]],
    label: str,
) -> None:
    if not isinstance(key, str) or not key:
        raise ValueError(f"{rule_key}: {label} 引用了空词库键")
    if key.startswith("rule:"):
        raise ValueError(
            f"{rule_key}: {label} 非法引用规则键 {key!r}；ban_refs/allow_refs "
            "只能引用词库"
        )
    if key == rule_key:
        raise ValueError(f"{rule_key}: {label} 存在自引用 {key!r}")
    if key not in known_lexicon_keys:
        raise ValueError(f"{rule_key}: {label} 引用了未知词库 {key!r}")
    if domain_lexicon_keys is not None and key not in domain_lexicon_keys:
        raise ValueError(
            f"{rule_key}: {label} 引用了非 domain（warning）词库 {key!r}；"
            "禁词规则只能引用 domain 词库"
        )


def validate_ban_rule_dag(
    rule_key: str,
    ban_refs: Sequence[Any],
    allow_refs: Sequence[Any],
    known_lexicon_keys: set[str],
    *,
    domain_lexicon_keys: Optional[set[str]] = None,
) -> None:
    """校验规则 DAG 单向依赖，任何违规抛 :class:`ValueError`。

    * ``ban_refs`` / ``allow_refs`` 只能引用已有词库，禁止空键、``rule:*``
      与自引用；
    * 提供 ``domain_lexicon_keys`` 时，只能引用 domain 词库（拒绝 warning）；
    * ``ban_refs`` 的 ``mode`` 仅允许 ``hard_ban`` / ``warning_only``。
    """

    for item in ban_refs:
        key = _extract_ref_key(item)
        _check_ref(
            key, rule_key, known_lexicon_keys, domain_lexicon_keys, "ban_refs"
        )
        mode = _extract_ref_mode(item)
        if mode not in _VALID_BAN_MODES:
            raise ValueError(
                f"{rule_key}: ban_refs mode 非法 {mode!r}；"
                f"仅允许 {_VALID_BAN_MODES}"
            )

    for item in allow_refs:
        key = _extract_ref_key(item)
        _check_ref(
            key, rule_key, known_lexicon_keys, domain_lexicon_keys, "allow_refs"
        )


# ---------------------------------------------------------------------------
# 内容哈希工具
# ---------------------------------------------------------------------------


def _entry_field(entry: Any, name: str, default: Any) -> Any:
    if isinstance(entry, dict):
        return entry.get(name, default)
    return getattr(entry, name, default)


def _canonical_entry(entry: Any) -> dict[str, Any]:
    exemptions = _entry_field(entry, "exemptions", ()) or ()
    return {
        "term": str(_entry_field(entry, "term", "")),
        "match_mode": str(_entry_field(entry, "match_mode", "literal")),
        "category": str(_entry_field(entry, "category", "")),
        "min_occurrences": int(_entry_field(entry, "min_occurrences", 1) or 1),
        "note": str(_entry_field(entry, "note", "")),
        "exemptions": sorted(str(item) for item in exemptions),
        "enabled": bool(_entry_field(entry, "enabled", True)),
    }


def compute_lexicon_content_hash(
    entries: Sequence[Any],
    exemptions: Sequence[str] = (),
    name: str = "",
    lexicon_type: str = "domain",
    is_active: bool = True,
) -> str:
    """返回确定性 64 位 SHA-256，用于缓存失效与漂移判断。"""

    records = [_canonical_entry(entry) for entry in entries]
    records.sort(
        key=lambda item: (
            item["term"],
            item["match_mode"],
            item["category"],
            item["note"],
            json.dumps(item["exemptions"], ensure_ascii=False),
        )
    )
    payload = {
        "entries": records,
        "exemptions": sorted(str(item) for item in (exemptions or ())),
        "name": str(name or ""),
        "lexicon_type": str(lexicon_type or "domain"),
        "is_active": bool(is_active),
    }
    serialized = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")
    )


# ---------------------------------------------------------------------------
# 基础注册表加载（Layer 1 + Layer 2）
# ---------------------------------------------------------------------------


def _resolve_dirs(
    base_dir: Optional[Path], override_dir: Optional[Path]
) -> tuple[Path, Optional[Path]]:
    base = Path(base_dir) if base_dir is not None else DEFAULT_LEXICON_ROOT
    if override_dir is not None:
        override: Optional[Path] = Path(override_dir)
    else:
        override = Path(settings.lexicon_upstream_dir)
    return base, override


def _asset_files(directory: Path) -> list[Path]:
    paths: list[Path] = []
    for sub in ("lexicons", "rules"):
        sub_dir = directory / sub
        if sub_dir.is_dir():
            paths.extend(sorted(sub_dir.glob("*.json")))
    script_path = directory / "common" / "script_purity.json"
    if script_path.is_file():
        paths.append(script_path)
    boundary_path = directory / "common" / "zh_boundary_dict.txt"
    if boundary_path.is_file():
        paths.append(boundary_path)
    return paths


def _dir_signature(directory: Path) -> tuple[tuple[str, int, int], ...]:
    if not directory or not directory.is_dir():
        return ()
    signature: list[tuple[str, int, int]] = []
    for path in _asset_files(directory):
        try:
            stat = path.stat()
        except OSError:
            continue
        signature.append((str(path), stat.st_mtime_ns, stat.st_size))
    signature.sort(key=lambda item: item[0])
    return tuple(signature)


def _load_into(
    registry: LexiconRegistry,
    sources: dict[str, str],
    directory: Path,
    source: str,
) -> None:
    lexicon_dir = directory / "lexicons"
    if lexicon_dir.is_dir():
        for path in sorted(lexicon_dir.glob("*.json")):
            try:
                pack = load_lexicon_file(path)
            except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
                logger.warning("跳过损坏的词库文件 %s：%s", path, exc)
                continue
            if not pack.lexicon_key:
                logger.warning("跳过缺少 lexicon_key 的词库文件 %s", path)
                continue
            registry.lexicons[pack.lexicon_key] = pack
            sources[pack.lexicon_key] = source

    rule_dir = directory / "rules"
    if rule_dir.is_dir():
        for path in sorted(rule_dir.glob("*.json")):
            try:
                rule = load_rule_file(path)
            except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
                logger.warning("跳过损坏的规则文件 %s：%s", path, exc)
                continue
            if not rule.rule_key:
                logger.warning("跳过缺少 rule_key 的规则文件 %s", path)
                continue
            registry.rules[rule.rule_key] = rule
            sources[rule.rule_key] = source


def _load_base_bundle(
    base_dir: Optional[Path], override_dir: Optional[Path]
) -> tuple[str, LexiconRegistry, dict[str, str]]:
    base, override = _resolve_dirs(base_dir, override_dir)
    key = (str(base), str(override))
    base_sig = _dir_signature(base)
    override_sig = _dir_signature(override) if override is not None else ()
    fingerprint = hashlib.sha256(
        _canonical_json([list(base_sig), list(override_sig)]).encode("utf-8")
    ).hexdigest()

    cached = _cache_get(_BASE_REGISTRY_CACHE, key)
    if cached is not None and cached[0] == fingerprint:
        return cached

    registry = LexiconRegistry()
    sources: dict[str, str] = {}
    _load_into(registry, sources, base, "system")
    if override is not None and override.is_dir():
        _load_into(registry, sources, override, "upstream")

    bundle = (fingerprint, registry, sources)
    _cache_put(_BASE_REGISTRY_CACHE, key, bundle, _CACHE_MAX)
    return bundle


def load_base_registry(
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> tuple[LexiconRegistry, str]:
    """加载「内置快照 < 运行时热更新」两层注册表。"""

    fingerprint, registry, _sources = _load_base_bundle(base_dir, override_dir)
    return copy.deepcopy(registry), fingerprint


def get_base_asset_sources(
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> dict[str, str]:
    """返回每个内置 key 的基础来源 ``"system"`` / ``"upstream"``。"""

    _fingerprint, _registry, sources = _load_base_bundle(base_dir, override_dir)
    return dict(sources)


def _load_maps_from_file(path: Path) -> ScriptPurityMaps:
    raw = path.read_bytes()
    content_hash = hashlib.sha256(raw).hexdigest()
    cache_key = (str(path), content_hash)
    cached = _cache_get(_SCRIPT_MAPS_CACHE, cache_key)
    if cached is not None:
        return cached
    maps = load_script_purity_maps(path)
    _cache_put(_SCRIPT_MAPS_CACHE, cache_key, maps, _CACHE_MAX)
    return maps


def load_effective_script_maps(
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> tuple[ScriptPurityMaps, str]:
    """优先热更新层简繁映射，缺失/损坏回退内置层，最终回退 cfl 默认。"""

    base, override = _resolve_dirs(base_dir, override_dir)
    candidates: list[Path] = []
    if override is not None:
        candidates.append(override / "common" / "script_purity.json")
    candidates.append(base / "common" / "script_purity.json")

    for path in candidates:
        if not path.is_file():
            continue
        try:
            maps = _load_maps_from_file(path)
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("跳过损坏的简繁映射文件 %s：%s", path, exc)
            continue
        return maps, hashlib.sha256(path.read_bytes()).hexdigest()

    return load_script_purity_maps(), "default"


def load_effective_segmenter(
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> tuple[Optional[Segmenter], str]:
    """优先热更新层词边界词典，缺失/损坏逐级回退，最终回退 ``(None, "off")``。"""

    base, override = _resolve_dirs(base_dir, override_dir)
    candidates: list[Path] = []
    if override is not None:
        candidates.append(Path(override) / "common" / "zh_boundary_dict.txt")
    candidates.append(Path(base) / "common" / "zh_boundary_dict.txt")
    candidates.append(DEFAULT_BOUNDARY_DICT_PATH)
    return load_segmenter_from_candidates(candidates)


def invalidate_lexicon_caches() -> None:
    """清空扫描器 LRU、基础注册表与简繁映射进程内缓存。"""

    _SCANNER_CACHE.clear()
    _BASE_REGISTRY_CACHE.clear()
    _SCRIPT_MAPS_CACHE.clear()


# ---------------------------------------------------------------------------
# 数据模型 <-> cfl 模型转换
# ---------------------------------------------------------------------------


def _entry_from_term(term: LexiconTerm) -> LexiconEntry:
    return LexiconEntry(
        term=term.term,
        match_mode=term.match_mode or "literal",
        category=term.category or "",
        min_occurrences=int(term.min_occurrences or 1),
        note=term.note or "",
        exemptions=tuple(term.exemptions or ()),
        enabled=bool(term.enabled),
    )


def _coerce_entry(item: Any) -> LexiconEntry:
    if isinstance(item, LexiconEntry):
        return item
    if isinstance(item, str):
        return LexiconEntry(term=item)
    if isinstance(item, dict):
        return LexiconEntry(
            term=str(item.get("term", "")),
            match_mode=str(item.get("match_mode", "literal")),
            category=str(item.get("category", "")),
            min_occurrences=int(item.get("min_occurrences", 1) or 1),
            note=str(item.get("note", "")),
            exemptions=tuple(item.get("exemptions", ()) or ()),
            enabled=bool(item.get("enabled", True)),
        )
    raise ValueError(f"非法词条 {item!r}")


def _coerce_ban_ref(item: Any) -> BanRef:
    return BanRef(
        lexicon_key=_extract_ref_key(item),
        mode=_extract_ref_mode(item),
    )


def _coerce_scale(item: Any) -> ScalePattern:
    if isinstance(item, ScalePattern):
        return item
    if isinstance(item, str):
        return ScalePattern(term=item)
    if isinstance(item, dict):
        return ScalePattern(
            term=str(item.get("term", "")),
            category=str(item.get("category", "")),
            note=str(item.get("note", "")),
        )
    raise ValueError(f"非法尺度模式 {item!r}")


def _entry_payload(item: Any) -> Optional[dict[str, Any]]:
    """把待校验的额外禁词统一成字段视图，非法类型返回 ``None``。"""

    if isinstance(item, str):
        return {"term": item, "match_mode": "literal", "min_occurrences": 1}
    if isinstance(item, LexiconEntry):
        return {
            "term": item.term,
            "match_mode": item.match_mode,
            "min_occurrences": item.min_occurrences,
        }
    if isinstance(item, dict):
        return {
            "term": item.get("term"),
            "match_mode": item.get("match_mode", "literal"),
            "min_occurrences": item.get("min_occurrences", 1),
        }
    return None


def _sanitize_extra_forbidden_terms(
    items: Sequence[Any], *, source: str
) -> list[Any]:
    """过滤空串/非法类型/缺字段/非法 mode 与计数的项目级额外禁词。"""

    cleaned: list[Any] = []
    for item in items:
        payload = _entry_payload(item)
        if payload is None:
            logger.warning("%s 忽略非法类型的额外禁词：%r", source, item)
            continue
        term = payload["term"]
        if not isinstance(term, str) or not term.strip():
            logger.warning("%s 忽略缺少非空 term 的额外禁词：%r", source, item)
            continue
        match_mode = payload["match_mode"]
        if match_mode not in _VALID_MATCH_MODES:
            logger.warning(
                "%s 忽略非法 match_mode=%r 的额外禁词：%r",
                source,
                match_mode,
                item,
            )
            continue
        min_occurrences = payload["min_occurrences"]
        if (
            isinstance(min_occurrences, bool)
            or not isinstance(min_occurrences, int)
            or min_occurrences < 1
        ):
            logger.warning(
                "%s 忽略非法 min_occurrences=%r 的额外禁词：%r",
                source,
                min_occurrences,
                item,
            )
            continue
        cleaned.append(item)
    return cleaned


def _sanitize_exempt_terms(items: Sequence[Any], *, source: str) -> list[str]:
    """仅保留非空字符串豁免词。"""

    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            logger.warning("%s 忽略非字符串豁免词：%r", source, item)
            continue
        text = item.strip()
        if not text:
            logger.warning("%s 忽略空豁免词：%r", source, item)
            continue
        cleaned.append(text)
    return cleaned


def _pack_from_lexicon(
    lexicon: Lexicon, terms: Sequence[LexiconTerm]
) -> LexiconPack:
    ordered = sorted(terms, key=lambda item: (item.term_norm, item.term))
    return LexiconPack(
        lexicon_key=lexicon.lexicon_key,
        name=lexicon.name or "",
        lexicon_type=lexicon.lexicon_type or "domain",
        description=lexicon.description or "",
        exemptions=tuple(lexicon.exemptions or ()),
        entries=tuple(_entry_from_term(term) for term in ordered),
        source_path=f"db:{lexicon.id}",
    )


def _rule_from_db(rule: LexiconBanRule) -> BanRule:
    ban_refs: list[BanRef] = []
    for item in rule.ban_refs or ():
        try:
            ban_refs.append(_coerce_ban_ref(item))
        except ValueError as exc:
            logger.warning(
                "%s: 忽略非法类型 ban_ref %r：%s", rule.rule_key, item, exc
            )

    allow_refs: list[str] = []
    for item in rule.allow_refs or ():
        try:
            key = _extract_ref_key(item)
        except ValueError as exc:
            logger.warning(
                "%s: 忽略非法类型 allow_ref %r：%s", rule.rule_key, item, exc
            )
            continue
        if not isinstance(key, str) or not key:
            logger.warning(
                "%s: 忽略空 allow_ref %r", rule.rule_key, item
            )
            continue
        allow_refs.append(key)

    extra_terms = [
        _coerce_entry(item)
        for item in _sanitize_extra_forbidden_terms(
            rule.extra_terms or (),
            source=f"rule {rule.rule_key}: extra_terms",
        )
    ]

    scale_patterns: list[ScalePattern] = []
    for item in rule.scale_patterns or ():
        try:
            pattern = _coerce_scale(item)
        except ValueError as exc:
            logger.warning(
                "%s: 忽略非法 scale_pattern %r：%s",
                rule.rule_key,
                item,
                exc,
            )
            continue
        if not pattern.term or not pattern.term.strip():
            logger.warning(
                "%s: 忽略空 scale_pattern %r", rule.rule_key, item
            )
            continue
        scale_patterns.append(pattern)

    return BanRule(
        rule_key=rule.rule_key,
        name=rule.name or "",
        description=rule.description or "",
        match_genres=tuple(rule.match_genres or ()),
        ban_refs=tuple(ban_refs),
        allow_refs=tuple(allow_refs),
        extra_terms=tuple(extra_terms),
        scale_patterns=tuple(scale_patterns),
        exemptions=tuple(rule.exemptions or ()),
        source_path=f"db:{rule.id}",
    )


def _rule_to_db_payload(rule: BanRule) -> dict[str, Any]:
    return {
        "match_genres": list(rule.match_genres),
        "ban_refs": [
            {"lexicon_key": ref.lexicon_key, "mode": ref.mode}
            for ref in rule.ban_refs
        ],
        "allow_refs": list(rule.allow_refs),
        "extra_terms": [
            {
                "term": entry.term,
                "match_mode": entry.match_mode,
                "category": entry.category,
                "min_occurrences": entry.min_occurrences,
                "note": entry.note,
                "exemptions": list(entry.exemptions),
                "enabled": entry.enabled,
            }
            for entry in rule.extra_terms
        ],
        "scale_patterns": [
            {
                "term": pattern.term,
                "category": pattern.category,
                "note": pattern.note,
            }
            for pattern in rule.scale_patterns
        ],
        "exemptions": list(rule.exemptions),
    }


# ---------------------------------------------------------------------------
# 用户级合并（Layer 1 + 2 + 3）
# ---------------------------------------------------------------------------


async def build_user_registry(
    user_id: str,
    db: AsyncSession,
    *,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> tuple[LexiconRegistry, str]:
    """在基础注册表上合并该用户 DB 覆盖/自建词库与规则。"""

    base_registry, base_fingerprint = load_base_registry(base_dir, override_dir)
    registry = LexiconRegistry(
        lexicons=dict(base_registry.lexicons),
        rules=dict(base_registry.rules),
    )

    lexicon_rows = (
        await db.execute(select(Lexicon).where(Lexicon.user_id == user_id))
    ).scalars().all()
    terms_by_lexicon: dict[str, list[LexiconTerm]] = {}
    if lexicon_rows:
        ids = [row.id for row in lexicon_rows]
        term_rows = (
            await db.execute(
                select(LexiconTerm).where(LexiconTerm.lexicon_id.in_(ids))
            )
        ).scalars().all()
        for term in term_rows:
            terms_by_lexicon.setdefault(term.lexicon_id, []).append(term)

    rule_rows = (
        await db.execute(
            select(LexiconBanRule).where(LexiconBanRule.user_id == user_id)
        )
    ).scalars().all()

    fingerprint_parts: list[Any] = []

    # 先合并词库层（含停用剔除）。
    for lexicon in sorted(lexicon_rows, key=lambda item: item.lexicon_key):
        terms = terms_by_lexicon.get(lexicon.id, [])
        content_hash = compute_lexicon_content_hash(
            terms,
            exemptions=lexicon.exemptions or (),
            name=lexicon.name or "",
            lexicon_type=lexicon.lexicon_type or "domain",
            is_active=bool(lexicon.is_active),
        )
        fingerprint_parts.append(
            (
                "lexicon",
                lexicon.lexicon_key,
                bool(lexicon.is_active),
                content_hash,
            )
        )
        if lexicon.is_active is False:
            registry.lexicons.pop(lexicon.lexicon_key, None)
        else:
            registry.lexicons[lexicon.lexicon_key] = _pack_from_lexicon(
                lexicon, terms
            )

    # 再合并规则层；停用则移除，否则覆盖同名内置项或追加自建项。
    for rule_row in sorted(rule_rows, key=lambda item: item.rule_key):
        fingerprint_parts.append(
            (
                "rule",
                rule_row.rule_key,
                bool(rule_row.is_active),
                str(rule_row.updated_at),
                _canonical_json(rule_row.ban_refs or []),
                _canonical_json(rule_row.allow_refs or []),
                _canonical_json(rule_row.extra_terms or []),
                _canonical_json(rule_row.scale_patterns or []),
                _canonical_json(rule_row.match_genres or []),
                _canonical_json(rule_row.exemptions or []),
            )
        )
        if rule_row.is_active is False:
            registry.rules.pop(rule_row.rule_key, None)
        else:
            registry.rules[rule_row.rule_key] = _rule_from_db(rule_row)

    # 过滤掉引用了已停用/不存在/非 domain 词库或非法 mode 的规则引用，
    # 保证脏 DB 行不会在 resolve_rules 阶段抛 ValueError。
    available = set(registry.lexicons)
    domain_keys = {
        key
        for key, pack in registry.lexicons.items()
        if (pack.lexicon_type or "domain") == "domain"
    }
    for rule_key in list(registry.rules):
        rule = registry.rules[rule_key]
        filtered_ban: list[BanRef] = []
        for ref in rule.ban_refs:
            key = ref.lexicon_key
            if key not in available:
                logger.warning(
                    "%s: 剔除引用不存在/已停用词库的 ban_ref：%s",
                    rule_key,
                    key,
                )
                continue
            if key not in domain_keys:
                logger.warning(
                    "%s: 剔除引用非 domain 词库的 ban_ref：%s", rule_key, key
                )
                continue
            if ref.mode not in _VALID_BAN_MODES:
                logger.warning(
                    "%s: 剔除非法 mode=%r 的 ban_ref：%s",
                    rule_key,
                    ref.mode,
                    key,
                )
                continue
            filtered_ban.append(ref)

        filtered_allow: list[str] = []
        for key in rule.allow_refs:
            if key not in available:
                logger.warning(
                    "%s: 剔除引用不存在/已停用词库的 allow_ref：%s",
                    rule_key,
                    key,
                )
                continue
            if key not in domain_keys:
                logger.warning(
                    "%s: 剔除引用非 domain 词库的 allow_ref：%s", rule_key, key
                )
                continue
            filtered_allow.append(key)

        new_ban = tuple(filtered_ban)
        new_allow = tuple(filtered_allow)
        if new_ban != rule.ban_refs or new_allow != rule.allow_refs:
            registry.rules[rule_key] = replace(
                rule, ban_refs=new_ban, allow_refs=new_allow
            )

    user_fingerprint = hashlib.sha256(
        _canonical_json([base_fingerprint, fingerprint_parts]).encode("utf-8")
    ).hexdigest()
    return registry, user_fingerprint


# ---------------------------------------------------------------------------
# 项目级扫描器（Layer 1~4 + LRU-64）
# ---------------------------------------------------------------------------


def _project_config_hash(config: Optional[ProjectLexiconConfig]) -> str:
    if config is None:
        payload = {
            "enabled_rule_keys": None,
            "disabled_ban_refs": [],
            "extra_ban_refs": [],
            "extra_forbidden_terms": [],
            "exempt_terms": [],
            "script_mode": "zh-Hans",
            "enable_style_warnings": True,
        }
    else:
        payload = {
            "enabled_rule_keys": config.enabled_rule_keys,
            "disabled_ban_refs": config.disabled_ban_refs or [],
            "extra_ban_refs": config.extra_ban_refs or [],
            "extra_forbidden_terms": config.extra_forbidden_terms or [],
            "exempt_terms": config.exempt_terms or [],
            "script_mode": config.script_mode or "zh-Hans",
            "enable_style_warnings": bool(config.enable_style_warnings),
        }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _to_cfl_registry(registry: LexiconRegistry) -> LexiconRegistry:
    cfl_lexicons: dict[str, LexiconPack] = {}
    for key, pack in registry.lexicons.items():
        cfl_key = to_cfl_lexicon_key(key)
        cfl_lexicons[cfl_key] = replace(pack, lexicon_key=cfl_key)

    cfl_rules: dict[str, BanRule] = {}
    for rule_key, rule in registry.rules.items():
        cfl_rules[rule_key] = replace(
            rule,
            ban_refs=tuple(
                BanRef(
                    lexicon_key=to_cfl_lexicon_key(ref.lexicon_key),
                    mode=ref.mode,
                )
                for ref in rule.ban_refs
            ),
            allow_refs=tuple(
                to_cfl_lexicon_key(key) for key in rule.allow_refs
            ),
        )
    return LexiconRegistry(lexicons=cfl_lexicons, rules=cfl_rules)


async def resolve_project_scanner(
    user_id: str,
    project: Project,
    db: AsyncSession,
    *,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> tuple[CompiledScanner, str, dict[str, Any]]:
    """解析项目级四层合并结果并返回已编译扫描器（LRU-64 缓存）。"""

    registry, user_fingerprint = await build_user_registry(
        user_id, db, base_dir=base_dir, override_dir=override_dir
    )

    config = (
        await db.execute(
            select(ProjectLexiconConfig).where(
                ProjectLexiconConfig.project_id == project.id
            )
        )
    ).scalar_one_or_none()

    genre = (getattr(project, "genre", "") or "").strip()
    if config is None:
        enabled_rule_keys: Optional[list[str]] = None
        disabled_ban_refs: list[Any] = []
        extra_ban_refs: list[Any] = []
        extra_forbidden_terms: list[Any] = []
        exempt_terms: list[Any] = []
        script_mode = "zh-Hans"
        enable_style_warnings = True
    else:
        enabled_rule_keys = config.enabled_rule_keys
        disabled_ban_refs = list(config.disabled_ban_refs or [])
        extra_ban_refs = list(config.extra_ban_refs or [])
        extra_forbidden_terms = list(config.extra_forbidden_terms or [])
        exempt_terms = list(config.exempt_terms or [])
        script_mode = config.script_mode or "zh-Hans"
        enable_style_warnings = bool(config.enable_style_warnings)

    if script_mode not in _VALID_SCRIPT_MODES:
        script_mode = "zh-Hans"

    project_config_hash = _project_config_hash(config)
    cache_key = (
        user_fingerprint,
        project_config_hash,
        genre,
        script_mode,
        enable_style_warnings,
    )

    cached = _SCANNER_CACHE.get(cache_key)
    if cached is not None:
        _SCANNER_CACHE.move_to_end(cache_key)
        scanner, cached_mode, meta = cached
        return scanner, cached_mode, copy.deepcopy(meta)

    cfl_registry = _to_cfl_registry(registry)

    # 安全过滤：孤立引用/无效规则键只记 warning，不阻断扫描。
    if enabled_rule_keys is None:
        rule_keys: Optional[list[str]] = None
    else:
        rule_keys = []
        for key in enabled_rule_keys:
            if key in cfl_registry.rules:
                rule_keys.append(key)
            else:
                logger.warning("忽略无效的 enabled_rule_keys 项：%s", key)

    safe_disabled: list[str] = []
    for key in disabled_ban_refs:
        cfl_key = to_cfl_lexicon_key(key)
        if cfl_key in cfl_registry.lexicons:
            safe_disabled.append(cfl_key)
        else:
            logger.warning("忽略孤立的 disabled_ban_refs 项：%s", key)

    safe_extra: list[BanRef] = []
    for item in extra_ban_refs:
        try:
            ref = _coerce_ban_ref(item)
        except ValueError as exc:
            logger.warning("忽略非法 extra_ban_refs 项 %r：%s", item, exc)
            continue
        cfl_key = to_cfl_lexicon_key(ref.lexicon_key)
        pack = cfl_registry.lexicons.get(cfl_key)
        if pack is None:
            logger.warning("忽略孤立的 extra_ban_refs 项：%s", ref.lexicon_key)
            continue
        if (pack.lexicon_type or "domain") != "domain":
            logger.warning(
                "忽略引用非 domain 词库的 extra_ban_refs 项：%s",
                ref.lexicon_key,
            )
            continue
        if ref.mode not in _VALID_BAN_MODES:
            logger.warning(
                "忽略非法 mode=%r 的 extra_ban_refs 项：%s",
                ref.mode,
                ref.lexicon_key,
            )
            continue
        safe_extra.append(BanRef(lexicon_key=cfl_key, mode=ref.mode))

    safe_extra_terms = _sanitize_extra_forbidden_terms(
        extra_forbidden_terms, source="extra_forbidden_terms"
    )
    safe_exempt_terms = _sanitize_exempt_terms(
        exempt_terms, source="exempt_terms"
    )

    plan = resolve_rules(
        cfl_registry,
        genre=genre,
        rule_keys=rule_keys,
        disabled_ban_refs=safe_disabled,
        extra_ban_refs=safe_extra,
        extra_forbidden_terms=safe_extra_terms,
        exempt_terms=safe_exempt_terms,
    )

    script_maps: Optional[ScriptPurityMaps] = None
    if script_mode != "off":
        script_maps, _script_fingerprint = load_effective_script_maps(
            base_dir, override_dir
        )

    segmenter, _boundary_fp = load_effective_segmenter(base_dir, override_dir)
    boundary_kwargs: dict[str, Any] = (
        {"segmenter": segmenter}
        if segmenter is not None
        else {"zh_boundary_mode": "off"}
    )

    scanner = CompiledScanner.from_plan(
        plan,
        include_style_warnings=enable_style_warnings,
        script_mode=script_mode,
        script_maps=script_maps,
        **boundary_kwargs,
    )

    resolved_meta: dict[str, Any] = {
        "applied_rules": list(plan.applied_rules),
        "effective_ban_refs": {
            from_cfl_lexicon_key(key): mode
            for key, mode in plan.effective_ban_refs.items()
        },
        "allowed_lexicon_keys": [
            from_cfl_lexicon_key(key) for key in plan.allowed_lexicon_keys
        ],
        "script_mode": script_mode,
        "enable_style_warnings": enable_style_warnings,
        "hard_ban_term_count": len(plan.hard_ban_entries),
        "warning_only_term_count": len(plan.warning_only_entries),
    }

    _SCANNER_CACHE[cache_key] = (scanner, script_mode, resolved_meta)
    _SCANNER_CACHE.move_to_end(cache_key)
    while len(_SCANNER_CACHE) > _LRU_MAX:
        _SCANNER_CACHE.popitem(last=False)

    return scanner, script_mode, copy.deepcopy(resolved_meta)


# ---------------------------------------------------------------------------
# 单章 / 全书零 token 扫描聚合（只读，供只读试测与人工复核复用）
# ---------------------------------------------------------------------------


def _extract_snippet(text: str, start: int, end: int, radius: int) -> str:
    """截取命中位置前后 ``radius`` 字的上下文片段。"""

    if not text:
        return ""
    length = len(text)
    start = max(0, min(int(start), length))
    end = max(start, min(int(end), length))
    radius = max(0, int(radius))
    left = max(0, start - radius)
    right = min(length, end + radius)
    snippet = text[left:right].replace("\n", " ").replace("\r", " ").strip()
    if left > 0:
        snippet = "…" + snippet
    if right < length:
        snippet = snippet + "…"
    return snippet


def _serialize_hit(text: str, hit: MatchHit, snippet_radius: int) -> dict[str, Any]:
    """序列化单条 ``MatchHit``；``sources`` 还原为对外词库键。"""

    return {
        "term": hit.term,
        "matched_text": hit.matched_text,
        "start": hit.start,
        "end": hit.end,
        "channel": hit.channel,
        "category": hit.category,
        "note": hit.note,
        "sources": [from_cfl_lexicon_key(s) for s in hit.sources],
        "match_mode": hit.match_mode,
        "occurrences": hit.occurrences,
        "snippet": _extract_snippet(text, hit.start, hit.end, snippet_radius),
    }


def serialize_scan_report(
    text: str, report: ScanReport, *, snippet_radius: int = 20
) -> dict[str, Any]:
    """把单篇 ``ScanReport`` 序列化为可 JSON 化的字典。

    红线：``summary.hard_hit_count`` 只统计 ``len(report.hits)``（每条命中即一处），
    绝不对 ``MatchHit.occurrences`` 求和。
    """

    radius = max(0, int(snippet_radius))
    return {
        "genre": report.genre,
        "script_mode": report.script_mode,
        "applied_rules": list(report.applied_rules),
        "hard_hits": [
            _serialize_hit(text, hit, radius) for hit in report.hits
        ],
        "script_hits": [sh.to_dict() for sh in report.script_hits],
        "warnings": [
            _serialize_hit(text, hit, radius) for hit in report.warnings
        ],
        "summary": {
            "hard_hit_count": len(report.hits),
            "script_hit_count": len(report.script_hits),
            "warning_count": len(report.warnings),
            "has_hard_issues": bool(report.hits or report.script_hits),
        },
    }


async def scan_single_chapter(
    user_id: str,
    project: Project,
    chapter: Chapter,
    db: AsyncSession,
    *,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """对单章正文执行项目级零 token 扫描并序列化。"""

    t0 = time.perf_counter()
    scanner, script_mode, resolved_meta = await resolve_project_scanner(
        user_id, project, db, base_dir=base_dir, override_dir=override_dir
    )
    text = getattr(chapter, "content", None) or ""
    chapter_number = getattr(chapter, "chapter_number", 0)
    title = getattr(chapter, "title", None) or ""
    report = scanner.scan_text(
        text, label=f"第{chapter_number}章 {title}"
    )
    payload = serialize_scan_report(text, report)
    payload.update(
        {
            "chapter_id": getattr(chapter, "id", None),
            "chapter_number": chapter_number,
            "title": title,
            "word_count": getattr(chapter, "word_count", None) or len(text),
            "effective_ban_refs": resolved_meta["effective_ban_refs"],
            "allowed_lexicon_keys": resolved_meta["allowed_lexicon_keys"],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
    )
    return payload


def _accumulate_term_stats(
    stats: dict[str, dict[str, Any]],
    hits: Sequence[Any],
    chapter_number: int,
    chapter_id: Any,
) -> None:
    """把一批命中并入聚合桶；每条命中计 1，绝不累加 ``occurrences``。"""

    for hit in hits:
        bucket = stats.get(hit.term)
        if bucket is None:
            bucket = {
                "term": hit.term,
                "count": 0,
                "category": hit.category,
                "note": hit.note,
                "sources": [],
                "chapters": [],
                "chapter_refs": [],
            }
            stats[hit.term] = bucket
        bucket["count"] += 1
        if not bucket["category"] and hit.category:
            bucket["category"] = hit.category
        if not bucket["note"] and hit.note:
            bucket["note"] = hit.note
        for source in hit.sources:
            restored = from_cfl_lexicon_key(source)
            if restored not in bucket["sources"]:
                bucket["sources"].append(restored)
        if chapter_number not in bucket["chapters"]:
            bucket["chapters"].append(chapter_number)
            if chapter_id is not None:
                bucket["chapter_refs"].append(
                    {
                        "chapter_id": str(chapter_id),
                        "chapter_number": chapter_number,
                    }
                )


async def scan_project_chapters(
    user_id: str,
    project: Project,
    chapters: Sequence[Chapter],
    db: AsyncSession,
    *,
    top_n: int = 20,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
    include_chapter_samples: bool = False,
) -> dict[str, Any]:
    """对全书章节执行一次项目级扫描并聚合统计。

    红线：全书硬禁词命中数 = 各章 ``len(report.hits)`` 之和；``top_terms``
    词频按 ``MatchHit`` 条目 ``+1`` 统计，绝不累加 ``hit.occurrences``。
    """

    t0 = time.perf_counter()
    scanner, script_mode, resolved_meta = await resolve_project_scanner(
        user_id, project, db, base_dir=base_dir, override_dir=override_dir
    )

    ordered = sorted(
        list(chapters), key=lambda item: getattr(item, "chapter_number", 0)
    )

    total_hard_hits = 0
    total_script_hits = 0
    total_warnings = 0
    hard_hit_chapters = 0
    script_chapters = 0
    flagged_chapters = 0
    warning_chapters = 0
    term_stats: dict[str, dict[str, Any]] = {}
    warning_stats: dict[str, dict[str, Any]] = {}
    chapter_summaries: list[dict[str, Any]] = []

    for chapter in ordered:
        text = getattr(chapter, "content", None) or ""
        chapter_number = getattr(chapter, "chapter_number", 0)
        chapter_id = getattr(chapter, "id", None)
        title = getattr(chapter, "title", None) or ""
        report = scanner.scan_text(
            text, label=f"第{chapter_number}章 {title}"
        )

        hard_count = len(report.hits)
        script_count = len(report.script_hits)
        warning_count = len(report.warnings)
        total_hard_hits += hard_count
        total_script_hits += script_count
        total_warnings += warning_count
        if hard_count:
            hard_hit_chapters += 1
        if script_count:
            script_chapters += 1
        if report.has_hard_issues:
            flagged_chapters += 1
        if report.warnings:
            warning_chapters += 1

        _accumulate_term_stats(
            term_stats, report.hits, chapter_number, chapter_id
        )
        _accumulate_term_stats(
            warning_stats, report.warnings, chapter_number, chapter_id
        )

        serialized = serialize_scan_report(text, report)
        summary: dict[str, Any] = {
            "chapter_id": chapter_id,
            "chapter_number": chapter_number,
            "title": title,
            "hard_hit_count": hard_count,
            "script_hit_count": script_count,
            "warning_count": warning_count,
            "has_hard_issues": report.has_hard_issues,
            "sample_hits": serialized["hard_hits"][:5],
        }
        if include_chapter_samples:
            # 仅快速体检按需展开：审计接口不为每章多背 10 条样例。
            summary["sample_warnings"] = serialized["warnings"][:5]
            summary["sample_script_hits"] = serialized["script_hits"][:5]
        chapter_summaries.append(summary)

    for bucket in term_stats.values():
        bucket["chapter_count"] = len(bucket["chapters"])
    for bucket in warning_stats.values():
        bucket["chapter_count"] = len(bucket["chapters"])

    top_terms = sorted(
        term_stats.values(),
        key=lambda item: (-item["count"], item["term"]),
    )[: max(0, int(top_n))]

    # 黄灯清单全量返回：既不受 top_n 截断，也不受章节样例开关影响。
    warning_terms = sorted(
        warning_stats.values(),
        key=lambda item: (-item["count"], item["term"]),
    )

    genre = getattr(scanner, "genre", "") or (
        (getattr(project, "genre", "") or "").strip()
    )

    return {
        "project_id": getattr(project, "id", None),
        "genre": genre,
        "script_mode": script_mode,
        "applied_rules": list(resolved_meta["applied_rules"]),
        "effective_ban_refs": resolved_meta["effective_ban_refs"],
        "total_chapters": len(ordered),
        "hard_hit_chapters": hard_hit_chapters,
        "script_chapters": script_chapters,
        "flagged_chapters": flagged_chapters,
        "warning_chapters": warning_chapters,
        "total_hard_hits": total_hard_hits,
        "total_script_hits": total_script_hits,
        "total_warnings": total_warnings,
        "total_hit_terms": len(term_stats),
        "top_terms": top_terms,
        "total_warning_terms": len(warning_stats),
        "warning_terms": warning_terms,
        "chapters": chapter_summaries,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


# ---------------------------------------------------------------------------
# 写时复制（CoW）与零残留重置
# ---------------------------------------------------------------------------


async def ensure_user_lexicon_cow(
    user_id: str,
    lexicon_key: str,
    db: AsyncSession,
    *,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> Lexicon:
    """把内置/热更新词库物化为用户可编辑的 DB 词库，幂等。"""

    existing = (
        await db.execute(
            select(Lexicon).where(
                Lexicon.user_id == user_id,
                Lexicon.lexicon_key == lexicon_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    registry, _fingerprint = load_base_registry(base_dir, override_dir)
    pack = registry.lexicons.get(lexicon_key)
    if pack is None:
        raise KeyError(lexicon_key)

    lexicon = Lexicon(
        user_id=user_id,
        lexicon_key=lexicon_key,
        lexicon_type=pack.lexicon_type,
        name=pack.name,
        description=pack.description,
        exemptions=list(pack.exemptions),
        term_count=0,
        content_hash="",
        is_active=True,
    )
    db.add(lexicon)
    await db.flush()

    def _strength(term: LexiconTerm) -> tuple[int, int, int]:
        # 语义强度：regex > literal；启用优先；同 mode 下 min_occurrences 越小越强。
        return (
            1 if term.match_mode == "regex" else 0,
            1 if term.enabled else 0,
            -int(term.min_occurrences or 1),
        )

    by_norm: dict[str, LexiconTerm] = {}
    for entry in pack.entries:
        term_norm = normalize_text_1to1(entry.term)
        candidate = LexiconTerm(
            lexicon_id=lexicon.id,
            term=entry.term,
            term_norm=term_norm,
            match_mode=entry.match_mode or "literal",
            category=entry.category or "",
            min_occurrences=int(entry.min_occurrences or 1),
            note=entry.note or "",
            exemptions=list(entry.exemptions),
            enabled=bool(entry.enabled),
        )
        existing = by_norm.get(term_norm)
        if existing is None:
            by_norm[term_norm] = candidate
            continue

        if _strength(candidate) > _strength(existing):
            kept, dropped = candidate, existing
            by_norm[term_norm] = candidate
        else:
            kept, dropped = existing, candidate

        logger.warning(
            "CoW 词条 term_norm 冲突：%s 在词库 %s 中丢弃 %r"
            "（mode=%s, min_occurrences=%s, enabled=%s），保留 %r"
            "（mode=%s, min_occurrences=%s, enabled=%s）",
            term_norm,
            lexicon_key,
            dropped.term,
            dropped.match_mode,
            dropped.min_occurrences,
            dropped.enabled,
            kept.term,
            kept.match_mode,
            kept.min_occurrences,
            kept.enabled,
        )

    terms = list(by_norm.values())
    if terms:
        db.add_all(terms)
        await db.flush()

    lexicon.term_count = len(terms)
    lexicon.content_hash = compute_lexicon_content_hash(
        terms,
        exemptions=pack.exemptions,
        name=pack.name,
        lexicon_type=pack.lexicon_type,
        is_active=True,
    )
    await db.flush()
    return lexicon


async def reset_user_lexicon(
    user_id: str,
    lexicon_key: str,
    db: AsyncSession,
    *,
    commit: bool = False,
) -> bool:
    """删除用户物化词库，显式先删词条再删词库（无外键级联）。

    默认仅 ``flush``，由调用方统一控制事务；``commit=True`` 时才提交。
    """

    lexicon = (
        await db.execute(
            select(Lexicon).where(
                Lexicon.user_id == user_id,
                Lexicon.lexicon_key == lexicon_key,
            )
        )
    ).scalar_one_or_none()
    if lexicon is None:
        return False

    await db.execute(
        delete(LexiconTerm).where(LexiconTerm.lexicon_id == lexicon.id)
    )
    await db.execute(delete(Lexicon).where(Lexicon.id == lexicon.id))
    await db.flush()
    if commit:
        await db.commit()
    invalidate_lexicon_caches()
    return True


async def ensure_user_rule_cow(
    user_id: str,
    rule_key: str,
    db: AsyncSession,
    *,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> LexiconBanRule:
    """把内置/热更新规则物化为用户可编辑的 DB 规则，幂等。"""

    existing = (
        await db.execute(
            select(LexiconBanRule).where(
                LexiconBanRule.user_id == user_id,
                LexiconBanRule.rule_key == rule_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    registry, _fingerprint = load_base_registry(base_dir, override_dir)
    rule = registry.rules.get(rule_key)
    if rule is None:
        raise KeyError(rule_key)

    payload = _rule_to_db_payload(rule)
    db_rule = LexiconBanRule(
        user_id=user_id,
        rule_key=rule.rule_key,
        name=rule.name,
        description=rule.description,
        match_genres=payload["match_genres"],
        ban_refs=payload["ban_refs"],
        allow_refs=payload["allow_refs"],
        extra_terms=payload["extra_terms"],
        scale_patterns=payload["scale_patterns"],
        exemptions=payload["exemptions"],
        is_active=True,
    )
    db.add(db_rule)
    await db.flush()
    return db_rule


async def reset_user_rule(
    user_id: str,
    rule_key: str,
    db: AsyncSession,
    *,
    commit: bool = False,
) -> bool:
    """删除用户物化规则，不存在返回 ``False``。

    默认仅 ``flush``，由调用方统一控制事务；``commit=True`` 时才提交。
    """

    rule = (
        await db.execute(
            select(LexiconBanRule).where(
                LexiconBanRule.user_id == user_id,
                LexiconBanRule.rule_key == rule_key,
            )
        )
    ).scalar_one_or_none()
    if rule is None:
        return False

    await db.execute(delete(LexiconBanRule).where(LexiconBanRule.id == rule.id))
    await db.flush()
    if commit:
        await db.commit()
    invalidate_lexicon_caches()
    return True


# ---------------------------------------------------------------------------
# 索引化词条分页检索
# ---------------------------------------------------------------------------


def _prefix_upper_bound(prefix: str) -> Optional[str]:
    """返回最小的「所有以 prefix 开头字符串」上界（不含）。"""

    if not prefix:
        return None
    chars = list(prefix)
    for index in range(len(chars) - 1, -1, -1):
        code = ord(chars[index])
        if code < 0x10FFFF:
            return "".join(chars[:index]) + chr(code + 1)
    return None


def _term_item(term_id: str, term: str, term_norm: str, source: Any) -> dict[str, Any]:
    return {
        "id": term_id,
        "term": term,
        "term_norm": term_norm,
        "match_mode": _entry_field(source, "match_mode", "literal"),
        "category": _entry_field(source, "category", "") or "",
        "min_occurrences": int(_entry_field(source, "min_occurrences", 1) or 1),
        "note": _entry_field(source, "note", "") or "",
        "exemptions": list(_entry_field(source, "exemptions", ()) or ()),
        "enabled": bool(_entry_field(source, "enabled", True)),
    }


async def search_lexicon_terms(
    user_id: str,
    lexicon_key: str,
    db: AsyncSession,
    *,
    q: str = "",
    category: str = "",
    enabled: Optional[bool] = None,
    page: int = 1,
    page_size: int = 50,
    base_dir: Optional[Path] = None,
    override_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """``term_norm`` 前缀优先 + 包含回退的分页检索（DB / 内存双通道）。"""

    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 50))
    offset = (page - 1) * page_size
    q_norm = normalize_text_1to1((q or "").strip())
    category = category or ""

    lexicon = (
        await db.execute(
            select(Lexicon).where(
                Lexicon.user_id == user_id,
                Lexicon.lexicon_key == lexicon_key,
            )
        )
    ).scalar_one_or_none()

    if lexicon is not None:
        return await _search_materialized(
            lexicon,
            db,
            q_norm=q_norm,
            category=category,
            enabled=enabled,
            page=page,
            page_size=page_size,
            offset=offset,
        )

    registry, _fingerprint = load_base_registry(base_dir, override_dir)
    pack = registry.lexicons.get(lexicon_key)
    if pack is None:
        return {
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
            "categories": [],
        }
    return _search_in_memory(
        pack,
        lexicon_key=lexicon_key,
        q_norm=q_norm,
        category=category,
        enabled=enabled,
        page=page,
        page_size=page_size,
        offset=offset,
    )


async def _search_materialized(
    lexicon: Lexicon,
    db: AsyncSession,
    *,
    q_norm: str,
    category: str,
    enabled: Optional[bool],
    page: int,
    page_size: int,
    offset: int,
) -> dict[str, Any]:
    base_conditions = [LexiconTerm.lexicon_id == lexicon.id]
    if category:
        base_conditions.append(LexiconTerm.category == category)
    if enabled is not None:
        base_conditions.append(LexiconTerm.enabled.is_(bool(enabled)))

    category_stmt = select(LexiconTerm.category).where(
        LexiconTerm.lexicon_id == lexicon.id,
        LexiconTerm.category.isnot(None),
        LexiconTerm.category != "",
    )
    if enabled is not None:
        category_stmt = category_stmt.where(
            LexiconTerm.enabled.is_(bool(enabled))
        )
    category_stmt = category_stmt.distinct().order_by(LexiconTerm.category)
    categories = [
        row[0] for row in (await db.execute(category_stmt)).all() if row[0]
    ]

    if not q_norm:
        total = (
            await db.execute(
                select(func.count())
                .select_from(LexiconTerm)
                .where(*base_conditions)
            )
        ).scalar_one()
        rows = (
            await db.execute(
                select(LexiconTerm)
                .where(*base_conditions)
                .order_by(LexiconTerm.term_norm, LexiconTerm.id)
                .offset(offset)
                .limit(page_size)
            )
        ).scalars().all()
        items = [
            _term_item(row.id, row.term, row.term_norm, row) for row in rows
        ]
        return {
            "items": items,
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "categories": categories,
        }

    upper = _prefix_upper_bound(q_norm)
    if upper is None:
        prefix_condition = LexiconTerm.term_norm >= q_norm
    else:
        prefix_condition = (
            (LexiconTerm.term_norm >= q_norm)
            & (LexiconTerm.term_norm < upper)
        )
    contains_condition = (
        LexiconTerm.term_norm.contains(q_norm, autoescape=True)
    ) & not_(prefix_condition)

    # 前缀与包含分别用 SQL COUNT(*) 统计，避免把全量命中拉进 Python 内存。
    prefix_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(LexiconTerm)
                .where(*base_conditions, prefix_condition)
            )
        ).scalar_one()
    )
    contains_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(LexiconTerm)
                .where(*base_conditions, contains_condition)
            )
        ).scalar_one()
    )
    total = prefix_count + contains_count

    # 合并视图的排序为「前缀在前、包含在后」，按偏移量只取当前页所需行。
    page_rows: list[LexiconTerm] = []
    remaining = page_size
    if offset < prefix_count:
        take = min(page_size, prefix_count - offset)
        prefix_rows = (
            await db.execute(
                select(LexiconTerm)
                .where(*base_conditions, prefix_condition)
                .order_by(LexiconTerm.term_norm, LexiconTerm.id)
                .offset(offset)
                .limit(take)
            )
        ).scalars().all()
        page_rows.extend(prefix_rows)
        remaining -= len(prefix_rows)
        contains_offset = 0
    else:
        contains_offset = offset - prefix_count

    if remaining > 0:
        contains_rows = (
            await db.execute(
                select(LexiconTerm)
                .where(*base_conditions, contains_condition)
                .order_by(LexiconTerm.term_norm, LexiconTerm.id)
                .offset(contains_offset)
                .limit(remaining)
            )
        ).scalars().all()
        page_rows.extend(contains_rows)

    items = [
        _term_item(row.id, row.term, row.term_norm, row) for row in page_rows
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "categories": categories,
    }


def _search_in_memory(
    pack: LexiconPack,
    *,
    lexicon_key: str,
    q_norm: str,
    category: str,
    enabled: Optional[bool],
    page: int,
    page_size: int,
    offset: int,
) -> dict[str, Any]:
    category_pool: set[str] = set()
    normalized: list[tuple[str, int, LexiconEntry]] = []
    for index, entry in enumerate(pack.entries):
        if enabled is not None and bool(entry.enabled) != bool(enabled):
            continue
        if entry.category:
            category_pool.add(entry.category)
        normalized.append((normalize_text_1to1(entry.term), index, entry))

    categories = sorted(category_pool)

    filtered = [
        item for item in normalized if not category or item[2].category == category
    ]

    if q_norm:
        prefix = [item for item in filtered if item[0].startswith(q_norm)]
        contains = [
            item
            for item in filtered
            if q_norm in item[0] and not item[0].startswith(q_norm)
        ]
        prefix.sort(key=lambda item: (item[0], item[1]))
        contains.sort(key=lambda item: (item[0], item[1]))
        ordered = prefix + contains
    else:
        ordered = sorted(filtered, key=lambda item: (item[0], item[1]))

    total = len(ordered)
    page_rows = ordered[offset:offset + page_size]
    items = [
        _term_item(
            f"builtin:{lexicon_key}:{index}",
            entry.term,
            term_norm,
            entry,
        )
        for term_norm, index, entry in page_rows
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "categories": categories,
    }
