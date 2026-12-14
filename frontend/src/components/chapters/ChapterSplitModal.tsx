import { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  App,
  Button,
  Card,
  Divider,
  Empty,
  Input,
  Modal,
  Space,
  Tag,
  Typography,
} from 'antd';
import { useTranslation } from 'react-i18next';

import { chapterApi } from '../../services/api';
import { splitParagraphsWithOffsets } from '../../utils/chapterParagraphs';
import type {
  Chapter,
  ChapterSplitPart,
  ChapterSplitResult,
} from '../../types';

const TARGET_CHARS = 4000;
const MAX_PARTS = 20;

interface ChapterSplitModalProps {
  open: boolean;
  chapter: Chapter | null;
  onClose: () => void;
  onSuccess: (result: ChapterSplitResult) => void;
}

interface SplitParagraphSpan {
  start: number;
  end: number;
  text: string;
}

/**
 * 按空行优先、单换行兜底切分段落，并保留原文精确偏移。
 *
 * 所有 chunk 最终都由 `raw.slice(start, end)` 拼装，绝不 trim 或归一化换行，
 * 保证拆分结果与手稿原文逐字一致。
 */
function splitChapterParagraphSpans(raw: string): SplitParagraphSpan[] {
  const lines = splitParagraphsWithOffsets(raw);
  if (lines.length === 0) return [];

  const gapHasBlankLine = (previousEnd: number, nextStart: number): boolean => {
    const gap = raw.slice(previousEnd, nextStart);
    return (gap.match(/\n/g) || []).length >= 2;
  };

  const usesBlankLines = lines.some((line, index) =>
    index > 0 && gapHasBlankLine(lines[index - 1].end, line.start),
  );
  if (!usesBlankLines) {
    return lines.map((line) => ({
      start: line.start,
      end: line.end,
      text: line.text,
    }));
  }

  const spans: SplitParagraphSpan[] = [];
  let first = lines[0];
  let last = lines[0];
  for (const line of lines.slice(1)) {
    if (gapHasBlankLine(last.end, line.start)) {
      spans.push({
        start: first.start,
        end: last.end,
        text: raw.slice(first.start, last.end),
      });
      first = line;
    }
    last = line;
  }
  spans.push({
    start: first.start,
    end: last.end,
    text: raw.slice(first.start, last.end),
  });
  return spans;
}

function buildChunks(
  raw: string,
  spans: SplitParagraphSpan[],
  splitAfter: number[],
): string[] {
  const cuts = Array.from(new Set(splitAfter))
    .filter((index) => index >= 0 && index < spans.length - 1)
    .sort((left, right) => left - right);
  const starts = [0, ...cuts.map((cut) => spans[cut + 1].start)];
  return starts.map((start, index) =>
    raw.slice(start, index + 1 < starts.length ? starts[index + 1] : raw.length),
  );
}

function previewText(text: string): string {
  const compact = text.replace(/\s+/g, ' ').trim();
  return compact.length > 80 ? `${compact.slice(0, 80)}…` : compact;
}

export default function ChapterSplitModal({
  open,
  chapter,
  onClose,
  onSuccess,
}: ChapterSplitModalProps) {
  const { t } = useTranslation('chapters');
  const { message, modal } = App.useApp();
  const [splitAfter, setSplitAfter] = useState<number[]>([]);
  const [titles, setTitles] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);

  const rawContent = chapter?.content ?? '';
  const spans = useMemo(
    () => splitChapterParagraphSpans(rawContent),
    [rawContent],
  );
  const chunks = useMemo(
    () => buildChunks(rawContent, spans, splitAfter),
    [rawContent, spans, splitAfter],
  );

  useEffect(() => {
    if (!open) return;
    setSplitAfter([]);
    setSubmitting(false);
    setTitles([]);
  }, [open, chapter?.id]);

  useEffect(() => {
    if (!open || !chapter) return;
    const baseTitle = chapter.title || '';
    setTitles((previous) =>
      Array.from({ length: chunks.length }, (_, index) => {
        const existing = previous[index];
        if (existing && existing.trim()) return existing;
        return index === 0 ? baseTitle : `${baseTitle}（${index + 1}）`;
      }),
    );
  }, [open, chapter, chunks.length]);

  const toggleSplit = (index: number) => {
    setSplitAfter((previous) =>
      previous.includes(index)
        ? previous.filter((item) => item !== index)
        : [...previous, index].sort((left, right) => left - right),
    );
  };

  const autoSplit = () => {
    const cuts: number[] = [];
    let accumulated = 0;
    spans.forEach((span, index) => {
      accumulated += span.text.length;
      if (
        accumulated >= TARGET_CHARS &&
        index < spans.length - 1 &&
        cuts.length < MAX_PARTS - 1
      ) {
        cuts.push(index);
        accumulated = 0;
      }
    });
    setSplitAfter(cuts);
  };

  const submit = async () => {
    if (!chapter) return;
    const invalidTitle = titles.some((title) => !title.trim());
    if (invalidTitle || chunks.length < 2) {
      message.error(t('splitModal.titleRequired'));
      return;
    }
    setSubmitting(true);
    try {
      const parts: ChapterSplitPart[] = chunks.map((content, index) => ({
        title: titles[index].trim(),
        content,
      }));
      const result = await chapterApi.splitChapter(chapter.id, parts);
      message.success(
        t('splitModal.splitSuccess', {
          total: result.created_chapters.length,
          shifted: result.shifted_chapters_count,
        }),
      );
      const notices: string[] = [];
      if (result.invalidated_anchors_count > 0) {
        notices.push(t('splitModal.anchorNotice'));
      }
      if (result.source_had_plot_analysis) {
        notices.push(t('splitModal.analysisNotice'));
      }
      if (notices.length > 0) {
        modal.info({
          title: t('splitModal.noticeTitle'),
          content: (
            <Space direction="vertical" size={4}>
              {notices.map((notice) => (
                <Typography.Text key={notice}>{notice}</Typography.Text>
              ))}
            </Space>
          ),
          okText: t('splitModal.close'),
        });
      }
      onSuccess(result);
    } catch {
      message.error(t('splitModal.submitFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  const noParagraphs = spans.length < 2;
  const tooManyParts = chunks.length > MAX_PARTS;
  const titleMissing = titles.some((title) => !title.trim());
  const canSubmit =
    Boolean(chapter) && chunks.length >= 2 && !tooManyParts && !titleMissing;

  return (
    <Modal
      open={open}
      title={t('splitModal.title')}
      width={920}
      onCancel={onClose}
      destroyOnHidden
      footer={
        <Space>
          <Button onClick={onClose}>{t('splitModal.cancel')}</Button>
          <Button
            type="primary"
            loading={submitting}
            disabled={!canSubmit}
            onClick={() => void submit()}
          >
            {submitting ? t('splitModal.submitting') : t('splitModal.submit')}
          </Button>
        </Space>
      }
    >
      <Typography.Paragraph type="secondary">
        {t('splitModal.description')}
      </Typography.Paragraph>
      {noParagraphs ? (
        <Alert type="warning" showIcon message={t('splitModal.noParagraphs')} />
      ) : (
        <>
          <Space style={{ marginBottom: 8 }} wrap>
            <Button size="small" onClick={autoSplit}>
              {t('splitModal.autoSplit')}
            </Button>
            <Typography.Text type="secondary">
              {t('splitModal.autoSplitHint', {
                target: TARGET_CHARS,
                total: MAX_PARTS,
              })}
            </Typography.Text>
          </Space>
          <Divider orientation="left" orientationMargin={0}>
            {t('splitModal.paragraphs')}
          </Divider>
          <div style={{ maxHeight: 220, overflowY: 'auto', paddingRight: 4 }}>
            {spans.map((span, index) => (
              <div key={`paragraph-${index}`} style={{ marginBottom: 8 }}>
                <Space size={6} wrap>
                  <Tag>{index + 1}</Tag>
                  <Typography.Text type="secondary">
                    {t('splitModal.paragraphItem', {
                      number: index + 1,
                      total: span.text.length,
                    })}
                  </Typography.Text>
                </Space>
                <Typography.Paragraph
                  style={{ margin: '4px 0' }}
                  ellipsis={{ rows: 2 }}
                >
                  {previewText(span.text)}
                </Typography.Paragraph>
                {index < spans.length - 1 && (
                  <Button
                    size="small"
                    type={splitAfter.includes(index) ? 'primary' : 'dashed'}
                    onClick={() => toggleSplit(index)}
                  >
                    {splitAfter.includes(index)
                      ? t('splitModal.mergeHere')
                      : t('splitModal.splitHere')}
                  </Button>
                )}
              </div>
            ))}
          </div>

          <Divider orientation="left" orientationMargin={0}>
            {t('splitModal.parts')}
          </Divider>
          {tooManyParts && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 8 }}
              message={t('splitModal.tooManyParts', { total: MAX_PARTS })}
            />
          )}
          {chunks.length <= 1 ? (
            <Empty description={t('splitModal.emptyPreview')} />
          ) : (
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              {chunks.map((chunk, index) => (
                <Card
                  key={`part-${index}`}
                  size="small"
                  title={t('splitModal.partItem', { number: index + 1 })}
                  extra={
                    <Space size={6}>
                      <Tag color="blue">
                        {t('splitModal.expectedChapter', {
                          number: (chapter?.chapter_number ?? 0) + index,
                        })}
                      </Tag>
                      <Typography.Text type="secondary">
                        {t('splitModal.wordCount', { total: chunk.length })}
                      </Typography.Text>
                    </Space>
                  }
                >
                  <Input
                    value={titles[index] ?? ''}
                    status={titles[index]?.trim() ? undefined : 'error'}
                    placeholder={t('splitModal.titlePlaceholder')}
                    onChange={(event) => {
                      const value = event.target.value;
                      setTitles((previous) => {
                        const next = [...previous];
                        next[index] = value;
                        return next;
                      });
                    }}
                  />
                  <Typography.Paragraph
                    type="secondary"
                    style={{ margin: '6px 0 0' }}
                    ellipsis={{ rows: 2 }}
                  >
                    {previewText(chunk)}
                  </Typography.Paragraph>
                </Card>
              ))}
            </Space>
          )}
          {titleMissing && (
            <Typography.Text type="danger">
              {t('splitModal.titleRequired')}
            </Typography.Text>
          )}
        </>
      )}
    </Modal>
  );
}
