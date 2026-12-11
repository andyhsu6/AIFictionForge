import { useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Checkbox, Collapse, Drawer, Input, Modal, Segmented, Space, Tag, Typography } from 'antd';
import { useTranslation } from 'react-i18next';
import { profileRefreshApi } from '../services/profileRefreshService';
import type {
  RefreshApplyResult,
  RefreshApplySelection,
  RefreshEntity,
  RefreshField,
  RefreshPlan,
} from '../services/profileRefreshService';
import { summarizeFieldChange } from '../utils/profileFieldDiff';
import type { FieldChangeSummary } from '../utils/profileFieldDiff';

type FieldDecisionMode = 'keep' | 'ai' | 'edit';

interface FieldDecision {
  mode: FieldDecisionMode;
  customText?: string;
}

/** 有非空 AI 建议的 add/change/preserved 行支持三态操作，其余（空新值 preserved / same / rejected）只读。 */
function isActionableField(field: RefreshField): boolean {
  return (field.action === 'add' || field.action === 'change' || field.action === 'preserved')
    && Boolean(field.new?.trim());
}

/** 实体级全选仅控制 add/change 行，避免一键覆写 preserved 保护字段。 */
function isBulkSelectableField(field: RefreshField): boolean {
  return (field.action === 'add' || field.action === 'change') && Boolean(field.new?.trim());
}

function hasQualityWarnings(field: RefreshField): boolean {
  return field.action === 'change' && Array.isArray(field.quality_warnings) && field.quality_warnings.length > 0;
}

function defaultFieldMode(field: RefreshField): FieldDecisionMode {
  if (field.action === 'add') return 'ai';
  if (field.action === 'change') return hasQualityWarnings(field) ? 'keep' : 'ai';
  return 'keep';
}

function selectionKey(entityId: string, field: string): string {
  return `${entityId}:${field}`;
}

/**
 * 折叠态的变化摘要：
 * - delta（高相似、列表式增删）：只显示「− 删除片段 / ＋ 新增片段」；
 * - rewrite（整段重写）：只显示字数变化，避免满屏红绿碎片。
 */
function ChangeSummaryLine({ summary }: { summary: FieldChangeSummary }) {
  const { t } = useTranslation('profileRefresh');
  const removed = summary.removed.join('、');
  const added = summary.added.join('、');
  if (summary.mode === 'rewrite' || (!removed && !added)) {
    return (
      <Typography.Text type="secondary">
        {t('rewritten', { old: summary.oldLength, new: summary.newLength })}
      </Typography.Text>
    );
  }
  return (
    <>
      {removed && <span style={{ color: 'var(--color-error)' }}>− {removed}</span>}
      {removed && added && <span>{'  '}</span>}
      {added && <span style={{ color: 'var(--color-success)' }}>＋ {added}</span>}
    </>
  );
}

/** 展开态：旧/新两栏对照（桌面并排、移动端堆叠），长文自动换行。 */
function OldNewBlocks({
  oldLabel,
  newLabel,
  oldText,
  newText,
  isMobile,
}: {
  oldLabel: string;
  newLabel: string;
  oldText: string | null;
  newText: string | null;
  isMobile: boolean;
}) {
  const { t } = useTranslation('profileRefresh');
  const blocks = [
    { label: oldLabel, text: oldText || t('emptyValue'), color: 'var(--color-error)' },
    { label: newLabel, text: newText || t('emptyValue'), color: 'var(--color-success)' },
  ];
  return (
    <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', gap: 12, width: '100%', minWidth: 0 }}>
      {blocks.map(block => (
        <div
          key={block.label}
          style={{ flex: 1, minWidth: 0, borderLeft: `2px solid ${block.color}`, paddingLeft: 8 }}
        >
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{block.label}</Typography.Text>
          <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', marginTop: 2 }}>{block.text}</div>
        </div>
      ))}
    </div>
  );
}

interface RefreshDiffModalProps {
  open: boolean;
  projectId?: string;
  plan: RefreshPlan;
  applying: boolean;
  result: RefreshApplyResult | null;
  onCancel: () => void;
  /** 只应用用户选中（采用 AI 或融合编辑）的字段。 */
  onApply: (selection: RefreshApplySelection[]) => void;
}

const ACTION_COLORS = {
  add: 'blue',
  change: 'orange',
  preserved: 'default',
  rejected: 'red',
  same: 'default',
} as const;

const REJECTION_KEYS = [
  'quote_not_found',
  'quote_invalid',
  'field_invalid',
  'claim_invalid',
  'chapter_invalid',
  'inferred_not_allowed',
  'org_personality_dropped',
  'org_preferences_dropped',
] as const;

export default function RefreshDiffModal({
  open,
  projectId,
  plan,
  applying,
  result,
  onCancel,
  onApply,
}: RefreshDiffModalProps) {
  const { t } = useTranslation('profileRefresh');
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [isMobile, setIsMobile] = useState(() => window.innerWidth <= 768);

  // 可操作字段的三态决策表，key = `${entityId}:${field}`。
  const defaultDecisions = useMemo(() => {
    const next: Record<string, FieldDecision> = {};
    for (const entity of plan.entities) {
      for (const field of entity.fields) {
        if (isActionableField(field)) {
          next[selectionKey(entity.id, field.field)] = { mode: defaultFieldMode(field) };
        }
      }
    }
    return next;
  }, [plan]);

  const [decisions, setDecisions] = useState<Record<string, FieldDecision>>(() => ({ ...defaultDecisions }));
  const [mergingKeys, setMergingKeys] = useState<Record<string, boolean>>({});
  const planSessionRef = useRef(0);
  const mergeRequestSeqRef = useRef<Record<string, number>>({});

  useEffect(() => {
    const handleResize = () => setIsMobile(window.innerWidth <= 768);
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  // open/plan 变化时重置展开态、决策态与在途融合请求序号。
  useEffect(() => {
    planSessionRef.current += 1;
    mergeRequestSeqRef.current = {};
    setMergingKeys({});
    if (!open) return;
    setExpanded({});
    setDecisions({ ...defaultDecisions });
  }, [open, defaultDecisions]);

  const bumpMergeSeq = (fieldKey: string): number => {
    const next = (mergeRequestSeqRef.current[fieldKey] ?? 0) + 1;
    mergeRequestSeqRef.current[fieldKey] = next;
    return next;
  };

  const clearMergingKey = (fieldKey: string) => {
    setMergingKeys(current => {
      if (!current[fieldKey]) return current;
      const next = { ...current };
      delete next[fieldKey];
      return next;
    });
  };

  const setFieldMode = (fieldKey: string, field: RefreshField, nextMode: FieldDecisionMode) => {
    bumpMergeSeq(fieldKey);
    clearMergingKey(fieldKey);
    setDecisions(current => {
      const prev = current[fieldKey] ?? { mode: defaultFieldMode(field) };
      const next: FieldDecision = { ...prev, mode: nextMode };
      if (nextMode === 'edit' && next.customText === undefined) {
        next.customText = field.old || field.new || '';
      }
      return { ...current, [fieldKey]: next };
    });
  };

  const updateCustomText = (fieldKey: string, text: string) => {
    bumpMergeSeq(fieldKey);
    clearMergingKey(fieldKey);
    setDecisions(current => {
      const prev = current[fieldKey] ?? { mode: 'edit' as const };
      return { ...current, [fieldKey]: { ...prev, mode: 'edit', customText: text } };
    });
  };

  const handleAiMerge = async (entityId: string, field: RefreshField) => {
    if (!projectId) return;
    if (!field.old?.trim() || !field.new?.trim()) return;
    const fieldKey = selectionKey(entityId, field.field);
    const session = planSessionRef.current;
    const seq = bumpMergeSeq(fieldKey);
    setMergingKeys(current => ({ ...current, [fieldKey]: true }));
    try {
      const res = await profileRefreshApi.mergeField(projectId, {
        entity_id: entityId,
        field: field.field,
        old_value: field.old ?? '',
        new_value: field.new ?? '',
      });
      if (planSessionRef.current !== session || mergeRequestSeqRef.current[fieldKey] !== seq) return;
      setDecisions(current => {
        const existing = current[fieldKey];
        if (!existing || existing.mode !== 'edit') return current;
        return { ...current, [fieldKey]: { ...existing, customText: res.merged_text } };
      });
    } catch {
      // 拦截器已展示本地化错误
    } finally {
      if (planSessionRef.current === session && mergeRequestSeqRef.current[fieldKey] === seq) {
        clearMergingKey(fieldKey);
      }
    }
  };

  const actionableKeys = Object.keys(defaultDecisions);
  const selectedCount = actionableKeys.filter(key => {
    const mode = decisions[key]?.mode;
    return mode === 'ai' || mode === 'edit';
  }).length;
  const hasEmptyEdit = actionableKeys.some(
    key => decisions[key]?.mode === 'edit' && !(decisions[key]?.customText ?? '').trim(),
  );
  const isAnyMerging = Object.values(mergingKeys).some(Boolean);
  const applyDisabled = selectedCount === 0 || hasEmptyEdit || isAnyMerging;

  const applySelection = () => {
    if (applyDisabled) return;
    const selection: RefreshApplySelection[] = [];
    for (const entity of plan.entities) {
      const fields: string[] = [];
      const overrides: Record<string, string> = {};
      for (const field of entity.fields) {
        if (!isActionableField(field)) continue;
        const fieldKey = selectionKey(entity.id, field.field);
        const decision = decisions[fieldKey];
        if (!decision || decision.mode === 'keep') continue;
        if (!fields.includes(field.field)) fields.push(field.field);
        if (decision.mode === 'edit') {
          overrides[field.field] = (decision.customText ?? '').trim();
        }
      }
      if (fields.length > 0) {
        const item: RefreshApplySelection = { entity_id: entity.id, fields };
        if (Object.keys(overrides).length > 0) item.overrides = overrides;
        selection.push(item);
      }
    }
    onApply(selection);
  };

  // 后端可能跳过部分批次（如上游超时/内容审核）；旧计划没有 `skipped` 字段。
  const skippedBatches = plan.skipped ?? [];
  const skippedBatchCount = plan.summary.skipped_batches || skippedBatches.length;
  const skippedChapters = Array.from(
    new Set(skippedBatches.flatMap(batch => batch.chapter_numbers ?? [])),
  ).sort((a, b) => a - b);
  const skippedReasons = Array.from(new Set(skippedBatches.map(batch => batch.code)))
    .map(code => t(`skipReasons.${code}`, { defaultValue: code }))
    .join('、');
  const hasSkippedBatches = skippedBatchCount > 0 || skippedBatches.length > 0;
  const hasAnyQualityWarnings = plan.entities.some(entity => entity.fields.some(hasQualityWarnings));
  const hasNoSnapshotPreserved = (plan.summary.preserved_no_snapshot ?? 0) > 0
    || plan.entities.some(entity =>
      entity.fields.some(field => field.action === 'preserved' && field.preserved_reason === 'no_snapshot'),
    );

  const content = (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <Alert type="info" showIcon message={t('scopeNotice')} style={{ position: 'sticky', top: 0, zIndex: 2 }} />
      {result ? (
        <Alert
          type="success"
          showIcon
          message={t('applyResult', { applied: result.applied, skipped: result.stale.length })}
          description={(
            <>
              <div>{t('fieldsWritten', { count: result.fields_written })}</div>
              {result.facts_merged > 0 && <div>{t('factsMerged', { count: result.facts_merged })}</div>}
            </>
          )}
        />
      ) : (
        <>
          {hasSkippedBatches && (
            <Alert
              type="warning"
              showIcon
              message={t('skippedBatches', {
                count: skippedBatchCount,
                chapters: skippedChapters.join('、') || '—',
                reasons: skippedReasons || '—',
              })}
            />
          )}
          {hasAnyQualityWarnings && (
            <Alert type="warning" showIcon message={t('qualityWarningNotice')} />
          )}
          {hasNoSnapshotPreserved && (
            <Alert type="info" showIcon message={t('noSnapshotNotice')} />
          )}
          <Space wrap size={[8, 8]}>
            <Tag color="blue">{t('summary.add', { count: plan.summary.add })}</Tag>
            <Tag color="orange">{t('summary.change', { count: plan.summary.change })}</Tag>
            <Tag>{t('summary.preserved', { count: plan.summary.preserved })}</Tag>
            <Tag color="red">{t('summary.rejected', { count: plan.summary.rejected })}</Tag>
            <Tag>{t('summary.same', { count: plan.summary.same })}</Tag>
          </Space>
          {plan.entities.length === 0 ? (
            <Typography.Text type="secondary">{t('emptyDiff')}</Typography.Text>
          ) : plan.entities.map((entity: RefreshEntity) => {
            const entityKeys = Array.from(new Set(
              entity.fields.filter(isBulkSelectableField).map(field => selectionKey(entity.id, field.field)),
            ));
            const entitySelectedCount = entityKeys.filter(key => {
              const mode = decisions[key]?.mode;
              return mode === 'ai' || mode === 'edit';
            }).length;
            const entityAllSelected = entityKeys.length > 0 && entitySelectedCount === entityKeys.length;
            const entityIndeterminate = entitySelectedCount > 0 && !entityAllSelected;
            const toggleEntity = () => {
              const targetMode: FieldDecisionMode = entityAllSelected ? 'keep' : 'ai';
              setDecisions(current => {
                const next = { ...current };
                for (const key of entityKeys) {
                  const existing = next[key];
                  if (existing?.mode === 'edit') continue;
                  next[key] = { ...existing, mode: targetMode };
                }
                return next;
              });
            };
            return (
              <section key={entity.id} style={{ width: '100%', minWidth: 0, boxSizing: 'border-box', overflow: 'hidden', border: '1px solid var(--color-border-secondary)', borderRadius: 8, padding: 12 }}>
                <Space size={8} align="center">
                  {entityKeys.length > 0 && (
                    <Checkbox
                      checked={entityAllSelected}
                      indeterminate={entityIndeterminate}
                      onChange={toggleEntity}
                      aria-label={t('selectEntity', { name: entity.name })}
                    />
                  )}
                  <Typography.Text strong>{entity.name}</Typography.Text>
                </Space>
                <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 10 }}>
                  {entity.fields.map((field, index) => {
                    const key = `${entity.id}:${index}`;
                    const isChange = field.action === 'change';
                    const isRejected = field.action === 'rejected';
                    const isPreserved = field.action === 'preserved';
                    const isActionable = isActionableField(field);
                    const fieldKey = selectionKey(entity.id, field.field);
                    const decision = isActionable ? (decisions[fieldKey] ?? { mode: defaultFieldMode(field) }) : undefined;
                    const fieldLabel = t(`fields.${field.field}`, { defaultValue: field.field });
                    const changeSummary = isChange ? summarizeFieldChange(field.old, field.new) : null;
                    const value = isPreserved
                      ? field.old || t('emptyValue')
                      : field.action === 'same'
                        ? field.old || t('emptyValue')
                        : [field.old || t('emptyValue'), field.new || t('emptyValue')].join(' → ');
                    const isExpanded = expanded[key] ?? false;
                    const toggle = () => setExpanded(current => ({ ...current, [key]: !isExpanded }));
                    const actionTagLabel = isPreserved
                      ? field.preserved_reason === 'no_snapshot'
                        ? t('actions.preservedNoSnapshot')
                        : field.preserved_reason === 'user_edited'
                          ? t('actions.preservedUserEdited')
                          : t('actions.preserved')
                      : t(`actions.${field.action}`);
                    const showPreservedOldNew = isPreserved && isActionable && decision && decision.mode !== 'keep' && isExpanded;
                    const customText = decision?.customText ?? '';
                    const isEmptyEdit = decision?.mode === 'edit' && !customText.trim();
                    const isMerging = Boolean(mergingKeys[fieldKey]);
                    const canAiMerge = Boolean(projectId && field.old?.trim() && field.new?.trim());
                    return (
                      <div key={key} style={{ minWidth: 0 }}>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6 }}>
                          <Space size={6} wrap>
                            <Typography.Text type="secondary">{fieldLabel}</Typography.Text>
                            <Tag color={ACTION_COLORS[field.action]}>{actionTagLabel}</Tag>
                            {hasQualityWarnings(field) && field.quality_warnings!.map(code => (
                              <Tag color="gold" key={code}>
                                {t(`qualityWarnings.${code}`, { defaultValue: code })}
                              </Tag>
                            ))}
                          </Space>
                          {isActionable && decision && (
                            <span
                              role="radiogroup"
                              aria-label={t('fieldActionAria', { field: fieldLabel })}
                              onClick={event => event.stopPropagation()}
                            >
                              <Segmented
                                name={fieldKey}
                                size="small"
                                value={decision.mode}
                                onChange={val => setFieldMode(fieldKey, field, val as FieldDecisionMode)}
                                options={[
                                  { label: t('decisions.keep'), value: 'keep' },
                                  { label: t('decisions.ai'), value: 'ai' },
                                  { label: t('decisions.edit'), value: 'edit' },
                                ]}
                              />
                            </span>
                          )}
                        </div>
                        <div
                          onClick={toggle}
                          style={{
                            width: '100%',
                            maxWidth: '100%',
                            boxSizing: 'border-box',
                            margin: '4px 0 0',
                            cursor: 'pointer',
                            overflowWrap: 'anywhere',
                            whiteSpace: isExpanded ? 'normal' : 'nowrap',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            display: 'block',
                          }}
                          title={t('expandValue')}
                        >
                          {(isChange && isExpanded) || showPreservedOldNew ? (
                            <OldNewBlocks
                              oldLabel={t('oldValue')}
                              newLabel={t('newValue')}
                              oldText={field.old}
                              newText={field.new}
                              isMobile={isMobile}
                            />
                          ) : isChange && changeSummary ? (
                            <ChangeSummaryLine summary={changeSummary} />
                          ) : isRejected && isExpanded ? (
                            <OldNewBlocks
                              oldLabel={t('currentValue')}
                              newLabel={t('discardedSuggestion')}
                              oldText={field.old}
                              newText={field.new}
                              isMobile={isMobile}
                            />
                          ) : isRejected ? (
                            <Typography.Text type="secondary">
                              {t('discardedSuggestion')}：{field.new || t('emptyValue')}
                            </Typography.Text>
                          ) : (
                            value
                          )}
                        </div>
                        {isPreserved && field.new && (!isActionable || decision?.mode === 'keep') && (
                          <Typography.Text type="secondary" style={{ display: 'block', marginTop: 4, overflowWrap: 'anywhere' }}>
                            {t('aiSuggestion', { suggestion: field.new })}
                          </Typography.Text>
                        )}
                        {isActionable && decision?.mode === 'edit' && (
                          <div
                            style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}
                            onClick={event => event.stopPropagation()}
                          >
                            <Input.TextArea
                              autoSize={{ minRows: 2, maxRows: 6 }}
                              value={customText}
                              onChange={event => updateCustomText(fieldKey, event.target.value)}
                              placeholder={t('fusion.placeholder')}
                              status={isEmptyEdit ? 'error' : undefined}
                            />
                            <Space wrap size={6}>
                              {canAiMerge && (
                                <Button
                                  size="small"
                                  type="primary"
                                  ghost
                                  loading={isMerging}
                                  onClick={() => void handleAiMerge(entity.id, field)}
                                >
                                  {isMerging ? t('fusion.merging') : t('fusion.aiMerge')}
                                </Button>
                              )}
                              {Boolean(field.old?.trim()) && (
                                <Button
                                  size="small"
                                  onClick={() => updateCustomText(fieldKey, field.old ?? '')}
                                >
                                  {t('fusion.resetOld')}
                                </Button>
                              )}
                              <Button
                                size="small"
                                onClick={() => updateCustomText(fieldKey, field.new ?? '')}
                              >
                                {t('fusion.resetAi')}
                              </Button>
                            </Space>
                            {isEmptyEdit && (
                              <Typography.Text type="danger" style={{ fontSize: 12 }}>
                                {t('fusion.emptyError')}
                              </Typography.Text>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
                {REJECTION_KEYS.some(key => (entity.stats[key] || 0) > 0) && (
                  <Collapse
                    ghost
                    size="small"
                    style={{ marginTop: 8 }}
                    items={[{
                      key: 'reasons',
                      label: t('rejectionReasons'),
                      children: (
                        <Space wrap>
                          {REJECTION_KEYS.filter(key => (entity.stats[key] || 0) > 0).map(key => (
                            <Tag color="red" key={key}>{t(`reasons.${key}`)} {entity.stats[key]}</Tag>
                          ))}
                        </Space>
                      ),
                    }]}
                  />
                )}
              </section>
            );
          })}
        </>
      )}
    </div>
  );

  const applyButtonLabel = t('applySelected', { count: selectedCount });

  const footer = result ? (
    <Button type="primary" onClick={onCancel}>{t('close')}</Button>
  ) : isMobile ? (
    <Space direction="vertical" style={{ width: '100%' }}>
      <Button block onClick={onCancel}>{t('cancel')}</Button>
      <Button block type="primary" loading={applying} onClick={applySelection} disabled={applyDisabled}>
        {applyButtonLabel}
      </Button>
    </Space>
  ) : (
    <Space>
      <Button onClick={onCancel}>{t('cancel')}</Button>
      <Button type="primary" loading={applying} onClick={applySelection} disabled={applyDisabled}>
        {applyButtonLabel}
      </Button>
    </Space>
  );

  if (isMobile) {
    return (
      <Drawer
        title={t('diffTitle')}
        open={open}
        onClose={onCancel}
        placement="bottom"
        height="100%"
        styles={{ body: { overflowY: 'auto' }, footer: { display: 'flex', justifyContent: 'flex-end' } }}
        footer={footer}
      >
        {content}
      </Drawer>
    );
  }

  return (
    <Modal
      title={t('diffTitle')}
      open={open}
      onCancel={onCancel}
      width={760}
      footer={footer}
      styles={{ body: { maxHeight: '70vh', overflowY: 'auto' } }}
    >
      {content}
    </Modal>
  );
}
