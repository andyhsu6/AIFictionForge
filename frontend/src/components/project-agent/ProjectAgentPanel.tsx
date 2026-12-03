import {
  CheckOutlined,
  CheckCircleOutlined,
  ApiOutlined,
  BulbOutlined,
  CloseOutlined,
  CloseCircleOutlined,
  DeleteOutlined,
  EditOutlined,
  HistoryOutlined,
  LoadingOutlined,
  MenuFoldOutlined,
  PlusOutlined,
  SafetyCertificateOutlined,
  SendOutlined,
  StopOutlined,
  ThunderboltOutlined,
  ToolOutlined,
  UserOutlined,
} from '@ant-design/icons';
import {
  App,
  Button,
  Collapse,
  Drawer,
  Dropdown,
  Input,
  Modal,
  Popconfirm,
  Space,
  Spin,
  Switch,
  Tag,
  Tooltip,
  Typography,
  theme,
} from 'antd';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { useLocation } from 'react-router-dom';

import { projectAgentApi, type AgentTurnCancelResult } from '../../services/api';
import { eventBus, EventNames } from '../../store/eventBus';
import type {
  AgentConversation,
  AgentExecutionStep,
  AgentMessage,
  AgentToolCall,
} from '../../types';
import MarkdownRenderer from '../MarkdownRenderer';
import PlanApprovalCard from './PlanApprovalCard';
import { decideSettleRefresh, isPlanSummaryMessage, isPlanToolCall, parsePlanPayload, planProgressSteps, planTaskIdOf, shouldPollRunningPlan } from './planCardModel';

const { Text, Title } = Typography;
const { TextArea } = Input;

const EXPANDED_KEY = 'project-agent-expanded';
const WIDTH_KEY = 'project-agent-width';
const AUTO_APPROVE_KEY = 'project-agent-auto-approve';
// 计划模式：开启时复杂请求会先生成计划待确认；关闭后助手直接回答或单步执行。
// 默认关闭——创作场景里用户多数时候是在讨论，不该被塞施工单。
const PLAN_MODE_KEY = 'project-agent-plan-mode';

function AssistantLogo({ size }: { size: number }) {
  const { t } = useTranslation('projectAgentPanel');
  return (
    <img
      src="/logo.svg"
      alt={t('assistantName')}
      draggable={false}
      style={{ width: size, height: size, display: 'block', objectFit: 'contain' }}
    />
  );
}

interface ProjectAgentPanelProps {
  projectId: string;
  mobile: boolean;
  mobileOpen: boolean;
  onMobileClose: () => void;
  onExpandedChange?: (expanded: boolean, width: number) => void;
}

function formatValue(value: unknown, t: TFunction<'projectAgentPanel'>): string {
  if (value === null || value === undefined || value === '') return t('emptyValue');
  if (typeof value === 'string') return value;
  return JSON.stringify(value, null, 2);
}

// tool_calls 是后端 TEXT 列存下的 JSON 字符串（数组或 { tool_calls: [...] } 包裹形式）。
// 解析失败或形状不符时返回 0，保证旧消息（无该字段）不受影响。
function countToolCalls(raw?: string): number {
  if (!raw) return 0;
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) return parsed.length;
    if (parsed && typeof parsed === 'object') {
      const list = (parsed as Record<string, unknown>).tool_calls;
      if (Array.isArray(list)) return list.length;
    }
  } catch {
    // 忽略解析失败
  }
  return 0;
}

function fieldLabel(field: string, t: TFunction<'projectAgentPanel'>): string {
  const labels: Record<string, string> = {
    title: t('fieldLabels.title'), description: t('fieldLabels.description'), theme: t('fieldLabels.theme'), genre: t('fieldLabels.genre'),
    target_words: t('fieldLabels.target_words'), status: t('fieldLabels.status'), content: t('fieldLabels.content'), summary: t('fieldLabels.summary'),
    name: t('fieldLabels.name'), age: t('fieldLabels.age'), gender: t('fieldLabels.gender'), role_type: t('fieldLabels.role_type'),
    personality: t('fieldLabels.personality'), background: t('fieldLabels.background'), appearance: t('fieldLabels.appearance'), preferences: t('fieldLabels.preferences'), traits: t('fieldLabels.traits'),
    world_time_period: t('fieldLabels.world_time_period'), world_location: t('fieldLabels.world_location'),
    world_atmosphere: t('fieldLabels.world_atmosphere'), world_rules: t('fieldLabels.world_rules'),
    chapter_count: t('fieldLabels.chapter_count'), narrative_perspective: t('fieldLabels.narrative_perspective'),
    character_count: t('fieldLabels.character_count'),
  };
  return labels[field] || field;
}

// I1：detail.risk.reason 是后端**审计码**（见 backend/app/services/project_agent_risk.py），
// 文案只能活在这里 —— 之前后端把码翻成中文拼进 step.content，英文用户在确认卡上
// 会读到整段中文。逐码写字面量键而不是 `riskReason.${code}`：i18next 开了 strict
// key typing（src/types/i18next.d.ts 声明了 resources），动态模板键过不了 tsc，
// 而且 i18next-cli extract 也扫不到动态键。未列出的码回退 undefined ⇒ 不多渲染一行
// （基础 content 已说明"等待确认"），未知码一律不猜文案。
function riskReasonText(reason: unknown, t: TFunction<'projectAgentPanel'>): string | undefined {
  const texts: Record<string, string> = {
    overwrite_existing_analysis: t('riskReason.overwrite_existing_analysis'),
    chapter_unresolvable: t('riskReason.chapter_unresolvable'),
    analysis_probe_failed: t('riskReason.analysis_probe_failed'),
  };
  return typeof reason === 'string' ? texts[reason] : undefined;
}

function riskReasonOf(detail: Record<string, unknown> | undefined): unknown {
  const risk = detail?.risk;
  if (!risk || typeof risk !== 'object') return undefined;
  return (risk as Record<string, unknown>).reason;
}

// I2：「查看参数与结果」的 <pre> 是调试出口，不得把 risk 的原始审计 JSON
// （{"action":..., "risk_level":2, ...}）dump 给用户 —— 人类可读版本已经在上面的
// content 与 riskReason 文案里。tool_call 同理（另有专门渲染出口）。
// 隐藏键只有这一个来源：过滤条件与"要不要展开 <details>"必须同一个谓词，
// 否则两处条件各写各的，迟早出现"点开来是个空块"或漏过滤。
const DEBUG_DETAIL_HIDDEN_KEYS = new Set(['tool_call', 'risk']);

function detailForDebugDump(detail: Record<string, unknown> | undefined): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(detail || {}).filter(([key]) => !DEBUG_DETAIL_HIDDEN_KEYS.has(key))
  );
}

function timestampMs(value?: string): number | undefined {
  if (!value) return undefined;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function elapsedSeconds(start?: string, end?: string, fallbackEnd?: number): number {
  const startMs = timestampMs(start);
  const endMs = timestampMs(end) ?? fallbackEnd;
  if (startMs === undefined || endMs === undefined) return 0;
  const rawDuration = endMs - startMs;
  const hasTimezone = Boolean(start && /(?:Z|[+-]\d{2}:?\d{2})$/i.test(start));
  if (hasTimezone) return Math.max(0, Math.floor(rawDuration / 1000));

  // SQLite 的 CURRENT_TIMESTAMP 是 UTC，而部分显式更新时间是本地时间。
  // 对无时区时间戳同时尝试本地偏移，选取合理的较短非负耗时。
  const offsetDuration = rawDuration + new Date().getTimezoneOffset() * 60_000;
  const candidates = [rawDuration, offsetDuration].filter(value => value >= 0);
  const duration = candidates.length ? Math.min(...candidates) : 0;
  return Math.floor(duration / 1000);
}

export default function ProjectAgentPanel({
  projectId,
  mobile,
  mobileOpen,
  onMobileClose,
  onExpandedChange,
}: ProjectAgentPanelProps) {
  const { message } = App.useApp();
  const { t } = useTranslation('projectAgentPanel');
  const { token } = theme.useToken();
  const location = useLocation();
  const [expanded, setExpanded] = useState(() => localStorage.getItem(EXPANDED_KEY) !== 'false');
  const [panelWidth, setPanelWidth] = useState(() => {
    const value = Number(localStorage.getItem(WIDTH_KEY));
    return Number.isFinite(value) && value >= 340 && value <= 560 ? value : 410;
  });
  const [conversations, setConversations] = useState<AgentConversation[]>([]);
  const [activeConversationId, setActiveConversationId] = useState<string>();
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameValue, setRenameValue] = useState('');
  const [renaming, setRenaming] = useState(false);
  const [messages, setMessages] = useState<AgentMessage[]>([]);
  const [toolCalls, setToolCalls] = useState<AgentToolCall[]>([]);
  const [executionSteps, setExecutionSteps] = useState<AgentExecutionStep[]>([]);
  const [expandedProcessIds, setExpandedProcessIds] = useState<Set<string>>(() => new Set());
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [input, setInput] = useState('');
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [sending, setSending] = useState(false);
  const [streamingMessageId, setStreamingMessageId] = useState<string>();
  const [decidingId, setDecidingId] = useState<string>();
  const [approvingAllMessageId, setApprovingAllMessageId] = useState<string>();
  const [autoApprove, setAutoApprove] = useState(() => localStorage.getItem(AUTO_APPROVE_KEY) === 'true');
  const [planMode, setPlanMode] = useState(() => localStorage.getItem(PLAN_MODE_KEY) === 'true');
  const endRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController>();

  // issue #262：卸载时清掉延迟刷新定时器，避免向已卸载/已切项目视图回写列表。
  useEffect(() => () => {
    if (titleRefreshTimerRef.current) window.clearTimeout(titleRefreshTimerRef.current);
  }, []);
  const autoApprovalAttemptedRef = useRef<Set<string>>(new Set());

  const notifyLayout = useCallback((nextExpanded: boolean, nextWidth = panelWidth) => {
    onExpandedChange?.(nextExpanded, nextWidth);
  }, [onExpandedChange, panelWidth]);

  const changeExpanded = useCallback((next: boolean) => {
    setExpanded(next);
    localStorage.setItem(EXPANDED_KEY, String(next));
    notifyLayout(next);
  }, [notifyLayout]);

  const notifyToolResources = useCallback((toolCall: AgentToolCall, resources: string[]) => {
    if (!resources.length) return;
    if (resources.includes('tasks')) {
      const taskId = typeof toolCall.result?.entity_id === 'string'
        ? toolCall.result.entity_id
        : undefined;
      eventBus.emit(EventNames.BACKGROUND_TASK_CREATED, {
        projectId,
        taskId,
        resources: resources.filter(resource => resource !== 'tasks'),
      });
    } else {
      eventBus.emit(EventNames.AGENT_DATA_CHANGED, { projectId, resources });
    }
  }, [projectId]);

  // silent：计划轮询 / 收尾刷新不得闪加载态，也不得重置用户手动展开的过程面板。
  const loadConversation = useCallback(async (conversationId: string, opts?: { silent?: boolean }) => {
    const silent = opts?.silent === true;
    if (!silent) setLoadingHistory(true);
    try {
      const detail = await projectAgentApi.getConversation(projectId, conversationId);
      setActiveConversationId(detail.id);
      setMessages(detail.messages);
      setToolCalls(detail.tool_calls);
      setExecutionSteps(detail.execution_steps || []);
      if (!silent) {
        setExpandedProcessIds(new Set(
          (detail.execution_steps || [])
            .filter(step => step.status === 'waiting_confirmation' && step.assistant_message_id)
            .map(step => step.assistant_message_id as string)
        ));
      }
    } catch (error) {
      console.error('加载灵创创作助手对话失败:', error);
    } finally {
      if (!silent) setLoadingHistory(false);
    }
  }, [projectId]);

  const loadConversations = useCallback(async (selectLatest = false) => {
    try {
      const items = await projectAgentApi.listConversations(projectId);
      setConversations(items);
      if (selectLatest && items[0]) await loadConversation(items[0].id);
    } catch (error) {
      console.error('加载灵创创作助手会话列表失败:', error);
    }
  }, [loadConversation, projectId]);

  // ---- PR-3：计划完成后的自动收尾刷新 -------------------------------------
  // 分工：业务数据刷新由 ProjectDetail.tsx 的 SETTLED 监听负责；
  // 本面板只刷会话（messages / tool_calls / execution_steps），两侧互不重叠。
  const sendingRef = useRef(false);
  const titleRefreshTimerRef = useRef<number>();
  const reloadInFlightRef = useRef(false);
  const reloadQueuedRef = useRef(false);
  const pendingSettleConversationRef = useRef<string | null>(null);
  const activeConversationIdRef = useRef<string | undefined>(undefined);
  const resultConversationIdRef = useRef<string | undefined>(undefined);
  // 本轮 SSE 已归属的会话：停止按钮要拿它打服务端取消接口（state 可能还没回填）。
  const turnConversationIdRef = useRef<string | undefined>(undefined);
  // 取消接口的在途 Promise：abort 后必须等它（服务端收尾落盘）再 reload，
  // 否则会读到还在 running 的旧行，界面又转圈。
  const stopPromiseRef = useRef<Promise<AgentTurnCancelResult | undefined> | null>(null);
  // 防重复点停止：等待收尾期间按钮还在，重复调用没有必要。
  const stoppingRef = useRef(false);
  // 停止后的延迟复查定时器：卸载时清掉，别让它在测试/路由切换后打到旧闭包。
  const resyncTimersRef = useRef<number[]>([]);

  useEffect(() => {
    sendingRef.current = sending;
  }, [sending]);

  useEffect(() => {
    activeConversationIdRef.current = activeConversationId;
  }, [activeConversationId]);

  /**
   * 同一时刻至多一条 getConversation 在途；在途期间的事件只留一个 trailing 标记，
   * 因此 N 条并发事件最多产生 2 次请求，而不是 N 次。
   */
  const reloadConversation = useCallback(async (conversationId: string) => {
    if (!conversationId) return;
    if (reloadInFlightRef.current) {
      reloadQueuedRef.current = true;
      return;
    }
    reloadInFlightRef.current = true;
    try {
      do {
        reloadQueuedRef.current = false;
        await loadConversation(conversationId, { silent: true });
      } while (reloadQueuedRef.current);
    } catch (error) {
      console.error('刷新灵创创作助手对话失败:', error);
    } finally {
      reloadInFlightRef.current = false;
    }
  }, [loadConversation]);

  useEffect(() => {
    const handlePlanSettled = (payload?: unknown) => {
      if (!payload || typeof payload !== 'object') return;
      const data = payload as {
        projectId?: string | null;
        conversationId?: string | null;
        taskType?: string | null;
      };
      const decision = decideSettleRefresh({
        taskType: data.taskType,
        eventProjectId: data.projectId,
        currentProjectId: projectId,
        eventConversationId: data.conversationId,
        activeConversationId: activeConversationIdRef.current,
        sending: sendingRef.current,
      });
      if (decision === 'ignore') return;
      if (decision === 'list-only') {
        void loadConversations();
        return;
      }
      const target = data.conversationId || activeConversationIdRef.current;
      if (!target) return;
      // defer：正在流式输出时立刻 reload 会用服务端快照覆盖 send() 的乐观占位消息
      if (decision === 'defer') {
        pendingSettleConversationRef.current = target;
        return;
      }
      void reloadConversation(target);
    };
    eventBus.on(EventNames.BACKGROUND_TASK_SETTLED, handlePlanSettled);
    return () => {
      eventBus.off(EventNames.BACKGROUND_TASK_SETTLED, handlePlanSettled);
      // 卸载或切换项目时丢弃延后的刷新：重订阅后 projectId 已变，旧会话 id
      // 不能再用新项目去拉取。
      pendingSettleConversationRef.current = null;
    };
  }, [loadConversations, projectId, reloadConversation]);

  // 流式结束后补做被 defer 的刷新；期间用户已切走会话则丢弃，避免用旧会话覆盖当前视图。
  useEffect(() => {
    if (sending) return;
    const pending = pendingSettleConversationRef.current;
    if (!pending) return;
    pendingSettleConversationRef.current = null;
    if (pending !== activeConversationIdRef.current) return;
    void reloadConversation(pending);
  }, [reloadConversation, sending]);

  // 计划执行期（数十分钟）SSE 早已关闭，服务端只写库不推事件 ⇒ 用 3s 轮询补偿，
  // 让计划卡逐步推进。停止条件取自服务端事实（计划工具调用离开 executing），
  // 不引入前端自己的超时，也不重复轮询 /api/tasks（FloatingTaskPanel 已在轮）。
  const planRunning = useMemo(() => shouldPollRunningPlan(toolCalls), [toolCalls]);

  useEffect(() => {
    if (!planRunning) return;
    const conversationId = activeConversationId;
    if (!conversationId) return;
    const timer = window.setInterval(() => {
      // 撞上流式输出时本轮跳过（下一轮再补），避免覆盖 send() 的乐观占位消息
      if (sendingRef.current) {
        pendingSettleConversationRef.current = conversationId;
        return;
      }
      void reloadConversation(conversationId);
    }, 3000);
    return () => window.clearInterval(timer);
  }, [activeConversationId, planRunning, reloadConversation]);

  useEffect(() => {
    setActiveConversationId(undefined);
    setMessages([]);
    setToolCalls([]);
    setExecutionSteps([]);
    setExpandedProcessIds(new Set());
    autoApprovalAttemptedRef.current.clear();
    // 切项目 = 换归属：旧会话的收尾标记与在途去重状态必须一起作废，
    // 否则上一项目的 SETTLED 事件会用旧 projectId 去 reload（跨项目串数据）。
    pendingSettleConversationRef.current = null;
    reloadQueuedRef.current = false;
    resultConversationIdRef.current = undefined;
    activeConversationIdRef.current = undefined;
    void loadConversations(true);
    return () => {
      resyncTimersRef.current.forEach(timer => window.clearTimeout(timer));
      resyncTimersRef.current = [];
      // 离开面板/切项目：在跑的回合要真正停掉（仅 abort 停不干净，见 #257）。
      const conversationId = turnConversationIdRef.current;
      if (conversationId) {
        void projectAgentApi.cancelTurn(projectId, conversationId).catch(() => undefined);
      }
      abortRef.current?.abort();
    };
  }, [loadConversations, projectId]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, toolCalls, executionSteps, sending]);

  useEffect(() => {
    if (!mobile) notifyLayout(expanded);
  }, [expanded, mobile, notifyLayout]);

  useEffect(() => {
    const waitingMessageIds = executionSteps
      .filter(step => step.status === 'waiting_confirmation' && step.assistant_message_id)
      .map(step => step.assistant_message_id as string);
    if (!waitingMessageIds.length) return;
    setExpandedProcessIds(current => {
      if (waitingMessageIds.every(id => current.has(id))) return current;
      const next = new Set(current);
      waitingMessageIds.forEach(id => next.add(id));
      return next;
    });
  }, [executionSteps]);

  useEffect(() => {
    if (!executionSteps.some(step => step.status === 'running')) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [executionSteps]);

  const newConversation = async () => {
    try {
      const conversation = await projectAgentApi.createConversation(projectId);
      setConversations(items => [conversation, ...items]);
      setActiveConversationId(conversation.id);
      setMessages([]);
      setToolCalls([]);
      setExecutionSteps([]);
      setExpandedProcessIds(new Set());
    } catch (error) {
      console.error('新建灵创创作助手对话失败:', error);
    }
  };

  const removeConversation = async () => {
    if (!activeConversationId) return;
    try {
      await projectAgentApi.deleteConversation(projectId, activeConversationId);
      setActiveConversationId(undefined);
      setMessages([]);
      setToolCalls([]);
      setExecutionSteps([]);
      setExpandedProcessIds(new Set());
      await loadConversations(true);
    } catch (error) {
      console.error('删除灵创创作助手对话失败:', error);
    }
  };

  const openRename = () => {
    const current = conversations.find(item => item.id === activeConversationId);
    setRenameValue(current?.title || '');
    setRenameOpen(true);
  };

  const submitRename = async () => {
    if (!activeConversationId) return;
    const title = renameValue.trim();
    if (!title) return;
    try {
      setRenaming(true);
      const updated = await projectAgentApi.renameConversation(
        projectId, activeConversationId, title
      );
      setConversations(items => items.map(item => (
        item.id === updated.id ? { ...item, ...updated } : item
      )));
      setRenameOpen(false);
      message.success(t('renameSuccess'));
    } catch (error) {
      console.error('重命名灵创创作助手对话失败:', error);
      message.error(t('renameFailed'));
    } finally {
      setRenaming(false);
    }
  };

  const send = useCallback(async () => {
    const content = input.trim();
    if (!content || sendingRef.current) return;
    setInput('');
    setSending(true);
    // 同步置位：settle 与本轮流式同 tick 到达时也必须判为 defer，不能等 effect 回填 ref。
    sendingRef.current = true;
    const now = new Date().toISOString();
    const userId = `local-user-${Date.now()}`;
    const assistantId = `local-assistant-${Date.now()}`;
    setMessages(items => [
      ...items,
      { id: userId, conversation_id: activeConversationId || '', role: 'user', content, created_at: now },
      { id: assistantId, conversation_id: activeConversationId || '', role: 'assistant', content: '', created_at: now },
    ]);
    setStreamingMessageId(assistantId);
    let streamConversationId = activeConversationId;
    let streamAssistantId = assistantId;
    turnConversationIdRef.current = activeConversationId;
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      await projectAgentApi.chatStream(projectId, {
        conversation_id: activeConversationId,
        message: content,
        page_context: { route: location.pathname, page: location.pathname.split('/').pop() },
        auto_approve: autoApprove,
        plan_mode: planMode,
      }, {
        onConversation: data => {
          streamConversationId = data.conversation_id;
          turnConversationIdRef.current = data.conversation_id;
          setActiveConversationId(data.conversation_id);
          // issue #260：预创建会话的首条消息由后端补出标题，列表即时更新，
          // 不用等下一次重新拉取。
          if (data.title) {
            setConversations(items => items.map(item => (
              item.id === data.conversation_id ? { ...item, title: data.title } : item
            )));
          }
        },
        onStepStart: step => setExecutionSteps(items => [
          ...items.filter(item => item.id !== step.id),
          { ...step, assistant_message_id: step.assistant_message_id || assistantId },
        ]),
        onStepUpdate: step => {
          setExecutionSteps(items => items.map(item => item.id === step.id
            ? { ...step, assistant_message_id: step.assistant_message_id || assistantId }
            : item));
          const toolCall = step.detail?.tool_call as AgentToolCall | undefined;
          if (toolCall) {
            setToolCalls(items => [...items.filter(item => item.id !== toolCall.id), toolCall]);
          }
        },
        onFinalStart: data => {
          streamAssistantId = data.message_id;
          setStreamingMessageId(data.message_id);
          setMessages(items => items.map(item => (
            item.id === assistantId ? { ...item, id: data.message_id } : item
          )));
          setExecutionSteps(items => items.map(step => (
            step.assistant_message_id === assistantId
              ? { ...step, assistant_message_id: data.message_id }
              : step
          )));
          setExpandedProcessIds(current => {
            if (!current.has(assistantId)) return current;
            const next = new Set(current);
            next.delete(assistantId);
            next.add(data.message_id);
            return next;
          });
        },
        onFinalChunk: chunk => setMessages(items => items.map(item => (
          item.id === streamAssistantId || item.id === assistantId
            ? { ...item, content: item.content + chunk }
            : item
        ))),
        onChunk: chunk => setMessages(items => items.map(item => (
          item.id === streamAssistantId || item.id === assistantId
            ? { ...item, content: item.content + chunk }
            : item
        ))),
        onToolProposed: toolCall => setToolCalls(items => [...items, toolCall]),
        onToolExecuted: data => {
          setToolCalls(items => [
            ...items.filter(item => item.id !== data.tool_call.id),
            data.tool_call,
          ]);
          notifyToolResources(data.tool_call, data.resources || []);
        },
        onResult: data => {
          // SSE 的权威收口：记下真正归属的会话，收尾后按它 reload，
          // 顺带让 Task 4 的 defer 队列有一个明确目标。
          if (data?.conversation_id) {
            streamConversationId = data.conversation_id;
            turnConversationIdRef.current = data.conversation_id;
            setActiveConversationId(data.conversation_id);
          }
          if (data?.conversation_id) resultConversationIdRef.current = data.conversation_id;
        },
        // 服务端收口成「已停止」（取消接口被其它端调用 / 单回合超时）：
        // 本端那次 fetch 可能还连着，所以由服务端事件把占位消息补上终止文案。
        onCancelled: content => {
          setExecutionSteps(items => items.map(step => (
            (step.assistant_message_id === assistantId
              || step.assistant_message_id === streamAssistantId)
            && step.status === 'running'
              ? {
                  ...step,
                  status: 'cancelled',
                  content: t('executionStoppedByUser'),
                  updated_at: new Date().toISOString(),
                }
              : step
          )));
          setMessages(items => items.map(item => (
            (item.id === streamAssistantId || item.id === assistantId) && !item.content
              ? { ...item, content }
              : item
          )));
        },
        onError: error => message.error(error),
      }, controller.signal);
      await loadConversations();
      const targetConversation = resultConversationIdRef.current || streamConversationId;
      resultConversationIdRef.current = undefined;
      if (targetConversation) await reloadConversation(targetConversation);
      // 流式期间被 defer 的计划收尾：此刻一定补一次，避免"要等下一次轮询才见收尾"
      const pendingSettle = pendingSettleConversationRef.current;
      if (pendingSettle) {
        pendingSettleConversationRef.current = null;
        await reloadConversation(pendingSettle);
      }
    } catch (error) {
      const aborted = (error as Error).name === 'AbortError';
      setExecutionSteps(items => items.map(step => (
        step.assistant_message_id === assistantId && step.status === 'running'
          ? {
              ...step,
              status: aborted ? 'cancelled' : 'failed',
              content: aborted ? t('executionStoppedByUser') : t('executionAbortedByFailure'),
              updated_at: new Date().toISOString(),
            }
          : step
      )));
      if (aborted) {
        setMessages(items => items.map(item => (
          (item.id === streamAssistantId || item.id === assistantId) && !item.content
            ? { ...item, content: t('stoppedGenerating') }
            : item
        )));
      } else {
        const detail = (error as Error).message || t('assistantRequestFailed');
        message.error(detail);
        setMessages(items => items.map(item => (
          (item.id === streamAssistantId || item.id === assistantId) && !item.content
            ? { ...item, content: t('requestFailed', { message: detail }) }
            : item
        )));
      }
      if (streamConversationId) {
        try {
          // 停止按钮触发的取消：等取消接口确认服务端已收尾（最长 8s），再读持久化
          // 状态；只等 100ms 会与后台 finalize 赛跑，读到 running 旧行。
          if (aborted && stopPromiseRef.current) {
            const pendingStop = stopPromiseRef.current;
            stopPromiseRef.current = null;
            const raced = await Promise.race([
              pendingStop,
              new Promise<null>(resolve => window.setTimeout(() => resolve(null), 8000)),
            ]);
            // 接口可能在「已请求停止但收尾还没落盘」(settled=false)、超时或请求失败时
            // 返回：此刻 reload 仍会读到 running 旧行，且之后没有任何刷新触发器 ⇒ 必须
            // 补一次延迟复查，否则转圈会一直留到用户手动操作（issue #257 的原始症状）。
            const needsResync = !raced || (raced.cancelled === true && raced.settled !== true);
            const resyncTarget = streamConversationId;
            if (needsResync && resyncTarget) {
              // 收尾可能排队等 SQLite 写锁：两次延迟复查覆盖 30s 量级的写锁等待里
              // 最常见的那一段；之后再没有 running 行就自然停在已停止状态。
              [1500, 4000].forEach(delay => {
                const timer = window.setTimeout(() => {
                  void reloadConversation(resyncTarget).catch(error => {
                    console.error('停止后复查会话失败:', error);
                  });
                }, delay);
                resyncTimersRef.current.push(timer);
              });
            }
          }
          // 等待服务端完成中断收尾，再以持久化消息和步骤替换本地占位内容。
          await new Promise(resolve => window.setTimeout(resolve, 100));
          await loadConversations();
          await loadConversation(streamConversationId);
        } catch (reloadError) {
          console.error('重新加载中断对话失败:', reloadError);
        }
      }
    } finally {
      setSending(false);
      sendingRef.current = false;
      abortRef.current = undefined;
      turnConversationIdRef.current = undefined;
      stopPromiseRef.current = null;
      stoppingRef.current = false;
      setStreamingMessageId(undefined);
      // issue #262：模型标题在首轮后异步生成，延迟拉一次列表让标题尽快出现。
      if (titleRefreshTimerRef.current) window.clearTimeout(titleRefreshTimerRef.current);
      titleRefreshTimerRef.current = window.setTimeout(() => {
        void loadConversations();
      }, 1500);
    }
  }, [activeConversationId, autoApprove, input, loadConversation, loadConversations, location.pathname, message, notifyToolResources, planMode, projectId, reloadConversation, t]);

  const stopTurn = useCallback(() => {
    if (stoppingRef.current) return;
    stoppingRef.current = true;
    // 双保险（issue #257）：先打服务端取消接口，再掐本地流。只 abort 时后端可能
    // 收不到断开信号（代理/后台标签页/回合已崩在半路），token 会继续烧。
    const conversationId = turnConversationIdRef.current;
    if (conversationId) {
      stopPromiseRef.current = projectAgentApi
        .cancelTurn(projectId, conversationId)
        .catch(error => {
          console.error('停止灵创创作助手回合失败:', error);
          return undefined;
        });
    }
    abortRef.current?.abort();
  }, [projectId]);

  const decideTool = async (toolCall: AgentToolCall, confirm: boolean) => {
    setDecidingId(toolCall.id);
    try {
      const result = confirm
        ? await projectAgentApi.confirmToolCall(projectId, toolCall.id)
        : await projectAgentApi.rejectToolCall(projectId, toolCall.id);
      message.success(result.message);
      notifyToolResources(result.tool_call, result.resources);
      if (activeConversationId) await loadConversation(activeConversationId);
      await loadConversations();
    } catch (error) {
      message.error((error as Error).message || t('processChangeFailed'));
      console.error('处理灵创创作助手修改失败:', error);
      if (activeConversationId) await loadConversation(activeConversationId);
    } finally {
      setDecidingId(undefined);
    }
  };

  const approveAllTools = useCallback(async (toolCallsToApprove: AgentToolCall[], messageId: string) => {
    if (!toolCallsToApprove.length || decidingId || approvingAllMessageId) return;
    setApprovingAllMessageId(messageId);
    let completed = 0;
    const failures: string[] = [];
    try {
      for (const toolCall of toolCallsToApprove) {
        try {
          const result = await projectAgentApi.confirmToolCall(projectId, toolCall.id);
          notifyToolResources(result.tool_call, result.resources);
          completed += 1;
        } catch (error) {
          failures.push((error as Error).message || toolCall.tool_name);
        }
      }
      if (activeConversationId) await loadConversation(activeConversationId);
      await loadConversations();
      if (completed && !failures.length) {
        message.success(t('approvedExecuted', { count: completed }));
      } else if (completed) {
        message.warning(t('partiallyExecuted', { completed, failed: failures.length }));
      } else if (failures.length) {
        message.error(t('noChangesExecuted'));
      }
    } finally {
      setApprovingAllMessageId(undefined);
    }
  }, [activeConversationId, approvingAllMessageId, decidingId, loadConversation, loadConversations, message, notifyToolResources, projectId, t]);

  const toggleAutoApprove = (enabled: boolean) => {
    setAutoApprove(enabled);
    localStorage.setItem(AUTO_APPROVE_KEY, String(enabled));
    message.info(enabled ? t('autoApproveEnabled') : t('manualApproveEnabled'));
  };

  const togglePlanMode = (enabled: boolean) => {
    setPlanMode(enabled);
    localStorage.setItem(PLAN_MODE_KEY, String(enabled));
    message.info(enabled ? t('planModeEnabled') : t('planModeDisabled'));
  };

  // 开启自动批准后，处理已经在历史对话中等待确认的修改。
  useEffect(() => {
    if (!autoApprove || sending || decidingId || approvingAllMessageId) return;
    const planWaiting = toolCalls.filter(toolCall => (
      isPlanToolCall(toolCall)
      && toolCall.status === 'waiting_confirmation'
      && !autoApprovalAttemptedRef.current.has(toolCall.id)
    ));
    const otherWaiting = toolCalls.filter(toolCall => (
      !isPlanToolCall(toolCall)
      && toolCall.status === 'waiting_confirmation'
      && !autoApprovalAttemptedRef.current.has(toolCall.id)
    ));
    if (planWaiting.length) {
      planWaiting.forEach(toolCall => autoApprovalAttemptedRef.current.add(toolCall.id));
      void (async () => {
        for (const toolCall of planWaiting) {
          const payload = parsePlanPayload(toolCall);
          if (!payload) continue;
          try {
            await projectAgentApi.approvePlan(projectId, toolCall.id, {
              selected_step_ids: payload.steps.map(step => step.id),
            });
            message.success(t('planApprovedToast'));
          } catch (error) {
            message.error(t('planApproveFailed', { message: (error as Error).message }));
          }
        }
        if (activeConversationId) await reloadConversation(activeConversationId);
      })();
    }
    if (!otherWaiting.length) return;
    otherWaiting.forEach(toolCall => autoApprovalAttemptedRef.current.add(toolCall.id));
    void approveAllTools(otherWaiting, 'auto-approve');
  }, [activeConversationId, approveAllTools, approvingAllMessageId, autoApprove, decidingId, message, projectId, reloadConversation, sending, t, toolCalls]);

  const startResize = (event: React.MouseEvent) => {
    event.preventDefault();
    const startX = event.clientX;
    const startWidth = panelWidth;
    const move = (moveEvent: MouseEvent) => {
      const next = Math.min(560, Math.max(340, startWidth + startX - moveEvent.clientX));
      setPanelWidth(next);
      notifyLayout(true, next);
    };
    const stop = (upEvent: MouseEvent) => {
      const next = Math.min(560, Math.max(340, startWidth + startX - upEvent.clientX));
      setPanelWidth(next);
      localStorage.setItem(WIDTH_KEY, String(next));
      notifyLayout(true, next);
      window.removeEventListener('mousemove', move);
      window.removeEventListener('mouseup', stop);
    };
    window.addEventListener('mousemove', move);
    window.addEventListener('mouseup', stop);
  };

  const conversationMenu = useMemo(() => ({
    items: conversations.length
      ? conversations.map(item => ({ key: item.id, label: item.title }))
      : [{ key: 'empty', label: t('noConversations'), disabled: true }],
    onClick: ({ key }: { key: string }) => key !== 'empty' && void loadConversation(key),
  }), [conversations, loadConversation, t]);

  // 计划卡单点挂载：整份计划只有一个批准入口（架构 §2「一次批准整份计划」）。
  // 判据取服务端事实（propose_plan 且仍 waiting_confirmation），刷新与轮询后都成立。
  const awaitingPlanCalls = useMemo(() => toolCalls.filter(toolCall => (
    isPlanToolCall(toolCall) && toolCall.status === 'waiting_confirmation'
  )), [toolCalls]);

  // 收尾摘要识别共用这一份集合；放进 renderToolMessage 里会让每条 tool 消息重建一次（O(n²)）。
  const planToolCallIds = useMemo(() => new Set(
    toolCalls.filter(isPlanToolCall).map(toolCall => toolCall.id)
  ), [toolCalls]);

  // 运行中的计划：进度块 + 唯一停止入口（planTaskIdOf 读 result.entity_id，
  // 需要 approve-plan 把 {entity_id, task_type} 持久化进 AgentToolCall.result）
  const runningPlans = useMemo(() => toolCalls
    .filter(toolCall => isPlanToolCall(toolCall) && toolCall.status === 'executing')
    .map(toolCall => ({ toolCall, planTaskId: planTaskIdOf(toolCall) }))
    .filter((item): item is { toolCall: AgentToolCall; planTaskId: string } => Boolean(item.planTaskId)), [toolCalls]);

  const stopPlan = useCallback(async (planTaskId: string) => {
    try {
      await projectAgentApi.cancelPlan(projectId, planTaskId);
      message.success(t('planCancelToast'));
      if (activeConversationId) await reloadConversation(activeConversationId);
    } catch (error) {
      console.error('停止计划失败:', error);
    }
  }, [activeConversationId, message, projectId, reloadConversation, t]);

  const renderStepIcon = (step: AgentExecutionStep) => {
    if (step.status === 'running') return <LoadingOutlined spin style={{ color: token.colorPrimary }} />;
    if (step.status === 'failed') return <CloseCircleOutlined style={{ color: token.colorError }} />;
    if (step.status === 'cancelled') return <StopOutlined style={{ color: token.colorTextSecondary }} />;
    if (step.status === 'rejected') return <CloseCircleOutlined style={{ color: token.colorTextSecondary }} />;
    if (step.status === 'waiting_confirmation') return <ToolOutlined style={{ color: token.colorWarning }} />;
    if (step.category === 'analysis') return <BulbOutlined style={{ color: token.colorPrimary }} />;
    if (step.category === 'mcp') return <ApiOutlined style={{ color: token.colorInfo }} />;
    if (step.category === 'skill') return <ThunderboltOutlined style={{ color: token.colorWarning }} />;
    return <CheckCircleOutlined style={{ color: token.colorSuccess }} />;
  };

  const categoryLabel = (category: string, t: TFunction<'projectAgentPanel'>) => ({
    analysis: t('category.analysis'),
    project: t('category.project'),
    mcp: 'MCP',
    skill: 'Skill',
  }[category] || t('category.default'));

  const renderChangePreview = (toolCall?: AgentToolCall) => {
    if (!toolCall?.preview) return null;
    return (
      <div style={{ marginTop: 10 }}>
        <Text strong style={{ fontSize: 12 }}>{toolCall.preview.label}</Text>
        {Object.entries(toolCall.preview.changes || {}).map(([field, change]) => (
          <div key={field} style={{ marginTop: 8 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>{fieldLabel(field, t)}</Text>
            <div style={{
              marginTop: 4, padding: 8, borderRadius: 6, fontSize: 12,
              background: token.colorErrorBg, textDecoration: 'line-through',
              whiteSpace: 'pre-wrap', maxHeight: 120, overflow: 'auto',
            }}>{formatValue(change.before, t)}</div>
            <div style={{
              marginTop: 4, padding: 8, borderRadius: 6, fontSize: 12,
              background: token.colorSuccessBg, whiteSpace: 'pre-wrap',
              maxHeight: 160, overflow: 'auto',
            }}>{formatValue(change.after, t)}</div>
          </div>
        ))}
        {toolCall.status === 'waiting_confirmation' && (
          <Space style={{ marginTop: 12 }}>
            <Button
              type="primary" size="small" icon={<CheckOutlined />}
              loading={decidingId === toolCall.id}
              disabled={Boolean(approvingAllMessageId)}
              onClick={() => void decideTool(toolCall, true)}
            >{t('confirmChange')}</Button>
            <Button
              size="small" icon={<CloseOutlined />} disabled={Boolean(decidingId || approvingAllMessageId)}
              onClick={() => void decideTool(toolCall, false)}
            >{t('cancel')}</Button>
          </Space>
        )}
      </div>
    );
  };

  const renderToolMessage = (item: AgentMessage) => {
    let toolName: string = t('tool');
    let resultText = item.content;
    try {
      const parsed = JSON.parse(item.content) as { tool?: unknown; error?: unknown; result?: unknown };
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.tool === 'string' && parsed.tool) toolName = parsed.tool;
        if (parsed.error) {
          const errorDetail = typeof parsed.error === 'string' ? parsed.error : JSON.stringify(parsed.error);
          resultText = t('error', { message: errorDetail });
        } else {
          resultText = formatValue(parsed.result, t);
        }
      }
    } catch {
      // content 不是合法 JSON 时回退为原始文本
    }
    const isPlanSummary = isPlanSummaryMessage(
      { tool_call_id: item.tool_call_id, parsedToolName: toolName },
      planToolCallIds,
    );
    // 收尾摘要：默认展开的纯文本块。刻意不接 MarkdownRenderer —— 这段文案由服务端
    // 结构化摘要生成，任何 markdown/HTML 都只应当作为字面量出现（既有安全决定）。
    if (isPlanSummary) {
      return (
        <div key={item.id} style={{ marginBottom: 10 }}>
          <div style={{ display: 'flex', gap: 8 }}>
            <div style={{
              width: 24, height: 24, borderRadius: '50%', flexShrink: 0,
              display: 'grid', placeItems: 'center',
              background: token.colorBgContainer,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}>
              <AssistantLogo size={20} />
            </div>
            <div style={{ maxWidth: 'calc(100% - 42px)', minWidth: 0, flex: 1 }}>
              <Text type="secondary" style={{ fontSize: 11 }}>{t('toolCall', { name: toolName })}</Text>
              <div
                data-testid="plan-summary-text"
                style={{
                  marginTop: 4, padding: 8, borderRadius: 6, fontSize: 12,
                  background: token.colorFillQuaternary,
                  whiteSpace: 'pre-wrap', wordBreak: 'break-word',
                  color: token.colorText,
                }}
              >{resultText}</div>
            </div>
          </div>
        </div>
      );
    }
    return (
      <div key={item.id} style={{ marginBottom: 10 }}>
        <div style={{ display: 'flex', gap: 8 }}>
          <div style={{
            width: 24, height: 24, borderRadius: '50%', flexShrink: 0,
            display: 'grid', placeItems: 'center',
            background: token.colorBgContainer,
            border: `1px solid ${token.colorBorderSecondary}`,
          }}>
            <AssistantLogo size={20} />
          </div>
          <div style={{ maxWidth: 'calc(100% - 42px)', minWidth: 0, flex: 1 }}>
            <details style={{ fontSize: 12 }}>
              <summary style={{ cursor: 'pointer', color: token.colorTextSecondary, userSelect: 'none' }}>
                {t('toolCall', { name: toolName })}
              </summary>
              <pre style={{
                margin: '6px 0 0', padding: 8, borderRadius: 6,
                background: token.colorFillQuaternary, whiteSpace: 'pre-wrap',
                wordBreak: 'break-word', maxHeight: 220, overflow: 'auto',
                color: token.colorTextSecondary,
              }}>{resultText}</pre>
            </details>
          </div>
        </div>
      </div>
    );
  };

  const renderProcess = (steps: AgentExecutionStep[], messageId: string) => {
    if (!steps.length) return null;
    const ordered = [...steps].sort((a, b) => a.sequence - b.sequence);
    const running = ordered.some(step => step.status === 'running');
    const waiting = ordered.some(step => step.status === 'waiting_confirmation');
    const failed = ordered.some(step => step.status === 'failed');
    const cancelled = ordered.some(step => step.status === 'cancelled');
    const firstStep = ordered.reduce<AgentExecutionStep | undefined>((earliest, step) => {
      const value = timestampMs(step.created_at);
      const earliestValue = timestampMs(earliest?.created_at);
      return value !== undefined && (earliestValue === undefined || value < earliestValue) ? step : earliest;
    }, undefined);
    const lastStep = ordered.reduce<AgentExecutionStep | undefined>((latest, step) => {
      const value = timestampMs(step.updated_at) ?? timestampMs(step.created_at);
      const latestValue = timestampMs(latest?.updated_at) ?? timestampMs(latest?.created_at);
      return value !== undefined && (latestValue === undefined || value > latestValue) ? step : latest;
    }, undefined);
    const processElapsed = elapsedSeconds(
      firstStep?.created_at,
      running ? undefined : (lastStep?.updated_at || lastStep?.created_at),
      nowMs
    );
    const processKey = `process-${messageId}`;
    const waitingToolCalls = toolCalls.filter(toolCall => (
      toolCall.status === 'waiting_confirmation'
      && !isPlanToolCall(toolCall)
      && ordered.some(step => step.tool_call_id === toolCall.id)
    ));
    const statusTag = running
      ? <Tag icon={<LoadingOutlined spin />} color="processing">{t('status.running')}</Tag>
      : waiting
        ? <Tag color="orange">{t('status.waitingConfirmation')}</Tag>
        : failed
          ? <Tag color="error">{t('status.partialFailed')}</Tag>
          : cancelled
            ? <Tag>{t('status.cancelled')}</Tag>
          : <Tag color="success">{t('status.completed')}</Tag>;

    return (
      <div style={{ width: '100%', marginBottom: 10 }}>
        <Collapse
          size="small"
          bordered={false}
          activeKey={expandedProcessIds.has(messageId) ? [processKey] : []}
          onChange={keys => {
            const open = (Array.isArray(keys) ? keys : [keys]).includes(processKey);
            setExpandedProcessIds(current => {
              const next = new Set(current);
              if (open) next.add(messageId);
              else next.delete(messageId);
              return next;
            });
          }}
          items={[{
            key: processKey,
            label: (
              <Space size={6} wrap>
                <BulbOutlined />
                <Text style={{ fontSize: 12 }}>{t('processLabel')}</Text>
                <Text type="secondary" style={{ fontSize: 11 }}>{t('stepCount', { count: ordered.length })}</Text>
                <Text type="secondary" style={{ fontSize: 11 }}>{processElapsed}S</Text>
                {statusTag}
              </Space>
            ),
            children: (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {waitingToolCalls.length > 1 && !autoApprove && (
                  <Button
                    type="primary"
                    size="small"
                    icon={<CheckOutlined />}
                    loading={approvingAllMessageId === messageId}
                    disabled={Boolean(decidingId || approvingAllMessageId)}
                    onClick={() => void approveAllTools(waitingToolCalls, messageId)}
                  >
                    {t('approveAll', { count: waitingToolCalls.length })}
                  </Button>
                )}
                {ordered.map(step => {
                  const toolCall = step.tool_call_id
                    ? toolCalls.find(item => item.id === step.tool_call_id)
                    : undefined;
                  const debugDetail = detailForDebugDump(step.detail);
                  const riskReason = riskReasonText(riskReasonOf(step.detail), t);
                  return (
                    <div key={step.id} style={{
                      borderLeft: `2px solid ${step.status === 'failed' ? token.colorError : step.status === 'waiting_confirmation' ? token.colorWarning : token.colorBorder}`,
                      paddingLeft: 10,
                    }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        {renderStepIcon(step)}
                        <Tag style={{ margin: 0, fontSize: 10 }}>{categoryLabel(step.category, t)}</Tag>
                        <Text strong style={{ fontSize: 12, flex: 1 }}>{step.title}</Text>
                        <Text type="secondary" style={{ fontSize: 11, flexShrink: 0 }}>
                          {elapsedSeconds(step.created_at, step.status === 'running' ? undefined : step.updated_at, nowMs)}S
                        </Text>
                      </div>
                      {step.content && (
                        <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 5 }}>
                          {step.content}
                        </Text>
                      )}
                      {riskReason && (
                        <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 5 }} data-testid="risk-reason">
                          {riskReason}
                        </Text>
                      )}
                      {Object.keys(debugDetail).length > 0 && (
                        <details style={{ marginTop: 7, fontSize: 12 }}>
                          <summary style={{ cursor: 'pointer', color: token.colorTextSecondary }}>{t('viewParams')}</summary>
                          <pre style={{
                            margin: '6px 0 0', padding: 8, borderRadius: 6,
                            background: token.colorFillQuaternary, whiteSpace: 'pre-wrap',
                            wordBreak: 'break-word', maxHeight: 220, overflow: 'auto',
                          }}>{formatValue(debugDetail, t)}</pre>
                        </details>
                      )}
                      {renderChangePreview(toolCall)}
                    </div>
                  );
                })}
              </div>
            ),
          }]}
        />
      </div>
    );
  };

  const body = (
    <div style={{ height: '100%', display: 'flex', flexDirection: 'column', minWidth: 0, minHeight: 0, overflow: 'hidden' }}>
      <div style={{
        height: 52, padding: '0 12px', borderBottom: `1px solid ${token.colorBorderSecondary}`,
        display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexShrink: 0,
      }}>
        <Space size={8}>
          <AssistantLogo size={28} />
          <Title level={5} style={{ margin: 0 }}>{t('assistantName')}</Title>
        </Space>
        <Space size={2}>
          <Dropdown menu={conversationMenu} trigger={['click']}>
            <Tooltip title={t('historyConversations')}><Button type="text" icon={<HistoryOutlined />} /></Tooltip>
          </Dropdown>
          <Tooltip title={t('newConversation')}><Button type="text" icon={<PlusOutlined />} onClick={() => void newConversation()} /></Tooltip>
          {activeConversationId && (
            <Tooltip title={t('renameConversation')}>
              <Button type="text" icon={<EditOutlined />} onClick={openRename} />
            </Tooltip>
          )}
          {activeConversationId && (
            <Popconfirm title={t('deleteCurrentConfirm')} onConfirm={() => void removeConversation()}>
              <Tooltip title={t('deleteConversation')}><Button type="text" danger icon={<DeleteOutlined />} /></Tooltip>
            </Popconfirm>
          )}
          {mobile ? (
            <Button type="text" icon={<CloseOutlined />} onClick={onMobileClose} />
          ) : (
            <Tooltip title={t('collapse')}><Button type="text" icon={<MenuFoldOutlined />} onClick={() => changeExpanded(false)} /></Tooltip>
          )}
        </Space>
        <Modal
          title={t('renameConversation')}
          open={renameOpen}
          onOk={() => void submitRename()}
          onCancel={() => setRenameOpen(false)}
          confirmLoading={renaming}
          okText={t('renameSave')}
          cancelText={t('renameCancel')}
          destroyOnHidden
        >
          <Input
            value={renameValue}
            onChange={event => setRenameValue(event.target.value)}
            placeholder={t('renamePlaceholder')}
            maxLength={60}
            onPressEnter={() => void submitRename()}
          />
        </Modal>
      </div>

      <div style={{ flex: '1 1 0', minHeight: 0, overflowY: 'auto', padding: 12 }}>
        {loadingHistory ? (
          <div style={{ height: '100%', display: 'grid', placeItems: 'center' }}><Spin /></div>
        ) : messages.length === 0 ? (
          <div style={{
            minHeight: '100%', display: 'flex', flexDirection: 'column',
            alignItems: 'center', justifyContent: 'center', textAlign: 'center', padding: 24,
          }}>
            <AssistantLogo size={72} />
            <div style={{ marginTop: 14 }}>
              <Text strong>{t('emptyStateTitle')}</Text><br />
              <Text type="secondary" style={{ fontSize: 12 }}>{t('emptyStateHint')}</Text>
            </div>
          </div>
        ) : messages.filter(item => item.role === 'user' || item.role === 'assistant' || item.role === 'tool').map((item, index, visibleMessages) => {
          if (item.role === 'tool') return renderToolMessage(item);
          const previousUserMessage = item.role === 'assistant'
            ? visibleMessages.slice(0, index).reverse().find(messageItem => messageItem.role === 'user')
            : undefined;
          const relatedSteps = item.role === 'assistant'
            ? executionSteps.filter(step => (
              step.assistant_message_id === item.id
              || (!step.assistant_message_id && step.user_message_id === previousUserMessage?.id)
            ))
            : [];
          const toolCallCount = item.role === 'assistant' ? countToolCalls(item.tool_calls) : 0;
          return (
            <div key={item.id} data-testid={`agent-message-${item.id}`} style={{ marginBottom: 14 }}>
              <div style={{
                display: 'flex', gap: 8,
                flexDirection: item.role === 'user' ? 'row-reverse' : 'row',
              }}>
                <div style={{
                  width: 28, height: 28, borderRadius: '50%', flexShrink: 0,
                  display: 'grid', placeItems: 'center',
                  background: item.role === 'user' ? token.colorPrimary : token.colorBgContainer,
                  color: item.role === 'user' ? token.colorWhite : token.colorText,
                  border: item.role === 'assistant' ? `1px solid ${token.colorBorderSecondary}` : undefined,
                }}>
                  {item.role === 'user'
                    ? <UserOutlined />
                    : <AssistantLogo size={24} />}
                </div>
                <div style={{ maxWidth: 'calc(100% - 42px)', flex: item.role === 'assistant' ? 1 : undefined, minWidth: 0 }}>
                  {item.role === 'assistant' && renderProcess(relatedSteps, item.id)}
                  <div style={{
                    padding: '8px 11px', borderRadius: 10,
                    background: item.role === 'user' ? token.colorPrimary : token.colorFillQuaternary,
                    color: item.role === 'user' ? token.colorWhite : token.colorText,
                    whiteSpace: item.role === 'user' ? 'pre-wrap' : undefined,
                  }}>
                    {item.role === 'assistant'
                      ? (item.content
                          ? <MarkdownRenderer content={item.content} compact />
                          : (toolCallCount > 0
                              ? <Text type="secondary" style={{ fontSize: 12 }}>{t('preparingToolCalls', { count: toolCallCount })}</Text>
                              : (sending && item.id === streamingMessageId
                                  ? <Spin size="small" />
                                  : null)))
                      : item.content}
                  </div>
                </div>
              </div>
            </div>
          );
        })}
        <div ref={endRef} />
      </div>

      {awaitingPlanCalls.length > 0 && (
        <div style={{
          padding: '0 12px 10px', display: 'flex', flexDirection: 'column',
          minHeight: 0, maxHeight: '50%', overflow: 'hidden', flexShrink: 1,
        }}>
          {awaitingPlanCalls.map(toolCall => (
            <PlanApprovalCard
              key={toolCall.id}
              projectId={projectId}
              toolCall={toolCall}
              onDecided={() => {
                if (activeConversationId) void reloadConversation(activeConversationId);
                void loadConversations();
              }}
            />
          ))}
        </div>
      )}

      {runningPlans.length > 0 && (
        <div data-testid="plan-progress" style={{
          padding: '0 12px 10px', display: 'flex', flexDirection: 'column', gap: 6,
          minHeight: 0, maxHeight: '25%', overflowY: 'auto', flexShrink: 1,
        }}>
          {runningPlans.map(({ toolCall, planTaskId }) => {
            const payload = parsePlanPayload(toolCall);
            const total = payload ? payload.steps.length : 0;
            const steps = planProgressSteps(executionSteps, toolCall.id);
            const done = steps.filter(step => step.status === 'completed' || step.status === 'failed').length;
            return (
              <div key={toolCall.id} style={{
                border: `1px solid ${token.colorBorderSecondary}`, borderRadius: 10, padding: 10,
              }}>
                <Space size={6} wrap>
                  <LoadingOutlined spin style={{ color: token.colorPrimary }} />
                  <Text strong style={{ fontSize: 12 }}>{t('planCardTitle')}</Text>
                  <Text type="secondary" style={{ fontSize: 11 }}>
                    {t('planStepProgress', { current: Math.min(done, total), total })}
                  </Text>
                </Space>
                <div data-testid="plan-steps" style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {steps.map(step => (
                    <div key={step.id} style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      {renderStepIcon(step)}
                      <Text style={{ fontSize: 12, flex: 1 }}>{step.title}</Text>
                    </div>
                  ))}
                </div>
                <Popconfirm
                  title={t('planStop')}
                  description={t('planUncancellableNotice')}
                  okText={t('planStop')}
                  cancelText={t('cancel')}
                  onConfirm={() => void stopPlan(planTaskId)}
                >
                  <Button
                    data-testid="plan-stop-button"
                    size="small"
                    danger
                    icon={<StopOutlined />}
                    style={{ marginTop: 8 }}
                  >{t('planStop')}</Button>
                </Popconfirm>
              </div>
            );
          })}
        </div>
      )}

      <div style={{ padding: 10, borderTop: `1px solid ${token.colorBorderSecondary}`, flexShrink: 0 }}>
        <TextArea
          value={input}
          onChange={event => setInput(event.target.value)}
          onPressEnter={event => {
            if (!event.shiftKey) {
              event.preventDefault();
              void send();
            }
          }}
          placeholder={t('placeholder.ask')}
          autoSize={{ minRows: 2, maxRows: 5 }}
          disabled={sending}
        />
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 8 }}>
        <Space size={10}>
          <Space size={6}>
            <SafetyCertificateOutlined style={{ color: autoApprove ? token.colorSuccess : token.colorTextSecondary }} />
            <Text type="secondary" style={{ fontSize: 11 }}>
              {autoApprove ? t('autoApprove') : t('manualApprove')}
            </Text>
            <Switch size="small" checked={autoApprove} onChange={toggleAutoApprove} />
          </Space>
          <Space size={6}>
            <ThunderboltOutlined style={{ color: planMode ? token.colorSuccess : token.colorTextSecondary }} />
            <Text type="secondary" style={{ fontSize: 11 }}>
              {t('planMode')}
            </Text>
            <Switch size="small" checked={planMode} onChange={togglePlanMode} />
          </Space>
        </Space>
          <Space size={6}>
            {sending && (
              <Button size="small" icon={<StopOutlined />} onClick={stopTurn}>{t('stop')}</Button>
            )}
            <Button
              data-testid="composer-send"
              type="primary"
              size="small"
              icon={<SendOutlined />}
              disabled={sending || !input.trim()}
              onClick={() => void send()}
            >{t('send')}</Button>
          </Space>
        </div>
      </div>
    </div>
  );

  if (mobile) {
    return (
      <Drawer
        placement="right"
        open={mobileOpen}
        onClose={onMobileClose}
        width="92vw"
        closable={false}
        styles={{ body: { padding: 0, height: '100%' } }}
      >
        {body}
      </Drawer>
    );
  }

  if (!expanded) {
    return (
      <div style={{
        width: 48, flex: '0 0 48px', borderLeft: `1px solid ${token.colorBorderSecondary}`,
        display: 'flex', justifyContent: 'center', paddingTop: 10, background: token.colorBgContainer,
      }}>
        <Tooltip title={t('expandAssistant', { name: t('assistantName') })} placement="left">
          <Button type="text" icon={<AssistantLogo size={20} />} onClick={() => changeExpanded(true)} />
        </Tooltip>
      </div>
    );
  }

  return (
    <div style={{
      width: panelWidth, flex: `0 0 ${panelWidth}px`, height: '100%', position: 'relative',
      borderLeft: `1px solid ${token.colorBorderSecondary}`, background: token.colorBgContainer,
    }}>
      <div
        onMouseDown={startResize}
        style={{ position: 'absolute', left: -4, top: 0, bottom: 0, width: 8, cursor: 'col-resize', zIndex: 2 }}
      />
      {body}
    </div>
  );
}
