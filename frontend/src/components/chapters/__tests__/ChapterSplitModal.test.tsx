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

  it('detects embedded headings, splits in one click with auto titles and strips headers by default', async () => {
    const filler = '正文内容'.repeat(65);
    const chapter: Chapter = {
      ...CHAPTER,
      content: `${filler}\n\n#第30章拉链\n\n${filler}\n\n11.面包\n\n${filler}\n\n发表于：2026-01-01\n\n夜半敲门\n\n${filler}`,
    };
    renderModal(chapter);

    expect(
      await screen.findByText(
        '检测到正文中包含 3 处疑似章节标题，可一键按已有章头切分',
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '识别正文已有章头' }));

    await screen.findByText('第 4 份');
    const titleInputs = screen.getAllByRole('textbox') as HTMLInputElement[];
    expect(titleInputs.map((input) => input.value)).toEqual([
      '占位章节',
      '拉链',
      '面包',
      '夜半敲门',
    ]);
    expect(
      screen.getByRole('checkbox', { name: '移除已识别的标题行与发帖分隔行' }),
    ).toBeChecked();
    expect(
      screen.getAllByText(/^已移除标题\/发帖行，-\d+ 字$/),
    ).toHaveLength(3);
  }, 15000);

  it('keeps heading splits in sync with per-paragraph split toggles', async () => {
    const filler = '正文内容'.repeat(65);
    const chapter: Chapter = {
      ...CHAPTER,
      content: `${filler}\n\n#第1章甲\n\n${filler}\n\n#第2章乙\n\n${filler}`,
    };
    renderModal(chapter);

    fireEvent.click(
      await screen.findByRole('button', { name: '识别正文已有章头' }),
    );
    await screen.findByText('第 3 份');
    expect(
      screen.getAllByRole('button', { name: '取消切分' }),
    ).toHaveLength(2);

    fireEvent.click(screen.getAllByRole('button', { name: '取消切分' })[0]);
    await screen.findByText('第 2 份');
    expect(screen.queryByText('第 3 份')).not.toBeInTheDocument();

    const splitButtons = screen.getAllByRole('button', { name: '在此切分' });
    fireEvent.click(splitButtons[1]);
    await screen.findByText('第 3 份');
    expect(screen.queryByText('第 4 份')).not.toBeInTheDocument();
  }, 15000);

  it('preserves manually edited titles across header removal toggles and restores raw slices when unchecked', async () => {
    const filler = '正文内容'.repeat(65);
    const chapter: Chapter = {
      ...CHAPTER,
      content: `${filler}\n\n#第1章甲\n\n${filler}`,
    };
    renderModal(chapter);

    fireEvent.click(
      await screen.findByRole('button', { name: '识别正文已有章头' }),
    );
    await screen.findByText('第 2 份');
    const titleInputs = screen.getAllByRole('textbox') as HTMLInputElement[];
    expect(titleInputs[1].value).toBe('甲');
    fireEvent.change(titleInputs[1], { target: { value: '手改标题' } });

    const checkbox = screen.getByRole('checkbox', {
      name: '移除已识别的标题行与发帖分隔行',
    });
    fireEvent.click(checkbox);
    expect(checkbox).not.toBeChecked();
    expect(
      (screen.getAllByRole('textbox')[1] as HTMLInputElement).value,
    ).toBe('手改标题');

    fireEvent.click(screen.getByRole('button', { name: '开始拆分' }));
    await waitFor(() => {
      expect(splitChapter).toHaveBeenCalledWith('chapter-1', [
        { title: '占位章节', content: `${filler}\n\n` },
        { title: '手改标题', content: `#第1章甲\n\n${filler}` },
      ]);
    });

    splitChapter.mockClear();
    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    expect(
      (screen.getAllByRole('textbox')[1] as HTMLInputElement).value,
    ).toBe('手改标题');

    fireEvent.click(screen.getByRole('button', { name: '开始拆分' }));
    await waitFor(() => {
      expect(splitChapter).toHaveBeenCalledWith('chapter-1', [
        { title: '占位章节', content: `${filler}\n\n` },
        { title: '手改标题', content: filler },
      ]);
    });
  }, 15000);

  it('strips leading separator-only header from the first part when removal is enabled', async () => {
    const filler = '正文内容'.repeat(65);
    const chapter: Chapter = {
      ...CHAPTER,
      content: `\n\n发表于：2026-01-01\n\n${filler}\n\n#第2章后继\n\n${filler}`,
    };
    renderModal(chapter);

    fireEvent.click(
      await screen.findByRole('button', { name: '识别正文已有章头' }),
    );
    await screen.findByText('第 2 份');
    expect(
      screen.getByRole('checkbox', { name: '移除已识别的标题行与发帖分隔行' }),
    ).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: '开始拆分' }));
    await waitFor(() => {
      expect(splitChapter).toHaveBeenCalledWith('chapter-1', [
        { title: '占位章节', content: `${filler}\n\n` },
        { title: '后继', content: filler },
      ]);
    });
  }, 15000);

  it('truncates to 20 parts and shows a warning when more than 19 embedded headings exist', async () => {
    const filler = '正文内容'.repeat(65);
    const parts = [filler];
    for (let index = 1; index <= 22; index += 1) {
      parts.push(`#第${index}章标题${index}`, filler);
    }
    const chapter: Chapter = { ...CHAPTER, content: parts.join('\n\n') };
    renderModal(chapter);

    expect(
      await screen.findByText(
        '检测到正文中包含 22 处疑似章节标题，可一键按已有章头切分',
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '识别正文已有章头' }));

    await screen.findByText('第 20 份');
    expect(screen.queryByText('第 21 份')).not.toBeInTheDocument();
    expect(
      screen.getByText(
        '检测到超过 20 份章头，本次已先取前 20 份；剩余部分可在本次拆分后继续拆',
      ),
    ).toBeInTheDocument();
  }, 15000);

  it('blocks submit when removing a heading leaves an empty part, and recovers when unchecked', async () => {
    const filler = '正文内容'.repeat(65);
    const chapter: Chapter = {
      ...CHAPTER,
      content: `${filler}\n\n#第2章次章\n\n${filler}\n\n#第99章空尾`,
    };
    renderModal(chapter);

    fireEvent.click(
      await screen.findByRole('button', { name: '识别正文已有章头' }),
    );
    await screen.findByText('第 3 份');
    expect(screen.getByRole('button', { name: '开始拆分' })).toBeDisabled();
    expect(
      screen.getByText('移除标题/分隔行后该份正文为空，请取消勾选或调整切点'),
    ).toBeInTheDocument();

    const checkbox = screen.getByRole('checkbox', {
      name: '移除已识别的标题行与发帖分隔行',
    });
    fireEvent.click(checkbox);
    expect(checkbox).not.toBeChecked();
    expect(
      screen.queryByText('移除标题/分隔行后该份正文为空，请取消勾选或调整切点'),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: '开始拆分' }),
    ).not.toBeDisabled();
  }, 15000);
});
