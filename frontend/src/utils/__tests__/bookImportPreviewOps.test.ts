import { describe, expect, it } from 'vitest';

import {
  SHORT_CHAPTER_THRESHOLD,
  deletePreviewChapter,
  mergePreviewChapter,
} from '../bookImportPreviewOps';
import type { BookImportPreview } from '../../types';

function makePreview(): BookImportPreview {
  return {
    task_id: 'task-1',
    project_suggestion: {
      title: '占位项目',
      description: '',
      theme: '占位主题',
      genre: '通用',
      narrative_perspective: '第三人称',
      target_words: 100000,
    },
    chapters: [
      { title: '第1章', content: '正文一', summary: '摘要一', chapter_number: 1 },
      { title: '第2章', content: '正文二', summary: '摘要二', chapter_number: 2 },
      { title: '第3章', content: '正文三', summary: '摘要三', chapter_number: 3 },
    ],
    outlines: [
      {
        title: '第1章',
        content: '大纲一',
        order_index: 1,
        structure: { chapter_number: 1, summary: '大纲一' },
      },
      {
        title: '第2章',
        content: '大纲二',
        order_index: 2,
        structure: { chapter_number: 2, summary: '大纲二' },
      },
      {
        title: '第3章',
        content: '大纲三',
        order_index: 3,
        structure: { chapter_number: 3, summary: '大纲三' },
      },
    ],
    warnings: [],
  };
}

describe('bookImportPreviewOps', () => {
  it('deletes a middle chapter and renumbers chapters and outlines to 1..N', () => {
    const preview = makePreview();

    const result = deletePreviewChapter(preview, 1);

    expect(SHORT_CHAPTER_THRESHOLD).toBe(100);
    expect(result.chapters.map((c) => c.chapter_number)).toEqual([1, 2]);
    expect(result.chapters.map((c) => c.title)).toEqual(['第1章', '第3章']);
    expect(result.outlines.map((o) => o.order_index)).toEqual([1, 2]);
    expect(result.outlines.map((o) => o.title)).toEqual(['第1章', '第3章']);
    expect(result.outlines.map((o) => o.structure?.chapter_number)).toEqual([1, 2]);
  });

  it('is a no-op when only one chapter remains', () => {
    const preview = makePreview();
    const single: BookImportPreview = {
      ...preview,
      chapters: [preview.chapters[0]],
      outlines: [preview.outlines[0]],
    };

    const result = deletePreviewChapter(single, 0);

    expect(result).toBe(single);
    expect(result.chapters).toHaveLength(1);
  });

  it('merges chapter into previous chapter preserving content order and renumbering', () => {
    const preview = makePreview();

    const result = mergePreviewChapter(preview, 1, 'prev');

    expect(result.chapters).toHaveLength(2);
    expect(result.chapters[0].title).toBe('第1章');
    expect(result.chapters[0].content).toBe('正文一\n\n正文二');
    expect(result.chapters.map((c) => c.chapter_number)).toEqual([1, 2]);
    expect(result.chapters[1].title).toBe('第3章');
    expect(result.outlines.map((o) => o.order_index)).toEqual([1, 2]);
    expect(result.outlines.map((o) => o.title)).toEqual(['第1章', '第3章']);
  });

  it('merges chapter into next chapter preserving content order and renumbering', () => {
    const preview = makePreview();

    const result = mergePreviewChapter(preview, 1, 'next');

    expect(result.chapters).toHaveLength(2);
    expect(result.chapters[0].title).toBe('第1章');
    expect(result.chapters[1].title).toBe('第3章');
    expect(result.chapters[1].content).toBe('正文二\n\n正文三');
    expect(result.chapters.map((c) => c.chapter_number)).toEqual([1, 2]);
    expect(result.outlines.map((o) => o.order_index)).toEqual([1, 2]);
    expect(result.outlines.map((o) => o.title)).toEqual(['第1章', '第3章']);
  });
});
