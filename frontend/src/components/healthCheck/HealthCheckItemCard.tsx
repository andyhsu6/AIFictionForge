/**
 * 红/黄/绿灯白话卡片。
 *
 * 文案规则（英文界面零 CJK 门禁）：
 * - `source === 'quick'`：只用 `healthCheck.items.<code>` 的 i18n 模板，参数来自后端 `params`；
 * - `source === 'deep_ai'`：模型已按当前界面语言生成，直接展示 `title` / `detail`。
 */
import { Card, Space, Tag, Typography } from 'antd';
import { CheckCircleFilled, CloseCircleFilled, ExclamationCircleFilled } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import type { HealthCheckItem } from '../../services/healthCheckApi';
import { tDynamic } from './translate';

const { Text } = Typography;

const SEVERITY_COLOR: Record<HealthCheckItem['severity'], string> = {
  green: 'success',
  yellow: 'warning',
  red: 'error',
};

const SEVERITY_ICON: Record<HealthCheckItem['severity'], React.ReactNode> = {
  green: <CheckCircleFilled style={{ color: '#52c41a' }} />,
  yellow: <ExclamationCircleFilled style={{ color: '#faad14' }} />,
  red: <CloseCircleFilled style={{ color: '#ff4d4f' }} />,
};

export interface HealthCheckItemCardProps {
  item: HealthCheckItem;
  /** 卡片右下角的自定义操作（如「本书放行」逐词按钮）。 */
  extra?: React.ReactNode;
  onClickAction?: () => void;
}

interface TermParam {
  term: string;
  count?: number;
  chapters?: number[];
}

function readTerms(params: Record<string, unknown>): TermParam[] {
  const terms = params.terms;
  if (!Array.isArray(terms)) return [];
  return terms
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
    .map((entry) => ({
      term: String(entry.term ?? ''),
      count: entry.count === undefined ? undefined : Number(entry.count),
      chapters: Array.isArray(entry.chapters) ? entry.chapters.map(Number) : undefined,
    }))
    .filter((entry) => entry.term);
}

export default function HealthCheckItemCard({ item, extra, onClickAction }: HealthCheckItemCardProps) {
  const { t } = useTranslation('healthCheck');
  const isDeep = item.source === 'deep_ai';
  const title = isDeep
    ? item.title || tDynamic(t, `items.${item.code}.title`)
    : tDynamic(t, `items.${item.code}.title`, item.params);
  const hint = isDeep ? item.detail : tDynamic(t, `items.${item.code}.hint`, item.params);
  const terms = readTerms(item.params);
  // 后端给的是完整键（如 `actions.open_lexicon_config`），这里不再拼前缀。
  const actionLabel = item.action_code ? tDynamic(t, item.action_code) : null;

  return (
    <Card
      size="small"
      style={{ marginBottom: 8 }}
      styles={{ body: { padding: '10px 12px' } }}
    >
      <Space align="start" size={8} style={{ width: '100%', justifyContent: 'space-between' }}>
        <Space align="start" size={8}>
          {SEVERITY_ICON[item.severity]}
          <div>
            <Text strong>{title}</Text>
            {hint ? (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {hint}
                </Text>
              </div>
            ) : null}
            {terms.length ? (
              <Space size={[4, 4]} wrap style={{ marginTop: 6 }}>
                {terms.map((entry) => (
                  <Tag key={entry.term} color={SEVERITY_COLOR[item.severity]}>
                    {entry.term}
                    {entry.count ? ` ×${entry.count}` : ''}
                  </Tag>
                ))}
              </Space>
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
