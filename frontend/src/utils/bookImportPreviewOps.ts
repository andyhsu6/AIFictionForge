import type {
  BookImportChapter,
  BookImportOutline,
  BookImportPreview,
} from '../types';

/** 少于该字数的章节在预览中视为残章，提供删除/合并微调入口。 */
export const SHORT_CHAPTER_THRESHOLD = 100;

function renumber(
  chapters: BookImportChapter[],
  outlines: BookImportOutline[],
): { chapters: BookImportChapter[]; outlines: BookImportOutline[] } {
  const nextChapters = chapters.map((chapter, idx) => ({
    ...chapter,
    chapter_number: idx + 1,
  }));
  const nextOutlines = outlines.map((outline, idx) => {
    const nextOrder = idx + 1;
    let nextStructure = outline.structure;
    if (
      outline.structure &&
      typeof outline.structure === 'object' &&
      'chapter_number' in outline.structure
    ) {
      nextStructure = { ...outline.structure, chapter_number: nextOrder };
    }
    return {
      ...outline,
      order_index: nextOrder,
      ...(nextStructure !== undefined ? { structure: nextStructure } : {}),
    };
  });
  return { chapters: nextChapters, outlines: nextOutlines };
}

function removeOutlineFor(
  outlines: BookImportOutline[],
  chapterCount: number,
  index: number,
  removedChapterNumber: number,
): BookImportOutline[] {
  if (outlines.length === chapterCount) {
    return outlines.filter((_, i) => i !== index);
  }
  return outlines.filter((outline) => outline.order_index !== removedChapterNumber);
}

export function deletePreviewChapter(
  preview: BookImportPreview,
  index: number,
): BookImportPreview {
  if (preview.chapters.length <= 1) {
    return preview;
  }
  if (index < 0 || index >= preview.chapters.length) {
    return preview;
  }
  const removed = preview.chapters[index];
  const nextChapters = preview.chapters.filter((_, i) => i !== index);
  const nextOutlines = removeOutlineFor(
    preview.outlines,
    preview.chapters.length,
    index,
    removed.chapter_number,
  );
  const renumbered = renumber(nextChapters, nextOutlines);
  return { ...preview, ...renumbered };
}

export function mergePreviewChapter(
  preview: BookImportPreview,
  index: number,
  direction: 'prev' | 'next',
): BookImportPreview {
  const chapters = preview.chapters;
  if (index < 0 || index >= chapters.length) {
    return preview;
  }
  if (direction === 'prev' && index === 0) {
    return preview;
  }
  if (direction === 'next' && index === chapters.length - 1) {
    return preview;
  }
  const current = chapters[index];
  const nextChapters = [...chapters];
  if (direction === 'prev') {
    const prev = nextChapters[index - 1];
    nextChapters[index - 1] = {
      ...prev,
      content: `${prev.content ?? ''}\n\n${current.content ?? ''}`,
    };
  } else {
    const next = nextChapters[index + 1];
    nextChapters[index + 1] = {
      ...next,
      content: `${current.content ?? ''}\n\n${next.content ?? ''}`,
    };
  }
  nextChapters.splice(index, 1);
  const nextOutlines = removeOutlineFor(
    preview.outlines,
    chapters.length,
    index,
    current.chapter_number,
  );
  const renumbered = renumber(nextChapters, nextOutlines);
  return { ...preview, ...renumbered };
}
