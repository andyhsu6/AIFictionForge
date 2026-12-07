"""独立只读章节约束体检模块（零迁移、无副作用，供人工/AI 草稿与已落库章节复用）。

本模块包含两套彼此独立、完全向后兼容的只读体检能力：

* 历史版本的内置正则体检（:func:`check_chapter_text` / :func:`format_check_report`），
  保持原有签名与行为不变；
* 基于本地 ``cfl`` 词库快照的新体检通道（:func:`get_compiled_scanner` /
  :func:`scan_chapter_with_cfl` / :func:`format_scan_report`），全部数据加载均显式
  传入快照目录，绝不依赖 ``cfl`` 的隐式默认路径。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union

from cfl.models import ScanReport
from cfl.resolver import LexiconRegistry, resolve_rules
from cfl.scanner import CompiledScanner
from cfl.script_purity import ScriptPurityMaps, load_script_purity_maps
from cfl.segmenter import Segmenter, get_builtin_segmenter, load_boundary_dict

from app.logger import get_logger

logger = get_logger(__name__)


# 高置信度跨题材修仙/玄幻词汇（避免误伤古典武侠常见词如「丹田」「内力」「真气」「剑气」「道长」）
DEFAULT_CROSS_GENRE_TERMS: Tuple[str, ...] = (
    "灵气",
    "灵力",
    "修仙",
    "修真",
    "筑基",
    "金丹",
    "元婴",
    "化神",
    "合体期",
    "渡劫",
    "飞升",
    "神识",
    "识海",
    "灵根",
    "仙尊",
    "仙帝",
    "道果",
    "法则之力",
    "空间裂缝",
    "撕裂虚空",
    "御剑飞行",
    "灵石",
    "储物戒",
    "纳戒",
    "丹田灵海",
    "天劫",
    "雷劫",
)

# 高置信度战力尺度膨胀与非武侠飞行/瞬移表达（绑定战斗/破坏语境，避免误伤地理描写如「千里之外」「百丈深谷」）
DEFAULT_SCALE_INFLATION_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "combat_area_scale",
        re.compile(
            r"(?:剑气|刀气|掌风|拳风|气浪|内劲|劲风|余波)"
            r"[^。！？\n]{0,12}"
            r"(?:[数十百千万]+丈|[数十百千万]+里|整条街|整座(?:山|城|楼|宅)|夷为平地)"
        ),
    ),
    (
        "single_strike_destruction",
        re.compile(
            r"一[剑刀掌拳指招]"
            r"[^。！？\n]{0,10}"
            r"(?:劈开|斩断|震碎|轰塌|夷平)"
            r"[^。！？\n]{0,8}"
            r"(?:山[岳峰头]?|城[墙门]?|整座|百丈|十丈)"
        ),
    ),
    (
        "non_wuxia_flight_or_teleport",
        re.compile(
            r"(?:凌空(?:而立|虚渡|飞遁|御风)|踏空而行|御空飞行|瞬移|缩地成寸|毁天灭地|移山倒海)"
        ),
    ),
)


# 本地词库快照默认根目录（显式加载，绝不依赖 cfl 隐式默认路径）
DEFAULT_LEXICON_ROOT: Path = Path(__file__).resolve().parent.parent / "data" / "lexicons"
DEFAULT_SCRIPT_PURITY_PATH: Path = DEFAULT_LEXICON_ROOT / "common" / "script_purity.json"
DEFAULT_BOUNDARY_DICT_PATH: Path = DEFAULT_LEXICON_ROOT / "common" / "zh_boundary_dict.txt"
_VALID_SCRIPT_MODES: Tuple[str, ...] = ("zh-Hans", "zh-Hant", "off")


@dataclass(frozen=True)
class ConstraintHit:
    category: str
    severity: str
    rule: str
    match: str
    offset: int
    snippet: str


@dataclass(frozen=True)
class ChapterCheckResult:
    label: str
    char_count: int
    hits: List[ConstraintHit] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.hits) == 0


def _extract_snippet(text: str, start: int, end: int, radius: int) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    excerpt = text[left:right].replace("\n", " ").strip()
    prefix = "…" if left > 0 else ""
    suffix = "…" if right < len(text) else ""
    return f"{prefix}{excerpt}{suffix}"


def check_chapter_text(
    text: str,
    *,
    label: str = "",
    cross_genre_terms: Sequence[str] = DEFAULT_CROSS_GENRE_TERMS,
    extra_forbidden_terms: Optional[Sequence[str]] = None,
    snippet_radius: int = 24,
) -> ChapterCheckResult:
    """对单章文本执行只读约束体检，返回所有高置信度命中及上下文片段。"""
    body = text or ""
    hits: List[ConstraintHit] = []

    for term in cross_genre_terms:
        if not term:
            continue
        for m in re.finditer(re.escape(term), body):
            hits.append(
                ConstraintHit(
                    category="cross_genre_term",
                    severity="high",
                    rule=f"cross_genre:{term}",
                    match=m.group(0),
                    offset=m.start(),
                    snippet=_extract_snippet(body, m.start(), m.end(), snippet_radius),
                )
            )

    for rule_name, pattern in DEFAULT_SCALE_INFLATION_PATTERNS:
        for m in pattern.finditer(body):
            hits.append(
                ConstraintHit(
                    category="scale_inflation",
                    severity="medium",
                    rule=f"scale:{rule_name}",
                    match=m.group(0),
                    offset=m.start(),
                    snippet=_extract_snippet(body, m.start(), m.end(), snippet_radius),
                )
            )

    for term in extra_forbidden_terms or ():
        cleaned = (term or "").strip()
        if not cleaned:
            continue
        for m in re.finditer(re.escape(cleaned), body):
            hits.append(
                ConstraintHit(
                    category="custom_forbidden_term",
                    severity="high",
                    rule=f"custom:{cleaned}",
                    match=m.group(0),
                    offset=m.start(),
                    snippet=_extract_snippet(body, m.start(), m.end(), snippet_radius),
                )
            )

    hits.sort(key=lambda h: (h.offset, h.rule))
    return ChapterCheckResult(label=label, char_count=len(body), hits=hits)


def format_check_report(results: Sequence[ChapterCheckResult]) -> str:
    """将体检结果格式化为便于人工复核的只读文本报告。"""
    total_chapters = len(results)
    flagged_chapters = sum(1 for r in results if not r.passed)
    total_hits = sum(len(r.hits) for r in results)

    lines = [
        f"约束体检完成：共检查 {total_chapters} 篇，{flagged_chapters} 篇有命中，合计 {total_hits} 处命中。"
    ]
    for r in results:
        if r.passed:
            continue
        lines.append(f"\n[{r.label or '未命名'}]（{r.char_count} 字，{len(r.hits)} 处命中）")
        for hit in r.hits:
            lines.append(
                f"  - ({hit.severity}/{hit.category}) 命中「{hit.match}」@{hit.offset}：{hit.snippet}"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# cfl 词库快照通道（显式快照加载 + LRU 缓存）
# ---------------------------------------------------------------------------


@lru_cache(maxsize=8)
def _load_script_purity_maps_cached(path_str: str) -> ScriptPurityMaps:
    """按显式文件路径加载并缓存简繁纯度映射表。"""
    return load_script_purity_maps(Path(path_str))


@lru_cache(maxsize=16)
def _load_registry_cached(root_str: str, extra_dirs: Tuple[str, ...]) -> LexiconRegistry:
    """按显式快照根目录（及附加目录）加载并缓存词库注册表。"""
    return LexiconRegistry.from_dirs(
        Path(root_str),
        [Path(item) for item in extra_dirs],
    )


def _boundary_candidates(root_str: Union[str, Path]) -> List[Path]:
    """返回显式快照根目录优先、内置快照兜底的词边界词典候选列表。"""
    return [
        Path(root_str) / "common" / "zh_boundary_dict.txt",
        DEFAULT_BOUNDARY_DICT_PATH,
    ]


def _unique_existing_paths(candidates: Sequence[Path]) -> List[Path]:
    """按 ``resolve()`` 去重并过滤掉不存在（非普通文件）的候选路径。"""
    unique: List[Path] = []
    seen: set[str] = set()
    for path in candidates:
        resolved = str(path.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        if not path.is_file():
            continue
        unique.append(path)
    return unique


def load_segmenter_from_candidates(
    candidates: Sequence[Path],
) -> tuple[Optional[Segmenter], str]:
    """按顺序加载首个可用且非空的词边界词典，返回 ``(分段器, sha256)``。

    * 候选路径按 ``str(path.resolve())`` 去重，保持调用方给定的优先级；
    * 跳过不存在、非普通文件或解析后无有效词条（0 字节 / 纯注释）的路径；
    * 损坏（非 UTF-8 / 无法解析）或空词表词典记 warning 后回退到下一候选；
    * 全部不可用时返回 ``(None, "off")``，绝不隐式读取 ``cfl`` 默认路径。
    """
    for path in _unique_existing_paths(candidates):
        try:
            words, _max_word_len = load_boundary_dict(path)
            if not words:
                logger.warning("跳过空词边界词典 %s（无有效词条）", path)
                continue
            segmenter = get_builtin_segmenter(path)
            fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("跳过损坏的词边界词典 %s：%s", path, exc)
            continue
        return segmenter, fingerprint
    return None, "off"


def _boundary_stat_key(
    candidates: Sequence[Path],
) -> Tuple[Tuple[str, int, int], ...]:
    """返回全部存在候选词典的 ``(resolved_path, st_mtime_ns, st_size)`` 元组作为 LRU 缓存键。"""
    entries: List[Tuple[str, int, int]] = []
    for path in _unique_existing_paths(candidates):
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append((str(path.resolve()), stat.st_mtime_ns, stat.st_size))
    return tuple(entries)


@lru_cache(maxsize=64)
def _get_compiled_scanner_cached(
    genre: str,
    rule_keys: Optional[Tuple[str, ...]],
    script_mode: str,
    include_style_warnings: bool,
    extra_dirs: Tuple[str, ...],
    extra_forbidden_terms: Tuple[str, ...],
    exempt_terms: Tuple[str, ...],
    root_str: str,
    boundary_stat: Tuple[Tuple[str, int, int], ...],
) -> CompiledScanner:
    """构建并缓存一个已编译扫描器（所有数据均按显式快照路径加载）。

    ``boundary_stat`` 仅用作 LRU 缓存键的一部分：同路径原地改写词边界词典时，
    其 ``(st_mtime_ns, st_size)`` 变化会让旧缓存自动失效，避免命中陈旧扫描器。
    """
    registry = _load_registry_cached(root_str, extra_dirs)
    plan = resolve_rules(
        registry,
        genre=genre,
        rule_keys=rule_keys,
        extra_forbidden_terms=extra_forbidden_terms,
        exempt_terms=exempt_terms,
    )

    script_maps: Optional[ScriptPurityMaps] = None
    if script_mode != "off":
        script_path = Path(root_str) / "common" / "script_purity.json"
        if not script_path.is_file():
            script_path = DEFAULT_SCRIPT_PURITY_PATH
        script_maps = _load_script_purity_maps_cached(str(script_path))

    segmenter, _boundary_fingerprint = load_segmenter_from_candidates(
        _boundary_candidates(root_str)
    )
    if segmenter is not None:
        boundary_kwargs: dict[str, Any] = {"segmenter": segmenter}
    else:
        # 隔离目录（如极简测试快照）缺词边界词典时安全降级，绝不隐式读取
        # ``cfl`` 的 ``site-packages/common/zh_boundary_dict.txt``。
        boundary_kwargs = {"zh_boundary_mode": "off"}

    return CompiledScanner.from_plan(
        plan,
        include_style_warnings=include_style_warnings,
        script_mode=script_mode,
        script_maps=script_maps,
        **boundary_kwargs,
    )


def _normalize_paths(value: Optional[Sequence[Union[str, Path]]]) -> Tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, (str, Path)):
        value = [value]
    return tuple(str(Path(item).expanduser().resolve()) for item in value)


def _normalize_terms(value: Optional[Sequence[str]]) -> Tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        value = [value]
    cleaned: List[str] = []
    for item in value:
        text = (item or "").strip()
        if text:
            cleaned.append(text)
    return tuple(cleaned)


def get_compiled_scanner(
    genre: str = "",
    *,
    rule_keys: Optional[Sequence[str]] = None,
    script_mode: str = "zh-Hans",
    include_style_warnings: bool = True,
    extra_dirs: Sequence[Union[str, Path]] = (),
    extra_forbidden_terms: Sequence[str] = (),
    exempt_terms: Sequence[str] = (),
    root_dir: Optional[Union[str, Path]] = None,
) -> CompiledScanner:
    """返回按本地词库快照编译的扫描器（同参调用命中 LRU 缓存）。

    未匹配到任何规则的 ``genre``（如 ``""`` 或未知题材）不会抛异常，
    此时 ``applied_rules`` 为空元组 ``()``。
    """
    root = Path(root_dir) if root_dir is not None else DEFAULT_LEXICON_ROOT
    root_path = root.expanduser().resolve()
    if not root_path.is_dir():
        raise FileNotFoundError(f"词库根目录不存在或不是目录：{root_path}")

    normalized_extra_dirs = _normalize_paths(extra_dirs)
    for extra_str in normalized_extra_dirs:
        extra_path = Path(extra_str)
        if not extra_path.is_dir():
            raise FileNotFoundError(f"附加词库目录不存在或不是目录：{extra_path}")

    return _get_compiled_scanner_cached(
        (genre or "").strip(),
        None if rule_keys is None else _normalize_terms(rule_keys),
        script_mode,
        bool(include_style_warnings),
        normalized_extra_dirs,
        _normalize_terms(extra_forbidden_terms),
        _normalize_terms(exempt_terms),
        str(root_path),
        _boundary_stat_key(_boundary_candidates(root_path)),
    )


# 便于单测核验缓存命中/清理
get_compiled_scanner.cache_info = _get_compiled_scanner_cached.cache_info  # type: ignore[attr-defined]
get_compiled_scanner.cache_clear = _get_compiled_scanner_cached.cache_clear  # type: ignore[attr-defined]


def scan_chapter_with_cfl(
    text: str,
    *,
    label: str = "",
    genre: str = "",
    rule_keys: Optional[Sequence[str]] = None,
    script_mode: str = "zh-Hans",
    include_style_warnings: bool = True,
    extra_dirs: Sequence[Union[str, Path]] = (),
    extra_forbidden_terms: Sequence[str] = (),
    exempt_terms: Sequence[str] = (),
    root_dir: Optional[Union[str, Path]] = None,
    scanner: Optional[CompiledScanner] = None,
) -> ScanReport:
    """用 cfl 词库快照对单章文本执行只读扫描。"""
    active_scanner = scanner
    if active_scanner is None:
        active_scanner = get_compiled_scanner(
            genre=genre,
            rule_keys=rule_keys,
            script_mode=script_mode,
            include_style_warnings=include_style_warnings,
            extra_dirs=extra_dirs,
            extra_forbidden_terms=extra_forbidden_terms,
            exempt_terms=exempt_terms,
            root_dir=root_dir,
        )
    return active_scanner.scan_text(text or "", label=label)


def format_scan_report(
    reports: Union[ScanReport, Sequence[ScanReport]],
) -> str:
    """将 cfl 扫描结果格式化为便于人工复核的中文只读报告。"""
    if isinstance(reports, ScanReport):
        items: List[ScanReport] = [reports]
    else:
        items = list(reports)

    total_hard = sum(len(item.hits) for item in items)
    total_script = sum(len(item.script_hits) for item in items)
    total_warnings = sum(len(item.warnings) for item in items)

    lines = [
        f"词库扫描完成：共 {len(items)} 篇，硬禁词 {total_hard} 处，"
        f"简繁混写 {total_script} 处，风格预警 {total_warnings} 处。"
    ]
    for report in items:
        lines.append("")
        lines.append(
            f"[{report.label or '未命名'}]"
            f"（genre={report.genre or '未指定'}，script_mode={report.script_mode}）"
        )
        rules = "、".join(report.applied_rules) if report.applied_rules else "无"
        lines.append(f"  生效规则：{rules}")

        if report.hits:
            lines.append(f"  硬禁词（{len(report.hits)} 处）：")
            for hit in report.hits:
                note = f"；建议：{hit.note}" if hit.note else ""
                lines.append(
                    f"    - 「{hit.term}」@{hit.start}"
                    f"（{hit.category or '未分类'}）{note}"
                )

        if report.script_hits:
            lines.append(f"  简繁混写（{len(report.script_hits)} 处）：")
            for hit in report.script_hits:
                lines.append(
                    f"    - {hit.char} -> {hit.suggested} @ {hit.index}"
                    f"（上下文：{hit.context}）"
                )

        if report.warnings:
            lines.append(
                f"  风格预警（{len(report.warnings)} 处，仅供参考，严禁机械删除）："
            )
            for hit in report.warnings:
                note = f"；建议：{hit.note}" if hit.note else ""
                lines.append(
                    f"    - 「{hit.term}」@{hit.start}"
                    f"（{hit.category or '未分类'}）{note}"
                )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 本地 CLI 入口：python -m app.services.constraint_checker <target>
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="constraint_checker",
        description="基于本地 cfl 词库快照的只读章节约束体检（退出码 0/1/2）。",
    )
    parser.add_argument("target", type=Path, help="待扫描的文件或目录")
    parser.add_argument("--genre", default="", help="题材名称（用于匹配禁词规则）")
    parser.add_argument(
        "--rule",
        action="append",
        default=None,
        dest="rules",
        help="显式指定规则键（可重复，优先于 --genre 自动匹配）",
    )
    parser.add_argument(
        "--script-mode",
        choices=_VALID_SCRIPT_MODES,
        default="zh-Hans",
        help="简繁纯度校验模式",
    )
    parser.add_argument(
        "--extra-dir",
        action="append",
        default=[],
        dest="extra_dirs",
        help="附加词库快照目录（可重复）",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_LEXICON_ROOT,
        help="词库快照根目录（默认使用内置快照）",
    )
    parser.add_argument("--pattern", default="*.txt", help="目录扫描的 glob 模式")
    parser.add_argument(
        "--no-style-warnings",
        action="store_true",
        help="关闭风格预警通道",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 输出结果",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.rules is not None and any(
        not (rule or "").strip() for rule in args.rules
    ):
        print("错误：--rule 不能为空字符串。", file=sys.stderr)
        return 2

    root = args.root
    if not root.exists():
        print(f"错误：词库根目录不存在：{root}", file=sys.stderr)
        return 2

    for extra in args.extra_dirs:
        extra_path = Path(extra)
        if not extra_path.exists():
            print(f"错误：附加词库目录不存在：{extra_path}", file=sys.stderr)
            return 2

    target = args.target
    if not target.exists():
        print(f"错误：目标路径不存在：{target}", file=sys.stderr)
        return 2

    try:
        scanner = get_compiled_scanner(
            genre=args.genre,
            rule_keys=args.rules,
            script_mode=args.script_mode,
            include_style_warnings=not args.no_style_warnings,
            extra_dirs=args.extra_dirs,
            root_dir=root,
        )
    except (ValueError, OSError, json.JSONDecodeError, re.error) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if (args.genre.strip() or args.rules) and not scanner.applied_rules:
        print(
            f"错误：题材「{args.genre}」或规则 {args.rules} 未匹配到任何规则；"
            "请检查 --genre，或改用 --rule 显式指定有效规则键。",
            file=sys.stderr,
        )
        return 2

    try:
        if target.is_dir():
            reports = scanner.scan_directory(target, pattern=args.pattern)
        else:
            content = target.read_text(encoding="utf-8")
            reports = [scanner.scan_text(content, label=target.name)]
    except UnicodeDecodeError as exc:
        print(f"错误：文件不是有效的 UTF-8 编码：{target}（{exc}）", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"错误：读取目标失败：{exc}", file=sys.stderr)
        return 2

    has_hard_issues = any(report.has_hard_issues for report in reports)

    if args.as_json:
        payload = {
            "genre": args.genre,
            "script_mode": args.script_mode,
            "applied_rules": list(scanner.applied_rules),
            "has_hard_issues": has_hard_issues,
            "report_count": len(reports),
            "reports": [report.to_dict() for report in reports],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_scan_report(reports))

    return 1 if has_hard_issues else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
