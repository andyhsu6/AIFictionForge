/**
 * 门禁补丁目标（GatePatchTarget）的前端定位工具。
 *
 * 契约与后端 `app/services/repetition_detector.py::split_paragraphs_with_offsets`
 * 严格一致：按 `\r` / `\n` 切分自然段，纯空白行跳过且不占序号，偏移保证
 * `text.slice(span.start, span.end) === span.text`。定位前可用
 * `expectedParagraphCount` 做段数漂移校验，避免正文改写后按旧段落号错位打补丁。
 */
import type { GatePatchTarget } from '../types';

export interface ParagraphSpan {
  index: number;
  start: number;
  end: number;
  text: string;
}

/**
 * 按 `\r` / `\n` 切分自然段并返回精确偏移。
 *
 * 空串或纯空白文本返回 `[]`；纯空白行跳过且不参与编号。
 */
export function splitParagraphsWithOffsets(text: string): ParagraphSpan[] {
  if (!text || !text.trim()) {
    return [];
  }

  const paragraphs: ParagraphSpan[] = [];
  const paragraphPattern = /[^\r\n]+/g;
  let match: RegExpExecArray | null;
  while ((match = paragraphPattern.exec(text)) !== null) {
    const paragraphText = match[0];
    if (!paragraphText.trim()) {
      continue;
    }
    const start = match.index;
    paragraphs.push({
      index: paragraphs.length,
      start,
      end: start + paragraphText.length,
      text: paragraphText,
    });
  }
  return paragraphs;
}

/**
 * 按 0-based 段落序号定位补丁目标段落。
 *
 * 返回 `null` 的判定顺序：索引非法 / 段数漂移 / 越界 / 匹配文本不符。
 * `matchedText` 为空或未传时不参与校验。
 */
export function locateParagraphForPatch(
  text: string,
  paragraphIndex: number,
  options?: { matchedText?: string; expectedParagraphCount?: number | null },
): ParagraphSpan | null {
  if (!Number.isInteger(paragraphIndex) || paragraphIndex < 0) {
    return null;
  }

  const paragraphs = splitParagraphsWithOffsets(text);
  if (
    options?.expectedParagraphCount != null &&
    paragraphs.length !== options.expectedParagraphCount
  ) {
    return null;
  }
  if (paragraphIndex >= paragraphs.length) {
    return null;
  }

  const span = paragraphs[paragraphIndex];
  if (options?.matchedText && !span.text.includes(options.matchedText)) {
    return null;
  }
  return span;
}

/** 生成同一补丁目标在列表中的稳定去重键。 */
export function getGateTargetKey(
  target: Pick<GatePatchTarget, 'paragraph_index' | 'source' | 'matched_text' | 'reason'>,
): string {
  return `${target.paragraph_index}:${target.source}:${target.matched_text ?? ''}:${target.reason}`;
}

/**
 * 将 `reason` 与 `fix_hint` 拼成补丁修复指引。
 *
 * 两者各自 trim 后只保留非空项，用换行连接；语言中性，不引入静态标签。
 */
export function buildGateFixInstructions(
  target: Pick<GatePatchTarget, 'reason' | 'fix_hint'>,
): string {
  return [target.reason.trim(), target.fix_hint.trim()].filter((part) => part !== '').join('\n');
}
