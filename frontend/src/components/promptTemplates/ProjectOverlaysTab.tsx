import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  App,
  Button,
  Card,
  Empty,
  Input,
  Modal,
  Select,
  Space,
  Switch,
  Tabs,
  Tag,
  Typography,
  theme,
} from 'antd';
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
} from '@ant-design/icons';
import axios from 'axios';
import { useTranslation } from 'react-i18next';

const { Text, Paragraph } = Typography;
const { TextArea } = Input;

const SCOPES = [
  'chapter_generation',
  'chapter_rewrite',
  'plot_analysis',
  'outline',
] as const;
type Scope = (typeof SCOPES)[number];

interface ProjectSummary {
  id: string;
  title: string;
}

interface Overlay {
  id: string;
  project_id: string;
  scope: Scope;
  title: string;
  content: string;
  is_active: boolean;
  sort_order: number;
}

interface OverlayForm {
  id?: string;
  scope: Scope;
  title: string;
  content: string;
  is_active: boolean;
}

interface ProjectOverlaysTabProps {
  initialProjectId?: string | null;
  onProjectChange?: (projectId: string) => void;
}

const emptyForm = (scope: Scope): OverlayForm => ({
  scope,
  title: '',
  content: '',
  is_active: true,
});

export default function ProjectOverlaysTab({
  initialProjectId,
  onProjectChange,
}: ProjectOverlaysTabProps) {
  const { message } = App.useApp();
  const { t } = useTranslation('promptTemplates');
  const { token } = theme.useToken();
  const [modal, contextHolder] = Modal.useModal();
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [projectId, setProjectId] = useState<string | null>(null);
  const [overlays, setOverlays] = useState<Overlay[]>([]);
  const [loading, setLoading] = useState(false);
  const [editorOpen, setEditorOpen] = useState(false);
  const [form, setForm] = useState<OverlayForm>(emptyForm('chapter_generation'));
  const [activeScope, setActiveScope] = useState<Scope>('chapter_generation');

  const baseUrl = projectId
    ? `/api/projects/${projectId}/prompt-overlays`
    : null;

  const loadProjects = useCallback(async () => {
    try {
      setLoading(true);
      const response = await axios.get('/api/projects');
      const raw = response.data;
      const items: ProjectSummary[] = Array.isArray(raw) ? raw : raw?.items ?? [];
      setProjects(items);
      const preferred =
        initialProjectId && items.some((item) => item.id === initialProjectId)
          ? initialProjectId
          : items[0]?.id ?? null;
      setProjectId(preferred);
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('overlays.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [initialProjectId, message, t]);

  const loadOverlays = useCallback(async () => {
    if (!baseUrl) {
      setOverlays([]);
      return;
    }
    try {
      setLoading(true);
      const response = await axios.get<Overlay[]>(baseUrl);
      const raw = response.data as unknown;
      const items = Array.isArray(raw) ? raw : (raw as { items?: Overlay[] })?.items ?? [];
      setOverlays(items);
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('overlays.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [baseUrl, message, t]);

  useEffect(() => {
    loadProjects();
  }, [loadProjects]);

  useEffect(() => {
    loadOverlays();
  }, [loadOverlays]);

  const scopedOverlays = useMemo(() => {
    const grouped: Record<Scope, Overlay[]> = {
      chapter_generation: [],
      chapter_rewrite: [],
      plot_analysis: [],
      outline: [],
    };
    for (const overlay of overlays) {
      if (grouped[overlay.scope]) grouped[overlay.scope].push(overlay);
    }
    for (const scope of SCOPES) {
      grouped[scope].sort(
        (a, b) => a.sort_order - b.sort_order || a.id.localeCompare(b.id)
      );
    }
    return grouped;
  }, [overlays]);

  const openCreate = (scope: Scope) => {
    setForm(emptyForm(scope));
    setEditorOpen(true);
  };

  const openEdit = (overlay: Overlay) => {
    setForm({
      id: overlay.id,
      scope: overlay.scope,
      title: overlay.title,
      content: overlay.content,
      is_active: overlay.is_active,
    });
    setEditorOpen(true);
  };

  const handleSave = async () => {
    if (!baseUrl) return;
    const title = form.title.trim();
    const content = form.content.trim();
    if (!title || !content) {
      message.warning(t('overlays.editor.required'));
      return;
    }
    try {
      setLoading(true);
      if (form.id) {
        await axios.put(`${baseUrl}/${form.id}`, {
          title,
          content,
          is_active: form.is_active,
        });
      } else {
        await axios.post(baseUrl, {
          scope: form.scope,
          title,
          content,
          is_active: form.is_active,
        });
      }
      message.success(t('overlays.saved'));
      setEditorOpen(false);
      await loadOverlays();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('overlays.saveFailed'));
    } finally {
      setLoading(false);
    }
  };

  const handleToggle = async (overlay: Overlay, checked: boolean) => {
    if (!baseUrl) return;
    try {
      await axios.put(`${baseUrl}/${overlay.id}`, { is_active: checked });
      await loadOverlays();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('overlays.saveFailed'));
    }
  };

  const handleDelete = (overlay: Overlay) => {
    if (!baseUrl) return;
    modal.confirm({
      title: t('overlays.deleteConfirm.title'),
      content: t('overlays.deleteConfirm.content', { name: overlay.title }),
      okText: t('overlays.deleteConfirm.ok'),
      cancelText: t('overlays.deleteConfirm.cancel'),
      okButtonProps: { danger: true },
      centered: true,
      onOk: async () => {
        try {
          await axios.delete(`${baseUrl}/${overlay.id}`);
          message.success(t('overlays.deleted'));
          await loadOverlays();
        } catch (error: unknown) {
          const err = error as { response?: { data?: { detail?: string } } };
          message.error(err.response?.data?.detail || t('overlays.deleteFailed'));
        }
      },
    });
  };

  const moveOverlay = async (overlay: Overlay, delta: number) => {
    if (!baseUrl) return;
    const list = [...scopedOverlays[overlay.scope]];
    const index = list.findIndex((item) => item.id === overlay.id);
    const target = index + delta;
    if (index < 0 || target < 0 || target >= list.length) return;
    [list[index], list[target]] = [list[target], list[index]];
    try {
      await axios.put(`${baseUrl}/reorder`, {
        scope: overlay.scope,
        overlay_ids: list.map((item) => item.id),
      });
      await loadOverlays();
    } catch (error: unknown) {
      const err = error as { response?: { data?: { detail?: string } } };
      message.error(err.response?.data?.detail || t('overlays.reorderFailed'));
    }
  };

  const activeChars = (scope: Scope) =>
    scopedOverlays[scope]
      .filter((overlay) => overlay.is_active)
      .reduce((sum, overlay) => sum + overlay.content.length, 0);

  const renderScope = (scope: Scope) => {
    const rows = scopedOverlays[scope];
    const chars = activeChars(scope);
    return (
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Alert
          type="info"
          showIcon
          message={t('overlays.boundary.title')}
          description={
            <div>
              <div>{t('overlays.boundary.item1')}</div>
              <div>{t('overlays.boundary.item2')}</div>
              <div>{t('overlays.boundary.item3')}</div>
            </div>
          }
        />
        {chars > 2000 && (
          <Alert
            type="warning"
            showIcon
            message={t('overlays.softLimit', { n: chars })}
          />
        )}
        <Button icon={<PlusOutlined />} type="primary" onClick={() => openCreate(scope)}>
          {t('overlays.add')}
        </Button>
        {rows.length === 0 ? (
          <Empty description={t('overlays.empty')} />
        ) : (
          <Space direction="vertical" size="small" style={{ width: '100%' }}>
            {rows.map((overlay, index) => (
              <Card
                key={overlay.id}
                size="small"
                style={{ borderRadius: 10, borderColor: token.colorBorderSecondary }}
              >
                <Space direction="vertical" size="small" style={{ width: '100%' }}>
                  <Space wrap style={{ width: '100%', justifyContent: 'space-between' }}>
                    <Space wrap>
                      <Text strong>{overlay.title}</Text>
                      <Tag color={overlay.is_active ? 'success' : 'default'}>
                        {overlay.is_active
                          ? t('overlays.active')
                          : t('overlays.inactive')}
                      </Tag>
                    </Space>
                    <Space wrap>
                      <Button
                        size="small"
                        icon={<ArrowUpOutlined />}
                        disabled={index === 0}
                        aria-label={t('overlays.moveUp')}
                        onClick={() => moveOverlay(overlay, -1)}
                      />
                      <Button
                        size="small"
                        icon={<ArrowDownOutlined />}
                        disabled={index === rows.length - 1}
                        aria-label={t('overlays.moveDown')}
                        onClick={() => moveOverlay(overlay, 1)}
                      />
                      <Switch
                        size="small"
                        checked={overlay.is_active}
                        onChange={(checked) => handleToggle(overlay, checked)}
                      />
                      <Button
                        size="small"
                        icon={<EditOutlined />}
                        onClick={() => openEdit(overlay)}
                      >
                        {t('overlays.edit')}
                      </Button>
                      <Button
                        size="small"
                        danger
                        icon={<DeleteOutlined />}
                        onClick={() => handleDelete(overlay)}
                      >
                        {t('overlays.delete')}
                      </Button>
                    </Space>
                  </Space>
                  <Paragraph
                    type="secondary"
                    ellipsis={{ rows: 2 }}
                    style={{ margin: 0, whiteSpace: 'pre-wrap' }}
                  >
                    {overlay.content}
                  </Paragraph>
                </Space>
              </Card>
            ))}
          </Space>
        )}
      </Space>
    );
  };

  return (
    <div>
      {contextHolder}
      <Card
        variant="borderless"
        style={{
          background: token.colorBgContainer,
          borderRadius: 16,
          boxShadow: token.boxShadowSecondary,
        }}
      >
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Space wrap>
            <Text strong>{t('overlays.projectLabel')}</Text>
            <Select
              style={{ minWidth: 240 }}
              placeholder={t('overlays.projectPlaceholder')}
              value={projectId ?? undefined}
              options={projects.map((project) => ({
                value: project.id,
                label: project.title,
              }))}
              onChange={(value) => {
                setProjectId(value);
                onProjectChange?.(value);
              }}
              loading={loading}
            />
            {projects.length === 0 && !loading && (
              <Text type="secondary">{t('overlays.noProjects')}</Text>
            )}
          </Space>

          {projectId ? (
            <Tabs
              activeKey={activeScope}
              onChange={(key) => setActiveScope(key as Scope)}
              items={SCOPES.map((scope) => ({
                key: scope,
                label: t(`overlays.tabs.${scope}`),
                children: renderScope(scope),
              }))}
            />
          ) : (
            <Empty description={t('overlays.noProjects')} />
          )}
        </Space>
      </Card>

      <Modal
        open={editorOpen}
        onCancel={() => setEditorOpen(false)}
        onOk={handleSave}
        confirmLoading={loading}
        title={
          form.id
            ? t('overlays.editor.editTitle')
            : t('overlays.editor.createTitle', {
                scope: t(`overlays.tabs.${form.scope}`),
              })
        }
        okText={t('overlays.editor.save')}
        cancelText={t('overlays.editor.cancel')}
        centered
      >
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <div>
            <label style={{ display: 'block', marginBottom: 6, fontWeight: 500 }}>
              {t('overlays.editor.titleLabel')}
            </label>
            <Input
              value={form.title}
              maxLength={200}
              placeholder={t('overlays.editor.titlePlaceholder')}
              onChange={(event) =>
                setForm((prev) => ({ ...prev, title: event.target.value }))
              }
            />
          </div>
          <div>
            <label style={{ display: 'block', marginBottom: 6, fontWeight: 500 }}>
              {t('overlays.editor.contentLabel')}
            </label>
            <TextArea
              value={form.content}
              rows={8}
              maxLength={800}
              showCount
              placeholder={t('overlays.editor.contentPlaceholder')}
              onChange={(event) =>
                setForm((prev) => ({ ...prev, content: event.target.value }))
              }
            />
          </div>
          <Space>
            <Text>{t('overlays.editor.activeLabel')}</Text>
            <Switch
              checked={form.is_active}
              onChange={(checked) =>
                setForm((prev) => ({ ...prev, is_active: checked }))
              }
            />
          </Space>
        </Space>
      </Modal>
    </div>
  );
}
