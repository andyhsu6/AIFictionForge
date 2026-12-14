/**
 * 红/黄/绿/技术详情卡片。
 *
 * 文案规则（英文界面零 CJK 门禁）：
 * - `source === 'quick'`：只用 `healthCheck.items.<code>` 的 i18n 模板，参数来自后端 `params`；
 * - `source === 'deep_ai'`：模型已按当前界面语言生成，直接展示 `title` / `detail`。
 * - 证据区只渲染后端 `evidence` 的结构化字段（章节、词、块键、定位符），不拼接后端文案。
 */
import { App, Button, Card, Space, Tag, Typography } from 'antd';
import {
  CheckCircleFilled,
  CloseCircleFilled,
  CopyOutlined,
  ExclamationCircleFilled,
  InfoCircleFilled,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import type { HealthCheckItem } from '../../services/healthCheckApi';
import { tDynamic } from './translate';

const { Text } = Typography;

const SEVERITY_COLOR: Record<HealthCheckItem['severity'], string> = {
  green: 'success',
  yellow: 'warning',
  red: 'error',
  info: 'default',
};

const SEVERITY_ICON: Record<HealthCheckItem['severity'], React.ReactNode> = {
  green: <CheckCircleFilled style={{ color: '#52c41a' }} />,
  yellow: <ExclamationCircleFilled style={{ color: '#faad14' }} />,
  red: <CloseCircleFilled style={{ color: '#ff4d4f' }} />,
  info: <InfoCircleFilled style={{ color: '#1677ff' }} />,
};

export interface HealthCheckItemCardProps {
  item: HealthCheckItem;
  /** 跳转章节详情所需（`/project/:projectId/chapters?chapterId=`）。 */
  projectId: string;
  /** 卡片右下角的自定义操作（如旧版内联动作）。 */
  extra?: React.ReactNode;
  onClickAction?: () => void;
  /** 词条行内「本书放行」回调；未提供时不渲染该按钮。 */
  onExemptTerm?: (term: string) => void;
  exemptingTerm?: string | null;
}

export default function HealthCheckItemCard({
  item,
  projectId,
  extra,
  onClickAction,
  onExemptTerm,
  exemptingTerm,
}: HealthCheckItemCardProps) {
  const { t } = useTranslation('healthCheck');
  const navigate = useNavigate();
  const { message } = App.useApp();
  const isDeep = item.source === 'deep_ai';
  const title = isDeep
    ? item.title || tDynamic(t, `items.${item.code}.title`)
    : tDynamic(t, `items.${item.code}.title`, item.params);
  const hint = isDeep ? item.detail : tDynamic(t, `items.${item.code}.hint`, item.params);
  // 后端给的是完整键（如 `actions.open_lexicon_config`），这里不再拼前缀。
  const actionLabel = item.action_code ? tDynamic(t, item.action_code) : null;
  const evidence = item.evidence;

  const blockLabel = (key: string): string => {
    const label = tDynamic(t, `blocks.${key}`);
    return label === `blocks.${key}` ? t('blocks.unknown') : label;
  };

  const openChapter = (chapterId: string) => {
    if (!chapterId) return;
    navigate(`/project/${projectId}/chapters?chapterId=${encodeURIComponent(chapterId)}`);
  };

  const copyTerm = async (term: string) => {
    if (!navigator.clipboard?.writeText) {
      message.warning(t('actions.copy_term_failed'));
      return;
    }
    try {
      await navigator.clipboard.writeText(term);
      message.success(t('actions.copy_term'));
    } catch {
      message.warning(t('actions.copy_term_failed'));
    }
  };

  const showExempt = item.code === 'lexicon.genre_hits' && Boolean(onExemptTerm);

  return (
    <Card size="small" style={{ marginBottom: 8 }} styles={{ body: { padding: '10px 12px' } }}>
      <Space align="start" size={8} style={{ width: '100%', justifyContent: 'space-between' }}>
        <Space align="start" size={8} style={{ flex: 1, minWidth: 0 }}>
          {SEVERITY_ICON[item.severity]}
          <div style={{ minWidth: 0 }}>
            <Text strong>{title}</Text>
            {hint ? (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {hint}
                </Text>
              </div>
            ) : null}

            {evidence?.chapters?.length ? (
              <div style={{ marginTop: 6 }}>
                {evidence.chapters.map((chapter) => (
                  <div key={chapter.chapter_id || chapter.chapter_number} style={{ marginBottom: 4 }}>
                    <Tag
                      color={SEVERITY_COLOR[item.severity]}
                      style={{ cursor: 'pointer' }}
                      onClick={() => openChapter(chapter.chapter_id)}
                    >
                      {chapter.char_count != null
                        ? t('evidence.chapterCharsTag', {
                            number: chapter.chapter_number,
                            chars: chapter.char_count,
                          })
                        : t('evidence.chapterTag', {
                            number: chapter.chapter_number,
                            hits: chapter.hit_count,
                          })}
                    </Tag>
                    {chapter.samples.map((sample) => (
                      <Tag key={`${chapter.chapter_id}-${sample}`}>
                        {sample}
                        {item.code === 'lexicon.style_warnings' ? (
                          <CopyOutlined
                            role="button"
                            aria-label={t('actions.copy_term')}
                            style={{ marginLeft: 4, cursor: 'pointer' }}
                            onClick={(event) => {
                              event.stopPropagation();
                              void copyTerm(sample);
                            }}
                          />
                        ) : null}
                      </Tag>
                    ))}
                  </div>
                ))}
                {evidence.more_chapters > 0 ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {t('evidence.moreChapters', { total: evidence.more_chapters })}
                  </Text>
                ) : null}
              </div>
            ) : null}

            {evidence?.chapter_id && !evidence.chapters.length ? (
              <div style={{ marginTop: 6 }}>
                <Tag
                  color={SEVERITY_COLOR[item.severity]}
                  style={{ cursor: 'pointer' }}
                  onClick={() => openChapter(evidence.chapter_id ?? '')}
                >
                  {t('evidence.chapterLabel', {
                    number: evidence.chapter_number ?? '-',
                  })}
                </Tag>
              </div>
            ) : null}

            {evidence?.terms?.length ? (
              <div style={{ marginTop: 6 }}>
                {evidence.terms.map((term) => (
                  <div key={term.term} style={{ marginBottom: 4 }}>
                    <Tag color={SEVERITY_COLOR[item.severity]}>
                      {term.term} ×{term.count}
                    </Tag>
                    {term.chapters.map((chapter) => (
                      <Tag
                        key={`${term.term}-${chapter.chapter_id}`}
                        style={{ cursor: 'pointer' }}
                        onClick={() => openChapter(chapter.chapter_id)}
                      >
                        {t('evidence.chapterLabel', { number: chapter.chapter_number })}
                      </Tag>
                    ))}
                    {term.more_chapters > 0 ? (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {t('evidence.moreChapters', { total: term.more_chapters })}
                      </Text>
                    ) : null}
                    {showExempt && onExemptTerm ? (
                      <Button
                        size="small"
                        type="link"
                        loading={exemptingTerm === term.term}
                        onClick={() => onExemptTerm(term.term)}
                      >
                        {t('actions.exempt_term_named', { term: term.term })}
                      </Button>
                    ) : null}
                  </div>
                ))}
                {evidence.more_terms > 0 ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {t('evidence.moreTerms', { total: evidence.more_terms })}
                  </Text>
                ) : null}
              </div>
            ) : null}

            {evidence?.pairs?.length || evidence?.block_keys?.length ? (
              <div style={{ marginTop: 6 }}>
                {evidence.pairs.map(([a, b]) => (
                  <div key={`${a}-${b}`}>
                    <Tag>{blockLabel(a)}</Tag>
                    <Text type="secondary">↔</Text>
                    <Tag>{blockLabel(b)}</Tag>
                  </div>
                ))}
                {!evidence.pairs.length
                  ? evidence.block_keys.map((key) => (
                      <Tag key={key}>{blockLabel(key)}</Tag>
                    ))
                  : null}
              </div>
            ) : null}

            {evidence?.ban_zone_lines?.length ? (
              <div style={{ marginTop: 6 }}>
                {evidence.ban_zone_lines.map((line) => (
                  <div key={line}>
                    <Text style={{ fontSize: 12 }}>· {line}</Text>
                  </div>
                ))}
              </div>
            ) : null}

            {evidence?.world_fields?.length ? (
              <div style={{ marginTop: 6 }}>
                {evidence.world_fields.map((field) => (
                  <Tag key={field} color={SEVERITY_COLOR[item.severity]}>
                    {tDynamic(t, `evidence.worldField.${field}`)}
                  </Tag>
                ))}
              </div>
            ) : null}

            {evidence?.excess_chars != null ? (
              <div style={{ marginTop: 6 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {t('evidence.excessChars', { total: evidence.excess_chars })}
                </Text>
              </div>
            ) : null}

            {evidence?.names?.length ? (
              <div style={{ marginTop: 6 }}>
                {evidence.names.map((name) => (
                  <Tag key={name}>{name}</Tag>
                ))}
                {evidence.more_names > 0 ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {t('evidence.moreNames', { total: evidence.more_names })}
                  </Text>
                ) : null}
              </div>
            ) : null}

            {evidence?.missing_target ? (
              <div style={{ marginTop: 6 }}>
                <Tag color={SEVERITY_COLOR[item.severity]}>
                  {tDynamic(t, `evidence.missing.${evidence.missing_target}`)}
                </Tag>
              </div>
            ) : null}

            {evidence?.reason ? (
              <div style={{ marginTop: 6 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {tDynamic(t, `evidence.reason.${evidence.reason}`)}
                </Text>
              </div>
            ) : null}
          </div>
        </Space>
        <Space size={4} wrap>
          {actionLabel && onClickAction ? (
            <a onClick={onClickAction} role="button">
              {actionLabel}
            </a>
          ) : actionLabel ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {actionLabel}
            </Text>
          ) : null}
          {extra}
        </Space>
      </Space>
    </Card>
  );
}
