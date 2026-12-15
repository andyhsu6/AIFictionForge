"""TXT 解析服务：编码识别、文本清洗与章节切分"""
from __future__ import annotations

import re

from app.logger import get_logger
from app.services.chapter_heading_detector import (
    detect_heading_blocks,
    strip_edge_forum_noise,
)

logger = get_logger(__name__)

_DECORATIVE_LINE_RE = re.compile(r"^[-=*_~—·#＋+／/\\|•●◆★☆\s]+$")


def _has_substantive_body(body: str) -> bool:
    """判断章节正文是否包含非空且非纯装饰分隔符的实质内容。"""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped and not _DECORATIVE_LINE_RE.match(stripped):
            return True
    return False


class TxtParserService:
    """TXT 解析服务（规则优先）"""

    def decode_bytes(self, content: bytes) -> tuple[str, str]:
        """
        尝试解码 TXT 字节流

        Returns:
            (text, encoding)
        """
        encodings = ["utf-8", "utf-8-sig", "gb18030", "gbk", "big5"]
        for enc in encodings:
            try:
                return content.decode(enc), enc
            except UnicodeDecodeError:
                continue

        # 最后兜底：不抛错，尽量读出内容
        logger.warning("TXT 编码自动识别失败，使用 utf-8(ignore) 兜底")
        return content.decode("utf-8", errors="ignore"), "utf-8(ignore)"

    def clean_text(self, text: str) -> str:
        """基础清洗：换行归一、去除异常空白、压缩多余空行"""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\ufeff", "")
        normalized = normalized.replace("\u3000", "  ")
        normalized = re.sub(r"[ \t]+\n", "\n", normalized)
        normalized = re.sub(r"\n{4,}", "\n\n\n", normalized)
        return normalized.strip()

    def split_chapters(self, text: str) -> list[dict]:
        """
        章节切分（规则优先，失败兜底）

        Returns:
            [{title, content, chapter_number}]
        """
        chapters, _ = self.split_chapters_with_meta(text)
        return chapters

    def split_chapters_with_meta(self, text: str) -> tuple[list[dict], dict[str, int]]:
        """章节切分并返回折叠无正文空章头的统计元数据。"""
        if not text.strip():
            return [], {"skipped_empty_headings": 0}

        blocks = detect_heading_blocks(
            text,
            min_chars_before_split=0,
            include_separator_only=False,
        )
        if blocks:
            chapters, skipped_empty = self._split_by_heading_blocks(text, blocks)
            if chapters:
                return chapters, {"skipped_empty_headings": skipped_empty}

        # 回退既有弱标题启发式（无强章头时的兜底）
        lines = text.splitlines()
        weak_indexes = [
            idx
            for idx, line in enumerate(lines)
            if line.strip() and self._is_weak_heading(lines, idx)
        ]
        if weak_indexes:
            chapters, skipped_empty = self._assemble_from_line_indexes(lines, weak_indexes)
            if chapters:
                return chapters, {"skipped_empty_headings": skipped_empty}

        fallback = self._fallback_split(text)
        for chapter in fallback:
            chapter["content"] = strip_edge_forum_noise(chapter["content"])
        return [c for c in fallback if c["title"] or c["content"]], {
            "skipped_empty_headings": 0,
        }

    def _split_by_heading_blocks(self, text: str, blocks: list) -> tuple[list[dict], int]:
        chapters: list[dict] = []
        chapter_no = 1
        skipped_empty = 0

        first_block = blocks[0]
        if first_block.block_start > 0:
            preface = strip_edge_forum_noise(text[: first_block.block_start])
            if len(preface) >= 200:
                chapters.append(
                    {
                        "title": "前言",
                        "content": preface,
                        "chapter_number": chapter_no,
                    }
                )
                chapter_no += 1

        for index, block in enumerate(blocks):
            next_start = (
                blocks[index + 1].block_start
                if index + 1 < len(blocks)
                else len(text)
            )
            title = block.raw_heading[:200] or f"第{chapter_no}章"
            body = strip_edge_forum_noise(
                text[block.body_start : next_start]
            ).strip()
            is_trailing = (index + 1 == len(blocks))
            if not is_trailing and not _has_substantive_body(body):
                skipped_empty += 1
                continue
            chapters.append(
                {
                    "title": title,
                    "content": body,
                    "chapter_number": chapter_no,
                }
            )
            chapter_no += 1

        filtered = [c for c in chapters if c["title"] or c["content"]]
        if not filtered:
            return self._fallback_split(text), 0
        return filtered, skipped_empty

    def _assemble_from_line_indexes(
        self, lines: list[str], indexes: list[int]
    ) -> tuple[list[dict], int]:
        heading_indexes = sorted(set(indexes))
        chapters: list[dict] = []
        chapter_no = 1
        skipped_empty = 0

        first_heading = heading_indexes[0]
        if first_heading > 0:
            preface = strip_edge_forum_noise("\n".join(lines[:first_heading])).strip()
            if len(preface) >= 200:
                chapters.append(
                    {
                        "title": "前言",
                        "content": preface,
                        "chapter_number": chapter_no,
                    }
                )
                chapter_no += 1

        for i, start_idx in enumerate(heading_indexes):
            end_idx = (
                heading_indexes[i + 1] if i + 1 < len(heading_indexes) else len(lines)
            )
            title = lines[start_idx].strip()[:200] or f"第{chapter_no}章"
            body = strip_edge_forum_noise(
                "\n".join(lines[start_idx + 1 : end_idx])
            ).strip()
            is_trailing = (i + 1 == len(heading_indexes))
            if not is_trailing and not _has_substantive_body(body):
                skipped_empty += 1
                continue

            chapters.append(
                {
                    "title": title,
                    "content": body,
                    "chapter_number": chapter_no,
                }
            )
            chapter_no += 1

        filtered = [c for c in chapters if c["title"] or c["content"]]
        return filtered, skipped_empty

    def _is_weak_heading(self, lines: list[str], idx: int) -> bool:
        """
        弱模式：短行 + 前后空行 + 避免普通句子误判
        """
        line = lines[idx].strip()
        if not line:
            return False
        if len(line) > 25:
            return False
        if re.search(r"[，。！？；：,.!?;:]", line):
            return False

        prev_blank = idx == 0 or not lines[idx - 1].strip()
        next_blank = idx == len(lines) - 1 or not lines[idx + 1].strip()
        return prev_blank and next_blank

    def _fallback_split(self, text: str, min_window: int = 3000, max_window: int = 5000) -> list[dict]:
        """
        固定窗口 + 标点边界切分
        """
        chapters: list[dict] = []
        n = len(text)
        start = 0
        chapter_no = 1
        boundary_punctuations = "。！？!?\n"

        while start < n:
            ideal_end = min(start + max_window, n)
            if ideal_end >= n:
                end = n
            else:
                search_from = min(start + min_window, n)
                segment = text[search_from:ideal_end]
                offset = max(segment.rfind(p) for p in boundary_punctuations)
                end = search_from + offset + 1 if offset >= 0 else ideal_end

            chunk = text[start:end].strip()
            if chunk:
                chapters.append(
                    {
                        "title": f"第{chapter_no}章",
                        "content": chunk,
                        "chapter_number": chapter_no,
                    }
                )
                chapter_no += 1

            start = end

        return chapters


txt_parser_service = TxtParserService()