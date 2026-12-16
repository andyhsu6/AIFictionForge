"""共享章头与论坛发帖分隔行检测纯函数（零 LLM / 零副作用）。

前后端镜像单一契约（PR 2 / PR 3）：
- 标准 / 井号章头（``hash_or_standard``）
- 论坛发帖分隔行 + 紧跟短标题（``forum_separator_heading``）或纯分隔行（``forum_separator_only``）
- 独立短行序号标题（``numbered_short``）

所有字符偏移基于 ``text.splitlines(keepends=True)`` 累计，完整保留
``\\r\\n`` / ``\\n`` 长度，禁止手写 ``split("\\n")`` 累加 ``+1``。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

HeadingKind = Literal[
    "hash_or_standard",
    "forum_separator_heading",
    "numbered_short",
    "forum_separator_only",
]


@dataclass(frozen=True)
class DetectedHeadingBlock:
    kind: HeadingKind
    block_start: int          # 字符偏移：章头块起点（含前置发帖分隔/元数据行）
    block_end: int            # 字符偏移：章头块终点（标题行或分隔行末尾）
    body_start: int           # 字符偏移：跳过紧随空行后的正文起点（<= len(text)）
    block_start_line: int     # 0-based 行号（基于 text.splitlines()）
    title_line: int           # 标题行 0-based 行号（forum_separator_only 时等于 block_start_line）
    body_start_line: int      # 跳过紧随空行后的正文 0-based 行号（<= len(lines)）
    raw_heading: str          # 原始标题行 strip 文本（forum_separator_only 时为 ""）
    cleaned_title: str        # 去前缀后建议标题（forum_separator_only 时为 ""）
    is_leading_header: bool   # 是否位于文本首个非空行处（第 0 份章首残留）


#: 标准章头（第X章 / Chapter N），允许 0-6 个井号前缀。
STANDARD_HEADING_PATTERNS = (
    re.compile(r"^#{0,6}\s*第\s*[0-9一二三四五六七八九十百千万零〇两]+\s*[章节回卷集部篇].*$"),
    re.compile(r"^#{0,6}\s*(?:chapter|chap\.)\s*\d+.*$", re.IGNORECASE),
)

QUOTE_CHARS = "「」『』“”"
SENTENCE_END_CHARS = "。！？；"
NUMBERED_END_PUNCTUATION = "，。！？；：,.!?;:"

FORUM_SEPARATOR_RE = re.compile(r"发表于\s*[:：]")
FORUM_META_RE = re.compile(r"^(?:作者|字数|更新时间|浏览|回复)\s*[:：]")

#: 量词 / 日期单位排除集（与 ``strip_chapter_heading_prefix`` 共用）。
QUANTIFIER_UNIT_RE = re.compile(
    r"^(?:分钟|小时|秒|天|日|月|年|岁|厘米|公里|米|斤|两|克|元|块|万|亿|千|百|次|遍|个|人|名|句|字|倍|成|分|号|楼|层|页|步|招)"
)

DECIMAL_PREFIX_RE = re.compile(r"^\d{1,4}\.\d+")
NUMBERED_SEP_RE = re.compile(r"^\d{1,4}\s*[\.、．]\s*(\S.{0,19})$")
NUMBERED_SPACE_RE = re.compile(r"^\d{1,4}\s+(\S.{0,19})$")
NUMBERED_BARE_RE = re.compile(r"^\d{1,4}(\S{1,20})$")
NUMBERED_NEIGHBOR_RE = re.compile(r"^(\d{1,4})(?:[\.、．\s]|[^\d])")

_PREFIX_CHAPTER_RE = re.compile(
    r"^第\s*[0-9零一二三四五六七八九十百千万两〇]+\s*[章节回卷集部篇]\s*[-—:：、.．）)】\]]*\s*"
)
_PREFIX_EN_CHAPTER_RE = re.compile(
    r"^(?:chapter|chap\.)\s*\d+\s*[-—:：、.．\s]*", re.IGNORECASE
)
_PREFIX_NUMBER_SEP_RE = re.compile(r"^\d{1,4}\s*[\.、．:：\-]\s*")
_PREFIX_NUMBER_SPACE_RE = re.compile(r"^\d{1,4}\s+")


def is_forum_separator_line(line: str) -> bool:
    """是否为论坛导出留下的「发表于：...」分隔行。"""
    return bool(FORUM_SEPARATOR_RE.search((line or "").strip()))


def is_forum_meta_line(line: str) -> bool:
    """是否为紧邻发帖分隔行的元信息行（作者/字数/更新时间/浏览/回复）。"""
    return bool(FORUM_META_RE.match((line or "").strip()))


def _is_standard_heading(stripped: str) -> bool:
    if not stripped or len(stripped) > 60:
        return False
    if any(ch in stripped for ch in QUOTE_CHARS):
        return False
    if stripped[-1] in SENTENCE_END_CHARS:
        return False
    return any(pattern.match(stripped) for pattern in STANDARD_HEADING_PATTERNS)


def strip_chapter_heading_prefix(title: str, *, allow_bare_number: bool = False) -> str:
    """去除章节标题前缀并返回建议标题。

    步骤：剥井号 → 剥「第X章 / Chapter N」→ 剥带分隔符序号或空格序号 →
    （可选，仅 ``allow_bare_number=True``）剥裸序号；全剥空时回退 ``after_hash``。
    """
    normalized = (title or "").strip()
    if not normalized:
        return ""

    after_hash = re.sub(r"^#{1,6}\s*", "", normalized)
    stripped = after_hash
    matched = False

    chapter_match = _PREFIX_CHAPTER_RE.match(after_hash) or _PREFIX_EN_CHAPTER_RE.match(
        after_hash
    )
    if chapter_match:
        stripped = after_hash[chapter_match.end():]
        matched = True
    else:
        is_decimal = bool(DECIMAL_PREFIX_RE.match(after_hash))
        if not is_decimal:
            num_match = _PREFIX_NUMBER_SEP_RE.match(after_hash) or _PREFIX_NUMBER_SPACE_RE.match(
                after_hash
            )
            if num_match:
                stripped = after_hash[num_match.end():]
                matched = True
        if not matched and allow_bare_number and not is_decimal:
            bare_match = re.match(r"^(\d{1,4})(.*)$", after_hash)
            if bare_match:
                suffix = bare_match.group(2)
                if suffix and not QUANTIFIER_UNIT_RE.match(suffix):
                    stripped = suffix
                    matched = True

    result = stripped.strip()
    if matched and result:
        return result
    return result or after_hash


def _is_symbolic_numeric(body: str) -> bool:
    """标题部分是否仅由数字、小数点、符号、日期/金额单位组成。"""
    remainder = re.sub(r"[\d\s]", "", body)
    remainder = re.sub(r"[\.\,\%\-\+\/：:％￥\$¥~…—·]", "", remainder)
    remainder = re.sub(
        r"(?:分钟|小时|秒|天|日|月|年|岁|厘米|公里|米|斤|两|克|元|块|万|亿|千|百|次|遍|个|人|名|句|字|倍|成|分|号|楼|层|页|步|招|角|％)",
        "",
        remainder,
    )
    return remainder == ""


def _forum_block_range(
    lines: list[str], nonempty: list[int], positions: dict[int, int], sep_idx: int
) -> tuple[int, int]:
    """返回分隔行及其紧邻元信息行的行号区间 [start, end]。"""
    pos = positions[sep_idx]
    start = sep_idx
    end = sep_idx

    count = 0
    q = pos - 1
    while q >= 0 and count < 3 and is_forum_meta_line(lines[nonempty[q]]):
        start = nonempty[q]
        count += 1
        q -= 1

    count = 0
    q = pos + 1
    while q < len(nonempty) and count < 2 and is_forum_meta_line(lines[nonempty[q]]):
        end = nonempty[q]
        count += 1
        q += 1

    return start, end


def _nonempty_line_context(text: str) -> tuple[list[str], list[int], dict[int, int]]:
    lines = text.splitlines()
    nonempty = [idx for idx, line in enumerate(lines) if line.strip()]
    positions = {idx: pos for pos, idx in enumerate(nonempty)}
    return lines, nonempty, positions


def detect_forum_noise_lines(text: str) -> list[int]:
    """返回命中发帖分隔行及其紧邻连续元信息行的 0-based 行号（有序去重）。"""
    lines, nonempty, positions = _nonempty_line_context(text)
    noise: set[int] = set()
    for idx in nonempty:
        stripped = lines[idx].strip()
        if not is_forum_separator_line(stripped):
            continue
        start, end = _forum_block_range(lines, nonempty, positions, idx)
        for line_idx in range(start, end + 1):
            raw = lines[line_idx].strip()
            if not raw:
                continue
            if is_forum_separator_line(raw) or is_forum_meta_line(raw):
                noise.add(line_idx)
    return sorted(noise)


def strip_edge_forum_noise(text: str) -> str:
    """剥离文本首部与尾部连续的发帖噪声行及伴随空行，不触碰中间正文。"""
    if not text:
        return ""
    lines = text.splitlines()
    noise = set(detect_forum_noise_lines(text))

    start = 0
    while start < len(lines) and (not lines[start].strip() or start in noise):
        start += 1
    end = len(lines)
    while end > start and (not lines[end - 1].strip() or (end - 1) in noise):
        end -= 1
    return "\n".join(lines[start:end]).strip()


def _bare_number_boundary_ok(
    lines: list[str], idx: int, follows_forum: bool
) -> bool:
    prev_blank = idx == 0 or not lines[idx - 1].strip()
    next_blank = idx == len(lines) - 1 or not lines[idx + 1].strip()
    if prev_blank and next_blank:
        return True
    return follows_forum


def _in_numbered_list_guard(
    stripped: str,
    idx: int,
    lines: list[str],
    nonempty: list[int],
    positions: dict[int, int],
) -> bool:
    """连续编号列表（带正文间距守卫）：满足条件则作为正文编号列表排除。"""
    lead = re.match(r"^(\d{1,4})", stripped)
    if not lead:
        return False
    current_number = int(lead.group(1))
    current_pos = positions[idx]

    for offset in (-3, -2, -1, 1, 2, 3):
        other_pos = current_pos + offset
        if other_pos < 0 or other_pos >= len(nonempty):
            continue
        other_idx = nonempty[other_pos]
        other = lines[other_idx].strip()
        neighbor = NUMBERED_NEIGHBOR_RE.match(other)
        if not neighbor:
            continue
        other_number = int(neighbor.group(1))
        if abs(other_number - current_number) != 1:
            continue

        lo, hi = sorted((current_pos, other_pos))
        total_chars = 0
        has_long_line = False
        for middle_pos in range(lo + 1, hi):
            middle = lines[nonempty[middle_pos]].strip()
            if len(middle) >= 80:
                has_long_line = True
                break
            total_chars += len(re.sub(r"\s+", "", middle))
        if not has_long_line and total_chars < 150:
            return True
    return False


def _match_numbered_short(
    stripped: str,
    idx: int,
    lines: list[str],
    nonempty: list[int],
    positions: dict[int, int],
    follows_forum: bool,
) -> str | None:
    if not stripped:
        return None
    if any(ch in stripped for ch in QUOTE_CHARS):
        return None
    if stripped[-1] in NUMBERED_END_PUNCTUATION:
        return None
    if DECIMAL_PREFIX_RE.match(stripped):
        return None

    body: str | None = None
    sep_match = NUMBERED_SEP_RE.match(stripped) or NUMBERED_SPACE_RE.match(stripped)
    if sep_match:
        body = sep_match.group(1)
    else:
        bare_match = NUMBERED_BARE_RE.match(stripped)
        if bare_match:
            if _bare_number_boundary_ok(lines, idx, follows_forum):
                body = bare_match.group(1)

    if not body:
        return None
    if body[0].isdigit() or body[0] in ".．":
        return None
    if QUANTIFIER_UNIT_RE.match(body):
        return None
    if _is_symbolic_numeric(body):
        return None
    if _in_numbered_list_guard(stripped, idx, lines, nonempty, positions):
        return None
    return body


def _next_body_line(lines: list[str], after_line: int) -> int:
    idx = after_line + 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return idx


def detect_heading_blocks(
    text: str,
    *,
    min_chars_before_split: int = 200,
    include_separator_only: bool = True,
) -> list[DetectedHeadingBlock]:
    """检测文本中的章头与发帖分隔行块（按字符偏移给出精确切分位置）。"""
    if not text:
        return []

    keep_lines = text.splitlines(keepends=True)
    lines = text.splitlines()
    line_starts: list[int] = []
    cursor = 0
    for raw in keep_lines:
        line_starts.append(cursor)
        cursor += len(raw)

    def content_end(line_idx: int) -> int:
        return line_starts[line_idx] + len(lines[line_idx])

    nonempty = [idx for idx, line in enumerate(lines) if line.strip()]
    positions = {idx: pos for pos, idx in enumerate(nonempty)}
    consumed_lines: set[int] = set()
    forum_touched_lines: set[int] = set()

    # 候选块（forum / standard / numbered），后续按行号排序后统一处理门槛。
    pending: list[dict] = []

    # 1) 论坛发帖分隔块（先消费其紧邻元信息行与候选标题行）。
    for sep_idx in nonempty:
        if sep_idx in consumed_lines:
            continue
        if not is_forum_separator_line(lines[sep_idx]):
            continue
        block_start_line, sep_end_line = _forum_block_range(
            lines, nonempty, positions, sep_idx
        )
        for line_idx in range(block_start_line, sep_end_line + 1):
            consumed_lines.add(line_idx)
            forum_touched_lines.add(line_idx)

        candidate_idx: int | None = None
        next_idx = sep_end_line + 1
        blanks = 0
        while next_idx < len(lines) and not lines[next_idx].strip():
            blanks += 1
            next_idx += 1
        if next_idx < len(lines) and blanks <= 2:
            candidate = lines[next_idx].strip()
            if (
                1 <= len(candidate) <= 40
                and not any(ch in candidate for ch in QUOTE_CHARS)
                and candidate[-1] not in SENTENCE_END_CHARS
                and not is_forum_separator_line(candidate)
                and not is_forum_meta_line(candidate)
            ):
                candidate_idx = next_idx

        if candidate_idx is not None:
            consumed_lines.add(candidate_idx)
            forum_touched_lines.add(candidate_idx)
            raw_heading = lines[candidate_idx].strip()
            kind: HeadingKind = "forum_separator_heading"
            title_line = candidate_idx
            folded_title = strip_chapter_heading_prefix(
                raw_heading, allow_bare_number=True
            )
            block_end_line = candidate_idx
        else:
            kind = "forum_separator_only"
            raw_heading = ""
            title_line = block_start_line
            folded_title = ""
            block_end_line = sep_end_line

        body_start_line = _next_body_line(lines, block_end_line)
        pending.append(
            {
                "kind": kind,
                "block_start_line": block_start_line,
                "title_line": title_line,
                "body_start_line": body_start_line,
                "block_start": line_starts[block_start_line],
                "block_end": content_end(block_end_line),
                "body_start": (
                    line_starts[body_start_line]
                    if body_start_line < len(lines)
                    else len(text)
                ),
                "raw_heading": raw_heading,
                "cleaned_title": folded_title,
            }
        )

    # 2) 标准 / 井号章头（跳过已被论坛块消费的标题行）。
    for idx in nonempty:
        if idx in consumed_lines:
            continue
        stripped = lines[idx].strip()
        if not _is_standard_heading(stripped):
            continue
        consumed_lines.add(idx)
        body_start_line = _next_body_line(lines, idx)
        pending.append(
            {
                "kind": "hash_or_standard",
                "block_start_line": idx,
                "title_line": idx,
                "body_start_line": body_start_line,
                "block_start": line_starts[idx],
                "block_end": content_end(idx),
                "body_start": (
                    line_starts[body_start_line]
                    if body_start_line < len(lines)
                    else len(text)
                ),
                "raw_heading": stripped,
                "cleaned_title": strip_chapter_heading_prefix(stripped),
            }
        )

    # 3) 独立短行序号标题（仅处理前两类未消费的行）。
    noise_lines = set(detect_forum_noise_lines(text))
    for idx in nonempty:
        if idx in consumed_lines:
            continue
        stripped = lines[idx].strip()
        follows_forum = False
        pos = positions[idx]
        if pos > 0:
            prev_idx = nonempty[pos - 1]
            if prev_idx in noise_lines or prev_idx in forum_touched_lines:
                follows_forum = True
        body = _match_numbered_short(
            stripped, idx, lines, nonempty, positions, follows_forum
        )
        if body is None:
            continue
        consumed_lines.add(idx)
        body_start_line = _next_body_line(lines, idx)
        pending.append(
            {
                "kind": "numbered_short",
                "block_start_line": idx,
                "title_line": idx,
                "body_start_line": body_start_line,
                "block_start": line_starts[idx],
                "block_end": content_end(idx),
                "body_start": (
                    line_starts[body_start_line]
                    if body_start_line < len(lines)
                    else len(text)
                ),
                "raw_heading": stripped,
                "cleaned_title": strip_chapter_heading_prefix(
                    stripped, allow_bare_number=True
                ),
            }
        )

    pending.sort(key=lambda item: item["block_start_line"])

    results: list[DetectedHeadingBlock] = []
    last_accepted_body_start: int | None = None
    for item in pending:
        block_start = item["block_start"]
        is_leading = len(re.sub(r"\s+", "", text[:block_start])) == 0
        block = DetectedHeadingBlock(
            kind=item["kind"],
            block_start=block_start,
            block_end=item["block_end"],
            body_start=item["body_start"],
            block_start_line=item["block_start_line"],
            title_line=item["title_line"],
            body_start_line=item["body_start_line"],
            raw_heading=item["raw_heading"],
            cleaned_title=item["cleaned_title"],
            is_leading_header=is_leading,
        )

        if block.kind == "forum_separator_only":
            if include_separator_only:
                results.append(block)
            continue

        if block.is_leading_header:
            results.append(block)
            last_accepted_body_start = block.body_start
            continue

        reference_start = last_accepted_body_start if last_accepted_body_start is not None else 0
        prior_chars = len(re.sub(r"\s+", "", text[reference_start:block.block_start]))
        if min_chars_before_split > 0 and prior_chars < min_chars_before_split:
            continue
        results.append(block)
        last_accepted_body_start = block.body_start

    return results


@dataclass(frozen=True)
class DuplicateParagraphStats:
    """单章内重复长段落统计结果（拆书预览与作品体检共用）。"""

    duplicate_count: int
    total_long_paragraphs: int
    ratio_pct: int
    samples: tuple[str, ...]


def _is_pure_separator_paragraph(paragraph: str) -> bool:
    return bool(re.fullmatch(r"[\s\-_=—－*~·\.…．。]+", paragraph or ""))


def detect_duplicate_paragraphs(
    content: str,
    *,
    min_norm_chars: int = 40,
) -> DuplicateParagraphStats:
    """检测单章内归一化长度 >= min_norm_chars 的重复段落，跳过纯分隔线。"""
    seen_norms: set[str] = set()
    total_long = 0
    duplicate_count = 0
    samples: list[str] = []

    for paragraph in (part.strip() for part in re.split(r"\n+", content or "")):
        if not paragraph or _is_pure_separator_paragraph(paragraph):
            continue
        norm = re.sub(r"\s+", "", paragraph)
        if len(norm) < min_norm_chars:
            continue
        total_long += 1
        if norm in seen_norms:
            duplicate_count += 1
            samples.append(paragraph[:20] + "…")
        else:
            seen_norms.add(norm)

    ratio_pct = round(duplicate_count * 100 / total_long) if total_long > 0 else 0
    return DuplicateParagraphStats(
        duplicate_count=duplicate_count,
        total_long_paragraphs=total_long,
        ratio_pct=ratio_pct,
        samples=tuple(samples),
    )
