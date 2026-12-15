import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert,
  App,
  Button,
  Card,
  Collapse,
  Empty,
  Input,
  InputNumber,
  Select,
  Space,
  Spin,
  Table,
  Tabs,
  Tag,
  Typography,
  theme,
} from 'antd';
import { ExperimentOutlined, PlayCircleOutlined } from '@ant-design/icons';
import axios from 'axios';
import { useTranslation } from 'react-i18next';

const { Text, Paragraph } = Typography;
const { TextArea } = Input;

const SCENES = [
  'chapter_generation',
  'chapter_rewrite',
  'partial_continue',
  'plot_analysis',
  'outline_continue',
] as const;
type Scene = (typeof SCENES)[number];

const BLOCK_KEYS = [
  'base_template',
  'style_content',
  'style_anchors',
  'style_tail',
  'project_overlays',
  'world_hard_limits',
  'world_context',
  'full_book_context',
  'volume_context',
  'continuity_anchor',
  'previous_context',
  'characters',
  'outline',
  'memories',
  'foreshadows',
  'established_names',
  'reference_knowledge',
  'original_content',
  'selected_text',
  'context_before',
  'context_after',
  'analysis_body',
  'recent_outlines',
] as const;

const ANOMALY_CODES = [
  'empty_block',
  'over_budget_block',
  'duplicate_content',
  'source_not_injected',
  'full_book_budget_usage',
  'content_truncated',
] as const;

// 后端 prompt_inspector_service 可能返回的全部降级/预览说明码（新增码必须同步 zh/en 文案）。
const NOTE_CODES = [
  'budget_assumed_from_min_window',
  'memory_service_disabled',
  'legacy_template_blocks',
  'system_prompt_empty',
  'resume_block_not_modeled',
  'content_language_ignored',
  'modification_instructions_placeholder',
  'selection_defaulted_to_placeholder',
  'style_fallback_to_project_default',
  'segment_budget_assumed',
  'plot_analysis_chunked_preview',
  'filter_character_names_override',
  'estimated_tokens_approximate',
] as const;

interface ProjectSummary {
  id: string;
  title: string;
}

interface ChapterSummary {
  id: string;
  chapter_number: number;
  title: string;
}

interface StyleSummary {
  id: number;
  name: string;
  is_default?: boolean;
}

interface PromptBlockStat {
  key: string;
  target: 'system' | 'user';
  char_count: number;
  estimated_tokens: number;
  ratio: number;
  is_empty: boolean;
  is_reserved: boolean;
  skipped_in_dry_run?: boolean;
}

interface PromptAnomaly {
  code: string;
  severity: 'info' | 'warning';
  block_keys: string[];
  detail: string;
}

interface InspectResponse {
  scene: Scene;
  resolved_template_key: string | null;
  system_prompt: string;
  user_prompt: string;
  blocks: PromptBlockStat[];
  anomalies: PromptAnomaly[];
  system_chars: number;
  user_chars: number;
  total_chars: number;
  total_estimated_tokens: number;
  full_book_budget_chars: number;
  budget_source: 'request' | 'cached_window' | 'assumed_min_window';
  window_tokens: number | null;
  notes: string[];
}

interface PromptInspectorTabProps {
  initialProjectId?: string | null;
  initialChapterId?: string | null;
  initialScene?: string | null;
  /** 深链 `?autoRun=1`：项目/章节加载完成后自动跑一次透视（仅一次）。 */
  autoRun?: boolean;
  onSelectionChange?: (selection: {
    projectId: string | null;
    chapterId: string | null;
    scene: Scene;
  }) => void;
}

const isScene = (value: string | null | undefined): value is Scene =>
  Boolean(value) && (SCENES as readonly string[]).includes(value as string);

export default function PromptInspectorTab({
  initialProjectId,
  initialChapterId,
  initialScene,
  autoRun = false,
  onSelectionChange,
}: PromptInspectorTabProps) {
  const { message } = App.useApp();
  const { t } = useTranslation('promptTemplates');
  const tx = t as (key: string, options?: Record<string, unknown>) => string;
  const { token } = theme.useToken();

  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [projectId, setProjectId] = useState<string | null>(null);
  const [chapters, setChapters] = useState<ChapterSummary[]>([]);
  const [chapterId, setChapterId] = useState<string | null>(null);
  const [styles, setStyles] = useState<StyleSummary[]>([]);
  const [styleId, setStyleId] = useState<number | null>(null);
  const [scene, setScene] = useState<Scene>(
    isScene(initialScene) ? initialScene : 'chapter_generation',
  );
  const [budgetChars, setBudgetChars] = useState<number | null>(null);
  const [targetWordCount, setTargetWordCount] = useState<number | null>(null);
  const [contentLanguage, setContentLanguage] = useState<'zh' | 'en' | null>(null);
  const [modificationInstructions, setModificationInstructions] = useState('');
  const [selectedText, setSelectedText] = useState('');
  const [targetChars, setTargetChars] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [response, setResponse] = useState<InspectResponse | null>(null);
  const [loadedProjectId, setLoadedProjectId] = useState<string | null>(null);
  const autoRunRef = useRef(false);

  const chapterRequired = scene !== 'outline_continue';

  const loadProjects = useCallback(async () => {
    try {
      setLoading(true);
      const res = await axios.get('/api/projects');
      const raw = res.data;
      const items: ProjectSummary[] = Array.isArray(raw) ? raw : raw?.items ?? [];
      setProjects(items);
      const preferred =
        initialProjectId && items.some((item) => item.id === initialProjectId)
          ? initialProjectId
          : items[0]?.id ?? null;
      setProjectId(preferred);
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('inspector.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [initialProjectId, message, t]);

  useEffect(() => {
    loadProjects();
  }, [loadProjects]);

  useEffect(() => {
    if (!projectId) {
      setChapters([]);
      setChapterId(null);
      setStyles([]);
      setStyleId(null);
      setLoadedProjectId(null);
      return;
    }
    let cancelled = false;
    const load = async () => {
      try {
        const [chapterRes, styleRes] = await Promise.all([
          axios.get(`/api/chapters/project/${projectId}`),
          axios.get(`/api/writing-styles/project/${projectId}`),
        ]);
        if (cancelled) return;
        const chapterItems: ChapterSummary[] = chapterRes.data?.items ?? [];
        setChapters(chapterItems);
        setChapterId((prev) => {
          if (prev && chapterItems.some((item) => item.id === prev)) return prev;
          if (
            initialChapterId &&
            chapterItems.some((item) => item.id === initialChapterId)
          ) {
            return initialChapterId;
          }
          return chapterItems[0]?.id ?? null;
        });
        const styleItems: StyleSummary[] = styleRes.data?.styles ?? [];
        setStyles(styleItems);
        setStyleId((prev) => {
          if (prev && styleItems.some((item) => item.id === prev)) return prev;
          return styleItems.find((item) => item.is_default)?.id ?? styleItems[0]?.id ?? null;
        });
        setLoadedProjectId(projectId);
      } catch (error: unknown) {
        if (cancelled) return;
        const err = error as { response?: { data?: { detail?: string } } };
        message.error(err.response?.data?.detail || t('inspector.loadFailed'));
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [projectId, initialChapterId, message, t]);

  useEffect(() => {
    // 项目尚未加载时不要把 URL 里的深链 projectId 抹掉。
    if (!projectId) return;
    onSelectionChange?.({ projectId, chapterId, scene });
  }, [projectId, chapterId, scene, onSelectionChange]);

  const runInspect = async () => {
    if (!projectId) {
      message.warning(t('inspector.projectRequired'));
      return;
    }
    if (chapterRequired && !chapterId) {
      message.warning(t('inspector.chapterRequired'));
      return;
    }
    try {
      setLoading(true);
      const payload: Record<string, unknown> = {
        scene,
        project_id: projectId,
      };
      if (chapterRequired) payload.chapter_id = chapterId;
      if (styleId) payload.style_id = styleId;
      if (budgetChars) payload.full_book_budget_chars = budgetChars;
      if (targetWordCount) payload.target_word_count = targetWordCount;
      if (contentLanguage) payload.content_language = contentLanguage;
      if (scene === 'chapter_rewrite' && modificationInstructions.trim()) {
        payload.modification_instructions = modificationInstructions.trim();
      }
      if (scene === 'partial_continue') {
        if (selectedText) payload.selected_text = selectedText;
        if (targetChars) payload.target_chars = targetChars;
      }
      const res = await axios.post<InspectResponse>(
        '/api/prompt-inspector/inspect',
        payload,
      );
      setResponse(res.data);
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('inspector.runFailed'));
    } finally {
      setLoading(false);
    }
  };

  // 深链 autoRun：等目标项目与目标章节都就绪后只跑一次 0-Token 透视。
  useEffect(() => {
    if (!autoRun || autoRunRef.current) return;
    if (!initialProjectId || !projectId) return;
    if (loadedProjectId !== initialProjectId) return;
    if (chapterRequired && (!initialChapterId || chapterId !== initialChapterId)) return;
    autoRunRef.current = true;
    void runInspect();
    // runInspect 依赖当前选择的可变状态，故意只在就绪时触发一次。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    autoRun,
    chapterId,
    chapterRequired,
    initialChapterId,
    initialProjectId,
    loadedProjectId,
    projectId,
  ]);

  const blockLabel = (key: string): string =>
    (BLOCK_KEYS as readonly string[]).includes(key)
      ? tx(`inspector.blocks.${key}`, { defaultValue: key })
      : key;

  const sceneLabel = (value: Scene): string =>
    tx(`inspector.scenes.${value}`, { defaultValue: value });

  const noteLabel = (code: string): string =>
    (NOTE_CODES as readonly string[]).includes(code)
      ? tx(`inspector.notes.${code}`, { defaultValue: code })
      : code;

  const responseNotes = response ? Array.from(new Set(response.notes ?? [])) : [];

  const budgetTag = (() => {
    if (!response) return null;
    if (response.budget_source === 'request') {
      return <Tag color="blue">{t('inspector.budget.request')}</Tag>;
    }
    if (response.budget_source === 'cached_window') {
      return (
        <Tag color="green">
          {tx('inspector.budget.cachedWindow', {
            tokens: response.window_tokens ?? 0,
          })}
        </Tag>
      );
    }
    return <Tag color="orange">{t('inspector.budget.assumedMinWindow')}</Tag>;
  })();

  const blockColumns = [
    {
      title: t('inspector.columns.block'),
      dataIndex: 'key',
      key: 'key',
      render: (key: string, row: PromptBlockStat) => (
        <Space size={4} wrap>
          <Text>{blockLabel(key)}</Text>
          {row.target === 'system' && <Tag color="geekblue">{t('inspector.target.system')}</Tag>}
          {row.is_reserved && <Tag>{t('inspector.reserved')}</Tag>}
          {row.skipped_in_dry_run ? (
            <Tag color="blue">{t('inspector.skippedInDryRun')}</Tag>
          ) : (
            row.is_empty && <Tag color="default">{t('inspector.empty')}</Tag>
          )}
        </Space>
      ),
    },
    {
      title: t('inspector.columns.chars'),
      dataIndex: 'char_count',
      key: 'char_count',
      width: 96,
    },
    {
      title: t('inspector.columns.tokens'),
      dataIndex: 'estimated_tokens',
      key: 'estimated_tokens',
      width: 110,
    },
    {
      title: t('inspector.columns.ratio'),
      dataIndex: 'ratio',
      key: 'ratio',
      width: 180,
      render: (ratio: number) => (
        <div
          style={{ height: 8, borderRadius: 4, background: token.colorFillSecondary }}
          aria-label={`ratio-${Math.round(ratio * 100)}`}
        >
          <div
            style={{
              width: `${Math.min(100, Math.round(ratio * 100))}%`,
              height: '100%',
              borderRadius: 4,
              background: token.colorPrimary,
            }}
          />
        </div>
      ),
    },
  ];

  return (
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      <Card variant="borderless" style={{ borderRadius: 16 }}>
        <Space wrap size="middle">
          <Select
            style={{ minWidth: 200 }}
            placeholder={t('inspector.project')}
            value={projectId ?? undefined}
            onChange={setProjectId}
            options={projects.map((project) => ({
              value: project.id,
              label: project.title,
            }))}
          />
          <Select
            style={{ minWidth: 170 }}
            value={scene}
            onChange={(value) => setScene(value)}
            options={SCENES.map((value) => ({
              value,
              label: sceneLabel(value),
            }))}
          />
          <Select
            style={{ minWidth: 190 }}
            placeholder={t('inspector.chapter')}
            value={chapterRequired ? chapterId ?? undefined : undefined}
            onChange={setChapterId}
            disabled={!chapterRequired}
            options={chapters.map((chapter) => ({
              value: chapter.id,
              label: `${chapter.chapter_number}. ${chapter.title}`,
            }))}
          />
          <Select
            allowClear
            style={{ minWidth: 190 }}
            placeholder={t('inspector.style')}
            value={styleId ?? undefined}
            onChange={(value) => setStyleId(value ?? null)}
            options={styles.map((style) => ({
              value: style.id,
              label: style.is_default
                ? `${style.name} (${t('inspector.defaultStyle')})`
                : style.name,
            }))}
          />
          <Button
            type="primary"
            icon={<PlayCircleOutlined />}
            loading={loading}
            onClick={runInspect}
          >
            {t('inspector.run')}
          </Button>
        </Space>

        <Collapse
          ghost
          style={{ marginTop: 12 }}
          items={[
            {
              key: 'advanced',
              label: t('inspector.advanced'),
              children: (
                <Space direction="vertical" style={{ width: '100%' }}>
                  <Space wrap>
                    <InputNumber
                      min={1}
                      style={{ width: 220 }}
                      placeholder={t('inspector.budgetChars')}
                      value={budgetChars ?? undefined}
                      onChange={(value) => setBudgetChars(value ?? null)}
                    />
                    <InputNumber
                      min={100}
                      max={100000}
                      style={{ width: 200 }}
                      placeholder={t('inspector.targetWordCount')}
                      value={targetWordCount ?? undefined}
                      onChange={(value) => setTargetWordCount(value ?? null)}
                    />
                    <Select
                      allowClear
                      style={{ width: 170 }}
                      placeholder={t('inspector.contentLanguage')}
                      value={contentLanguage ?? undefined}
                      onChange={(value) => setContentLanguage(value ?? null)}
                      options={[
                        { value: 'zh', label: t('inspector.language.zh') },
                        { value: 'en', label: t('inspector.language.en') },
                      ]}
                    />
                  </Space>
                  {scene === 'chapter_rewrite' && (
                    <TextArea
                      rows={2}
                      placeholder={t('inspector.modificationInstructions')}
                      value={modificationInstructions}
                      onChange={(event) => setModificationInstructions(event.target.value)}
                    />
                  )}
                  {scene === 'partial_continue' && (
                    <Space wrap align="start">
                      <TextArea
                        rows={2}
                        style={{ minWidth: 320 }}
                        placeholder={t('inspector.selectedText')}
                        value={selectedText}
                        onChange={(event) => setSelectedText(event.target.value)}
                      />
                      <InputNumber
                        min={100}
                        max={50000}
                        style={{ width: 180 }}
                        placeholder={t('inspector.targetChars')}
                        value={targetChars ?? undefined}
                        onChange={(value) => setTargetChars(value ?? null)}
                      />
                    </Space>
                  )}
                </Space>
              ),
            },
          ]}
        />
      </Card>

      {response && (
        <>
          <Card variant="borderless" style={{ borderRadius: 16 }}>
            <Space direction="vertical" size="small" style={{ width: '100%' }}>
              <Space wrap>
                <ExperimentOutlined />
                <Text strong>{t('inspector.overview')}</Text>
                {response.resolved_template_key && (
                  <Tag color="purple">{response.resolved_template_key}</Tag>
                )}
                {budgetTag}
              </Space>
              <Space wrap size="large">
                <Text>{t('inspector.systemChars', { n: response.system_chars })}</Text>
                <Text>{t('inspector.userChars', { n: response.user_chars })}</Text>
                <Text>{t('inspector.totalChars', { n: response.total_chars })}</Text>
                <Text>
                  {t('inspector.totalTokens', { n: response.total_estimated_tokens })}
                </Text>
                <Text type="secondary">
                  {t('inspector.budgetCharsValue', { n: response.full_book_budget_chars })}
                </Text>
              </Space>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {t('inspector.tokenHint')}
              </Text>
              {responseNotes.length > 0 && (
                <Alert
                  type="info"
                  showIcon
                  message={t('inspector.notesTitle')}
                  description={
                    <Space direction="vertical" size={0}>
                      {responseNotes.map((note) => (
                        <Text key={note} type="secondary">
                          {noteLabel(note)}
                        </Text>
                      ))}
                    </Space>
                  }
                />
              )}
            </Space>
          </Card>

          <Card variant="borderless" style={{ borderRadius: 16 }}>
            <Tabs
              items={[
                {
                  key: 'blocks',
                  label: t('inspector.tabs.blocks', { n: response.blocks.length }),
                  children: (
                    <Table
                      size="small"
                      rowKey={(row) => `${row.target}-${row.key}`}
                      pagination={false}
                      dataSource={response.blocks}
                      columns={blockColumns}
                    />
                  ),
                },
                {
                  key: 'user',
                  label: t('inspector.tabs.user'),
                  children: (
                    <PromptPanel
                      text={response.user_prompt}
                      copyLabel={t('inspector.copy')}
                      emptyLabel={t('inspector.emptyPrompt')}
                      onCopied={() => message.success(t('inspector.copied'))}
                      onCopyError={() => message.error(t('inspector.copyFailed'))}
                    />
                  ),
                },
                {
                  key: 'system',
                  label: t('inspector.tabs.system'),
                  children: (
                    <PromptPanel
                      text={response.system_prompt}
                      copyLabel={t('inspector.copy')}
                      emptyLabel={t('inspector.emptyPrompt')}
                      onCopied={() => message.success(t('inspector.copied'))}
                      onCopyError={() => message.error(t('inspector.copyFailed'))}
                    />
                  ),
                },
                {
                  key: 'anomalies',
                  label: t('inspector.tabs.anomalies', { n: response.anomalies.length }),
                  children: response.anomalies.length ? (
                    <Space direction="vertical" style={{ width: '100%' }}>
                      {response.anomalies.map((anomaly, index) => (
                        <Alert
                          key={`${anomaly.code}-${index}`}
                          type={anomaly.severity === 'warning' ? 'warning' : 'info'}
                          showIcon
                          message={
                            (ANOMALY_CODES as readonly string[]).includes(anomaly.code)
                              ? tx(`inspector.anomalies.${anomaly.code}`, {
                                  defaultValue: anomaly.code,
                                })
                              : anomaly.code
                          }
                          description={
                            <Space direction="vertical" size={0}>
                              <Text type="secondary">
                                {anomaly.block_keys.map(blockLabel).join(' / ')}
                              </Text>
                              {anomaly.detail && (
                                <Text type="secondary">{anomaly.detail}</Text>
                              )}
                            </Space>
                          }
                        />
                      ))}
                    </Space>
                  ) : (
                    <Empty description={t('inspector.noAnomalies')} />
                  ),
                },
              ]}
            />
          </Card>
        </>
      )}

      {!response && !loading && (
        <Card variant="borderless" style={{ borderRadius: 16 }}>
          <Empty description={t('inspector.emptyState')} />
        </Card>
      )}
      {loading && !response && (
        <Space style={{ width: '100%', justifyContent: 'center', padding: 24 }}>
          <Spin />
        </Space>
      )}
    </Space>
  );
}

function PromptPanel({
  text,
  copyLabel,
  emptyLabel,
  onCopied,
  onCopyError,
}: {
  text: string;
  copyLabel: string;
  emptyLabel: string;
  onCopied: () => void;
  onCopyError: () => void;
}) {
  if (!text) {
    return <Empty description={emptyLabel} />;
  }
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      onCopied();
    } catch {
      onCopyError();
    }
  };
  return (
    <Space direction="vertical" style={{ width: '100%' }}>
      <Button size="small" onClick={copy}>
        {copyLabel}
      </Button>
      <Paragraph
        style={{
          maxHeight: 520,
          overflow: 'auto',
          whiteSpace: 'pre-wrap',
          fontFamily: 'monospace',
          fontSize: 12,
          background: 'rgba(127,127,127,0.06)',
          padding: 12,
          borderRadius: 8,
          margin: 0,
        }}
      >
        {text}
      </Paragraph>
    </Space>
  );
}
