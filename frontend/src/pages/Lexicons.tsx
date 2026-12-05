import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  App,
  Button,
  Card,
  Col,
  Empty,
  Input,
  Row,
  Segmented,
  Space,
  Spin,
  Switch,
  Tabs,
  Tag,
  Typography,
  theme,
} from 'antd';
import {
  BookOutlined,
  CloudSyncOutlined,
  DeleteOutlined,
  EyeOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
  UploadOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../services/lexiconApi';
import type { BanRuleSummary, LexiconSummary, LexiconType } from '../types/lexicon';
import LexiconDetailDrawer from '../components/lexicons/LexiconDetailDrawer';
import LexiconImportModal from '../components/lexicons/LexiconImportModal';
import BanRuleDetailDrawer from '../components/lexicons/BanRuleDetailDrawer';
import UpstreamSyncModal from '../components/lexicons/UpstreamSyncModal';

const { Title, Text, Paragraph } = Typography;

type ActiveTab = 'lexicons' | 'rules';
type TypeFilter = 'all' | LexiconType;

const getHttpStatus = (error: unknown): number | undefined =>
  (error as { response?: { status?: number } } | null)?.response?.status;

const cardGrid = { xs: 24, sm: 12, lg: 8, xl: 6 } as const;

export default function Lexicons() {
  const { t } = useTranslation('lexicons');
  const { message, modal } = App.useApp();
  const { token } = theme.useToken();

  const [activeTab, setActiveTab] = useState<ActiveTab>('lexicons');
  const [lexicons, setLexicons] = useState<LexiconSummary[]>([]);
  const [rules, setRules] = useState<BanRuleSummary[]>([]);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState('');
  const [typeFilter, setTypeFilter] = useState<TypeFilter>('all');

  const [lexiconDrawerOpen, setLexiconDrawerOpen] = useState(false);
  const [activeLexiconKey, setActiveLexiconKey] = useState<string | null>(null);
  const [ruleDrawerOpen, setRuleDrawerOpen] = useState(false);
  const [activeRuleKey, setActiveRuleKey] = useState<string | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [importTargetKey, setImportTargetKey] = useState<string | null>(null);
  const [upstreamOpen, setUpstreamOpen] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [lexiconResponse, ruleResponse] = await Promise.all([
        lexiconApi.listLexicons(),
        lexiconApi.listRules(),
      ]);
      setLexicons(lexiconResponse.items);
      setRules(ruleResponse.items);
    } catch {
      message.error(t('page.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [message, t]);

  useEffect(() => {
    void load();
  }, [load]);

  const filteredLexicons = useMemo(() => {
    const keyword = search.trim().toLowerCase();
    return lexicons.filter((item) => {
      if (typeFilter !== 'all' && item.lexicon_type !== typeFilter) return false;
      if (!keyword) return true;
      return [item.name, item.lexicon_key, item.description]
        .some((value) => (value ?? '').toLowerCase().includes(keyword));
    });
  }, [lexicons, search, typeFilter]);

  const openLexiconDetail = (lexiconKey: string) => {
    setActiveLexiconKey(lexiconKey);
    setLexiconDrawerOpen(true);
  };

  const openRuleDetail = (ruleKey: string) => {
    setActiveRuleKey(ruleKey);
    setRuleDrawerOpen(true);
  };

  const openCreate = () => {
    if (activeTab === 'lexicons') {
      setActiveLexiconKey(null);
      setLexiconDrawerOpen(true);
    } else {
      setActiveRuleKey(null);
      setRuleDrawerOpen(true);
    }
  };

  const openImport = (lexiconKey?: string | null) => {
    setImportTargetKey(lexiconKey ?? null);
    setImportOpen(true);
  };

  const toggleLexicon = async (item: LexiconSummary, checked: boolean) => {
    try {
      await lexiconApi.updateLexicon(item.lexicon_key, { is_active: checked });
      setLexicons((old) => old.map((row) => (row.lexicon_key === item.lexicon_key ? { ...row, is_active: checked } : row)));
      message.success(t(checked ? 'lexiconDrawer.enableSuccess' : 'lexiconDrawer.disableSuccess'));
    } catch {
      message.error(t('toast.operationFailed'));
    }
  };

  const toggleRule = async (item: BanRuleSummary, checked: boolean) => {
    try {
      await lexiconApi.updateRule(item.rule_key, { is_active: checked });
      setRules((old) => old.map((row) => (row.rule_key === item.rule_key ? { ...row, is_active: checked } : row)));
      message.success(t('toast.updated'));
    } catch {
      message.error(t('toast.operationFailed'));
    }
  };

  const deleteLexicon = (item: LexiconSummary) => {
    const confirmDelete = (force: boolean) => {
      modal.confirm({
        title: t('confirm.title'),
        content: t('confirm.deleteLexicon', { name: item.name }),
        okText: t('confirm.ok'),
        cancelText: t('confirm.cancel'),
        okButtonProps: { danger: true },
        onOk: async () => {
          try {
            await lexiconApi.deleteLexicon(item.lexicon_key, force);
            message.success(t('toast.deleted'));
            await load();
          } catch (error) {
            if (!force && getHttpStatus(error) === 409) {
              // Referenced by rules: ask again before stripping the references.
              window.setTimeout(() => confirmDelete(true), 0);
              return;
            }
            message.error(t('toast.operationFailed'));
          }
        },
      });
    };
    confirmDelete(false);
  };

  const deleteRule = (item: BanRuleSummary) => {
    modal.confirm({
      title: t('confirm.title'),
      content: t('ruleDrawer.deleteConfirm', { name: item.name }),
      okText: t('confirm.ok'),
      cancelText: t('confirm.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await lexiconApi.deleteRule(item.rule_key);
          message.success(t('toast.deleted'));
          await load();
        } catch {
          message.error(t('toast.operationFailed'));
        }
      },
    });
  };

  const isMobile = window.innerWidth <= 768;
  const pageBackground = `linear-gradient(180deg, ${token.colorBgLayout} 0%, ${token.colorFillSecondary} 100%)`;
  const headerBackground = `linear-gradient(135deg, ${token.colorPrimary} 0%, ${token.colorPrimaryHover} 100%)`;

  const headerButtonStyle = {
    borderRadius: 12,
    background: token.colorWhite,
    border: `1px solid ${token.colorWhite}`,
    boxShadow: token.boxShadow,
    color: token.colorPrimary,
    fontWeight: 600,
  } as const;

  return (
    <div style={{ minHeight: '90vh', background: pageBackground, padding: isMobile ? '20px 16px 70px' : '24px 24px 70px' }}>
      <div style={{ maxWidth: 1400, margin: '0 auto', width: '100%' }}>
        <Card
          variant="borderless"
          style={{
            background: headerBackground,
            borderRadius: isMobile ? 16 : 24,
            boxShadow: token.boxShadowSecondary,
            marginBottom: isMobile ? 20 : 24,
            border: 'none',
            position: 'relative',
            overflow: 'hidden',
          }}
        >
          <div style={{ position: 'absolute', top: -60, right: -60, width: 200, height: 200, borderRadius: '50%', background: token.colorWhite, opacity: 0.08, pointerEvents: 'none' }} />
          <div style={{ position: 'absolute', bottom: -40, left: '30%', width: 120, height: 120, borderRadius: '50%', background: token.colorWhite, opacity: 0.05, pointerEvents: 'none' }} />
          <Row align="middle" justify="space-between" gutter={[16, 16]} style={{ position: 'relative', zIndex: 1 }}>
            <Col xs={24} sm={12} md={12}>
              <Space direction="vertical" size={4}>
                <Title level={isMobile ? 3 : 2} style={{ margin: 0, color: token.colorWhite, textShadow: `0 2px 4px ${token.colorBgMask}` }}>
                  <BookOutlined style={{ marginRight: 8 }} />
                  {t('page.title')}
                </Title>
                <Text style={{ fontSize: isMobile ? 12 : 14, color: token.colorTextLightSolid, opacity: 0.85 }}>
                  {t('page.subtitle')}
                </Text>
              </Space>
            </Col>
            <Col xs={24} sm={12} md={12}>
              <Space wrap style={{ justifyContent: isMobile ? 'flex-start' : 'flex-end', width: '100%' }}>
                <Button icon={<CloudSyncOutlined />} size={isMobile ? 'small' : 'middle'} style={headerButtonStyle} onClick={() => setUpstreamOpen(true)}>
                  {t('actions.checkUpdates')}
                </Button>
                <Button icon={<UploadOutlined />} size={isMobile ? 'small' : 'middle'} style={headerButtonStyle} onClick={() => openImport(null)}>
                  {t('actions.import')}
                </Button>
                <Button icon={<PlusOutlined />} size={isMobile ? 'small' : 'middle'} style={headerButtonStyle} onClick={openCreate}>
                  {t('actions.create')}
                </Button>
                <Button icon={<ReloadOutlined />} size={isMobile ? 'small' : 'middle'} style={headerButtonStyle} loading={loading} onClick={() => void load()}>
                  {t('actions.refresh')}
                </Button>
              </Space>
            </Col>
          </Row>
        </Card>

        <Card
          variant="borderless"
          style={{ background: token.colorBgContainer, borderRadius: isMobile ? 12 : 16, boxShadow: token.boxShadowSecondary, marginBottom: isMobile ? 16 : 24 }}
          styles={{ body: { padding: isMobile ? 12 : 16 } }}
        >
          <Tabs
            activeKey={activeTab}
            onChange={(key) => setActiveTab(key as ActiveTab)}
            items={[
              { key: 'lexicons', label: `${t('tabs.lexicons')} (${lexicons.length})` },
              { key: 'rules', label: `${t('tabs.rules')} (${rules.length})` },
            ]}
          />
          {activeTab === 'lexicons' && (
            <Space wrap style={{ width: '100%' }}>
              <Input
                allowClear
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder={t('page.searchPlaceholder')}
                prefix={<SearchOutlined />}
                style={{ width: isMobile ? '100%' : 260 }}
              />
              <Segmented
                value={typeFilter}
                onChange={(value) => setTypeFilter(value as TypeFilter)}
                options={[
                  { value: 'all', label: t('page.filterAll') },
                  { value: 'domain', label: t('types.domain') },
                  { value: 'warning', label: t('types.warning') },
                ]}
              />
            </Space>
          )}
        </Card>

        <Spin spinning={loading}>
          {activeTab === 'lexicons' ? (
            filteredLexicons.length === 0 ? (
              <Card variant="borderless" style={{ background: token.colorBgContainer, borderRadius: 16 }}>
                <Empty description={t('page.empty')} style={{ padding: '60px 0' }} />
              </Card>
            ) : (
              <Row gutter={[16, 16]}>
                {filteredLexicons.map((item) => (
                  <Col {...cardGrid} key={item.lexicon_key}>
                    <Card hoverable variant="borderless" style={{ borderRadius: 16, boxShadow: token.boxShadowSecondary, height: '100%' }}>
                      <Space direction="vertical" size={10} style={{ width: '100%' }}>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                          <Title level={5} style={{ margin: 0 }} ellipsis>{item.name}</Title>
                          <Switch size="small" checked={item.is_active} onChange={(checked) => void toggleLexicon(item, checked)} />
                        </div>
                        <Text code style={{ fontSize: 12 }}>{item.lexicon_key}</Text>
                        <Paragraph type="secondary" ellipsis={{ rows: 2 }} style={{ marginBottom: 0, minHeight: 42 }}>
                          {item.description || t('common.none')}
                        </Paragraph>
                        <Space wrap size={[4, 4]}>
                          <Tag color="blue">{t('page.termCount', { count: item.term_count })}</Tag>
                          <Tag>{t(`sources.${item.source}`)}</Tag>
                          <Tag color={item.lexicon_type === 'domain' ? 'geekblue' : 'gold'}>{t(`types.${item.lexicon_type}`)}</Tag>
                          <Tag color={item.referenced_by.length ? 'purple' : 'default'}>
                            {item.referenced_by.length ? t('page.referencedBy', { count: item.referenced_by.length }) : t('page.noReferences')}
                          </Tag>
                        </Space>
                        <Space style={{ width: '100%', justifyContent: 'space-between' }}>
                          <Button icon={<EyeOutlined />} onClick={() => openLexiconDetail(item.lexicon_key)}>
                            {t('actions.viewDetails')}
                          </Button>
                          {item.source === 'custom' && (
                            <Button danger icon={<DeleteOutlined />} onClick={() => deleteLexicon(item)}>
                              {t('actions.delete')}
                            </Button>
                          )}
                        </Space>
                      </Space>
                    </Card>
                  </Col>
                ))}
              </Row>
            )
          ) : rules.length === 0 ? (
            <Card variant="borderless" style={{ background: token.colorBgContainer, borderRadius: 16 }}>
              <Empty description={t('page.empty')} style={{ padding: '60px 0' }} />
            </Card>
          ) : (
            <Row gutter={[16, 16]}>
              {rules.map((rule) => (
                <Col {...cardGrid} key={rule.rule_key}>
                  <Card hoverable variant="borderless" style={{ borderRadius: 16, boxShadow: token.boxShadowSecondary, height: '100%' }}>
                    <Space direction="vertical" size={10} style={{ width: '100%' }}>
                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                        <Title level={5} style={{ margin: 0 }} ellipsis>{rule.name}</Title>
                        <Switch size="small" checked={rule.is_active} onChange={(checked) => void toggleRule(rule, checked)} />
                      </div>
                      <Text code style={{ fontSize: 12 }}>{rule.rule_key}</Text>
                      <Paragraph type="secondary" ellipsis={{ rows: 2 }} style={{ marginBottom: 0, minHeight: 42 }}>
                        {rule.description || t('common.none')}
                      </Paragraph>
                      <Space wrap size={[4, 4]}>
                        <Tag color="blue">{t('ruleDrawer.resolvedTermCount', { count: rule.resolved_term_count })}</Tag>
                        <Tag>{t(`sources.${rule.source}`)}</Tag>
                        {rule.match_genres.map((genre) => (
                          <Tag key={`genre-${genre}`} color="cyan">{genre}</Tag>
                        ))}
                        {rule.ban_refs.map((ref) => (
                          <Tag key={`ref-${ref.lexicon_key}`} color={ref.mode === 'hard_ban' ? 'red' : 'gold'}>
                            {`${t(ref.mode === 'hard_ban' ? 'modes.hardBan' : 'modes.warningOnly')} · ${ref.lexicon_key}`}
                          </Tag>
                        ))}
                      </Space>
                      <Space style={{ width: '100%', justifyContent: 'space-between' }}>
                        <Button icon={<EyeOutlined />} onClick={() => openRuleDetail(rule.rule_key)}>
                          {t('actions.viewDetails')}
                        </Button>
                        {!rule.is_builtin && (
                          <Button danger icon={<DeleteOutlined />} onClick={() => deleteRule(rule)}>
                            {t('actions.delete')}
                          </Button>
                        )}
                      </Space>
                    </Space>
                  </Card>
                </Col>
              ))}
            </Row>
          )}
        </Spin>
      </div>

      <LexiconDetailDrawer
        open={lexiconDrawerOpen}
        lexiconKey={activeLexiconKey}
        onClose={() => setLexiconDrawerOpen(false)}
        onChanged={() => void load()}
        onOpenImport={(lexiconKey) => openImport(lexiconKey)}
      />
      <LexiconImportModal
        open={importOpen}
        lexicons={lexicons}
        defaultTargetKey={importTargetKey}
        onClose={() => setImportOpen(false)}
        onCommitted={() => void load()}
      />
      <BanRuleDetailDrawer
        open={ruleDrawerOpen}
        ruleKey={activeRuleKey}
        lexicons={lexicons}
        onClose={() => setRuleDrawerOpen(false)}
        onChanged={() => void load()}
      />
      <UpstreamSyncModal
        open={upstreamOpen}
        onClose={() => setUpstreamOpen(false)}
        onSynced={() => void load()}
      />
    </div>
  );
}
