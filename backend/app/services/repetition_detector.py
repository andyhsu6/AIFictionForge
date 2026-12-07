"""跨章 N-gram 复读检测器。

纯标准库实现，按自然段定位当前章节中与最近若干章重复的中文/英文片段。

设计要点：
- 文本掩码只做等长替换（专名 -> ``\\x00``），绝不改变字符串长度，
  因此段落偏移、字符区间、原文字符串切片三者始终严格对齐。
- 中文按 ``cjk_min_len`` 建立倒排索引，扫描时把同一连续 CJK 片段内
  相互重叠的命中区间合并成一条最长跨度，避免 16 字复读被拆成多条碎片。
- 英文按词元建立倒排索引，遇到 ``\\x00`` 或强分隔标点即拆分为独立子序列，
  合并重叠词区间后用原段切片作为 ``matched_text``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

__all__ = [
    "RepetitionHit",
    "split_paragraphs_with_offsets",
    "detect_cross_chapter_repetitions",
]

_PARAGRAPH_RE = re.compile(r"[^\r\n]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_EN_WORD_RE = re.compile(r"\b[a-zA-Z][a-zA-Z'-]*\b")
_EN_ALLOWED_GAP_RE = re.compile(r"^[ \t,'–—-]*$")

# 中性通用口语豁免集：短对话客套话不视为复读。
_COLLOQUIAL_EXEMPT = (
    "你这是什么意思",
    "这到底是怎么回事",
    "我不知道你在说什么",
    "到底发生了什么事",
    "你先冷静一下",
    "你在说什么",
    "我怎么会知道",
)

# 常见英文停用词：窗口内实词（非停用词）少于 2 个时跳过。
_EN_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "if", "then", "so", "of",
        "to", "in", "on", "at", "by", "for", "with", "about", "against",
        "between", "into", "through", "during", "before", "after", "above",
        "below", "from", "up", "down", "out", "off", "over", "under",
        "again", "further", "once", "here", "there", "when", "where", "why",
        "how", "all", "any", "both", "each", "few", "more", "most", "other",
        "some", "such", "no", "nor", "not", "only", "own", "same", "than",
        "too", "very", "just", "also", "as", "is", "am", "are", "was",
        "were", "be", "been", "being", "do", "does", "did", "doing", "have",
        "has", "had", "having", "will", "would", "shall", "should", "can",
        "could", "may", "might", "must", "i", "you", "he", "she", "it", "we",
        "they", "me", "him", "her", "us", "them", "my", "your", "his", "its",
        "our", "their", "this", "that", "these", "those", "what", "which",
        "who", "whom", "whose", "s", "t", "yes",
    }
)


@dataclass
class RepetitionHit:
    """一条复读命中。"""

    paragraph_index: int
    matched_text: str
    source_chapters: list[int]
    char_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "paragraph_index": self.paragraph_index,
            "matched_text": self.matched_text,
            "source_chapters": list(self.source_chapters),
            "char_count": self.char_count,
        }


def split_paragraphs_with_offsets(text: str) -> list[tuple[int, int, int, str]]:
    """按 ``\\r`` / ``\\n`` 切分自然段，返回精确偏移。

    返回 ``(paragraph_index, start_offset, end_offset, paragraph_text)``，
    并保证 ``text[start_offset:end_offset] == paragraph_text``。
    纯空白行跳过且不参与编号；空串或纯空白文本返回 ``[]``。
    """

    if not text or not text.strip():
        return []

    paragraphs: list[tuple[int, int, int, str]] = []
    paragraph_index = 0
    for match in _PARAGRAPH_RE.finditer(text):
        paragraph_text = match.group()
        if not paragraph_text.strip():
            continue
        paragraphs.append(
            (paragraph_index, match.start(), match.end(), paragraph_text)
        )
        paragraph_index += 1
    return paragraphs


def _select_recent_chapters(
    recent_chapters: Sequence[dict[str, Any]], max_recent_chapters: int
) -> list[tuple[int, str]]:
    selected: list[tuple[int, str]] = []
    for item in recent_chapters:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        try:
            chapter_number = int(item.get("chapter_number", 0))
        except (TypeError, ValueError):
            continue
        selected.append((chapter_number, content))

    if max_recent_chapters <= 0:
        return []
    if len(selected) > max_recent_chapters:
        selected.sort(key=lambda pair: pair[0], reverse=True)
        selected = selected[:max_recent_chapters]
    return selected


def _build_exempt_patterns(exempt_terms: Iterable[str]) -> list[re.Pattern[str]]:
    terms: list[str] = []
    seen: set[str] = set()
    for term in exempt_terms:
        if not isinstance(term, str):
            continue
        if "\r" in term or "\n" in term:
            continue
        term = term.strip()
        if not term or term in seen:
            continue
        seen.add(term)
        terms.append(term)

    terms.sort(key=len, reverse=True)

    cjk_terms = [term for term in terms if not term.isascii()]
    ascii_terms = [term for term in terms if term.isascii()]

    patterns: list[re.Pattern[str]] = []
    if cjk_terms:
        patterns.append(re.compile("|".join(re.escape(term) for term in cjk_terms)))
    if ascii_terms:
        ascii_alternation = "|".join(re.escape(term) for term in ascii_terms)
        patterns.append(
            re.compile(
                r"(?<![A-Za-z0-9])(?:" + ascii_alternation + r")(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
        )
    return patterns


def _mask_text(text: str, patterns: Sequence[re.Pattern[str]]) -> str:
    for pattern in patterns:
        text = pattern.sub(lambda match: "\x00" * len(match.group()), text)
    return text


def _content_word_count(words: Sequence[str]) -> int:
    return sum(1 for word in words if word.lower() not in _EN_STOPWORDS)


def _english_sequences(
    text: str,
) -> list[list[tuple[str, int, int]]]:
    """返回仅由水平空白与轻连接符连接的英文词元子序列。"""

    sequences: list[list[tuple[str, int, int]]] = []
    current: list[tuple[str, int, int]] = []
    previous_end = 0

    for match in _EN_WORD_RE.finditer(text):
        gap = text[previous_end : match.start()]
        if current and not _EN_ALLOWED_GAP_RE.match(gap):
            sequences.append(current)
            current = []
        current.append((match.group(), match.start(), match.end()))
        previous_end = match.end()

    if current:
        sequences.append(current)
    return sequences


def _filter_redundant_intervals(
    intervals: list[tuple[int, int, set[int]]],
) -> list[tuple[int, int, set[int]]]:
    if len(intervals) <= 1:
        return intervals

    ordered = sorted(
        intervals,
        key=lambda item: (item[0], -item[1], -len(item[2])),
    )
    kept: list[tuple[int, int, set[int]]] = []
    active_kept: list[int] = []

    for start, end, chapter_ids in ordered:
        active_kept = [idx for idx in active_kept if kept[idx][1] > start]
        if any(
            kept[idx][0] <= start
            and end <= kept[idx][1]
            and chapter_ids <= kept[idx][2]
            for idx in active_kept
        ):
            continue
        active_kept.append(len(kept))
        kept.append((start, end, chapter_ids))
    return kept


def _merge_intervals(
    intervals: list[tuple[int, int, set[int]]],
    contains_span: Callable[[int, int, int], bool],
) -> list[tuple[int, int, set[int]]]:
    """合并重叠区间，仅当存在单章逐字包含完整跨度时才合并。"""

    if not intervals:
        return []

    intervals.sort(key=lambda item: (item[0], -item[1]))
    merged: list[tuple[int, int, set[int]]] = []
    active_indices: list[int] = []

    for start, end, chapter_ids in intervals:
        active_indices = [
            idx for idx in active_indices if merged[idx][1] > start
        ]
        target_index: int | None = None
        target_span: tuple[int, int, set[int]] | None = None

        for pass_shared_only in (True, False):
            for idx in reversed(active_indices):
                prev_start, prev_end, prev_ids = merged[idx]
                if end <= prev_start:
                    continue
                if pass_shared_only and not (prev_ids & chapter_ids):
                    continue
                cand_start = min(prev_start, start)
                cand_end = max(prev_end, end)
                valid_ids = {
                    cid
                    for cid in (prev_ids | chapter_ids)
                    if contains_span(cid, cand_start, cand_end)
                }
                if valid_ids:
                    target_index = idx
                    target_span = (cand_start, cand_end, valid_ids)
                    break
            if target_index is not None:
                break

        if target_index is not None and target_span is not None:
            merged[target_index] = target_span
        else:
            active_indices.append(len(merged))
            merged.append((start, end, set(chapter_ids)))

    return _filter_redundant_intervals(merged)


def _detect_cjk(
    paragraphs: list[tuple[int, int, int, str]],
    masked_paragraphs: list[str],
    recent: list[tuple[int, str, str]],
    *,
    cjk_min_len: int,
    cjk_max_len: int,
) -> list[RepetitionHit]:
    if cjk_min_len <= 0:
        return []

    index: dict[str, int] = {}
    multi_occ_grams: set[str] = set()
    for recent_index, (_number, _original, masked) in enumerate(recent):
        bit = 1 << recent_index
        for run_match in _CJK_RUN_RE.finditer(masked):
            run = run_match.group()
            for offset in range(len(run) - cjk_min_len + 1):
                gram = run[offset : offset + cjk_min_len]
                prev_mask = index.get(gram, 0)
                if prev_mask & bit:
                    multi_occ_grams.add(gram)
                index[gram] = prev_mask | bit

    if not index:
        return []

    hits: list[RepetitionHit] = []
    for (paragraph_index, _start, _end, paragraph_text), masked_paragraph in zip(
        paragraphs, masked_paragraphs
    ):
        for run_match in _CJK_RUN_RE.finditer(masked_paragraph):
            run = run_match.group()
            run_start = run_match.start()
            intervals: list[tuple[int, int, set[int]]] = []
            covered_end: dict[int, int] = {}
            covered_diag_end: dict[tuple[int, int], int] = {}
            run_len = len(run)

            for offset in range(run_len - cjk_min_len + 1):
                gram = run[offset : offset + cjk_min_len]
                mask = index.get(gram)
                if not mask:
                    continue

                base_end = offset + cjk_min_len
                is_multi = gram in multi_occ_grams
                remaining = mask
                while remaining:
                    lowbit = remaining & -remaining
                    cid = lowbit.bit_length() - 1
                    remaining ^= lowbit
                    if not is_multi and covered_end.get(cid, -1) >= base_end:
                        continue
                    recent_text = recent[cid][2]
                    recent_len = len(recent_text)
                    best_end = -1
                    pos = recent_text.find(gram)
                    while pos != -1:
                        diag_key = (cid, pos - offset)
                        if covered_diag_end.get(diag_key, -1) >= base_end:
                            pos = recent_text.find(gram, pos + 1)
                            continue
                        cur_run = base_end
                        cur_rec = pos + cjk_min_len
                        while (
                            cur_run < run_len
                            and cur_rec < recent_len
                            and run[cur_run] == recent_text[cur_rec]
                        ):
                            cur_run += 1
                            cur_rec += 1
                        covered_diag_end[diag_key] = cur_run
                        if cur_run > best_end:
                            best_end = cur_run
                            if best_end == run_len:
                                break
                        pos = recent_text.find(gram, pos + 1)
                    if best_end > 0:
                        if best_end > covered_end.get(cid, -1):
                            covered_end[cid] = best_end
                        intervals.append((offset, best_end, {cid}))

            for start, end, chapter_ids in _merge_intervals(
                intervals,
                lambda cid, s, e, _run=run: _run[s:e] in recent[cid][2],
            ):
                matched_text = paragraph_text[run_start + start : run_start + end]
                if matched_text in _COLLOQUIAL_EXEMPT:
                    continue
                hits.append(
                    RepetitionHit(
                        paragraph_index=paragraph_index,
                        matched_text=matched_text,
                        source_chapters=sorted(
                            {recent[chapter_id][0] for chapter_id in chapter_ids}
                        ),
                        char_count=end - start,
                    )
                )
    return hits


def _detect_english(
    paragraphs: list[tuple[int, int, int, str]],
    masked_paragraphs: list[str],
    recent: list[tuple[int, str, str]],
    *,
    en_min_words: int,
    en_max_words: int,
) -> list[RepetitionHit]:
    if en_min_words <= 0:
        return []
    en_max_words = max(en_max_words, en_min_words)

    index: dict[tuple[str, ...], set[int]] = {}
    joined_texts: dict[int, str] = {}

    for recent_index, (_number, _original, masked) in enumerate(recent):
        sequences = _english_sequences(masked)
        joined_texts[recent_index] = (
            " "
            + " \x00 ".join(
                " ".join(word.lower() for word, _s, _e in sequence)
                for sequence in sequences
            )
            + " "
        )
        for sequence in sequences:
            words = [word.lower() for word, _s, _e in sequence]
            for offset in range(len(words) - en_min_words + 1):
                window = words[offset : offset + en_min_words]
                if _content_word_count(window) < 2:
                    continue
                key = tuple(window)
                bucket = index.get(key)
                if bucket is None:
                    index[key] = {recent_index}
                else:
                    bucket.add(recent_index)

    if not index:
        return []

    hits: list[RepetitionHit] = []
    for (paragraph_index, _start, _end, paragraph_text), masked_paragraph in zip(
        paragraphs, masked_paragraphs
    ):
        for sequence in _english_sequences(masked_paragraph):
            words = [word.lower() for word, _s, _e in sequence]
            intervals: list[tuple[int, int, set[int]]] = []

            for offset in range(len(words) - en_min_words + 1):
                window = words[offset : offset + en_min_words]
                if _content_word_count(window) < 2:
                    continue
                chapter_ids = index.get(tuple(window))
                if not chapter_ids:
                    continue

                end = offset + en_min_words
                limit = min(len(words), offset + en_max_words)
                active_ids = set(chapter_ids)
                while end < limit:
                    candidate = " " + " ".join(words[offset : end + 1]) + " "
                    next_ids = {
                        chapter_id
                        for chapter_id in active_ids
                        if candidate in joined_texts[chapter_id]
                    }
                    if next_ids:
                        end += 1
                        active_ids = next_ids
                    else:
                        break

                intervals.append((offset, end, active_ids))

            for start, end, chapter_ids in _merge_intervals(
                intervals,
                lambda cid, s, e, _words=words: (
                    " " + " ".join(_words[s:e]) + " "
                )
                in joined_texts[cid],
            ):
                first_char = sequence[start][1]
                last_char = sequence[end - 1][2]
                matched_text = paragraph_text[first_char:last_char]
                hits.append(
                    RepetitionHit(
                        paragraph_index=paragraph_index,
                        matched_text=matched_text,
                        source_chapters=sorted(
                            {recent[chapter_id][0] for chapter_id in chapter_ids}
                        ),
                        char_count=last_char - first_char,
                    )
                )
    return hits


def detect_cross_chapter_repetitions(
    current_text: str,
    recent_chapters: Sequence[dict[str, Any]],
    *,
    exempt_terms: Iterable[str] = (),
    cjk_min_len: int = 8,
    cjk_max_len: int = 12,
    en_min_words: int = 5,
    en_max_words: int = 8,
    max_recent_chapters: int = 10,
) -> list[RepetitionHit]:
    """检测当前章节与最近章节之间的跨章复读。"""

    if not current_text or not current_text.strip():
        return []

    selected = _select_recent_chapters(recent_chapters, max_recent_chapters)
    if not selected:
        return []

    paragraphs = split_paragraphs_with_offsets(current_text)
    if not paragraphs:
        return []

    patterns = _build_exempt_patterns(exempt_terms)
    masked_paragraphs = [_mask_text(paragraph[3], patterns) for paragraph in paragraphs]

    recent: list[tuple[int, str, str]] = [
        (number, original, _mask_text(original, patterns))
        for number, original in selected
    ]

    hits = _detect_cjk(
        paragraphs,
        masked_paragraphs,
        recent,
        cjk_min_len=cjk_min_len,
        cjk_max_len=cjk_max_len,
    )
    hits.extend(
        _detect_english(
            paragraphs,
            masked_paragraphs,
            recent,
            en_min_words=en_min_words,
            en_max_words=en_max_words,
        )
    )

    hits.sort(
        key=lambda hit: (
            hit.paragraph_index,
            -hit.char_count,
            hit.matched_text,
        )
    )
    return hits
