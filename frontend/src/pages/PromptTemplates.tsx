import { useState, useEffect, useCallback, useMemo } from 'react';
import {
  Card,
  Tabs,
  Button,
  Switch,
  Modal,
  Input,
  Tag,
  App,
  Space,
  Typography,
  Row,
  Col,
  Alert,
  Upload,
  Spin,
  Empty,
  Collapse,
  theme
} from 'antd';
import {
  EditOutlined,
  ReloadOutlined,
  DownloadOutlined,
  UploadOutlined,
  CheckCircleOutlined,
  FileSearchOutlined,
  InfoCircleOutlined,
  DiffOutlined,
  DeleteOutlined
} from '@ant-design/icons';
import axios from 'axios';
import { promptTemplateCardStyles, promptTemplateCardHoverHandlers, promptTemplateGridConfig } from '../components/CardStyles';
import { Trans, useTranslation } from 'react-i18next';
import TemplateDiffModal from '../components/promptTemplates/TemplateDiffModal';
import TemplatePreviewPanel from '../components/promptTemplates/TemplatePreviewPanel';
import ProjectOverlaysTab from '../components/promptTemplates/ProjectOverlaysTab';
import PromptInspectorTab from '../components/promptTemplates/PromptInspectorTab';

const { TextArea } = Input;
const { Title, Text, Paragraph } = Typography;

type MainTab = 'system' | 'overlays' | 'inspector';
type EditorTab = 'edit' | 'preview';

interface PromptTemplate {
  id: string;
  template_key: string;
  template_name: string;
  template_content: string;
  description: string;
  category: string;
  parameters: string;
  is_active: boolean;
  is_system_default: boolean;
  created_at: string;
  updated_at: string;
  tier?: 'core' | 'contract';
  output_contract?: 'json' | 'prose' | null;
  base_content_hash?: string | null;
  system_content_hash?: string | null;
  is_drifted?: boolean;
  base_hash_missing?: boolean;
  is_legacy?: boolean;
  required_placeholders?: string[];
}

interface CategoryGroup {
  category: string;
  count: number;
  templates: PromptTemplate[];
}

interface DiffTarget {
  templateKey: string;
}

// 种子分类的稳定本地化映射；自定义分类（不在映射内）回退显示 DB 原名
const CATEGORY_KEYS: Record<string, string> = {
  '章节创作': 'chapterWriting',
  '章节重写': 'chapterRewrite',
  '大纲生成': 'outlineGeneration',
  '世界构建': 'worldBuilding',
  '角色生成': 'characterGeneration',
  '情节分析': 'plotAnalysis',
  '情节展开': 'plotExpansion',
  '封面生成': 'coverGeneration',
  '拆书导入': 'bookImport',
  '自动角色引入': 'autoCharacter',
  '自动组织引入': 'autoOrganization',
};

// 与后端同为“非转义单花括号”口径：跳过 JSON 示例里的 {{...}}；
// 支持 {x} / {x.attr} / {x[0]} / {x!r} / {x:>3}，统一取基名 x
function extractPlaceholders(content: string): Set<string> {
  const found = new Set<string>();
  const matcher = /\{([A-Za-z_][A-Za-z0-9_]*)(?=[.!:[}])/g;
  let match: RegExpExecArray | null;
  while ((match = matcher.exec(content)) !== null) {
    if (match.index > 0 && content[match.index - 1] === '{') continue;
    found.add(match[1]);
  }
  return found;
}

function initialMainTab(): MainTab {
  if (typeof window === 'undefined') return 'system';
  const tab = new URLSearchParams(window.location.search).get('tab');
  if (tab === 'overlays') return 'overlays';
  if (tab === 'inspector') return 'inspector';
  return 'system';
}

function initialInspectorSelection() {
  if (typeof window === 'undefined') {
    return { chapterId: null as string | null, scene: null as string | null };
  }
  const params = new URLSearchParams(window.location.search);
  return { chapterId: params.get('chapterId'), scene: params.get('scene') };
}

function initialAutoRun(): boolean {
  if (typeof window === 'undefined') return false;
  return new URLSearchParams(window.location.search).get('autoRun') === '1';
}

export default function PromptTemplates() {
  const { message } = App.useApp();
  const { t } = useTranslation('promptTemplates');
  const tCategory = t as (key: string, opts?: Record<string, unknown>) => string;
  const categoryLabel = (name: string) => {
    const key = CATEGORY_KEYS[name];
    return key ? tCategory(`categories.${key}`, { defaultValue: name }) : name;
  };
  const { token } = theme.useToken();
  const [modal, contextHolder] = Modal.useModal();
  const [categories, setCategories] = useState<CategoryGroup[]>([]);
  const [mainTab, setMainTab] = useState<MainTab>(initialMainTab);
  const [selectedCategory, setSelectedCategory] = useState<string>('0');
  const [editingTemplate, setEditingTemplate] = useState<PromptTemplate | null>(null);
  const [editorVisible, setEditorVisible] = useState(false);
  const [editorTab, setEditorTab] = useState<EditorTab>('edit');
  const [diffTarget, setDiffTarget] = useState<DiffTarget | null>(null);
  const [loading, setLoading] = useState(false);

  const isMobile = window.innerWidth <= 768;
  const initialProjectId =
    typeof window !== 'undefined'
      ? new URLSearchParams(window.location.search).get('projectId')
      : null;
  const initialInspector = initialInspectorSelection();
  // 一次性深链参数：必须在首帧捕获，URL 被清理后不再回读（否则父组件重渲染会把 true 变 false）。
  const [autoRunOnce] = useState(initialAutoRun);

  // 顶层 Tab 同步到 URL，便于从项目页 / 章节页深链到项目级规则或实发透视
  useEffect(() => {
    const url = new URL(window.location.href);
    if (mainTab === 'overlays') {
      url.searchParams.set('tab', 'overlays');
      url.searchParams.delete('chapterId');
      url.searchParams.delete('scene');
    } else if (mainTab === 'inspector') {
      url.searchParams.set('tab', 'inspector');
    } else {
      url.searchParams.delete('tab');
      url.searchParams.delete('projectId');
      url.searchParams.delete('chapterId');
      url.searchParams.delete('scene');
    }
    url.searchParams.delete('autoRun');
    window.history.replaceState({}, '', url);
  }, [mainTab]);

  const handleInspectorSelection = useCallback(
    (selection: {
      projectId: string | null;
      chapterId: string | null;
      scene: string;
    }) => {
      if (mainTab !== 'inspector') return;
      const url = new URL(window.location.href);
      url.searchParams.set('tab', 'inspector');
      if (selection.projectId) {
        url.searchParams.set('projectId', selection.projectId);
      } else {
        url.searchParams.delete('projectId');
      }
      if (selection.chapterId) {
        url.searchParams.set('chapterId', selection.chapterId);
      } else {
        url.searchParams.delete('chapterId');
      }
      url.searchParams.set('scene', selection.scene);
      url.searchParams.delete('autoRun');
      window.history.replaceState({}, '', url);
    },
    [mainTab]
  );

  const loadTemplates = useCallback(async () => {
    try {
      setLoading(true);
      const response = await axios.get<CategoryGroup[]>('/api/prompt-templates/categories');
      setCategories(response.data);
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('toast.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [message, t]);

  useEffect(() => {
    loadTemplates();
  }, [loadTemplates]);

  const allTemplates = useMemo(
    () => categories.flatMap((cat) => cat.templates),
    [categories]
  );

  const currentTemplates = useMemo(() => {
    const index = parseInt(selectedCategory);
    if (index === 0) return allTemplates;
    return categories[index - 1]?.templates || [];
  }, [allTemplates, categories, selectedCategory]);

  const coreTemplates = currentTemplates.filter(
    (template) => template.tier === 'core' && !template.is_legacy
  );
  const contractTemplates = currentTemplates.filter(
    (template) => template.tier !== 'core' || template.is_legacy
  );

  const openEditor = (template: PromptTemplate) => {
    setEditingTemplate({
      ...template,
      required_placeholders: template.required_placeholders ?? []
    });
    setEditorTab('edit');
    setEditorVisible(true);
  };

  // 系统契约模板与 JSON 输出模板：编辑前二次确认
  const requestEdit = (template: PromptTemplate) => {
    if (template.tier === 'contract' || template.output_contract === 'json') {
      modal.confirm({
        title: t('risk.title'),
        content:
          template.output_contract === 'json' ? t('risk.json') : t('risk.content'),
        okText: t('risk.ok'),
        cancelText: t('risk.cancel'),
        centered: true,
        onOk: () => openEditor(template)
      });
      return;
    }
    openEditor(template);
  };

  const handleSave = async () => {
    if (!editingTemplate) return;

    const required = editingTemplate.required_placeholders ?? [];
    const used = extractPlaceholders(editingTemplate.template_content || '');
    const missing = required.filter((name) => !used.has(name));
    if (missing.length > 0) {
      message.error(t('validation.saveBlocked', { vars: missing.join(', ') }));
      setEditorTab('edit');
      return;
    }

    try {
      setLoading(true);
      const createsAccountCopy = editingTemplate.is_system_default;
      await axios.post('/api/prompt-templates', {
        template_key: editingTemplate.template_key,
        template_name: editingTemplate.template_name,
        template_content: editingTemplate.template_content,
        description: editingTemplate.description,
        category: editingTemplate.category,
        parameters: editingTemplate.parameters,
        is_active: editingTemplate.is_active
      });
      message.success(createsAccountCopy ? t('toast.savedAsCustomCopy') : t('toast.saveSuccess'));
      setEditorVisible(false);
      loadTemplates();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('toast.saveFailed'));
    } finally {
      setLoading(false);
    }
  };

  const handleReset = async (templateKey: string) => {
    modal.confirm({
      title: t('resetConfirm.title'),
      content: t('resetConfirm.content'),
      okText: t('resetConfirm.ok'),
      cancelText: t('resetConfirm.cancel'),
      centered: true,
      onOk: async () => {
        try {
          setLoading(true);
          await axios.post(`/api/prompt-templates/${templateKey}/reset`);
          message.success(t('toast.resetSuccess'));
          setDiffTarget(null);
          loadTemplates();
        } catch (error: unknown) {
          const err = error as { response?: { data?: { detail?: string } } };
          message.error(err.response?.data?.detail || t('toast.resetFailed'));
        } finally {
          setLoading(false);
        }
      }
    });
  };

  const handleDelete = (template: PromptTemplate) => {
    modal.confirm({
      title: t('deleteConfirm.title'),
      content: t('deleteConfirm.content', { name: template.template_name }),
      okText: t('deleteConfirm.ok'),
      cancelText: t('deleteConfirm.cancel'),
      okButtonProps: { danger: true },
      centered: true,
      onOk: async () => {
        try {
          setLoading(true);
          await axios.delete(`/api/prompt-templates/${template.template_key}`);
          message.success(t('toast.deleteSuccess'));
          loadTemplates();
        } catch (error: unknown) {
          const err = error as { response?: { data?: { detail?: string } } };
          message.error(err.response?.data?.detail || t('toast.deleteFailed'));
        } finally {
          setLoading(false);
        }
      }
    });
  };

  const handleToggleActive = async (template: PromptTemplate, checked: boolean) => {
    try {
      await axios.put(`/api/prompt-templates/${template.template_key}`, {
        is_active: checked
      });
      loadTemplates();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('toast.actionFailed'));
    }
  };

  const handleExport = async () => {
    try {
      const response = await axios.post('/api/prompt-templates/export');
      const stats = response.data.statistics;

      const blob = new Blob([JSON.stringify(response.data, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `prompt-templates-${new Date().toISOString().split('T')[0]}.json`;
      a.click();
      URL.revokeObjectURL(url);

      if (stats) {
        message.success(
          t('toast.exportStats', { total: stats.total, customized: stats.customized, systemDefault: stats.system_default }),
          5
        );
      } else {
        message.success(t('toast.exportSuccess'));
      }
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('toast.exportFailed'));
    }
  };

  const handleImport = async (file: File) => {
    try {
      const text = await file.text();
      const data = JSON.parse(text);
      const response = await axios.post('/api/prompt-templates/import', data);

      const result = response.data;
      const stats = result.statistics;

      let successMsg = `${t('import.successPrefix')}\n`;
      if (stats) {
        successMsg += `${t('import.keptSystemDefault', { n: stats.kept_system_default })}\n`;
        successMsg += t('import.createdOrUpdated', { n: stats.created_or_updated });
        if (stats.converted_to_custom > 0) {
          successMsg += `\n${t('import.convertedToCustom', { n: stats.converted_to_custom })}`;
        }
        if (stats.rejected > 0) {
          successMsg += `\n${t('import.rejectedCount', { n: stats.rejected })}`;
        }
      }

      if (
        (result.converted_templates && result.converted_templates.length > 0) ||
        (result.rejected_templates && result.rejected_templates.length > 0)
      ) {
        modal.info({
          title: t('import.doneTitle'),
          width: 600,
          centered: true,
          content: (
            <div>
              <p style={{ marginBottom: 16 }}>{successMsg}</p>
              {result.converted_templates?.length > 0 && (
                <div>
                  <p style={{ fontWeight: 'bold', marginBottom: 8 }}>{t('import.convertedListTitle')}</p>
                  <ul style={{ marginLeft: 20 }}>
                    {result.converted_templates.map((item: { template_key: string; template_name: string }) => (
                      <li key={item.template_key}>
                        {item.template_name} ({item.template_key})
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {result.rejected_templates?.length > 0 && (
                <div>
                  <p style={{ fontWeight: 'bold', marginBottom: 8 }}>{t('import.rejectedListTitle')}</p>
                  <ul style={{ marginLeft: 20 }}>
                    {result.rejected_templates.map((item: { template_key: string; reason: string }) => (
                      <li key={item.template_key}>
                        {item.template_key}: {item.reason}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          ),
          okText: t('import.ok')
        });
      } else {
        message.success(successMsg, 5);
      }

      loadTemplates();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('toast.importFailed'));
    }
    return false;
  };

  const handleUseSystem = (templateKey: string, systemContent: string) => {
    const template = allTemplates.find((item) => item.template_key === templateKey);
    setDiffTarget(null);
    if (template) {
      openEditor({ ...template, template_content: systemContent });
    }
  };

  const usedPlaceholders = editingTemplate
    ? extractPlaceholders(editingTemplate.template_content || '')
    : new Set<string>();
  const requiredPlaceholders = editingTemplate?.required_placeholders ?? [];
  const missingPlaceholders = requiredPlaceholders.filter(
    (name) => !usedPlaceholders.has(name)
  );
  const extraPlaceholders =
    requiredPlaceholders.length > 0
      ? Array.from(usedPlaceholders).filter((name) => !requiredPlaceholders.includes(name))
      : [];

  const pageBackground = `linear-gradient(180deg, ${token.colorBgLayout} 0%, ${token.colorFillSecondary} 100%)`;
  const headerBackground = `linear-gradient(135deg, ${token.colorPrimary} 0%, ${token.colorPrimaryHover} 100%)`;
  const totalCount = categories.reduce((sum, cat) => sum + cat.count, 0);

  const renderTemplateCard = (template: PromptTemplate) => {
    const isJsonContract = template.output_contract === 'json';
    const showDrift = Boolean(template.is_drifted);
    return (
      <Col {...promptTemplateGridConfig} key={template.id}>
        <Card
          hoverable
          variant="borderless"
          style={promptTemplateCardStyles.templateCard}
          styles={{ body: { padding: 0, overflow: 'hidden' } }}
          {...promptTemplateCardHoverHandlers}
        >
          <div style={{
            background: template.is_system_default ? token.colorFillTertiary : token.colorPrimary,
            padding: isMobile ? '16px' : '20px',
            position: 'relative'
          }}>
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                <Title level={isMobile ? 5 : 4} style={{ margin: 0, color: template.is_system_default ? token.colorText : token.colorWhite, flex: 1 }} ellipsis>
                  {template.template_name}
                </Title>
                {!template.is_system_default && (
                  <Switch
                    checked={template.is_active}
                    onChange={(checked) => handleToggleActive(template, checked)}
                    size={isMobile ? 'small' : 'default'}
                    style={{ marginLeft: 8 }}
                  />
                )}
              </div>
              <Space wrap>
                <Tag color={template.is_system_default ? 'default' : 'rgba(255,255,255,0.3)'} style={{ color: template.is_system_default ? token.colorTextSecondary : token.colorWhite, border: 'none' }}>
                  {categoryLabel(template.category)}
                </Tag>
                <Tag color={template.is_system_default ? 'default' : 'rgba(255,255,255,0.3)'} style={{ color: template.is_system_default ? token.colorTextSecondary : token.colorWhite, border: 'none' }}>
                  {template.is_system_default ? t('tag.systemDefault') : t('tag.customized')}
                </Tag>
                {template.is_legacy && <Tag color="orange">{t('tag.legacy')}</Tag>}
                {template.tier === 'contract' && !template.is_legacy && (
                  <Tag color="blue">{t('tag.contract')}</Tag>
                )}
                {isJsonContract && <Tag color="purple">{t('tag.jsonOutput')}</Tag>}
              </Space>
            </Space>
          </div>

          <div style={{ padding: isMobile ? '16px' : '20px' }}>
            <Paragraph type="secondary" ellipsis={{ rows: 3 }} style={{ minHeight: 66, marginBottom: 16 }}>
              {template.description || t('tag.noDescription')}
            </Paragraph>

            <Space wrap style={{ marginBottom: 16 }}>
              <Tag
                icon={<CheckCircleOutlined />}
                color={template.is_system_default || template.is_active ? 'success' : 'default'}
              >
                {template.is_system_default ? t('status.alwaysEnabled') : (template.is_active ? t('status.enabled') : t('status.disabled'))}
              </Tag>
              {showDrift && (
                <Tag color="warning">
                  {template.base_hash_missing ? t('drift.missingBase') : t('drift.systemUpdated')}
                </Tag>
              )}
            </Space>

            <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 16 }}>
              {t('card.templateKey')}: {template.template_key}
            </Text>

            <Space style={{ width: '100%', justifyContent: 'space-between' }} wrap>
              <Space wrap>
                <Button
                  type="primary"
                  icon={<EditOutlined />}
                  onClick={() => requestEdit(template)}
                  size={isMobile ? 'small' : 'middle'}
                  style={{ borderRadius: 6 }}
                >
                  {t('actions.edit')}
                </Button>
                {showDrift && (
                  <Button
                    icon={<DiffOutlined />}
                    onClick={() => setDiffTarget({ templateKey: template.template_key })}
                    size={isMobile ? 'small' : 'middle'}
                    style={{ borderRadius: 6 }}
                  >
                    {t('drift.compare')}
                  </Button>
                )}
                <Button
                  icon={<ReloadOutlined />}
                  onClick={() => handleReset(template.template_key)}
                  size={isMobile ? 'small' : 'middle'}
                  style={{ borderRadius: 6 }}
                >
                  {t('actions.reset')}
                </Button>
                {!template.is_system_default && (
                  <Button
                    danger
                    icon={<DeleteOutlined />}
                    onClick={() => handleDelete(template)}
                    size={isMobile ? 'small' : 'middle'}
                    style={{ borderRadius: 6 }}
                  >
                    {t('actions.delete')}
                  </Button>
                )}
              </Space>
            </Space>
          </div>
        </Card>
      </Col>
    );
  };

  const systemPanel = (
    <>
      {categories.length > 0 && (
        <Card
          variant="borderless"
          style={{
            background: token.colorBgContainer,
            borderRadius: isMobile ? 12 : 16,
            boxShadow: token.boxShadowSecondary,
            marginBottom: isMobile ? 16 : 24
          }}
          styles={{ body: { padding: isMobile ? '12px' : '16px' } }}
        >
          <Tabs
            activeKey={selectedCategory}
            onChange={setSelectedCategory}
            items={[
              { key: '0', label: t('tabs.all', { n: totalCount }) },
              ...categories.map((cat, index) => ({
                key: (index + 1).toString(),
                label: `${categoryLabel(cat.category)} (${cat.count})`
              }))
            ]}
          />
        </Card>
      )}

      {currentTemplates.length === 0 ? (
        <Card
          variant="borderless"
          style={{
            background: token.colorBgContainer,
            borderRadius: isMobile ? 12 : 16,
            boxShadow: token.boxShadowSecondary,
          }}
        >
          <Empty description={t('empty.noTemplates')} style={{ padding: '80px 0' }} />
        </Card>
      ) : (
        <Space direction="vertical" size="large" style={{ width: '100%' }}>
          {coreTemplates.length > 0 && (
            <div>
              <Title level={4} style={{ marginTop: 0, marginBottom: 4 }}>
                {t('sections.core')}
              </Title>
              <Text type="secondary">{t('sections.coreHint')}</Text>
              <Row gutter={[16, 16]} style={{ marginTop: 16 }}>
                {coreTemplates.map(renderTemplateCard)}
              </Row>
            </div>
          )}

          {contractTemplates.length > 0 && (
            <Collapse
              ghost
              items={[
                {
                  key: 'contract',
                  label: (
                    <Space>
                      <Text strong>{t('sections.contract')}</Text>
                      <Tag>{contractTemplates.length}</Tag>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {t('sections.contractHint')}
                      </Text>
                    </Space>
                  ),
                  children: (
                    <Row gutter={[16, 16]}>{contractTemplates.map(renderTemplateCard)}</Row>
                  )
                }
              ]}
            />
          )}
        </Space>
      )}
    </>
  );

  return (
    <>
      {contextHolder}
      <div style={{
        minHeight: '90vh',
        background: pageBackground,
        padding: isMobile ? '20px 16px 70px' : '24px 24px 70px',
        display: 'flex',
        flexDirection: 'column',
      }}>
        <div style={{
          maxWidth: 1400,
          margin: '0 auto',
          width: '100%',
          flex: 1,
          display: 'flex',
          flexDirection: 'column',
        }}>
          <Card
            variant="borderless"
            style={{
              background: headerBackground,
              borderRadius: isMobile ? 16 : 24,
              boxShadow: token.boxShadowSecondary,
              marginBottom: isMobile ? 20 : 24,
              border: 'none',
              position: 'relative',
              overflow: 'hidden'
            }}
          >
            <div style={{ position: 'absolute', top: -60, right: -60, width: 200, height: 200, borderRadius: '50%', background: token.colorWhite, opacity: 0.08, pointerEvents: 'none' }} />
            <div style={{ position: 'absolute', bottom: -40, left: '30%', width: 120, height: 120, borderRadius: '50%', background: token.colorWhite, opacity: 0.05, pointerEvents: 'none' }} />
            <div style={{ position: 'absolute', top: '50%', right: '15%', width: 80, height: 80, borderRadius: '50%', background: token.colorWhite, opacity: 0.06, pointerEvents: 'none' }} />

            <Row align="middle" justify="space-between" gutter={[16, 16]} style={{ position: 'relative', zIndex: 1 }}>
              <Col xs={24} sm={12} md={14}>
                <Space direction="vertical" size={4}>
                  <Title level={isMobile ? 3 : 2} style={{ margin: 0, color: token.colorWhite, textShadow: `0 2px 4px ${token.colorBgMask}` }}>
                    <FileSearchOutlined style={{ color: token.colorWhite, opacity: 0.9, marginRight: 8 }} />
                    {t('page.title')}
                  </Title>
                  <Text style={{ fontSize: isMobile ? 12 : 14, color: token.colorTextLightSolid, opacity: 0.85, marginLeft: isMobile ? 40 : 48 }}>
                    {t('page.subtitle')}
                  </Text>
                </Space>
              </Col>
              <Col xs={24} sm={12} md={10}>
                <Space wrap style={{ justifyContent: isMobile ? 'flex-start' : 'flex-end', width: '100%' }}>
                  <Button
                    icon={<DownloadOutlined />}
                    onClick={handleExport}
                    size={isMobile ? 'small' : 'middle'}
                    style={{
                      borderRadius: 12,
                      background: token.colorWhite,
                      border: `1px solid ${token.colorWhite}`,
                      boxShadow: token.boxShadow,
                      color: token.colorPrimary,
                      fontWeight: 600,
                      backdropFilter: 'blur(10px)',
                      transition: 'all 0.3s ease'
                    }}
                  >
                    {t('actions.export')}
                  </Button>
                  <Upload accept=".json" showUploadList={false} beforeUpload={handleImport}>
                    <Button
                      icon={<UploadOutlined />}
                      size={isMobile ? 'small' : 'middle'}
                      style={{
                        borderRadius: 12,
                        background: token.colorWhite,
                        border: `1px solid ${token.colorWhite}`,
                        boxShadow: token.boxShadow,
                        color: token.colorPrimary,
                        fontWeight: 600,
                        backdropFilter: 'blur(10px)',
                      }}
                    >
                      {t('actions.import')}
                    </Button>
                  </Upload>
                </Space>
              </Col>
            </Row>

            <Alert
              message={
                <Space align="center">
                  <InfoCircleOutlined style={{ fontSize: 16, color: token.colorPrimary }} />
                  <Text strong style={{ fontSize: isMobile ? 13 : 14 }}>{t('usage.title')}</Text>
                </Space>
              }
              description={
                <div>
                  <Text style={{ fontSize: isMobile ? 12 : 13, display: 'block', marginBottom: 8 }}>
                    <Trans ns="promptTemplates" i18nKey="usage.item1" components={{ strong: <strong /> }} />
                  </Text>
                  <Text style={{ fontSize: isMobile ? 12 : 13, display: 'block', marginBottom: 8 }}>
                    <Trans ns="promptTemplates" i18nKey="usage.item2" components={{ strong: <strong />, code: <Text code /> }} />
                  </Text>
                  <Text style={{ fontSize: isMobile ? 12 : 13, display: 'block' }}>
                    <Trans ns="promptTemplates" i18nKey="usage.item3" components={{ strong: <strong /> }} />
                  </Text>
                </div>
              }
              type="info"
              showIcon={false}
              style={{
                marginTop: isMobile ? 16 : 24,
                borderRadius: 12,
                background: token.colorInfoBg,
                border: `1px solid ${token.colorInfoBorder}`
              }}
            />
          </Card>

          <div style={{ flex: 1 }}>
            <Spin spinning={loading}>
              <Tabs
                activeKey={mainTab}
                onChange={(key) => setMainTab(key as MainTab)}
                items={[
                  {
                    key: 'system',
                    label: t('mainTabs.system'),
                    children: systemPanel
                  },
                  {
                    key: 'overlays',
                    label: t('mainTabs.overlays'),
                    children: (
                      <ProjectOverlaysTab
                        initialProjectId={initialProjectId}
                        onProjectChange={(projectId) => {
                          const url = new URL(window.location.href);
                          url.searchParams.set('tab', 'overlays');
                          url.searchParams.set('projectId', projectId);
                          window.history.replaceState({}, '', url);
                        }}
                      />
                    )
                  },
                  {
                    key: 'inspector',
                    label: t('mainTabs.inspector'),
                    children: (
                      <PromptInspectorTab
                        initialProjectId={initialProjectId}
                        initialChapterId={initialInspector.chapterId}
                        initialScene={initialInspector.scene}
                        autoRun={autoRunOnce}
                        onSelectionChange={handleInspectorSelection}
                      />
                    )
                  }
                ]}
              />
            </Spin>
          </div>
        </div>

        <Modal
          title={t('editor.title', { name: editingTemplate?.template_name ?? '' })}
          open={editorVisible}
          onCancel={() => setEditorVisible(false)}
          onOk={handleSave}
          width={isMobile ? '100%' : 960}
          centered={!isMobile}
          confirmLoading={loading}
          okText={t('editor.save')}
          cancelText={t('editor.cancel')}
          style={isMobile ? { top: 0, paddingBottom: 0, maxWidth: '100vw' } : undefined}
          styles={isMobile ? {
            body: {
              maxHeight: 'calc(100vh - 110px)',
              overflowY: 'auto',
              padding: '16px'
            }
          } : undefined}
        >
          <Tabs
            activeKey={editorTab}
            onChange={(key) => setEditorTab(key as EditorTab)}
            items={[
              {
                key: 'edit',
                label: t('editor.tabEdit'),
                children: (
                  <Space direction="vertical" style={{ width: '100%' }} size="middle">
                    <div>
                      <label style={{ display: 'block', marginBottom: '8px', fontWeight: 500 }}>{t('editor.nameLabel')}</label>
                      <Input
                        value={editingTemplate?.template_name || ''}
                        onChange={(e) => setEditingTemplate(prev => prev ? { ...prev, template_name: e.target.value } : null)}
                        placeholder={t('editor.namePlaceholder')}
                      />
                    </div>

                    <div>
                      <label style={{ display: 'block', marginBottom: '8px', fontWeight: 500 }}>{t('editor.descLabel')}</label>
                      <TextArea
                        value={editingTemplate?.description || ''}
                        onChange={(e) => setEditingTemplate(prev => prev ? { ...prev, description: e.target.value } : null)}
                        rows={2}
                        placeholder={t('editor.descPlaceholder')}
                      />
                    </div>

                    <div>
                      <label style={{ display: 'block', marginBottom: '8px', fontWeight: 500 }}>{t('editor.contentLabel')}</label>
                      <TextArea
                        value={editingTemplate?.template_content || ''}
                        onChange={(e) => setEditingTemplate(prev => prev ? { ...prev, template_content: e.target.value } : null)}
                        rows={isMobile ? 12 : 18}
                        style={{ fontFamily: 'monospace', fontSize: '13px' }}
                        placeholder={t('editor.contentPlaceholder')}
                      />
                    </div>

                    {missingPlaceholders.length > 0 && (
                      <Alert
                        type="error"
                        showIcon
                        message={t('validation.missing', { vars: missingPlaceholders.join(', ') })}
                      />
                    )}
                    {extraPlaceholders.length > 0 && (
                      <Alert
                        type="warning"
                        showIcon
                        message={t('validation.extra', { vars: extraPlaceholders.join(', ') })}
                      />
                    )}

                    <Alert
                      message={t('editor.variableHint')}
                      type="info"
                      showIcon
                      style={{ borderRadius: 8 }}
                    />
                  </Space>
                )
              },
              {
                key: 'preview',
                label: t('editor.tabPreview'),
                children: editingTemplate ? (
                  <TemplatePreviewPanel
                    templateKey={editingTemplate.template_key}
                    templateContent={editingTemplate.template_content}
                    parameters={editingTemplate.parameters}
                    requiredPlaceholders={requiredPlaceholders}
                  />
                ) : null
              }
            ]}
          />
        </Modal>

        <TemplateDiffModal
          open={Boolean(diffTarget)}
          templateKey={diffTarget?.templateKey ?? null}
          onClose={() => setDiffTarget(null)}
          onReset={(key) => {
            handleReset(key);
          }}
          onUseSystem={handleUseSystem}
        />
      </div>
    </>
  );
}
