import { useEffect, useMemo, useState } from 'react';
import { Alert, Button, Empty, Input, Space, Typography } from 'antd';
import axios from 'axios';
import { useTranslation } from 'react-i18next';

const { Text } = Typography;

interface TemplatePreviewPanelProps {
  templateKey: string;
  templateContent: string;
  parameters?: string | null;
  requiredPlaceholders?: string[];
}

function parseParameterNames(raw?: string | null): string[] {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed)
      ? parsed.filter((item): item is string => typeof item === 'string')
      : [];
  } catch {
    return [];
  }
}

function extractPlaceholders(content: string): string[] {
  const found = new Set<string>();
  const matcher = /\{([A-Za-z_][A-Za-z0-9_]*)\}/g;
  let match: RegExpExecArray | null;
  while ((match = matcher.exec(content)) !== null) {
    // 跳过 JSON 示例里的 {{...}} 转义
    if (match.index > 0 && content[match.index - 1] === '{') continue;
    if (content[match.index + match[0].length] === '}') continue;
    found.add(match[1]);
  }
  return Array.from(found);
}

export default function TemplatePreviewPanel({
  templateKey,
  templateContent,
  parameters,
  requiredPlaceholders = [],
}: TemplatePreviewPanelProps) {
  const { t } = useTranslation('promptTemplates');
  const names = useMemo(() => {
    const merged = [
      ...requiredPlaceholders,
      ...parseParameterNames(parameters),
      ...extractPlaceholders(templateContent ?? ''),
    ];
    return Array.from(new Set(merged));
  }, [parameters, requiredPlaceholders, templateContent]);
  const namesKey = names.join('|');

  const [values, setValues] = useState<Record<string, string>>({});
  const [rendered, setRendered] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    setValues((prev) => {
      const next: Record<string, string> = {};
      for (const name of names) {
        next[name] = prev[name] ?? `示例${name}`;
      }
      return next;
    });
    setRendered('');
    setError(null);
    // names 由 namesKey 稳定标识
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [namesKey, templateKey]);

  const handleRender = async () => {
    try {
      setLoading(true);
      setError(null);
      const response = await axios.post<{
        success: boolean;
        rendered_content: string | null;
        error?: string;
      }>(`/api/prompt-templates/${templateKey}/preview`, {
        template_content: templateContent,
        parameters: values,
      });
      if (response.data.success) {
        setRendered(response.data.rendered_content ?? '');
      } else {
        setRendered('');
        setError(response.data.error || t('preview.failed'));
      }
    } catch (err: unknown) {
      const e = err as { response?: { data?: { detail?: string } } };
      setError(e.response?.data?.detail || t('preview.failed'));
    } finally {
      setLoading(false);
    }
  };

  return (
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      <Text type="secondary">{t('preview.fillHint')}</Text>
      {names.length === 0 ? (
        <Empty description={t('preview.noParams')} />
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))', gap: 12 }}>
          {names.map((name) => (
            <div key={name}>
              <label style={{ display: 'block', marginBottom: 4, fontSize: 12, fontWeight: 500 }}>
                {name}
              </label>
              <Input
                size="small"
                value={values[name] ?? ''}
                onChange={(event) =>
                  setValues((prev) => ({ ...prev, [name]: event.target.value }))
                }
              />
            </div>
          ))}
        </div>
      )}

      <Button type="primary" loading={loading} onClick={handleRender}>
        {t('preview.render')}
      </Button>

      {error && <Alert type="error" showIcon message={error} />}
      {rendered && (
        <pre
          style={{
            maxHeight: 360,
            overflow: 'auto',
            padding: 12,
            background: 'rgba(0,0,0,0.04)',
            borderRadius: 8,
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            margin: 0,
          }}
        >
          {rendered}
        </pre>
      )}
    </Space>
  );
}
