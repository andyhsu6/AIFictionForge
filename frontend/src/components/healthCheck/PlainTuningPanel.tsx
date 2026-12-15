/**
 * 大白话调教面板：自然语言 → 1–4 条定向变更提案 → 勾选/微调 → 一键采纳。
 *
 * 只有「生成修改方案」会调用 AI（副标签明确标注）；「一键采纳」是纯写库。
 * 允许逐条取消勾选与直接改写拟写入文本；写作规范可切换白话生效范围。
 */
import { useEffect, useMemo, useState } from 'react';
import { Alert, App, Button, Card, Checkbox, Empty, Input, Select, Space, Tag, Typography } from 'antd';
import { useTranslation } from 'react-i18next';
import { healthCheckApi, isRequestTimeoutError } from '../../services/healthCheckApi';
import { tDynamic } from './translate';
import type {
  ExtraTermEntry,
  OverlayScope,
  TuneApplyResponse,
  TuningApplyItem,
  TuningProposal,
} from '../../services/healthCheckApi';

const { Text } = Typography;
const { TextArea } = Input;

const SCOPES: OverlayScope[] = [
  'chapter_generation',
  'chapter_rewrite',
  'outline',
  'plot_analysis',
];

const CHIPS = ['cliche', 'numbers', 'pacing', 'dialogue'] as const;

interface ProposalEdit {
  selected: boolean;
  /** 词条 / 禁区条目（每行一条），或 writing_style 的追加句、writing_rule 的正文。 */
  text: string;
  title: string;
  scope: OverlayScope;
}

function buildEntry(term: string): ExtraTermEntry {
  return {
    term,
    match_mode: 'literal',
    category: '',
    min_occurrences: 1,
    note: '',
    exemptions: [],
    enabled: true,
  };
}

function splitLines(value: string): string[] {
  return value
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
}

function sourceEntries(proposal: TuningProposal): ExtraTermEntry[] {
  const entries = (proposal.payload.entries ?? []) as Array<ExtraTermEntry | string>;
  return entries
    .map((entry) => (typeof entry === 'string' ? buildEntry(entry) : entry))
    .filter((entry) => Boolean(entry?.term));
}

function initialEdit(proposal: TuningProposal): ProposalEdit {
  const payload = proposal.payload;
  let text = '';
  if (proposal.target_bucket === 'lexicon_forbidden') {
    const entries = (payload.entries ?? []) as Array<ExtraTermEntry | string>;
    text = entries
      .map((entry) => (typeof entry === 'string' ? entry : entry.term))
      .join('\n');
  } else if (proposal.target_bucket === 'lexicon_exempt') {
    text = (payload.terms ?? []).join('\n');
  } else if (proposal.target_bucket === 'writing_ban_zone') {
    text = (payload.entries ?? []).map(String).join('\n');
  } else if (proposal.target_bucket === 'writing_rule') {
    text = payload.content ?? '';
  } else {
    text = payload.append_text ?? '';
  }
  return {
    selected: true,
    text,
    title: payload.title || proposal.title,
    scope: (payload.scope as OverlayScope) || 'chapter_generation',
  };
}

function buildPayload(proposal: TuningProposal, edit: ProposalEdit): TuningApplyItem['payload'] {
  const lines = splitLines(edit.text);
  switch (proposal.target_bucket) {
    case 'lexicon_forbidden': {
      // 保留 AI 给出的非 term 字段（regex 模式、备注、最小出现次数），只按文本重排顺序。
      const originals = new Map(sourceEntries(proposal).map((entry) => [entry.term, entry]));
      return {
        entries: lines.map((term) => ({ ...(originals.get(term) ?? buildEntry(term)), term })),
      };
    }
    case 'lexicon_exempt':
      return { terms: lines };
    case 'writing_ban_zone':
      return { entries: lines };
    case 'writing_rule':
      return { scope: edit.scope, title: edit.title, content: edit.text.trim() };
    default:
      return { append_text: edit.text.trim() };
  }
}

export interface PlainTuningPanelProps {
  projectId: string;
  prefillFeedback?: string;
  onApplied?: (result: TuneApplyResponse) => void;
}

export default function PlainTuningPanel({ projectId, prefillFeedback, onApplied }: PlainTuningPanelProps) {
  const { t, i18n } = useTranslation('healthCheck');
  const { message } = App.useApp();
  const [feedback, setFeedback] = useState(prefillFeedback ?? '');
  const [loading, setLoading] = useState(false);
  const [applying, setApplying] = useState(false);
  const [proposals, setProposals] = useState<TuningProposal[]>([]);
  const [edits, setEdits] = useState<Record<string, ProposalEdit>>({});
  const [unmapped, setUnmapped] = useState<string | null>(null);
  const [rejectNotes, setRejectNotes] = useState<string[]>([]);

  const language = i18n.language === 'en' ? 'en' : 'zh';

  // 深度体检卡的「让 AI 帮我改」是在页面已挂载后写入预填的，必须同步进输入框。
  useEffect(() => {
    if (prefillFeedback) setFeedback(prefillFeedback);
  }, [prefillFeedback]);

  const selectedCount = useMemo(
    () => proposals.filter((proposal) => edits[proposal.proposal_id]?.selected).length,
    [edits, proposals],
  );

  const updateEdit = (id: string, patch: Partial<ProposalEdit>) => {
    setEdits((current) => ({ ...current, [id]: { ...current[id], ...patch } }));
  };

  const handlePlan = async () => {
    if (!feedback.trim()) {
      message.warning(t('tuning.needFeedback'));
      return;
    }
    setLoading(true);
    setRejectNotes([]);
    try {
      const data = await healthCheckApi.tunePlan(projectId, feedback.trim(), {
        uiLanguage: language,
      });
      setProposals(data.proposals);
      setUnmapped(data.unmapped_note ?? null);
      setEdits(
        Object.fromEntries(data.proposals.map((proposal) => [proposal.proposal_id, initialEdit(proposal)])),
      );
      if (!data.proposals.length && !data.unmapped_note) {
        message.info(t('tuning.empty'));
      }
    } catch (err) {
      message.error(isRequestTimeoutError(err) ? t('error.tuneTimeout') : t('error.requestFailed'));
    } finally {
      setLoading(false);
    }
  };

  const handleApply = async () => {
    const chosen = proposals.filter((proposal) => edits[proposal.proposal_id]?.selected);
    if (!chosen.length) {
      message.warning(t('tuning.nothingSelected'));
      return;
    }
    setApplying(true);
    setRejectNotes([]);
    try {
      const result = await healthCheckApi.tuneApply(
        projectId,
        chosen.map((proposal) => ({
          target_bucket: proposal.target_bucket,
          payload: buildPayload(proposal, edits[proposal.proposal_id]),
        })),
      );
      const rejected = result.results.filter((entry) => entry.status === 'rejected');
      if (result.applied_count > 0) {
        message.success(t('tuning.applied', { total: result.applied_count }));
      }
      if (rejected.length) {
        setRejectNotes(
          rejected.map((entry) => {
            const key = String(entry.code ?? '').replace(/^reject\./, '');
            return tDynamic(t, `tuning.reject.${key}`, entry.params as Record<string, unknown>);
          }),
        );
      }
      onApplied?.(result);
    } catch {
      message.error(t('error.requestFailed'));
    } finally {
      setApplying(false);
    }
  };

  const renderEditor = (proposal: TuningProposal, edit: ProposalEdit) => {
    if (proposal.target_bucket === 'writing_rule') {
      return (
        <Space direction="vertical" style={{ width: '100%' }} size={6}>
          <Space size={8} wrap>
            <Text type="secondary">{t('tuning.card.scope')}</Text>
            <Select
              size="small"
              value={edit.scope}
              style={{ minWidth: 130 }}
              onChange={(value) => updateEdit(proposal.proposal_id, { scope: value })}
              options={SCOPES.map((scope) => ({ value: scope, label: t(`tuning.scopes.${scope}`) }))}
            />
            <Text type="secondary">{t('tuning.card.title')}</Text>
            <Input
              size="small"
              value={edit.title}
              style={{ maxWidth: 240 }}
              maxLength={200}
              onChange={(event) => updateEdit(proposal.proposal_id, { title: event.target.value })}
            />
          </Space>
          <TextArea
            value={edit.text}
            autoSize={{ minRows: 2, maxRows: 4 }}
            maxLength={800}
            showCount
            onChange={(event) => updateEdit(proposal.proposal_id, { text: event.target.value })}
          />
        </Space>
      );
    }
    const label =
      proposal.target_bucket === 'writing_style'
        ? t('tuning.card.appendText')
        : proposal.target_bucket === 'writing_ban_zone'
          ? t('tuning.card.entries')
          : t('tuning.card.terms');
    return (
      <TextArea
        value={edit.text}
        autoSize={{ minRows: 1, maxRows: 4 }}
        placeholder={label}
        onChange={(event) => updateEdit(proposal.proposal_id, { text: event.target.value })}
      />
    );
  };

  const safetyNote = (proposal: TuningProposal): string | null => {
    const code = proposal.safety_note_code;
    if (!code) return null;
    if (code === 'safety.ban_zone_over_limit') {
      return tDynamic(t, 'tuning.safety.banZoneOverLimit', proposal.safety_note_params);
    }
    if (code.startsWith('safety.style_downgraded')) {
      const reason = code.split('.').pop() || 'unbound';
      return t('tuning.safety.styleDowngraded', {
        reason: tDynamic(t, `tuning.safety.reasons.${reason}`),
      });
    }
    return null;
  };

  return (
    <Card
      title={t('tuning.title')}
      style={{ marginTop: 16 }}
      extra={<Text type="secondary" style={{ fontSize: 12 }}>{t('tuning.subtitle')}</Text>}
    >
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        <TextArea
          value={feedback}
          autoSize={{ minRows: 2, maxRows: 4 }}
          maxLength={1000}
          showCount
          placeholder={t('tuning.placeholder')}
          onChange={(event) => setFeedback(event.target.value)}
        />
        <Space size={[6, 6]} wrap>
          {CHIPS.map((chip) => (
            <Tag
              key={chip}
              style={{ cursor: 'pointer' }}
              onClick={() => setFeedback(t(`tuning.chips.${chip}`))}
            >
              {t(`tuning.chips.${chip}`)}
            </Tag>
          ))}
        </Space>
        <Space size={12} wrap>
          <Button type="primary" loading={loading} onClick={handlePlan}>
            <Space direction="vertical" size={0} style={{ lineHeight: 1.15 }}>
              <span>{t('tuning.generate')}</span>
              <span style={{ fontSize: 11, opacity: 0.75 }}>{t('tuning.generateHint')}</span>
            </Space>
          </Button>
          <Button loading={applying} disabled={!proposals.length} onClick={handleApply}>
            <Space direction="vertical" size={0} style={{ lineHeight: 1.15 }}>
              <span>{t('tuning.apply')}</span>
              <span style={{ fontSize: 11, opacity: 0.75 }}>{t('tuning.applyHint')}</span>
            </Space>
          </Button>
          {proposals.length ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {t('tuning.selectedCount', { selected: selectedCount, total: proposals.length })}
            </Text>
          ) : null}
        </Space>

        {unmapped ? (
          <Alert
            type="info"
            showIcon
            message={unmapped === 'tune_unmapped_default' ? t('tuning.unmapped') : unmapped}
          />
        ) : null}

        {rejectNotes.map((note) => (
          <Alert key={note} type="warning" showIcon message={note} />
        ))}

        {proposals.length ? (
          proposals.map((proposal) => {
            const edit = edits[proposal.proposal_id];
            if (!edit) return null;
            const note = safetyNote(proposal);
            return (
              <Card key={proposal.proposal_id} size="small" type="inner">
                <Space align="start" size={8} style={{ width: '100%' }}>
                  <Checkbox
                    checked={edit.selected}
                    onChange={(event) =>
                      updateEdit(proposal.proposal_id, { selected: event.target.checked })
                    }
                  />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <Space size={6} wrap>
                      <Text strong>{proposal.title}</Text>
                      <Tag color="blue">{t(`tuning.buckets.${proposal.target_bucket}`)}</Tag>
                      {proposal.downgraded_from ? (
                        <Tag color="orange">{t('tuning.card.downgraded')}</Tag>
                      ) : null}
                    </Space>
                    {proposal.summary ? (
                      <div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {proposal.summary}
                        </Text>
                      </div>
                    ) : null}
                    {note ? (
                      <Alert type="warning" showIcon message={note} style={{ margin: '6px 0' }} />
                    ) : null}
                    <div style={{ marginTop: 6 }}>{renderEditor(proposal, edit)}</div>
                  </div>
                </Space>
              </Card>
            );
          })
        ) : (
          <Empty description={t('tuning.empty')} image={Empty.PRESENTED_IMAGE_SIMPLE} />
        )}
      </Space>
    </Card>
  );
}
