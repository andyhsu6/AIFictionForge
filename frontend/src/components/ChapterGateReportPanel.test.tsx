import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from 'antd';
import i18n from '../i18n';
import type { GatePatchTarget, GateReport } from '../types';
import type { ParagraphSpan } from '../utils/chapterParagraphs';
import { getGateTargetKey } from '../utils/chapterParagraphs';
import {
  ChapterGateReportPanel,
  type ChapterGateReportPanelProps,
} from './ChapterGateReportPanel';

// 全部使用中性占位文本，避免引入任何真实书稿内容。
const content = ['占位段落甲。', '占位段落乙的关键句。', '占位段落丙。'].join('\n');

const makeTarget = (overrides: Partial<GatePatchTarget> = {}): GatePatchTarget => ({
  paragraph_index: 1,
  source: 'repetition',
  severity: 'high',
  reason: '占位原因文本',
  fix_hint: '占位修复方向',
  matched_text: '占位段落乙',
  ...overrides,
});

const makeReport = (overrides: Partial<GateReport> = {}): GateReport => ({
  available: true,
  passed: false,
  level: 'L1',
  hard_hit_count: 0,
  script_hit_count: 0,
  cliche_alert_count: 0,
  repetition_hit_count: 0,
  patch_targets: [],
  elapsed_ms: 8,
  ...overrides,
});

const renderPanel = (props: Partial<ChapterGateReportPanelProps> = {}) =>
  render(
    <App>
      <ChapterGateReportPanel report={null} content={content} onQuickFix={vi.fn()} {...props} />
    </App>
  );

describe('ChapterGateReportPanel', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('renders nothing when the report is missing or unavailable', () => {
    const { container: missing } = renderPanel({ report: null });
    expect(missing.querySelector('.ant-card')).toBeNull();
    cleanup();

    const { container: unavailable } = renderPanel({ report: makeReport({ available: false }) });
    expect(unavailable.querySelector('.ant-card')).toBeNull();
    expect(screen.queryByText('章节质量门禁报告')).toBeNull();
  });

  it('renders the passed summary and dismiss control when there are no patch targets', () => {
    const onDismiss = vi.fn();
    renderPanel({ report: makeReport({ passed: true }), onDismiss });

    expect(screen.getByText('章节质量门禁报告')).toBeInTheDocument();
    expect(screen.getByText('门禁 L1')).toBeInTheDocument();
    expect(screen.getByText('门禁检测通过，未发现高危问题')).toBeInTheDocument();
    expect(screen.queryByText(/检测到 \d+ 处待关注问题/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /收起/ }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('shows both passed status and the warning count when lower-severity targets remain', () => {
    renderPanel({
      report: makeReport({
        passed: true,
        level: 'L2',
        contract_l2_hit_count: 1,
        patch_targets: [makeTarget({ severity: 'medium' })],
      }),
    });

    expect(screen.getByText('门禁 L2')).toBeInTheDocument();
    expect(screen.getByText('门禁检测通过，未发现高危问题')).toBeInTheDocument();
    expect(screen.getByText('检测到 1 处待关注问题')).toBeInTheDocument();
    expect(screen.getByText(/契约 1/)).toBeInTheDocument();
  });

  it('renders patch targets with 1-based indices, labels and located spans', () => {
    const onQuickFix = vi.fn();
    const targets = [
      makeTarget(),
      makeTarget({
        paragraph_index: 0,
        source: 'lexicon',
        severity: 'medium',
        reason: '占位原因二',
        fix_hint: '占位修复二',
        matched_text: undefined,
      }),
    ];

    renderPanel({ report: makeReport({ patch_targets: targets }), onQuickFix });

    expect(screen.getByText('第 2 段')).toBeInTheDocument();
    expect(screen.getByText('第 1 段')).toBeInTheDocument();
    expect(screen.getByText('跨章复读')).toBeInTheDocument();
    expect(screen.getByText('词库规则')).toBeInTheDocument();
    expect(screen.getByText('高危')).toBeInTheDocument();
    expect(screen.getByText('提醒')).toBeInTheDocument();
    expect(screen.getByText('占位原因文本')).toBeInTheDocument();
    expect(screen.getByText('占位修复方向')).toBeInTheDocument();

    const buttons = screen.getAllByRole('button', { name: /一键局部修复/ });
    expect(buttons).toHaveLength(2);
    expect(buttons[0]).toBeEnabled();

    fireEvent.click(buttons[0]);
    expect(onQuickFix).toHaveBeenCalledTimes(1);

    const [calledTarget, calledSpan] = onQuickFix.mock.calls[0] as [
      GatePatchTarget,
      ParagraphSpan,
    ];
    expect(calledTarget).toEqual(targets[0]);
    expect(calledSpan.text).toBe('占位段落乙的关键句。');
    expect(content.slice(calledSpan.start, calledSpan.end)).toBe(calledSpan.text);
  });

  it('disables quick fix for drifted, out-of-range, mismatched and applied targets', () => {
    // 段落数漂移（正文已改写）→ 全部目标不可定位
    renderPanel({
      report: makeReport({ patch_targets: [makeTarget({ matched_text: undefined })] }),
      baselineParagraphCount: 5,
    });
    expect(screen.getByRole('button', { name: /一键局部修复/ })).toBeDisabled();
    expect(
      screen.getByText('正文段落已变化或无法定位该处，请手动划词重写')
    ).toBeInTheDocument();
    cleanup();

    // 越界段落号
    renderPanel({
      report: makeReport({ patch_targets: [makeTarget({ paragraph_index: 9 })] }),
    });
    expect(screen.getByRole('button', { name: /一键局部修复/ })).toBeDisabled();
    cleanup();

    // matched_text 失配
    renderPanel({
      report: makeReport({ patch_targets: [makeTarget({ matched_text: '不存在的占位片段' })] }),
    });
    expect(screen.getByRole('button', { name: /一键局部修复/ })).toBeDisabled();
    cleanup();

    // 已应用的目标显示「已修复」且禁用
    const applied = makeTarget({ paragraph_index: 0, matched_text: undefined });
    renderPanel({
      report: makeReport({ patch_targets: [applied] }),
      appliedKeys: new Set([getGateTargetKey(applied)]),
    });
    expect(screen.getByRole('button', { name: /已修复/ })).toBeDisabled();
  });

  it('shows the unsaved hint and blocks quick fix when there are unsaved edits', () => {
    renderPanel({
      report: makeReport({
        patch_targets: [makeTarget({ paragraph_index: 0, matched_text: undefined })],
      }),
      hasUnsavedChanges: true,
    });

    expect(
      screen.getByText('正文有未保存修改，请先保存后再使用一键局部修复')
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /一键局部修复/ })).toBeDisabled();
  });

  it('respects the disabled prop even when a target is locatable', () => {
    renderPanel({
      report: makeReport({
        patch_targets: [makeTarget({ paragraph_index: 0, matched_text: undefined })],
      }),
      disabled: true,
    });

    expect(
      screen.queryByText('正文段落已变化或无法定位该处，请手动划词重写')
    ).toBeNull();
    expect(screen.getByRole('button', { name: /一键局部修复/ })).toBeDisabled();
  });

  it('renders self-heal summaries for patched and rolled-back attempts', () => {
    renderPanel({
      report: makeReport({
        passed: true,
        self_heal: {
          attempted: true,
          patched_blocks: 2,
          patched_paragraphs: [0, 1],
          rolled_back: false,
          before_high_hits: 3,
          after_high_hits: 0,
          l2_reverified: false,
        },
      }),
    });

    expect(
      screen.getByText('落库前已自动局部修补 2 处（高危问题 3 → 0）')
    ).toBeInTheDocument();
    expect(
      screen.getByText('自愈后已复验 L1，L2 剧情契约未重复复验')
    ).toBeInTheDocument();
    cleanup();

    renderPanel({
      report: makeReport({
        self_heal: {
          attempted: true,
          patched_blocks: 1,
          patched_paragraphs: [0],
          rolled_back: true,
          rollback_reason: '占位回退原因',
          before_high_hits: 2,
          after_high_hits: 2,
        },
      }),
    });

    expect(
      screen.getByText('自动局部自愈复验未通过，已安全回退初稿（占位回退原因）')
    ).toBeInTheDocument();
    cleanup();

    renderPanel({
      report: makeReport({
        self_heal: {
          attempted: true,
          patched_blocks: 1,
          patched_paragraphs: [0],
          rolled_back: true,
          rollback_reason: null,
          before_high_hits: 1,
          after_high_hits: 1,
        },
      }),
    });

    expect(
      screen.getByText('自动局部自愈复验未通过，已安全回退初稿（未知错误）')
    ).toBeInTheDocument();
  });
});
