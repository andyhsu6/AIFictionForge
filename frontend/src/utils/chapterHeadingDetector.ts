/**
 * 章头与论坛发帖分隔行检测纯函数（零副作用）。
 *
 * 与后端 `app/services/chapter_heading_detector.py` 保持同一套规则契约与
 * 14 组脱敏黄金样本；所有字符偏移基于 `splitParagraphsWithOffsets` 的非空行
 * 精确 start/end，通过原文字符串切片计算空行与偏移，完整保留 `\r\n` / `\n`。
 */
import { splitParagraphsWithOffsets } from './chapterParagraphs';

export type HeadingKind =
  | 'hash_or_standard'
  | 'forum_separator_heading'
  | 'numbered_short'
  | 'forum_separator_only';

export interface DetectedHeadingBlock {
  kind: HeadingKind;
  /** 章头块起点字符偏移（含前置发帖分隔/元数据行） */
  blockStart: number;
  /** 章头块终点字符偏移（标题行或分隔行末尾） */
  blockEnd: number;
  /** 若移除标题与分隔行，正文应从此偏移开始（跳过紧随空行；<= rawContent.length） */
  bodyStart: number;
  /** 原始标题行 trim 文本（forum_separator_only 时为 ''） */
  rawHeading: string;
  /** 去前缀后的建议标题（forum_separator_only 时为 ''） */
  cleanedTitle: string;
  /** 是否位于文本首个非空行（第 0 份头部，绝不作为切分点） */
  isLeadingHeader: boolean;
}

const STANDARD_HEADING_PATTERNS = [
  /^#{0,6}\s*第\s*[0-9一二三四五六七八九十百千万零〇两]+\s*[章节回卷集部篇].*$/,
  /^#{0,6}\s*(?:chapter|chap\.)\s*\d+.*$/i,
];

const QUOTE_CHARS = ['「', '」', '『', '』', '“', '”'];
const SENTENCE_END_CHARS = '。！？；';
const NUMBERED_END_PUNCTUATION = '，。！？；：,.!?;:';

const FORUM_SEPARATOR_RE = /发表于\s*[:：]/;
const FORUM_META_RE = /^(?:作者|字数|更新时间|浏览|回复)\s*[:：]/;

const QUANTIFIER_UNIT_RE =
  /^(?:分钟|小时|秒|天|日|月|年|岁|厘米|公里|米|斤|两|克|元|块|万|亿|千|百|次|遍|个|人|名|句|字|倍|成|分|号|楼|层|页|步|招)/;

const DECIMAL_PREFIX_RE = /^\d{1,4}\.\d+/;
const NUMBERED_SEP_RE = /^\d{1,4}\s*[.、．]\s*(\S.{0,19})$/;
const NUMBERED_SPACE_RE = /^\d{1,4}\s+(\S.{0,19})$/;
const NUMBERED_BARE_RE = /^\d{1,4}(\S{1,20})$/;
const NUMBERED_NEIGHBOR_RE = /^(\d{1,4})(?:[.、．\s]|[^\d])/;

const PREFIX_CHAPTER_RE =
  /^第\s*[0-9零一二三四五六七八九十百千万两〇]+\s*[章节回卷集部篇]\s*[-—:：、.．）)】\]]*\s*/;
const PREFIX_EN_CHAPTER_RE = /^(?:chapter|chap\.)\s*\d+\s*[-—:：、.．\s]*/i;
const PREFIX_NUMBER_SEP_RE = /^\d{1,4}\s*[.、．:：-]\s*/;
const PREFIX_NUMBER_SPACE_RE = /^\d{1,4}\s+/;
const DIGIT_START_RE = /^\p{Nd}/u;

function hasQuoteChar(text: string): boolean {
  return QUOTE_CHARS.some((char) => text.includes(char));
}

function isForumSeparatorLine(line: string): boolean {
  return FORUM_SEPARATOR_RE.test((line ?? '').trim());
}

function isForumMetaLine(line: string): boolean {
  return FORUM_META_RE.test((line ?? '').trim());
}

function isStandardHeading(stripped: string): boolean {
  if (!stripped || stripped.length > 60) return false;
  if (hasQuoteChar(stripped)) return false;
  if (SENTENCE_END_CHARS.includes(stripped[stripped.length - 1])) return false;
  return STANDARD_HEADING_PATTERNS.some((pattern) => pattern.test(stripped));
}

export function stripChapterHeadingPrefix(
  title: string,
  allowBareNumber = false,
): string {
  const normalized = (title ?? '').trim();
  if (!normalized) return '';

  const afterHash = normalized.replace(/^#{1,6}\s*/, '');
  let stripped = afterHash;
  let matched = false;

  const chapterMatch =
    PREFIX_CHAPTER_RE.exec(afterHash) ?? PREFIX_EN_CHAPTER_RE.exec(afterHash);
  if (chapterMatch) {
    stripped = afterHash.slice(chapterMatch[0].length);
    matched = true;
  } else {
    const isDecimal = DECIMAL_PREFIX_RE.test(afterHash);
    if (!isDecimal) {
      const numMatch =
        PREFIX_NUMBER_SEP_RE.exec(afterHash) ?? PREFIX_NUMBER_SPACE_RE.exec(afterHash);
      if (numMatch) {
        stripped = afterHash.slice(numMatch[0].length);
        matched = true;
      }
    }
    if (!matched && allowBareNumber && !isDecimal) {
      const bareMatch = /^(\d{1,4})(.*)$/.exec(afterHash);
      if (bareMatch) {
        const suffix = bareMatch[2];
        if (suffix && !QUANTIFIER_UNIT_RE.test(suffix)) {
          stripped = suffix;
          matched = true;
        }
      }
    }
  }

  const result = stripped.trim();
  if (matched && result) return result;
  return result || afterHash;
}

function isSymbolicNumeric(body: string): boolean {
  let remainder = body.replace(/[\d\s]/g, '');
  remainder = remainder.replace(/[.,%\-+/：:％￥$¥~…—·]/g, '');
  remainder = remainder.replace(
    /(?:分钟|小时|秒|天|日|月|年|岁|厘米|公里|米|斤|两|克|元|块|万|亿|千|百|次|遍|个|人|名|句|字|倍|成|分|号|楼|层|页|步|招|角|％)/g,
    '',
  );
  return remainder === '';
}

function isForumBlockMeta(stripped: string): boolean {
  return isForumMetaLine(stripped);
}

function forumBlockRange(
  strippedList: string[],
  sepPos: number,
): [number, number] {
  let start = sepPos;
  let end = sepPos;

  let count = 0;
  let q = sepPos - 1;
  while (q >= 0 && count < 3 && isForumBlockMeta(strippedList[q])) {
    start = q;
    count += 1;
    q -= 1;
  }

  count = 0;
  q = sepPos + 1;
  while (q < strippedList.length && count < 2 && isForumBlockMeta(strippedList[q])) {
    end = q;
    count += 1;
    q += 1;
  }

  return [start, end];
}

function countLineBreaks(gap: string): number {
  const matches = gap.match(/\r\n|\r|\n/g);
  return matches ? matches.length : 0;
}

function inNumberedListGuard(
  stripped: string,
  pos: number,
  strippedList: string[],
): boolean {
  const lead = /^(\d{1,4})/.exec(stripped);
  if (!lead) return false;
  const currentNumber = Number.parseInt(lead[1], 10);

  for (const offset of [-3, -2, -1, 1, 2, 3]) {
    const otherPos = pos + offset;
    if (otherPos < 0 || otherPos >= strippedList.length) continue;
    const other = strippedList[otherPos];
    const neighbor = NUMBERED_NEIGHBOR_RE.exec(other);
    if (!neighbor) continue;
    const otherNumber = Number.parseInt(neighbor[1], 10);
    if (Math.abs(otherNumber - currentNumber) !== 1) continue;

    const lo = Math.min(pos, otherPos);
    const hi = Math.max(pos, otherPos);
    let totalChars = 0;
    let hasLongLine = false;
    for (let middlePos = lo + 1; middlePos < hi; middlePos += 1) {
      const middle = strippedList[middlePos];
      if (middle.length >= 80) {
        hasLongLine = true;
        break;
      }
      totalChars += middle.replace(/\s+/g, '').length;
    }
    if (!hasLongLine && totalChars < 150) return true;
  }
  return false;
}

function matchNumberedShort(
  stripped: string,
  pos: number,
  strippedList: string[],
  raw: string,
  spans: ReturnType<typeof splitParagraphsWithOffsets>,
  followsForum: boolean,
): string | null {
  if (!stripped) return null;
  if (hasQuoteChar(stripped)) return null;
  if (NUMBERED_END_PUNCTUATION.includes(stripped[stripped.length - 1])) return null;
  if (DECIMAL_PREFIX_RE.test(stripped)) return null;

  let body: string | null = null;
  const sepMatch = NUMBERED_SEP_RE.exec(stripped) ?? NUMBERED_SPACE_RE.exec(stripped);
  if (sepMatch) {
    body = sepMatch[1];
  } else {
    const bareMatch = NUMBERED_BARE_RE.exec(stripped);
    if (bareMatch) {
      const prevBlank =
        pos === 0 ||
        countLineBreaks(raw.slice(spans[pos - 1].end, spans[pos].start)) >= 2;
      const nextBlank =
        pos === strippedList.length - 1 ||
        countLineBreaks(raw.slice(spans[pos].end, spans[pos + 1].start)) >= 2;
      if ((prevBlank && nextBlank) || followsForum) {
        body = bareMatch[1];
      }
    }
  }

  if (!body) return null;
  const first = body[0];
  if (DIGIT_START_RE.test(first) || first === '.' || first === '．') return null;
  if (QUANTIFIER_UNIT_RE.test(body)) return null;
  if (isSymbolicNumeric(body)) return null;
  if (inNumberedListGuard(stripped, pos, strippedList)) return null;
  return body;
}

interface PendingBlock {
  kind: HeadingKind;
  blockStart: number;
  blockEnd: number;
  bodyStart: number;
  rawHeading: string;
  cleanedTitle: string;
}

export function detectHeadingBlocks(
  rawContent: string,
  options?: { minCharsBeforeSplit?: number; includeSeparatorOnly?: boolean },
): DetectedHeadingBlock[] {
  const text = rawContent || '';
  if (!text) return [];
  const minCharsBeforeSplit = options?.minCharsBeforeSplit ?? 200;
  const includeSeparatorOnly = options?.includeSeparatorOnly ?? true;

  const spans = splitParagraphsWithOffsets(text);
  if (spans.length === 0) return [];

  const strippedList = spans.map((span) => span.text.trim());
  const consumed = new Set<number>();
  const forumTouched = new Set<number>();
  const noisePositions = new Set<number>();
  const pending: PendingBlock[] = [];

  const bodyStartAfter = (endPos: number): number =>
    endPos + 1 < spans.length ? spans[endPos + 1].start : text.length;

  // 1) 论坛发帖分隔块（先消费其紧邻元信息行与候选标题行）。
  for (let sepPos = 0; sepPos < spans.length; sepPos += 1) {
    if (consumed.has(sepPos)) continue;
    if (!isForumSeparatorLine(strippedList[sepPos])) continue;

    const [blockStartPos, sepEndPos] = forumBlockRange(strippedList, sepPos);
    for (let p = blockStartPos; p <= sepEndPos; p += 1) {
      consumed.add(p);
      forumTouched.add(p);
      noisePositions.add(p);
    }

    let candidatePos: number | null = null;
    const nextPos = sepEndPos + 1;
    if (nextPos < spans.length) {
      const gap = text.slice(spans[sepEndPos].end, spans[nextPos].start);
      const blanks = Math.max(0, countLineBreaks(gap) - 1);
      if (blanks <= 2) {
        const candidate = strippedList[nextPos];
        if (
          candidate.length >= 1 &&
          candidate.length <= 40 &&
          !hasQuoteChar(candidate) &&
          !SENTENCE_END_CHARS.includes(candidate[candidate.length - 1]) &&
          !isForumSeparatorLine(candidate) &&
          !isForumMetaLine(candidate)
        ) {
          candidatePos = nextPos;
        }
      }
    }

    if (candidatePos !== null) {
      consumed.add(candidatePos);
      forumTouched.add(candidatePos);
      const rawHeading = strippedList[candidatePos];
      pending.push({
        kind: 'forum_separator_heading',
        blockStart: spans[blockStartPos].start,
        blockEnd: spans[candidatePos].end,
        bodyStart: bodyStartAfter(candidatePos),
        rawHeading,
        cleanedTitle: stripChapterHeadingPrefix(rawHeading, true),
      });
    } else {
      pending.push({
        kind: 'forum_separator_only',
        blockStart: spans[blockStartPos].start,
        blockEnd: spans[sepEndPos].end,
        bodyStart: bodyStartAfter(sepEndPos),
        rawHeading: '',
        cleanedTitle: '',
      });
    }
  }

  // 2) 标准 / 井号章头（跳过已被论坛块消费的标题行）。
  for (let pos = 0; pos < spans.length; pos += 1) {
    if (consumed.has(pos)) continue;
    const stripped = strippedList[pos];
    if (!isStandardHeading(stripped)) continue;
    consumed.add(pos);
    pending.push({
      kind: 'hash_or_standard',
      blockStart: spans[pos].start,
      blockEnd: spans[pos].end,
      bodyStart: bodyStartAfter(pos),
      rawHeading: stripped,
      cleanedTitle: stripChapterHeadingPrefix(stripped),
    });
  }

  // 3) 独立短行序号标题（仅处理前两类未消费的行）。
  for (let pos = 0; pos < spans.length; pos += 1) {
    if (consumed.has(pos)) continue;
    const stripped = strippedList[pos];
    let followsForum = false;
    if (pos > 0) {
      if (noisePositions.has(pos - 1) || forumTouched.has(pos - 1)) {
        followsForum = true;
      }
    }
    const body = matchNumberedShort(
      stripped,
      pos,
      strippedList,
      text,
      spans,
      followsForum,
    );
    if (body === null) continue;
    consumed.add(pos);
    pending.push({
      kind: 'numbered_short',
      blockStart: spans[pos].start,
      blockEnd: spans[pos].end,
      bodyStart: bodyStartAfter(pos),
      rawHeading: stripped,
      cleanedTitle: stripChapterHeadingPrefix(stripped, true),
    });
  }

  pending.sort((left, right) => left.blockStart - right.blockStart);

  const results: DetectedHeadingBlock[] = [];
  let lastAcceptedBodyStart: number | null = null;
  for (const item of pending) {
    const isLeadingHeader = text.slice(0, item.blockStart).replace(/\s+/g, '') === '';
    const block: DetectedHeadingBlock = {
      kind: item.kind,
      blockStart: item.blockStart,
      blockEnd: item.blockEnd,
      bodyStart: item.bodyStart,
      rawHeading: item.rawHeading,
      cleanedTitle: item.cleanedTitle,
      isLeadingHeader,
    };

    if (block.kind === 'forum_separator_only') {
      if (includeSeparatorOnly) results.push(block);
      continue;
    }

    if (block.isLeadingHeader) {
      results.push(block);
      lastAcceptedBodyStart = block.bodyStart;
      continue;
    }

    const referenceStart = lastAcceptedBodyStart ?? 0;
    const priorChars = text
      .slice(referenceStart, block.blockStart)
      .replace(/\s+/g, '').length;
    if (minCharsBeforeSplit > 0 && priorChars < minCharsBeforeSplit) continue;
    results.push(block);
    lastAcceptedBodyStart = block.bodyStart;
  }

  return results;
}
