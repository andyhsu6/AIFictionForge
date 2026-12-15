import { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  App,
  Button,
  Card,
  Checkbox,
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
import {
  detectHeadingBlocks,
  type DetectedHeadingBlock,
} from '../../utils/chapterHeadingDetector';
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
function splitChapterParagraphSpans(
  raw: string,
  splitBlockStarts: ReadonlySet<number>,
): SplitParagraphSpan[] {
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
    if (gapHasBlankLine(last.end, line.start) || splitBlockStarts.has(line.start)) {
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

interface ChunkPart {
  rawStart: number;
  rawEnd: number;
  content: string;
  removedChars: number;
  isEmptyAfterStrip: boolean;
}

function buildChunkParts(
  raw: string,
  spans: SplitParagraphSpan[],
  splitAfter: number[],
  stripDetectedHeaders: boolean,
  leadingHeader: DetectedHeadingBlock | null,
  blockByStart: ReadonlyMap<number, DetectedHeadingBlock>,
): ChunkPart[] {
  const cuts = Array.from(new Set(splitAfter))
    .filter((index) => index >= 0 && index < spans.length - 1)
    .sort((left, right) => left - right);
  const starts = [0, ...cuts.map((cut) => spans[cut + 1].start)];
  return starts.map((rawStart, index) => {
    const rawEnd = index + 1 < starts.length ? starts[index + 1] : raw.length;
    let effectiveStart = rawStart;
    if (stripDetectedHeaders) {
      if (index === 0 && leadingHeader && leadingHeader.bodyStart <= rawEnd) {
        effectiveStart = leadingHeader.bodyStart;
      } else if (index > 0) {
        const matched = blockByStart.get(rawStart);
        if (matched && matched.bodyStart <= rawEnd) {
          effectiveStart = matched.bodyStart;
        }
      }
    }
    const content = raw.slice(effectiveStart, rawEnd);
    return {
      rawStart,
      rawEnd,
      content,
      removedChars: effectiveStart - rawStart,
      isEmptyAfterStrip: !content.trim(),
    };
  });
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
  const [editedTitlesByStart, setEditedTitlesByStart] = useState<Record<number, string>>({});
  const [autoTitlesByStart, setAutoTitlesByStart] = useState<Record<number, string>>({});
  const [stripDetectedHeaders, setStripDetectedHeaders] = useState(true);
  const [headingsTruncated, setHeadingsTruncated] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const rawContent = chapter?.content ?? '';
  const detectedBlocks = useMemo(
    () =>
      detectHeadingBlocks(rawContent, {
        minCharsBeforeSplit: 200,
        includeSeparatorOnly: true,
      }),
    [rawContent],
  );
  const splittableHeadings = useMemo(
    () =>
      detectedBlocks.filter(
        (block) => !block.isLeadingHeader && block.kind !== 'forum_separator_only',
      ),
    [detectedBlocks],
  );
  const leadingHeader = useMemo(
    () => detectedBlocks.find((block) => block.isLeadingHeader) ?? null,
    [detectedBlocks],
  );
  const hasRemovableHeaders = Boolean(leadingHeader || splittableHeadings.length > 0);
  const splitBlockStarts = useMemo(
    () => new Set(splittableHeadings.map((block) => block.blockStart)),
    [splittableHeadings],
  );
  const headingSpanStarts = useMemo(() => {
    const starts = new Set<number>(
      splittableHeadings.map((block) => block.blockStart),
    );
    if (leadingHeader) starts.add(leadingHeader.blockStart);
    return starts;
  }, [splittableHeadings, leadingHeader]);
  const blockByStart = useMemo(() => {
    const map = new Map<number, DetectedHeadingBlock>();
    for (const block of detectedBlocks) map.set(block.blockStart, block);
    return map;
  }, [detectedBlocks]);
  const spans = useMemo(
    () => splitChapterParagraphSpans(rawContent, splitBlockStarts),
    [rawContent, splitBlockStarts],
  );
  const chunkParts = useMemo(
    () =>
      buildChunkParts(
        rawContent,
        spans,
        splitAfter,
        stripDetectedHeaders && hasRemovableHeaders,
        leadingHeader,
        blockByStart,
      ),
    [
      rawContent,
      spans,
      splitAfter,
      stripDetectedHeaders,
      hasRemovableHeaders,
      leadingHeader,
      blockByStart,
    ],
  );
  const baseTitle = chapter?.title || '';
  const resolvedTitles = useMemo(
    () =>
      chunkParts.map((part, index) => {
        if (
          Object.prototype.hasOwnProperty.call(editedTitlesByStart, part.rawStart)
        ) {
          return editedTitlesByStart[part.rawStart];
        }
        const autoTitle = autoTitlesByStart[part.rawStart];
        if (autoTitle) return autoTitle;
        return index === 0 ? baseTitle : `${baseTitle}（${index + 1}）`;
      }),
    [chunkParts, editedTitlesByStart, autoTitlesByStart, baseTitle],
  );

  useEffect(() => {
    if (!open) return;
    setSplitAfter([]);
    setSubmitting(false);
    setEditedTitlesByStart({});
    setAutoTitlesByStart({});
    setStripDetectedHeaders(true);
    setHeadingsTruncated(false);
  }, [open, chapter?.id]);

  const toggleSplit = (index: number) => {
    setHeadingsTruncated(false);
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
    setAutoTitlesByStart({});
    setHeadingsTruncated(false);
  };

  const splitByDetectedHeadings = () => {
    const spanIndexByStart = new Map(
      spans.map((span, index) => [span.start, index]),
    );
    const acceptedBlocks: DetectedHeadingBlock[] = [];
    const cutsSet = new Set<number>();
    for (const block of splittableHeadings) {
      const spanIndex = spanIndexByStart.get(block.blockStart);
      if (spanIndex === undefined || spanIndex <= 0) continue;
      const cut = spanIndex - 1;
      if (cutsSet.has(cut)) continue;
      if (cutsSet.size >= MAX_PARTS - 1) break;
      cutsSet.add(cut);
      acceptedBlocks.push(block);
    }
    const cuts = Array.from(cutsSet).sort((left, right) => left - right);
    setSplitAfter(cuts);
    setHeadingsTruncated(splittableHeadings.length > MAX_PARTS - 1);
    const nextAutoTitles: Record<number, string> = {};
    for (const block of acceptedBlocks) {
      nextAutoTitles[block.blockStart] = block.cleanedTitle;
    }
    if (leadingHeader?.cleanedTitle) {
      nextAutoTitles[0] = leadingHeader.cleanedTitle;
    }
    setAutoTitlesByStart(nextAutoTitles);
  };

  const submit = async () => {
    if (!chapter) return;
    const invalidTitle = resolvedTitles.some((title) => !title.trim());
    const hasEmptyPart = chunkParts.some((part) => part.isEmptyAfterStrip);
    if (invalidTitle || chunkParts.length < 2) {
      message.error(t('splitModal.titleRequired'));
      return;
    }
    if (hasEmptyPart) {
      message.error(t('splitModal.emptyPartBlocked'));
      return;
    }
    setSubmitting(true);
    try {
      const parts: ChapterSplitPart[] = chunkParts.map((part, index) => ({
        title: resolvedTitles[index].trim(),
        content: part.content,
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
  const tooManyParts = chunkParts.length > MAX_PARTS;
  const titleMissing = resolvedTitles.some((title) => !title.trim());
  const hasEmptyPart = chunkParts.some((part) => part.isEmptyAfterStrip);
  const canSubmit =
    Boolean(chapter) &&
    chunkParts.length >= 2 &&
    !tooManyParts &&
    !titleMissing &&
    !hasEmptyPart;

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
          {splittableHeadings.length > 0 && (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 8 }}
              message={t('splitModal.detectedHeadingsAlert', {
                total: splittableHeadings.length,
              })}
            />
          )}
          {headingsTruncated && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 8 }}
              message={t('splitModal.headingsTruncated', { total: MAX_PARTS })}
            />
          )}
          <Space style={{ marginBottom: 8 }} wrap>
            {splittableHeadings.length > 0 && (
              <Button
                size="small"
                type="primary"
                onClick={splitByDetectedHeadings}
              >
                {t('splitModal.splitByHeadings')}
              </Button>
            )}
            <Button size="small" onClick={autoSplit}>
              {t('splitModal.autoSplit')}
            </Button>
            {hasRemovableHeaders && (
              <Checkbox
                checked={stripDetectedHeaders}
                onChange={(event) =>
                  setStripDetectedHeaders(event.target.checked)
                }
              >
                {t('splitModal.stripDetectedHeaders')}
              </Checkbox>
            )}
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
                  {headingSpanStarts.has(span.start) && (
                    <Tag color="cyan">{t('splitModal.detectedHeadingTag')}</Tag>
                  )}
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
          {chunkParts.length <= 1 ? (
            <Empty description={t('splitModal.emptyPreview')} />
          ) : (
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              {chunkParts.map((part, index) => {
                const partTitle = resolvedTitles[index] ?? '';
                return (
                  <Card
                    key={`part-${index}`}
                    size="small"
                    style={
                      part.isEmptyAfterStrip
                        ? { borderColor: '#ff4d4f' }
                        : undefined
                    }
                    title={t('splitModal.partItem', { number: index + 1 })}
                    extra={
                      <Space size={6}>
                        <Tag color="blue">
                          {t('splitModal.expectedChapter', {
                            number: (chapter?.chapter_number ?? 0) + index,
                          })}
                        </Tag>
                        {part.removedChars > 0 && (
                          <Tag color="green">
                            {t('splitModal.removedHeaderChars', {
                              total: part.removedChars,
                            })}
                          </Tag>
                        )}
                        <Typography.Text type="secondary">
                          {t('splitModal.wordCount', {
                            total: part.content.length,
                          })}
                        </Typography.Text>
                      </Space>
                    }
                  >
                    {part.isEmptyAfterStrip && (
                      <Alert
                        type="error"
                        showIcon
                        style={{ marginBottom: 8 }}
                        message={t('splitModal.emptyPartBlocked')}
                      />
                    )}
                    <Input
                      value={partTitle}
                      status={partTitle.trim() ? undefined : 'error'}
                      placeholder={t('splitModal.titlePlaceholder')}
                      onChange={(event) => {
                        const value = event.target.value;
                        setEditedTitlesByStart((previous) => ({
                          ...previous,
                          [part.rawStart]: value,
                        }));
                      }}
                    />
                    <Typography.Paragraph
                      type="secondary"
                      style={{ margin: '6px 0 0' }}
                      ellipsis={{ rows: 2 }}
                    >
                      {previewText(part.content)}
                    </Typography.Paragraph>
                  </Card>
                );
              })}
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
