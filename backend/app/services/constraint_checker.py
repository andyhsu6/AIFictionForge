"""独立只读章节约束体检模块（零迁移、无副作用，供人工/AI 草稿与已落库章节复用）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple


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
