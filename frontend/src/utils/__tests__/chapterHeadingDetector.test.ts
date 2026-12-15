import { describe, expect, it } from 'vitest';

import {
  detectHeadingBlocks,
  stripChapterHeadingPrefix,
} from '../chapterHeadingDetector';

const body80 = '前情提要内容'.repeat(13); // 78 字
const body220 = '正文段落'.repeat(55); // 220 字
const body250 = '正文内容'.repeat(63); // 252 字
const body50 = '短文内容'.repeat(13); // 52 字

describe('chapterHeadingDetector (shared golden samples)', () => {
  it('1. detects hash heading #第30章拉链 and cleans title', () => {
    const blocks = detectHeadingBlocks('#第30章拉链', { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'hash_or_standard',
      rawHeading: '#第30章拉链',
      cleanedTitle: '拉链',
      isLeadingHeader: true,
    });
  });

  it('2. detects ## 第30章：拉链 and cleans title', () => {
    const blocks = detectHeadingBlocks('## 第30章：拉链', { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'hash_or_standard',
      cleanedTitle: '拉链',
    });
  });

  it('3. keeps bare #第30章 title non-empty', () => {
    const blocks = detectHeadingBlocks('#第30章', { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'hash_or_standard',
      cleanedTitle: '第30章',
    });
  });

  it('4. detects 11.面包 / 11、面包 as numbered_short', () => {
    for (const line of ['11.面包', '11、面包']) {
      const blocks = detectHeadingBlocks(line, { minCharsBeforeSplit: 0 });
      expect(blocks).toHaveLength(1);
      expect(blocks[0]).toMatchObject({
        kind: 'numbered_short',
        rawHeading: line,
        cleanedTitle: '面包',
      });
    }
  });

  it('5. detects 11面包 surrounded by blank lines as numbered_short', () => {
    const raw = '\n\n11面包\n\n';
    const blocks = detectHeadingBlocks(raw, { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'numbered_short',
      rawHeading: '11面包',
      cleanedTitle: '面包',
      isLeadingHeader: true,
    });
    expect(raw.slice(blocks[0].blockStart, blocks[0].blockEnd)).toBe('11面包');
  });

  it('6. merges forum meta + separator + title into one forum_separator_heading block', () => {
    const raw = '作者：匿名\n发表于：2026-01-01 12:00\n\n夜半敲门\n正文...';
    const blocks = detectHeadingBlocks(raw);
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'forum_separator_heading',
      rawHeading: '夜半敲门',
      cleanedTitle: '夜半敲门',
      isLeadingHeader: true,
    });
    expect(raw.slice(blocks[0].blockStart, blocks[0].blockEnd)).toBe(
      '作者：匿名\n发表于：2026-01-01 12:00\n\n夜半敲门',
    );
    expect(raw.slice(blocks[0].bodyStart)).toBe('正文...');
  });

  it('7. treats separator followed by long paragraph as forum_separator_only', () => {
    const raw = `发表于：2026-01-01 12:00\n${'长正文'.repeat(30)}`;
    const blocks = detectHeadingBlocks(raw);
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'forum_separator_only',
      rawHeading: '',
      cleanedTitle: '',
      isLeadingHeader: true,
    });
  });

  it('8. excludes continuous numbered list from headings', () => {
    const raw = '1. 准备材料\n2. 开始行动\n3. 收尾';
    expect(detectHeadingBlocks(raw, { minCharsBeforeSplit: 0 })).toEqual([]);
  });

  it('9. excludes time/quantifier/decimal short lines', () => {
    for (const line of ['10分钟后', '1.5万元', '3.5小时后', '2026.12']) {
      expect(detectHeadingBlocks(line, { minCharsBeforeSplit: 0 })).toEqual([]);
    }
  });

  it('10. excludes quoted dialogue and long sentence that start with chapter words', () => {
    const quoted = '「第3章他说完就走了。」';
    const longSentence =
      '第一章的故事还没讲完，他就已经推门而入，接着又匆匆离开，留下了满屋的疑问和许多没有说完的话以及更多等待解答的谜题，最后消失在夜色之中';
    expect(detectHeadingBlocks(quoted, { minCharsBeforeSplit: 0 })).toEqual([]);
    expect(detectHeadingBlocks(longSentence, { minCharsBeforeSplit: 0 })).toEqual([]);
  });

  it('11. marks leading residual heading at line 0 as isLeadingHeader', () => {
    const raw = '发表于：2026-01-01\n#第1章开端\n正文...';
    const blocks = detectHeadingBlocks(raw, { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0].isLeadingHeader).toBe(true);
    expect(blocks[0].cleanedTitle).toBe('开端');
  });

  it('12. applies minCharsBeforeSplit gate to embedded heading after short preamble', () => {
    const raw = `${body80}\n\n#第2章次章\n后续正文`;
    expect(detectHeadingBlocks(raw, { minCharsBeforeSplit: 200 })).toEqual([]);
    const relaxed = detectHeadingBlocks(raw, { minCharsBeforeSplit: 0 });
    expect(relaxed).toHaveLength(1);
    expect(relaxed[0]).toMatchObject({
      kind: 'hash_or_standard',
      cleanedTitle: '次章',
      isLeadingHeader: false,
    });
  });

  it('13. keeps adjacent numbered short chapters when separated by >=200 chars of body', () => {
    const raw = `11.面包\n\n${body220}\n\n12.牛奶\n\n${body220}`;
    const blocks = detectHeadingBlocks(raw, { minCharsBeforeSplit: 200 });
    expect(blocks.map((block) => [block.kind, block.cleanedTitle, block.isLeadingHeader])).toEqual([
      ['numbered_short', '面包', true],
      ['numbered_short', '牛奶', false],
    ]);
  });

  it('14. computes prior chars from previous accepted heading body_start', () => {
    const raw = `#第1章开端\n${body250}\n#第2章次章\n${body50}\n#第3章短段\n结尾`;
    const blocks = detectHeadingBlocks(raw, { minCharsBeforeSplit: 200 });
    expect(blocks.map((block) => [block.kind, block.cleanedTitle, block.isLeadingHeader])).toEqual([
      ['hash_or_standard', '开端', true],
      ['hash_or_standard', '次章', false],
    ]);
  });
});

describe('chapterHeadingDetector (frontend offset specifics)', () => {
  it('15. detects embedded heading in single-newline text with exact offsets', () => {
    const raw = '正文...\n#第2章新起\n下一段';
    const blocks = detectHeadingBlocks(raw, { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'hash_or_standard',
      rawHeading: '#第2章新起',
      cleanedTitle: '新起',
      isLeadingHeader: false,
    });
    expect(raw.slice(blocks[0].blockStart, blocks[0].blockEnd)).toBe('#第2章新起');
    expect(raw.slice(blocks[0].bodyStart)).toBe('下一段');
  });

  it('16. keeps byte-exact offsets with CRLF and full-width indentation', () => {
    const raw = '　　开场第一段。\r\n\r\n　　第二段正文。\r\n\r\n#第2章新章\r\n\r\n　　正文开始。';
    const blocks = detectHeadingBlocks(raw, { minCharsBeforeSplit: 0 });
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'hash_or_standard',
      cleanedTitle: '新章',
      isLeadingHeader: false,
    });
    expect(raw.slice(blocks[0].blockStart, blocks[0].blockEnd)).toBe('#第2章新章');
    expect(raw.slice(blocks[0].bodyStart)).toBe('　　正文开始。');
  });

  it('17. handles leading CRLF blanks + forum_separator_only at line 0', () => {
    const longBody =
      '正文第一段内容很长很长，足以超过四十个字符，并且以句号结束，补充一些字数让它确实超过四十个字符。';
    const raw = `\r\n\r\n发表于：2026-01-01 12:00\r\n\r\n${longBody}`;
    const blocks = detectHeadingBlocks(raw);
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toMatchObject({
      kind: 'forum_separator_only',
      rawHeading: '',
      cleanedTitle: '',
      isLeadingHeader: true,
    });
    expect(raw.slice(blocks[0].bodyStart)).toBe(longBody);
  });
});

describe('stripChapterHeadingPrefix', () => {
  it('strips hashes, chapter prefixes and numbered prefixes', () => {
    expect(stripChapterHeadingPrefix('#第30章拉链')).toBe('拉链');
    expect(stripChapterHeadingPrefix('## 第30章：拉链')).toBe('拉链');
    expect(stripChapterHeadingPrefix('#第30章')).toBe('第30章');
    expect(stripChapterHeadingPrefix('11.面包')).toBe('面包');
    expect(stripChapterHeadingPrefix('11、面包')).toBe('面包');
    expect(stripChapterHeadingPrefix('11面包', true)).toBe('面包');
    expect(stripChapterHeadingPrefix('1984年夏')).toBe('1984年夏');
  });
});
