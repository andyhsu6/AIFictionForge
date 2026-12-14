import { App as AntdApp } from 'antd';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../../i18n';
import type { Chapter, ChapterSplitResult } from '../../../types';

const splitChapter = vi.hoisted(() => vi.fn());

vi.mock('../../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../services/api')>();
  return {
    ...actual,
    chapterApi: {
      ...actual.chapterApi,
      splitChapter,
    },
  };
});

import ChapterSplitModal from '../ChapterSplitModal';

const CHAPTER: Chapter = {
  id: 'chapter-1',
  project_id: 'project-1',
  title: '占位章节',
  chapter_number: 2,
  content: '',
  word_count: 0,
  status: 'completed',
  created_at: '2026-01-01T00:00:00',
  updated_at: '2026-01-01T00:00:00',
};

function renderModal(chapter: Chapter, onSuccess = vi.fn()) {
  render(
    <AntdApp>
      <ChapterSplitModal
        open
        chapter={chapter}
        onClose={vi.fn()}
        onSuccess={onSuccess}
      />
    </AntdApp>,
  );
  return { onSuccess };
}

describe('ChapterSplitModal', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    splitChapter.mockResolvedValue({
      source_chapter_id: 'chapter-1',
      created_chapters: [
        { chapter_id: 'chapter-1', chapter_number: 2, title: '占位章节', word_count: 10, sub_index: 1 },
        { chapter_id: 'chapter-2', chapter_number: 3, title: '拆分二', word_count: 20, sub_index: 1 },
      ],
      shifted_chapters_count: 1,
      shifted_outlines_count: 1,
      shifted_memories_count: 0,
      shifted_foreshadows_count: 0,
      invalidated_anchors_count: 1,
      source_had_plot_analysis: true,
      project_current_words: 100,
    } satisfies ChapterSplitResult);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('splits blank-line paragraphs, validates titles and reports follow-up notices', async () => {
    const chapter: Chapter = {
      ...CHAPTER,
      content: '段落一内容。\n\n段落二内容。\n\n段落三内容。\n\n段落四内容。',
    };
    const { onSuccess } = renderModal(chapter);

    const splitButtons = await screen.findAllByRole('button', { name: '在此切分' });
    expect(splitButtons).toHaveLength(3);
    fireEvent.click(splitButtons[0]);

    await screen.findByText('第 2 份');
    expect(screen.getByText('预计第 3 章')).toBeInTheDocument();

    const titleInputs = screen.getAllByRole('textbox');
    expect(titleInputs).toHaveLength(2);
    fireEvent.change(titleInputs[1], { target: { value: '' } });
    const submitButton = screen.getByRole('button', { name: '开始拆分' });
    expect(submitButton).toBeDisabled();
    expect(screen.getByText('每份都需要填写标题')).toBeInTheDocument();

    fireEvent.change(titleInputs[1], { target: { value: '拆分二' } });
    expect(submitButton).not.toBeDisabled();
    fireEvent.click(submitButton);

    await waitFor(() => {
      expect(splitChapter).toHaveBeenCalledWith('chapter-1', [
        { title: '占位章节', content: '段落一内容。\n\n' },
        {
          title: '拆分二',
          content: '段落二内容。\n\n段落三内容。\n\n段落四内容。',
        },
      ]);
    });
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByText('源章节的语感锚点已失效，请重新选择锚点。'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('源章节已有剧情分析，请重跑分析。'),
    ).toBeInTheDocument();
  }, 15000);

  it('preserves indentation and CRLF separators byte-for-byte', async () => {
    const chapter: Chapter = {
      ...CHAPTER,
      content: '　　第一段开头。\r\n\r\n　　第二段开头。',
    };
    renderModal(chapter);

    const splitButtons = await screen.findAllByRole('button', { name: '在此切分' });
    expect(splitButtons).toHaveLength(1);
    fireEvent.click(splitButtons[0]);
    await screen.findByText('第 2 份');
    fireEvent.click(screen.getByRole('button', { name: '开始拆分' }));

    await waitFor(() => {
      expect(splitChapter).toHaveBeenCalledWith('chapter-1', [
        { title: '占位章节', content: '　　第一段开头。\r\n\r\n' },
        { title: '占位章节（2）', content: '　　第二段开头。' },
      ]);
    });
  }, 15000);

  it('falls back to single-newline paragraphs for legacy long chapters', async () => {
    const chapter: Chapter = {
      ...CHAPTER,
      content: '第一行内容\n第二行内容\n第三行内容',
    };
    renderModal(chapter);

    const splitButtons = await screen.findAllByRole('button', { name: '在此切分' });
    expect(splitButtons).toHaveLength(2);
    fireEvent.click(splitButtons[0]);

    await screen.findByText('第 2 份');
    fireEvent.click(screen.getByRole('button', { name: '开始拆分' }));

    await waitFor(() => {
      expect(splitChapter).toHaveBeenCalledWith('chapter-1', [
        { title: '占位章节', content: '第一行内容\n' },
        { title: '占位章节（2）', content: '第二行内容\n第三行内容' },
      ]);
    });
  }, 15000);
});
