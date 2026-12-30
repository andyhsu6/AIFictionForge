import { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { List, Button, Modal, Form, Input, Select, App, Empty, Space, Badge, Tag, Card, InputNumber, Alert, Radio, Descriptions, Collapse, Popconfirm, Pagination, Switch, theme } from 'antd';
import { EditOutlined, FileTextOutlined, ThunderboltOutlined, LockOutlined, DownloadOutlined, SettingOutlined, FundOutlined, SyncOutlined, CheckCircleOutlined, CloseCircleOutlined, RocketOutlined, StopOutlined, InfoCircleOutlined, CaretRightOutlined, DeleteOutlined, BookOutlined, FormOutlined, PlusOutlined, ReadOutlined, FileSearchOutlined, SplitCellsOutlined } from '@ant-design/icons';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useStore } from '../store';
import { eventBus, EventNames } from '../store/eventBus';
import { useChapterSync, useVolumeSync } from '../store/hooks';
import { generateChapterBackground } from '../services/backgroundTaskService';
import type { BatchChapterIssue } from '../services/backgroundTaskService';
import { projectApi, writingStyleApi, chapterApi, volumeApi } from '../services/api';
import type { Chapter, ChapterUpdate, ApiError, WritingStyle, AnalysisTask, ExpansionPlanData, StyleCheckResult, Volume, VolumeCreate, GateReport, GatePatchTarget } from '../types';
import { VolumeGroupedList } from '../components/volumes/VolumeGroupedList';
import { VolumeModal } from '../components/volumes/VolumeModal';
import { VolumeAssignModal } from '../components/volumes/VolumeAssignModal';
import { buildViewStorageKey } from '../utils/viewPositionStorage';
import {
  enumParam,
  positiveIntParam,
  stringParam,
  usePersistentViewState,
} from '../hooks/usePersistentViewState';
import { useSessionViewState } from '../hooks/useSessionViewState';
import { useScrollPositionRestore } from '../hooks/useScrollPositionRestore';

const PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const;
const CHAPTERS_VIEW_SCHEMA = {
  page: positiveIntParam(1),
  pageSize: enumParam<number>(PAGE_SIZE_OPTIONS, 20),
  vol: stringParam('all'),
};
import type { ContentLanguage } from '../utils/languageSync';
import type { TextAreaRef } from 'antd/es/input/TextArea';
import ChapterAnalysis from '../components/ChapterAnalysis';
import ExpansionPlanEditor from '../components/ExpansionPlanEditor';
import { SSELoadingOverlay } from '../components/SSELoadingOverlay';
import ChapterReader from '../components/ChapterReader';
import PartialRegenerateToolbar from '../components/PartialRegenerateToolbar';
import PartialRegenerateModal from '../components/PartialRegenerateModal';
import ChapterSplitModal from '../components/chapters/ChapterSplitModal';
import ChapterGateReportPanel from '../components/ChapterGateReportPanel';
import { buildGateFixInstructions, getGateTargetKey, splitParagraphsWithOffsets } from '../utils/chapterParagraphs';
import type { ParagraphSpan } from '../utils/chapterParagraphs';
import { Trans, useTranslation } from 'react-i18next';
import HealthCheckTriggerBanner from '../components/healthCheck/HealthCheckTriggerBanner';

const { TextArea } = Input;

// localStorage 缓存键名
const WORD_COUNT_CACHE_KEY = 'chapter_default_word_count';
const DEFAULT_WORD_COUNT = 3000;

// 从 localStorage 读取缓存的字数
const getCachedWordCount = (): number => {
  try {
    const cached = localStorage.getItem(WORD_COUNT_CACHE_KEY);
    if (cached) {
      const value = parseInt(cached, 10);
      if (!isNaN(value) && value >= 500 && value <= 10000) {
        return value;
      }
    }
  } catch (error) {
    console.warn('read word count cache failed:', error);
  }
  return DEFAULT_WORD_COUNT;
};

// 保存字数到 localStorage
const setCachedWordCount = (value: number): void => {
  try {
    localStorage.setItem(WORD_COUNT_CACHE_KEY, String(value));
  } catch (error) {
    console.warn('save word count cache failed:', error);
  }
};

export default function Chapters() {
  const navigate = useNavigate();
  const { projectId: routeProjectId } = useParams<{ projectId: string }>();
  const [searchParams] = useSearchParams();
  const { message } = App.useApp();
  const { currentProject, chapters, outlines, setCurrentChapter, setCurrentProject, volumes } = useStore();
  const { refreshVolumes } = useVolumeSync();
  const [modal, contextHolder] = Modal.useModal();
  const { token } = theme.useToken();
  const { t } = useTranslation('chapters');
  const { t: tVolumes } = useTranslation('volumes');
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [isEditorOpen, setIsEditorOpen] = useState(false);
  const [isContinuing, setIsContinuing] = useState(false);
  const [isGenerating, setIsGenerating] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form] = Form.useForm();
  const [editorForm] = Form.useForm();
  const watchedEditorContent = (Form.useWatch('content', editorForm) as string | undefined) ?? '';
  const [enableContractL2, setEnableContractL2] = useState(false);
  const [lastSyncedEditorContent, setLastSyncedEditorContent] = useState('');
  const [chapterGateReport, setChapterGateReport] = useState<GateReport | null>(null);
  const [gateReportParagraphCount, setGateReportParagraphCount] = useState<number | null>(null);
  const [appliedGateTargetKeys, setAppliedGateTargetKeys] = useState<Set<string>>(() => new Set());
  const [activeGateTargetKey, setActiveGateTargetKey] = useState<string | null>(null);
  const [partialRegenerateInitialInstructions, setPartialRegenerateInitialInstructions] = useState('');
  const hasUnsavedEditorChanges = watchedEditorContent !== lastSyncedEditorContent;

  const resetGateReportState = useCallback(() => {
    setChapterGateReport(null);
    setGateReportParagraphCount(null);
    setAppliedGateTargetKeys(new Set());
    setActiveGateTargetKey(null);
    setPartialRegenerateInitialInstructions('');
  }, []);

  const applyGateReport = useCallback((report: GateReport | null | undefined, content: string) => {
    if (report?.available) {
      setChapterGateReport(report);
      setGateReportParagraphCount(splitParagraphsWithOffsets(content).length);
      setAppliedGateTargetKeys(new Set());
      setActiveGateTargetKey(null);
    } else {
      resetGateReportState();
    }
  }, [resetGateReportState]);

  const [isMobile, setIsMobile] = useState(window.innerWidth <= 768);
  const contentTextAreaRef = useRef<TextAreaRef>(null);
  // 本次生成的内容语言（modal.confirm 内容为静态快照，用 ref 捕获 Select 值，避免重渲染问题）
  const generateContentLanguageRef = useRef<ContentLanguage>('auto');
  const [writingStyles, setWritingStyles] = useState<WritingStyle[]>([]);
  const [selectedStyleId, setSelectedStyleId] = useState<number | undefined>();
  const [targetWordCount, setTargetWordCount] = useState<number>(getCachedWordCount);
  const [availableModels, setAvailableModels] = useState<Array<{ value: string, label: string }>>([]);
  const [selectedModel, setSelectedModel] = useState<string | undefined>();
  const [batchSelectedModel, setBatchSelectedModel] = useState<string | undefined>(); // 批量生成的模型选择
  const [temporaryNarrativePerspective, setTemporaryNarrativePerspective] = useState<string | undefined>(); // 临时人称选择
  const [analysisVisible, setAnalysisVisible] = useState(false);
  const [analysisChapterId, setAnalysisChapterId] = useState<string | null>(null);
  // 分析任务状态管理
  const [analysisTasksMap, setAnalysisTasksMap] = useState<Record<string, AnalysisTask>>({});
  const analysisPollingIntervalRef = useRef<number | null>(null);
  const activeAnalysisPollingIdsRef = useRef<Set<string>>(new Set());
  const analysisPollingInFlightRef = useRef(false);
  const analysisPollingRequestIdRef = useRef(0);
  const currentProjectIdRef = useRef<string | undefined>(currentProject?.id);
  currentProjectIdRef.current = currentProject?.id;
  const editingIdRef = useRef<string | null>(editingId);
  editingIdRef.current = editingId;

  const effectiveProjectId = routeProjectId ?? currentProject?.id ?? null;
  const scopeKey = effectiveProjectId ? `${effectiveProjectId}:chapters` : null;
  const listScrollRef = useRef<HTMLDivElement>(null);

  // 分卷与列表查询/分页状态
  const {
    values: viewState,
    patchState: patchViewState,
    deleteExternalParams,
  } = usePersistentViewState(scopeKey, CHAPTERS_VIEW_SCHEMA);
  const [chapterSearchKeyword, setChapterSearchKeyword] = useSessionViewState<string>(
    scopeKey ? buildViewStorageKey(scopeKey, 'search') : null,
    '',
    {
      sanitize: (raw) => (typeof raw === 'string' ? raw : ''),
      isEmpty: (value) => value === '',
    },
  );
  const volumeFilter = viewState.vol;
  const chapterPage = viewState.page;
  const chapterPageSize = viewState.pageSize;
  const [volumeModalOpen, setVolumeModalOpen] = useState(false);
  const [editingVolume, setEditingVolume] = useState<Volume | null>(null);
  const [assignModalOpen, setAssignModalOpen] = useState(false);
  const [createTargetVolumeId, setCreateTargetVolumeId] = useState<string | null>(null);

  useScrollPositionRestore({
    storageKey: scopeKey ? buildViewStorageKey(scopeKey, 'scroll') : null,
    signature: `${volumeFilter}|${chapterPage}|${chapterPageSize}|${chapterSearchKeyword}|${currentProject?.outline_mode ?? ''}`,
    ready: Boolean(currentProject) && (chapters.length > 0 || volumes.length > 0),
    resolveElement: () => listScrollRef.current,
  });

  // 阅读器状态
  const [readerVisible, setReaderVisible] = useState(false);
  const [readingChapter, setReadingChapter] = useState<Chapter | null>(null);
  const [splitModalOpen, setSplitModalOpen] = useState(false);
  const [splittingChapter, setSplittingChapter] = useState<Chapter | null>(null);

  // 规划编辑状态
  const [planEditorVisible, setPlanEditorVisible] = useState(false);
  const [editingPlanChapter, setEditingPlanChapter] = useState<Chapter | null>(null);

  // 局部重写状态
  const [partialRegenerateToolbarVisible, setPartialRegenerateToolbarVisible] = useState(false);
  const [partialRegenerateToolbarPosition, setPartialRegenerateToolbarPosition] = useState({ top: 0, left: 0 });
  const [selectedTextForRegenerate, setSelectedTextForRegenerate] = useState('');
  const [selectionStartPosition, setSelectionStartPosition] = useState(0);
  const [selectionEndPosition, setSelectionEndPosition] = useState(0);
  const [partialRegenerateModalVisible, setPartialRegenerateModalVisible] = useState(false);
  const [partialRegenerateMode, setPartialRegenerateMode] = useState<'rewrite' | 'continue'>('rewrite');

  // 单章节生成进度状态
  const [singleChapterProgress, setSingleChapterProgress] = useState(0);
  const [singleChapterProgressMessage, setSingleChapterProgressMessage] = useState('');


  // 批量生成相关状态
  const [batchGenerateVisible, setBatchGenerateVisible] = useState(false);
  const batchGenerateVisibleRef = useRef(false);
  const [batchGenerating, setBatchGenerating] = useState(false);
  const [batchAnalyzingUnanalyzed, setBatchAnalyzingUnanalyzed] = useState(false);
  const [batchTaskId, setBatchTaskId] = useState<string | null>(null);
  const [batchForm] = Form.useForm();
  const batchEnableAnalysis = Form.useWatch('enableAnalysis', batchForm);
  const [manualCreateForm] = Form.useForm();
  const [batchProgress, setBatchProgress] = useState<{
    status: string;
    total: number;
    completed: number;
    current_chapter_number: number | null;
    estimated_time_minutes?: number;
    failed_chapters?: BatchChapterIssue[];
    analysis_failed_chapters?: BatchChapterIssue[];
    error_message?: string | null;
  } | null>(null);
  const batchPollingIntervalRef = useRef<number | null>(null);
  const batchCloseTimerRef = useRef<number | null>(null);

  useEffect(() => {
    const handleResize = () => {
      setIsMobile(window.innerWidth <= 768);
    };

    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  // 读取 textarea 原生选区。textarea 的选区不会出现在 window.getSelection() 中，
  // 且失焦后 selectionStart/selectionEnd 仍然保留，因此可以稳定支持拖拽出编辑框和点击外部。
  const getTextAreaSelection = useCallback(() => {
    if (!isEditorOpen || isGenerating) return null;

    const textArea = contentTextAreaRef.current?.resizableTextArea?.textArea;
    if (!textArea) return null;

    const start = textArea.selectionStart;
    const end = textArea.selectionEnd;
    if (end <= start) return null;

    const selectedText = textArea.value.substring(start, end);
    if (selectedText.trim().length < 10) return null;

    return { textArea, start, end, selectedText };
  }, [isEditorOpen, isGenerating]);

  // 处理文本选中 - 检测选中文本并显示浮动工具栏
  const handleTextSelection = useCallback(() => {
    const currentSelection = getTextAreaSelection();
    if (!currentSelection) {
      setPartialRegenerateToolbarVisible(false);
      return;
    }

    const { textArea, start, end, selectedText: selectedInTextArea } = currentSelection;
    const textContent = textArea.value;

    // 计算浮动工具栏位置
    const rect = textArea.getBoundingClientRect();
    const computedStyle = window.getComputedStyle(textArea);
    const lineHeight = parseFloat(computedStyle.lineHeight) || 24;
    const paddingTop = parseFloat(computedStyle.paddingTop) || 0;

    // 计算选中文本起始位置所在的行号
    const textBeforeSelection = textContent.substring(0, start);
    const startLine = textBeforeSelection.split('\n').length - 1;

    // 计算选中文本在 textarea 中的视觉位置，并考虑内部滚动偏移
    const scrollTop = textArea.scrollTop;
    const visualTop = (startLine * lineHeight) + paddingTop - scrollTop;
    const toolbarTop = rect.top + visualTop - 45;
    const toolbarLeft = rect.right - 180;

    setSelectedTextForRegenerate(selectedInTextArea);
    setSelectionStartPosition(start);
    setSelectionEndPosition(end);

    // 如果选中位置不在可视区域内，固定在 textarea 边缘
    let finalTop = toolbarTop;
    if (visualTop < 0) {
      finalTop = rect.top + 10;
    } else if (visualTop > textArea.clientHeight) {
      finalTop = rect.bottom - 50;
    }

    setPartialRegenerateToolbarPosition({
      top: Math.max(rect.top + 10, Math.min(finalTop, rect.bottom - 50)),
      left: Math.min(Math.max(rect.left + 20, toolbarLeft), window.innerWidth - 200),
    });
    setPartialRegenerateToolbarVisible(true);
  }, [getTextAreaSelection]);
  // 更新工具栏位置的函数（不检测选中，只更新位置）
  const updateToolbarPosition = useCallback(() => {
    if (!partialRegenerateToolbarVisible || !selectedTextForRegenerate) return;
    
    const textArea = contentTextAreaRef.current?.resizableTextArea?.textArea;
    if (!textArea) return;
    
    const rect = textArea.getBoundingClientRect();
    const computedStyle = window.getComputedStyle(textArea);
    const lineHeight = parseFloat(computedStyle.lineHeight) || 24;
    const paddingTop = parseFloat(computedStyle.paddingTop) || 0;
    
    const textContent = textArea.value;
    const textBeforeSelection = textContent.substring(0, selectionStartPosition);
    const startLine = textBeforeSelection.split('\n').length - 1;
    
    const scrollTop = textArea.scrollTop;
    const visualTop = (startLine * lineHeight) + paddingTop - scrollTop;
    
    const toolbarTop = rect.top + visualTop - 45;
    // 固定在 textarea 右上角，不随选中位置变化
    const toolbarLeft = rect.right - 180;
    
    // 工具栏固定在 textarea 可视区域内，即使选中文本滚出视野也保持显示
    // 如果选中位置在可视区域内，跟随选中位置
    // 如果滚出视野，固定在顶部或底部边缘
    let finalTop = toolbarTop;
    if (visualTop < 0) {
      // 选中位置在上方视野外，工具栏固定在顶部
      finalTop = rect.top + 10;
    } else if (visualTop > textArea.clientHeight) {
      // 选中位置在下方视野外，工具栏固定在底部
      finalTop = rect.bottom - 50;
    }
    
    setPartialRegenerateToolbarPosition({
      top: Math.max(rect.top + 10, Math.min(finalTop, rect.bottom - 50)),
      left: Math.min(Math.max(rect.left + 20, toolbarLeft), window.innerWidth - 200),
    });
  }, [partialRegenerateToolbarVisible, selectedTextForRegenerate, selectionStartPosition]);

  // 监听选中事件
  useEffect(() => {
    if (!isEditorOpen) return;

    const textArea = contentTextAreaRef.current?.resizableTextArea?.textArea;
    if (!textArea) return;

    const handleMouseUp = (event: MouseEvent) => {
      const target = event.target;
      if (target instanceof Element && target.closest('[data-partial-regenerate-toolbar]')) return;

      // 在 document 级别监听，拖拽出 textarea 后松开鼠标也能捕获选区。
      window.setTimeout(handleTextSelection, 0);
    };

    const handleKeyUp = () => {
      // 键盘扩选、收缩选区以及清除选区都通过统一逻辑处理。
      window.setTimeout(handleTextSelection, 0);
    };

    const handleSelect = () => {
      // 原生 textarea 的 select 事件比 window.selection 更可靠。
      handleTextSelection();
    };
    const handleScroll = () => {
      // 滚动时更新位置（使用 requestAnimationFrame 优化性能）
      requestAnimationFrame(updateToolbarPosition);
    };

    // 监听 textarea 滚动
    document.addEventListener('mouseup', handleMouseUp, true);
    textArea.addEventListener('keyup', handleKeyUp);
    textArea.addEventListener('select', handleSelect);
    textArea.addEventListener('scroll', handleScroll);

    // 同时监听 Modal body 滚动（Modal 内容可能在外层容器滚动）
    const modalBody = textArea.closest('.ant-modal-body');
    if (modalBody) {
      modalBody.addEventListener('scroll', handleScroll);
    }

    // 监听窗口大小变化
    window.addEventListener('resize', handleScroll);

    return () => {
      document.removeEventListener('mouseup', handleMouseUp, true);
      textArea.removeEventListener('keyup', handleKeyUp);
      textArea.removeEventListener('select', handleSelect);
      textArea.removeEventListener('scroll', handleScroll);
      if (modalBody) {
        modalBody.removeEventListener('scroll', handleScroll);
      }
      window.removeEventListener('resize', handleScroll);
    };
  }, [isEditorOpen, handleTextSelection, updateToolbarPosition]);



  const {
    refreshChapters,
    updateChapter,
    deleteChapter,
    generateChapterContentStream
  } = useChapterSync();

  useEffect(() => {
    if (currentProject?.id) {
      const projectId = currentProject.id;
      if (analysisPollingIntervalRef.current !== null) {
        clearInterval(analysisPollingIntervalRef.current);
        analysisPollingIntervalRef.current = null;
      }
      analysisPollingRequestIdRef.current += 1;
      analysisPollingInFlightRef.current = false;
      activeAnalysisPollingIdsRef.current.clear();
      setAnalysisTasksMap({});

      void refreshChapters(projectId).then((latestChapters) => {
        if (currentProjectIdRef.current === projectId) {
          void loadAnalysisTasks(latestChapters, projectId);
        }
      });
      loadWritingStyles();
      checkAndRestoreBatchTask();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentProject?.id]);

  useEffect(() => {
    batchGenerateVisibleRef.current = batchGenerateVisible;
  }, [batchGenerateVisible]);

  // 清理轮询定时器
  useEffect(() => {
    return () => {
      if (analysisPollingIntervalRef.current !== null) {
        clearInterval(analysisPollingIntervalRef.current);
        analysisPollingIntervalRef.current = null;
      }
      if (batchPollingIntervalRef.current !== null) {
        clearInterval(batchPollingIntervalRef.current);
        batchPollingIntervalRef.current = null;
      }
      if (batchCloseTimerRef.current !== null) {
        clearTimeout(batchCloseTimerRef.current);
        batchCloseTimerRef.current = null;
      }
    };
  }, []);

  const clearAnalysisPollingIfIdle = useCallback(() => {
    if (activeAnalysisPollingIdsRef.current.size === 0 && analysisPollingIntervalRef.current) {
      clearInterval(analysisPollingIntervalRef.current);
      analysisPollingIntervalRef.current = null;
    }
  }, []);

  const pollActiveAnalysisTasks = useCallback(async () => {
    const projectId = currentProjectIdRef.current;
    if (!projectId || analysisPollingInFlightRef.current) return;

    const activeIds = Array.from(activeAnalysisPollingIdsRef.current);
    if (activeIds.length === 0) {
      clearAnalysisPollingIfIdle();
      return;
    }

    analysisPollingInFlightRef.current = true;
    const requestId = analysisPollingRequestIdRef.current + 1;
    analysisPollingRequestIdRef.current = requestId;

    try {
      const response = await chapterApi.getBatchAnalysisStatuses(projectId, activeIds);
      if (currentProjectIdRef.current !== projectId) return;

      const tasksMap = response.items || {};

      setAnalysisTasksMap(prev => ({
        ...prev,
        ...tasksMap,
      }));

      activeIds.forEach((chapterId) => {
        const task = tasksMap[chapterId];
        if (!task || task.status === 'completed' || task.status === 'failed' || task.status === 'none') {
          activeAnalysisPollingIdsRef.current.delete(chapterId);

          if (task?.status === 'completed') {
            message.success(t('toast.analysisDone'));
          } else if (task?.status === 'failed') {
            message.error(t('toast.analysisFailed', { error: task.error_message || t('label.unknownError') }));
          }
        }
      });

      clearAnalysisPollingIfIdle();
    } catch (error) {
      console.error('batch poll analysis tasks failed:', error);
    } finally {
      if (analysisPollingRequestIdRef.current === requestId) {
        analysisPollingInFlightRef.current = false;
      }
    }
  }, [clearAnalysisPollingIfIdle, t, message]);

  const ensureAnalysisPolling = useCallback(() => {
    if (analysisPollingIntervalRef.current) return;

    analysisPollingIntervalRef.current = window.setInterval(() => {
      void pollActiveAnalysisTasks();
    }, 2000);

    // 立即执行一次
    void pollActiveAnalysisTasks();
  }, [pollActiveAnalysisTasks]);

  // 加载所有章节的分析任务状态（批量接口，避免逐章请求风暴）
  // 接受可选的 chaptersToLoad 参数，解决 React 状态更新延迟导致的问题
  const loadAnalysisTasks = useCallback(async (
    chaptersToLoad?: typeof chapters,
    projectId?: string,
  ) => {
    const targetChapters = chaptersToLoad || chapters;
    const targetProjectId = projectId || currentProjectIdRef.current;
    if (!targetChapters || targetChapters.length === 0 || !targetProjectId) return;

    const chapterIds = targetChapters
      .filter(chapter => chapter.content && chapter.content.trim() !== '')
      .map(chapter => chapter.id);

    if (chapterIds.length === 0) {
      setAnalysisTasksMap({});
      activeAnalysisPollingIdsRef.current.clear();
      clearAnalysisPollingIfIdle();
      return;
    }

    try {
      const response = await chapterApi.getBatchAnalysisStatuses(targetProjectId, chapterIds);
      if (currentProjectIdRef.current !== targetProjectId) return;

      const tasksMap = response.items || {};
      setAnalysisTasksMap(tasksMap);

      activeAnalysisPollingIdsRef.current.clear();
      Object.entries(tasksMap).forEach(([chapterId, task]) => {
        if (task?.status === 'pending' || task?.status === 'running') {
          activeAnalysisPollingIdsRef.current.add(chapterId);
        }
      });

      if (activeAnalysisPollingIdsRef.current.size > 0) {
        ensureAnalysisPolling();
      } else {
        clearAnalysisPollingIfIdle();
      }
    } catch (error) {
      console.error('batch load analysis statuses failed:', error);
    }
  }, [chapters, clearAnalysisPollingIfIdle, ensureAnalysisPolling]);

  useEffect(() => {
    const handleTaskSettled = (payload?: unknown) => {
      if (!payload || typeof payload !== 'object') return;
      const data = payload as { projectId?: string; resources?: string[] };
      if (data.projectId && data.projectId !== currentProjectIdRef.current) return;
      if (!data.resources?.includes('analysis')) return;
      void refreshChapters().then(latestChapters => loadAnalysisTasks(latestChapters));
    };
    eventBus.on(EventNames.BACKGROUND_TASK_SETTLED, handleTaskSettled);
    return () => eventBus.off(EventNames.BACKGROUND_TASK_SETTLED, handleTaskSettled);
  }, [loadAnalysisTasks, refreshChapters]);

  // 启动单个章节的任务轮询（内部合并到批量轮询）
  const startPollingTask = (chapterId: string) => {
    activeAnalysisPollingIdsRef.current.add(chapterId);
    ensureAnalysisPolling();
  };

  const loadWritingStyles = async () => {
    if (!currentProject?.id) return;

    try {
      const response = await writingStyleApi.getProjectStyles(currentProject.id);
      setWritingStyles(response.styles);

      // 设置默认风格为初始选中
      const defaultStyle = response.styles.find(s => s.is_default);
      if (defaultStyle) {
        setSelectedStyleId(defaultStyle.id);
      }
    } catch (error) {
      console.error('load writing styles failed:', error);
      message.error(t('toast.loadStylesFailed'));
    }
  };

  const loadAvailableModels = useCallback(async () => {
    try {
      // 从设置API获取用户配置的模型列表
      const settingsResponse = await fetch('/api/settings');
      if (settingsResponse.ok) {
        const settings = await settingsResponse.json();
        const { api_key, api_base_url, api_provider } = settings;

        if (api_base_url) {
          try {
            const modelsResponse = await fetch(
              `/api/settings/models?api_key=${encodeURIComponent(api_key || '')}&api_base_url=${encodeURIComponent(api_base_url)}&provider=${api_provider}`
            );
            if (modelsResponse.ok) {
              const data = await modelsResponse.json();
              if (data.models && data.models.length > 0) {
                setAvailableModels(data.models);
                // 设置默认模型为当前配置的模型
                setSelectedModel(settings.llm_model);
                return settings.llm_model; // 返回模型名称
              }
            }
          } catch {
            console.log('fetch model list failed, using default model');
          }
        }
      }
    } catch (error) {
      console.error('load available models failed:', error);
    }
    return null;
  }, []);

  // 检查并恢复批量生成任务
  const checkAndRestoreBatchTask = async () => {
    if (!currentProject?.id) return;

    try {
      const response = await fetch(`/api/chapters/project/${currentProject.id}/batch-generate/active`);
      if (!response.ok) return;

      const data = await response.json();

      if (data.has_active_task && data.task) {
        const task = data.task;

        // 恢复任务状态（只在顶部进度条显示，不弹出Modal）
        setBatchTaskId(task.batch_id);
        setBatchProgress({
          status: task.status,
          total: task.total,
          completed: task.completed,
          current_chapter_number: task.current_chapter_number,
        });
        setBatchGenerating(true);
        // 不设置 setBatchGenerateVisible(true)，避免弹出Modal遮挡页面

        // 启动轮询
        startBatchPolling(task.batch_id);

        message.info(t('toast.restoreBatchTask'));
      }
    } catch (error) {
      console.error('check batch generate task failed:', error);
    }
  };

  // 🔔 显示浏览器通知
  const showBrowserNotification = (title: string, body: string, type: 'success' | 'error' | 'info' = 'info') => {
    // 检查浏览器是否支持通知
    if (!('Notification' in window)) {
      console.log('browser notifications not supported');
      return;
    }

    // 检查通知权限
    if (Notification.permission === 'granted') {
      // 选择图标
      const icon = type === 'success' ? '/logo.svg' : type === 'error' ? '/favicon.ico' : '/logo.svg';
      
      const notification = new Notification(title, {
        body,
        icon,
        badge: '/favicon.ico',
        tag: 'batch-generation', // 相同tag会替换旧通知
        requireInteraction: false, // 自动关闭
        silent: false, // 播放提示音
      });

      // 点击通知时聚焦到窗口
      notification.onclick = () => {
        window.focus();
        notification.close();
      };

      // 5秒后自动关闭
      setTimeout(() => {
        notification.close();
      }, 5000);
    } else if (Notification.permission !== 'denied') {
      // 如果权限未被明确拒绝，尝试请求权限
      Notification.requestPermission().then(permission => {
        if (permission === 'granted') {
          showBrowserNotification(title, body, type);
        }
      });
    }
  };

  // 按章节号排序并按大纲分组章节 (必须在早返回之前调用，避免违反 Hooks 规则)
  const { sortedChapters } = useMemo(() => {
    const sorted = [...chapters].sort((a, b) => a.chapter_number - b.chapter_number);

    const groups: Record<string, {
      outlineId: string | null;
      outlineTitle: string;
      outlineOrder: number;
      chapters: Chapter[];
    }> = {};

    sorted.forEach(chapter => {
      const key = chapter.outline_id || 'uncategorized';

      if (!groups[key]) {
        groups[key] = {
          outlineId: chapter.outline_id || null,
          outlineTitle: chapter.outline_title || t('label.uncategorized'),
          outlineOrder: chapter.outline_order ?? 999,
          chapters: []
        };
      }

      groups[key].chapters.push(chapter);
    });

    return { sortedChapters: sorted };
  }, [chapters, t]);

  // 章节查询过滤（前端过滤，减少渲染压力）
  const filteredSortedChapters = useMemo(() => {
    const keyword = chapterSearchKeyword.trim().toLowerCase();
    const byVolume = sortedChapters.filter((chapter) => {
      if (volumeFilter === 'all') return true;
      if (volumeFilter === 'unassigned') return !chapter.volume_id;
      return chapter.volume_id === volumeFilter;
    });
    if (!keyword) return byVolume;

    return byVolume.filter((chapter) => {
      return (
        String(chapter.chapter_number).includes(keyword) ||
        chapter.title.toLowerCase().includes(keyword) ||
        (chapter.outline_title || '').toLowerCase().includes(keyword)
      );
    });
  }, [sortedChapters, chapterSearchKeyword, volumeFilter]);

  const volumeFilterOptions = useMemo(
    () => [
      { value: 'all', label: tVolumes('filter.all') },
      ...[...volumes]
        .sort((a, b) => a.order_index - b.order_index)
        .map((volume) => ({
          value: volume.id,
          label: tVolumes('group.volume', { number: volume.volume_number, title: volume.title }),
        })),
      { value: 'unassigned', label: tVolumes('unassigned') },
    ],
    [volumes, tVolumes],
  );

  // one-to-many：卷内按大纲子分组渲染
  const renderOutlineGroups = (items: Chapter[]) => {
    const groups: Record<string, {
      outlineId: string | null;
      outlineTitle: string;
      outlineOrder: number;
      chapters: Chapter[];
    }> = {};

    items.forEach((chapter) => {
      const key = chapter.outline_id || 'uncategorized';
      if (!groups[key]) {
        groups[key] = {
          outlineId: chapter.outline_id || null,
          outlineTitle: chapter.outline_title || t('label.uncategorized'),
          outlineOrder: chapter.outline_order ?? 999,
          chapters: [],
        };
      }
      groups[key].chapters.push(chapter);
    });

    const sortedGroups = Object.values(groups).sort((a, b) => a.outlineOrder - b.outlineOrder);
    if (sortedGroups.length === 0) return null;

    return (
      <Collapse
        bordered={false}
        defaultActiveKey={sortedGroups.map((_, index) => String(index))}
        destroyInactivePanel
        expandIcon={({ isActive }) => <CaretRightOutlined rotate={isActive ? 90 : 0} />}
        style={{ background: 'transparent' }}
      >
        {sortedGroups.map((group, groupIndex) => (
          <Collapse.Panel
            key={groupIndex.toString()}
            header={
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <Tag color={group.outlineId ? 'blue' : 'default'} style={{ margin: 0 }}>
                  {group.outlineId
                    ? t('group.outlineTag', { order: group.outlineOrder })
                    : t('group.uncategorizedTag')}
                </Tag>
                <span style={{ fontWeight: 600, fontSize: 16 }}>{group.outlineTitle}</span>
                <Badge
                  count={t('group.chapterCount', { n: group.chapters.length })}
                  style={{ backgroundColor: token.colorSuccess }}
                />
                <Badge
                  count={t('group.wordCount', {
                    n: group.chapters.reduce((sum, chapter) => sum + (chapter.word_count || 0), 0),
                  })}
                  style={{ backgroundColor: token.colorPrimary }}
                />
              </div>
            }
            style={{
              marginBottom: 16,
              background: token.colorBgContainer,
              borderRadius: token.borderRadius,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <List dataSource={group.chapters} renderItem={renderChapterItem} />
          </Collapse.Panel>
        ))}
      </Collapse>
    );
  };

  const handleSubmitVolume = async (values: VolumeCreate) => {
    if (!currentProject) return;
    try {
      if (editingVolume) {
        await volumeApi.updateVolume(currentProject.id, editingVolume.id, values);
      } else {
        await volumeApi.createVolume(currentProject.id, values);
      }
      message.success(tVolumes('saveSuccess'));
      setVolumeModalOpen(false);
      setEditingVolume(null);
      await Promise.all([refreshVolumes(currentProject.id), refreshChapters()]);
    } catch (error) {
      console.error('保存分卷失败:', error);
    }
  };

  const handleDeleteVolume = (volume: Volume) => {
    if (!currentProject) return;
    modal.confirm({
      title: tVolumes('delete'),
      content: tVolumes('deleteConfirm', { title: volume.title }),
      okText: tVolumes('action.delete'),
      okButtonProps: { danger: true },
      cancelText: tVolumes('action.cancel'),
      onOk: async () => {
        await volumeApi.deleteVolume(currentProject.id, volume.id);
        message.success(tVolumes('deleteSuccess'));
        if (volumeFilter === volume.id) {
          patchViewState({ vol: 'all', page: 1 });
        }
        await Promise.all([refreshVolumes(currentProject.id), refreshChapters()]);
      },
    });
  };

  const handleMoveVolume = async (volume: Volume, direction: 'up' | 'down') => {
    if (!currentProject) return;
    const ordered = [...volumes].sort((a, b) => a.order_index - b.order_index);
    const index = ordered.findIndex((item) => item.id === volume.id);
    const swapWith = direction === 'up' ? index - 1 : index + 1;
    if (index < 0 || swapWith < 0 || swapWith >= ordered.length) return;
    const ids = ordered.map((item) => item.id);
    [ids[index], ids[swapWith]] = [ids[swapWith], ids[index]];
    await volumeApi.reorderVolumes(currentProject.id, ids);
    await refreshVolumes(currentProject.id);
  };

  const handleCreateInVolume = (volume: Volume | null) => {
    setCreateTargetVolumeId(volume?.id ?? null);
    showManualCreateChapterModal(volume?.id ?? null);
  };

  // 分页后的扁平章节
  const pagedSortedChapters = useMemo(() => {
    const start = (chapterPage - 1) * chapterPageSize;
    return filteredSortedChapters.slice(start, start + chapterPageSize);
  }, [filteredSortedChapters, chapterPage, chapterPageSize]);


  // 仅当 outline_mode 前后非空且实际变化时重置到第一页
  const prevOutlineModeRef = useRef<string | undefined>(currentProject?.outline_mode);
  useEffect(() => {
    const nextMode = currentProject?.outline_mode;
    const prevMode = prevOutlineModeRef.current;
    if (prevMode && nextMode && prevMode !== nextMode) {
      patchViewState({ page: 1 });
    }
    prevOutlineModeRef.current = nextMode;
  }, [currentProject?.outline_mode, patchViewState]);

  // 数据变化导致页码越界时自动纠正
  useEffect(() => {
    if (!(chapters.length > 0 && volumes.length === 0)) {
      return;
    }
    const maxPage = Math.max(1, Math.ceil(filteredSortedChapters.length / chapterPageSize));
    if (chapterPage > maxPage) {
      patchViewState({ page: maxPage });
    }
  }, [chapters.length, volumes.length, filteredSortedChapters.length, chapterPage, chapterPageSize, patchViewState]);

  // 失效分卷筛选兜底回退到全部
  useEffect(() => {
    if (!currentProject) return;
    if (
      volumeFilter !== 'all' &&
      volumeFilter !== 'unassigned' &&
      !volumes.some((v) => v.id === volumeFilter)
    ) {
      patchViewState({ vol: 'all', page: 1 });
    }
  }, [currentProject, volumeFilter, volumes, patchViewState]);

  // 预计算每章可生成状态，避免在渲染阶段重复 O(n²) 扫描
  const chapterGenerateGateMap = useMemo(() => {
    const gateMap: Record<string, {
      canGenerate: boolean;
      reason: string;
      hasIncompletePrevContent: boolean;
      contentGateReason: string;
    }> = {};
    const incompleteChapterNumbers: number[] = [];
    const unanalyzedChapters: Array<{ chapterNumber: number; reason: string }> = [];

    sortedChapters.forEach((chapter) => {
      if (incompleteChapterNumbers.length > 0) {
        const contentGateReason = t('gate.needCompletedPrefix', { chapters: incompleteChapterNumbers.join(t('gate.listSep')) });
        gateMap[chapter.id] = {
          canGenerate: false,
          reason: contentGateReason,
          hasIncompletePrevContent: true,
          contentGateReason,
        };
      } else if (unanalyzedChapters.length > 0) {
        gateMap[chapter.id] = {
          canGenerate: false,
          reason: t('gate.needAnalyzedPrefix', { chapters: unanalyzedChapters.map(c => c.chapterNumber).join(t('gate.listSep')), reasons: unanalyzedChapters.map(c => c.reason).join(t('gate.listSep')) }),
          hasIncompletePrevContent: false,
          contentGateReason: '',
        };
      } else {
        gateMap[chapter.id] = { canGenerate: true, reason: '', hasIncompletePrevContent: false, contentGateReason: '' };
      }

      // 将当前章纳入“后续章节”的前置条件
      if (!chapter.content || chapter.content.trim() === '') {
        incompleteChapterNumbers.push(chapter.chapter_number);
      }

      const task = analysisTasksMap[chapter.id];
      if (!task || !task.has_task) {
        unanalyzedChapters.push({ chapterNumber: chapter.chapter_number, reason: t('gate.reasonUnanalyzed') });
      } else if (task.status === 'pending') {
        unanalyzedChapters.push({ chapterNumber: chapter.chapter_number, reason: t('gate.reasonPending') });
      } else if (task.status === 'running') {
        unanalyzedChapters.push({ chapterNumber: chapter.chapter_number, reason: t('gate.reasonRunning') });
      } else if (task.status === 'failed') {
        unanalyzedChapters.push({ chapterNumber: chapter.chapter_number, reason: t('gate.reasonFailed') });
      } else if (task.status !== 'completed') {
        unanalyzedChapters.push({ chapterNumber: chapter.chapter_number, reason: t('gate.reasonUnknown') });
      }
    });

    return gateMap;
  }, [sortedChapters, analysisTasksMap, t]);

  useEffect(() => {
    if (!batchGenerateVisible || batchProgress) return;
    const availableChapters = sortedChapters.filter((chapter) => {
      if (chapter.content && chapter.content.trim() !== '') return false;
      return batchEnableAnalysis === false
        ? !chapterGenerateGateMap[chapter.id]?.hasIncompletePrevContent
        : chapterGenerateGateMap[chapter.id]?.canGenerate ?? true;
    });
    const selectedChapter = batchForm.getFieldValue('startChapterNumber');
    if (!availableChapters.some(chapter => chapter.chapter_number === selectedChapter)) {
      batchForm.setFieldValue('startChapterNumber', availableChapters[0]?.chapter_number);
    }
  }, [batchEnableAnalysis, batchForm, batchGenerateVisible, batchProgress, chapterGenerateGateMap, sortedChapters]);

  // 当前编辑章节若被前置章节门禁挡住，在编辑器内直接给出原因
  // （必须放在早返回之前，保证 Hook 调用顺序稳定）
  const editorGateReason = useMemo(() => {
    if (!editingId) return '';
    const gate = chapterGenerateGateMap[editingId];
    return gate && !gate.canGenerate ? gate.reason || '' : '';
  }, [editingId, chapterGenerateGateMap]);

  // 当前可被“一键分析”的章节（有内容且未处于完成/进行中）
  const batchAnalyzableChapterCount = useMemo(() => {
    return sortedChapters.filter((chapter) => {
      if (!chapter.content || chapter.content.trim() === '') return false;
      const task = analysisTasksMap[chapter.id];
      if (!task || !task.has_task) return true;
      return task.status !== 'completed' && task.status !== 'pending' && task.status !== 'running';
    }).length;
  }, [sortedChapters, analysisTasksMap]);

  // 单章卡片渲染（扁平列表与按卷/按纲分组共用）
  const renderChapterItem = (item: Chapter) => (
              <List.Item
                id={`chapter-item-${item.id}`}
                style={{
                  padding: '16px',
                  marginBottom: 16,
                  background: token.colorBgContainer,
                  borderRadius: token.borderRadius,
                  border: `1px solid ${token.colorBorderSecondary}`,
                  flexDirection: isMobile ? 'column' : 'row',
                  alignItems: isMobile ? 'flex-start' : 'center',
                }}
              >
                <div style={{ width: '100%' }}>
                  <List.Item.Meta
                    avatar={!isMobile && <FileTextOutlined style={{ fontSize: 32, color: token.colorPrimary }} />}
                    title={
                      <div style={{
                        display: 'flex',
                        flexDirection: isMobile ? 'column' : 'row',
                        alignItems: isMobile ? 'flex-start' : 'center',
                        gap: isMobile ? 6 : 12,
                        width: '100%'
                      }}>
                        <span style={{ fontSize: isMobile ? 14 : 16, fontWeight: 500, flexShrink: 0 }}>
                          {t('list.chapterTitle', { number: item.chapter_number, title: item.title })}
                        </span>
                        <Space wrap size={isMobile ? 4 : 8}>
                          <Tag color={getStatusColor(item.status)}>{getStatusText(item.status)}</Tag>
                          <Badge count={t('label.wordsSuffix', { n: item.word_count || 0 })} style={{ backgroundColor: token.colorSuccess }} />
                          {renderAnalysisStatus(item.id)}
                          {!canGenerateChapter(item) && (
                            <Tag icon={<LockOutlined />} color="warning" title={getGenerateDisabledReason(item)}>
                              {t('list.needPrevious')}
                            </Tag>
                          )}
                          {currentProject?.outline_mode === 'one-to-many' && (
                            <Space size={4}>
                              {item.expansion_plan && (
                                <InfoCircleOutlined
                                  title={t('list.viewPlanDetail')}
                                  style={{ color: token.colorPrimary, cursor: 'pointer', fontSize: 16 }}
                                  onClick={(event) => {
                                    event.stopPropagation();
                                    showExpansionPlanModal(item);
                                  }}
                                />
                              )}
                              <FormOutlined
                                title={item.expansion_plan ? t('list.editPlan') : t('list.createPlan')}
                                style={{ color: token.colorSuccess, cursor: 'pointer', fontSize: 16 }}
                                onClick={(event) => {
                                  event.stopPropagation();
                                  handleOpenPlanEditor(item);
                                }}
                              />
                            </Space>
                          )}
                        </Space>
                      </div>
                    }
                    description={
                      item.content ? (
                        <div style={{ marginTop: 8, color: token.colorTextSecondary, lineHeight: 1.6, fontSize: isMobile ? 12 : 14 }}>
                          {item.content.substring(0, isMobile ? 80 : 150)}
                          {item.content.length > (isMobile ? 80 : 150) && '...'}
                        </div>
                      ) : (
                        <span style={{ color: token.colorTextTertiary, fontSize: isMobile ? 12 : 14 }}>{t('list.noContent')}</span>
                      )
                    }
                  />

                  {/* 操作按钮统一一行排布：桌面显示文字，移动端仅图标（不撑高卡片、不挤压正文） */}
                  <Space
                    style={{ marginTop: 12, width: '100%', justifyContent: 'flex-end' }}
                    size={isMobile ? 4 : 8}
                    wrap
                  >
                    <Button
                      type="text"
                      icon={<ReadOutlined />}
                      onClick={() => handleOpenReader(item)}
                      size={isMobile ? 'small' : 'middle'}
                      disabled={!item.content || item.content.trim() === ''}
                      title={
                        !item.content || item.content.trim() === ''
                          ? t('list.noContent')
                          : isMobile
                            ? t('list.read')
                            : t('list.immersiveRead')
                      }
                    >
                      {!isMobile && t('list.read')}
                    </Button>
                    <Button
                      type="text"
                      icon={<EditOutlined />}
                      onClick={() => handleOpenEditor(item.id)}
                      size={isMobile ? 'small' : 'middle'}
                      title={t('list.edit')}
                    >
                      {!isMobile && t('list.edit')}
                    </Button>
                    <Button
                      type="text"
                      icon={<SplitCellsOutlined />}
                      onClick={() => handleOpenSplit(item)}
                      size={isMobile ? 'small' : 'middle'}
                      disabled={!item.content || item.content.trim() === ''}
                      title={t('list.split')}
                    >
                      {!isMobile && t('list.split')}
                    </Button>
                    {(() => {
                      const task = analysisTasksMap[item.id];
                      const isAnalyzing = task && (task.status === 'pending' || task.status === 'running');
                      const hasContent = item.content && item.content.trim() !== '';

                      return (
                        <Button
                          type="text"
                          icon={isAnalyzing ? <SyncOutlined spin /> : <FundOutlined />}
                          onClick={() => handleShowAnalysis(item.id)}
                          size={isMobile ? 'small' : 'middle'}
                          disabled={!hasContent || isAnalyzing}
                          loading={isAnalyzing}
                          title={
                            !hasContent ? t('list.analyzeNeedContent') :
                              isAnalyzing ? t('list.analyzeInProgress') :
                                t('list.analyze')
                          }
                        >
                          {!isMobile && (isAnalyzing ? t('list.analyzing') : t('list.analyze'))}
                        </Button>
                      );
                    })()}
                    <Button
                      type="text"
                      icon={<SettingOutlined />}
                      onClick={() => handleOpenModal(item.id)}
                      size={isMobile ? 'small' : 'middle'}
                      title={t('list.modify')}
                    >
                      {!isMobile && t('list.modify')}
                    </Button>
                    {currentProject?.outline_mode === 'one-to-many' && (
                      <Popconfirm
                        title={t('list.deleteConfirm')}
                        onConfirm={() => handleDeleteChapter(item.id)}
                        okText={t('list.deleteOk')}
                        cancelText={t('list.cancel')}
                      >
                        <Button
                          type="text"
                          danger
                          icon={<DeleteOutlined />}
                          size={isMobile ? 'small' : 'middle'}
                          title={t('list.delete')}
                        >
                          {!isMobile && t('list.delete')}
                        </Button>
                      </Popconfirm>
                    )}
                  </Space>
                </div>
              </List.Item>
  );

  // 深链：写作体检证据里的 /chapters?chapterId=...&open=plan 一次性打开编辑器/规划弹窗。
  const handledDeepLinkRef = useRef<string | null>(null);
  useEffect(() => {
    const chapterIdParam = searchParams.get('chapterId');
    const chapterNumberParam = searchParams.get('chapterNumber');
    const openParam = searchParams.get('open');
    if (!chapterIdParam && !chapterNumberParam) return;
    if (!currentProject) return;

    const projectChapters = chapters.filter(
      (chapter) => chapter.project_id === currentProject.id,
    );
    let target = chapterIdParam
      ? projectChapters.find((chapter) => chapter.id === chapterIdParam)
      : undefined;
    if (!target && chapterNumberParam) {
      const number = Number(chapterNumberParam);
      if (Number.isFinite(number)) {
        target = projectChapters.find(
          (chapter) => chapter.chapter_number === number,
        );
      }
    }
    if (!target) return;

    const linkKey = `${currentProject.id}:${target.id}:${openParam ?? ''}`;
    if (handledDeepLinkRef.current === linkKey) return;
    handledDeepLinkRef.current = linkKey;

    if (openParam === 'plan') {
      setEditingPlanChapter(target);
      setPlanEditorVisible(true);
    } else if (openParam === 'split') {
      handleOpenSplit(target);
    } else {
      const initialContent = target.content ?? '';
      setCurrentChapter(target);
      editorForm.setFieldsValue({ title: target.title, content: initialContent });
      setLastSyncedEditorContent(initialContent);
      setEnableContractL2(false);
      resetGateReportState();
      setEditingId(target.id);
      setTemporaryNarrativePerspective(undefined);
      setIsEditorOpen(true);
      loadAvailableModels();
    }
    // 一次性参数用完即清，与同周期 PUSH 回填共用同一工作副本避免互相覆盖。
    deleteExternalParams(['chapterId', 'chapterNumber', 'open']);
  }, [
    chapters,
    currentProject,
    deleteExternalParams,
    editorForm,
    loadAvailableModels,
    resetGateReportState,
    searchParams,
    setCurrentChapter,
  ]);

  if (!currentProject) return null;

  // 获取人称的中文显示文本（同时支持中英文值）
  const getNarrativePerspectiveText = (perspective?: string): string => {
    const texts: Record<string, string> = {
      // 英文值映射（向后兼容）
      'first_person': t('perspective.firstPerson'),
      'third_person': t('perspective.thirdPerson'),
      'omniscient': t('perspective.omniscient'),
      // 中文值映射（项目设置使用）
      '第一人称': t('perspective.firstPerson'),
      '第三人称': t('perspective.thirdPerson'),
      '全知视角': t('perspective.omniscient'),
    };
    return texts[perspective || ''] || t('perspective.thirdPersonDefault');
  };

  const canGenerateChapter = (chapter: Chapter): boolean => {
    return chapterGenerateGateMap[chapter.id]?.canGenerate ?? true;
  };

  const getGenerateDisabledReason = (chapter: Chapter): string => {
    return chapterGenerateGateMap[chapter.id]?.reason || '';
  };

  const handleOpenModal = (id: string) => {
    const chapter = chapters.find(c => c.id === id);
    if (chapter) {
      form.setFieldsValue(chapter);
      setEditingId(id);
      setIsModalOpen(true);
    }
  };

  const handleSubmit = async (values: ChapterUpdate) => {
    if (!editingId) return;

    try {
      await updateChapter(editingId, values);

      // 刷新章节列表以获取完整的章节数据（包括outline_title等联查字段）
      await refreshChapters();

      message.success(t('toast.updateSuccess'));
      setIsModalOpen(false);
      form.resetFields();
    } catch {
      message.error(t('toast.operateFailed'));
    }
  };

  const handleOpenEditor = (id: string) => {
    const chapter = chapters.find(c => c.id === id);
    if (chapter) {
      const initialContent = chapter.content ?? '';
      setCurrentChapter(chapter);
      editorForm.setFieldsValue({
        title: chapter.title,
        content: initialContent,
      });
      setLastSyncedEditorContent(initialContent);
      setEnableContractL2(false);
      resetGateReportState();
      setEditingId(id);
      setTemporaryNarrativePerspective(undefined); // 重置人称选择
      setIsEditorOpen(true);
      // 打开编辑窗口时加载模型列表
      loadAvailableModels();
    }
  };

  const handleEditorSubmit = async (values: ChapterUpdate) => {
    if (!editingId || !currentProject) return;

    try {
      await updateChapter(editingId, values);
      setLastSyncedEditorContent(values.content ?? '');

      // 刷新项目信息以更新总字数统计
      const updatedProject = await projectApi.getProject(currentProject.id);
      setCurrentProject(updatedProject);

      message.success(t('toast.saveSuccess'));
      setIsEditorOpen(false);
      resetGateReportState();
    } catch {
      message.error(t('toast.saveFailed'));
    }
  };

  // issue #254 P2：文笔画像一致性提示（非阻断，仅一条 warning 摘要）
  const showStyleCheckWarning = (styleCheck?: StyleCheckResult | null) => {
    if (!styleCheck?.available || !styleCheck.alerts?.length) return;

    const metricLabels: Record<string, string> = {
      avg_sentence_chars: t('styleCheck.metrics.avgSentenceChars'),
      median_sentence_chars: t('styleCheck.metrics.medianSentenceChars'),
      short_sentence_ratio: t('styleCheck.metrics.shortSentenceRatio'),
      dialogue_ratio: t('styleCheck.metrics.dialogueRatio'),
      paragraph_chars_p50: t('styleCheck.metrics.paragraphCharsP50'),
      cliche_density: t('styleCheck.metrics.clicheDensity'),
    };
    const metrics = styleCheck.alerts
      .slice(0, 3)
      .map(alert => metricLabels[alert.metric] ?? alert.metric)
      .join(t('styleCheck.listSeparator'));

    message.warning(t('styleCheck.warning', { n: styleCheck.alerts.length, metrics }));
  };

  // 门禁摘要与后台自愈提示（非阻断，仅一条 message）
  const showGateReportNotice = (report?: GateReport | null) => {
    if (!report?.available) return;

    if (report.self_heal?.attempted) {
      if (report.self_heal.rolled_back) {
        message.warning(t('verifyGate.selfHealRolledBack', { reason: report.self_heal.rollback_reason || t('label.unknownError') }));
        return;
      }
      if (report.self_heal.patched_blocks > 0) {
        message.info(t('verifyGate.selfHealPatched', {
          blocks: report.self_heal.patched_blocks,
          before: report.self_heal.before_high_hits,
          after: report.self_heal.after_high_hits,
        }));
        if (!report.passed) {
          message.warning(t('verifyGate.bgWarningNotice', { n: report.patch_targets?.length || report.self_heal.after_high_hits }));
        }
        return;
      }
    }

    if (!report.passed) {
      const remaining = report.patch_targets?.length || (report.hard_hit_count + report.script_hit_count + report.cliche_alert_count + report.repetition_hit_count + (report.contract_l2_hit_count ?? 0));
      message.warning(t('verifyGate.bgWarningNotice', { n: remaining }));
    }
  };

  const handleGenerate = async () => {
    if (!editingId) return;

    try {
      resetGateReportState();
      setIsContinuing(true);
      setIsGenerating(true);
      setSingleChapterProgress(0);
      setSingleChapterProgressMessage(t('toast.prepareGenerate'));

      const result = await generateChapterContentStream(
        editingId,
        (content) => {
          editorForm.setFieldsValue({ content });

          if (contentTextAreaRef.current) {
            const textArea = contentTextAreaRef.current.resizableTextArea?.textArea;
            if (textArea) {
              textArea.scrollTop = textArea.scrollHeight;
            }
          }
        },
        selectedStyleId,
        targetWordCount,
        (progressMsg, progressValue) => {
          // 进度回调
          setSingleChapterProgress(progressValue);
          setSingleChapterProgressMessage(progressMsg);
        },
        selectedModel,  // 传递选中的模型
        temporaryNarrativePerspective,  // 传递临时人称参数
        generateContentLanguageRef.current,  // 传递本次生成的内容语言（todo16 仅透传，注入行为在 todo17/19 接入）
        enableContractL2  // 传递本次生成的 L2 剧情契约开关
      );

      if (!result?.content || !result.content.trim()) {
        message.error(t('toast.aiCreateFailed', { error: t('label.unknownError') }));
        return;
      }

      // 生成结果直接落库展示，不回写覆盖编辑器正文，只更新已同步基准以便门禁面板判定
      setLastSyncedEditorContent(result.content);
      if (result.gate_report?.available) {
        applyGateReport(result.gate_report, result.content);
      }

      message.success(t('toast.aiCreateSuccess'));
      showStyleCheckWarning(result?.style_check);

      // 如果返回了分析任务ID，启动轮询
      if (result?.analysis_task_id) {
        const taskId = result.analysis_task_id;
        setAnalysisTasksMap(prev => ({
          ...prev,
          [editingId]: {
            has_task: true,
            task_id: taskId,
            chapter_id: editingId,
            status: 'pending',
            progress: 0
          }
        }));

        // 启动轮询
        startPollingTask(editingId);
      }
    } catch (error) {
      const apiError = error as ApiError;
      message.error(t('toast.aiCreateFailed', { error: apiError.response?.data?.detail || apiError.message || t('label.unknownError') }));
    } finally {
      setIsContinuing(false);
      setIsGenerating(false);
      setSingleChapterProgress(0);
      setSingleChapterProgressMessage('');
    }
  };

  const showGenerateModal = (chapter: Chapter) => {
    const previousChapters = chapters.filter(
      c => c.chapter_number < chapter.chapter_number
    ).sort((a, b) => a.chapter_number - b.chapter_number);

    const selectedStyle = writingStyles.find(s => s.id === selectedStyleId);

    // 每次打开对话框重置为默认（跟随界面语言）
    generateContentLanguageRef.current = 'auto';

    const instance = modal.confirm({
      title: t('generateModal.title'),
      width: 700,
      centered: true,
      content: (
        <div style={{ marginTop: 16 }}>
          <p>{t('generateModal.intro')}</p>
          <ul>
            <li>{t('generateModal.bulletOutline')}</li>
            <li>{t('generateModal.bulletWorld')}</li>
            <li>{t('generateModal.bulletChars')}</li>
            <li><strong>{t('generateModal.bulletPrevious')}</strong></li>
            {selectedStyle && (
              <li><strong>{t('generateModal.styleLine', { name: selectedStyle.name })}</strong></li>
            )}
            <li><strong>{t('generateModal.wordsLine', { words: targetWordCount })}</strong></li>
          </ul>

          <div style={{ marginTop: 16, display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span style={{ fontSize: 13, color: token.colorTextSecondary }}>
              {t('generateModal.contentLanguage.label')}
            </span>
            <Select<'auto' | 'zh' | 'en'>
              size="small"
              style={{ minWidth: 160 }}
              defaultValue="auto"
              onChange={(value) => { generateContentLanguageRef.current = value; }}
              options={[
                { value: 'auto', label: t('generateModal.contentLanguage.auto') },
                { value: 'zh', label: t('generateModal.contentLanguage.zh') },
                { value: 'en', label: t('generateModal.contentLanguage.en') },
              ]}
            />
          </div>

          {previousChapters.length > 0 && (
            <div style={{
              marginTop: 16,
              padding: 12,
              background: token.colorInfoBg,
              borderRadius: token.borderRadius,
              border: `1px solid ${token.colorInfoBorder}`
            }}>
              <div style={{ marginBottom: 8, fontWeight: 500, color: token.colorPrimary }}>
                {t('generateModal.refChaptersTitle', { n: previousChapters.length })}
              </div>
              <div style={{ maxHeight: 150, overflowY: 'auto' }}>
                {previousChapters.map(ch => (
                  <div key={ch.id} style={{ padding: '4px 0', fontSize: 13 }}>
                    {t('generateModal.refChapterItem', { number: ch.chapter_number, title: ch.title, words: ch.word_count || 0 })}
                  </div>
                ))}
              </div>
              <div style={{ marginTop: 8, fontSize: 12, color: token.colorTextSecondary }}>
                {t('generateModal.refTip')}
              </div>
            </div>
          )}

          <p style={{ color: token.colorError, marginTop: 16, marginBottom: 0 }}>
            {t('generateModal.overwriteWarning')}
          </p>
        </div>
      ),
      okText: t('generateModal.okStart'),
      okButtonProps: { danger: true },
      cancelText: t('generateModal.cancel'),
      onOk: async () => {
        instance.update({
          okButtonProps: { danger: true, loading: true },
          cancelButtonProps: { disabled: true },
          closable: false,
          maskClosable: false,
          keyboard: false,
        });

        try {
          if (!selectedStyleId) {
            message.error(t('toast.styleRequiredFirst'));
            instance.update({
              okButtonProps: { danger: true, loading: false },
              cancelButtonProps: { disabled: false },
              closable: true,
              maskClosable: true,
              keyboard: true,
            });
            return;
          }
          await handleGenerate();
          instance.destroy();
        } catch {
          instance.update({
            okButtonProps: { danger: true, loading: false },
            cancelButtonProps: { disabled: false },
            closable: true,
            maskClosable: true,
            keyboard: true,
          });
        }
      },
      onCancel: () => {
        if (isGenerating) {
          message.warning(t('toast.analyzingHint'));
          return false;
        }
      },
    });
  };


  // 后台生成章节（关闭浏览器也不影响）
  // 不再强制显示进度弹窗，任务进度在右下角悬浮任务框中显示
  const handleBackgroundGenerate = async () => {
    if (!editingId) return;
    if (!selectedStyleId) {
      message.error(t('toast.styleRequiredFirst'));
      return;
    }

    try {
      resetGateReportState();
      const generatedChapterId = editingId;
      const generatedProjectId = currentProject?.id;
      let analysisTrackingStarted = false;

      const refreshGeneratedChapter = async () => {
        if (!generatedProjectId || currentProjectIdRef.current !== generatedProjectId) return [];

        const latestChapters = await refreshChapters(generatedProjectId);
        const latestChapter = latestChapters.find(chapter => chapter.id === generatedChapterId);
        if (latestChapter && editingIdRef.current === generatedChapterId) {
          setCurrentChapter(latestChapter);
          editorForm.setFieldsValue({
            title: latestChapter.title,
            content: latestChapter.content,
          });
          setLastSyncedEditorContent(latestChapter.content ?? '');
        }

        projectApi.getProject(generatedProjectId).then(setCurrentProject).catch(console.error);
        return latestChapters;
      };

      await generateChapterBackground(
        generatedChapterId,
        {
          style_id: selectedStyleId,
          target_word_count: targetWordCount,
          model: selectedModel,
          narrative_perspective: temporaryNarrativePerspective,
          enable_contract_l2: enableContractL2,
        },
        async (status) => {
          if (status.progress_details?.stage !== 'analyzing' || analysisTrackingStarted) return;

          analysisTrackingStarted = true;
          const latestChapters = await refreshGeneratedChapter();
          await loadAnalysisTasks(latestChapters);
        },
        async (completedStatus) => {
          message.success(t('toast.taskDoneBackground'));
          showStyleCheckWarning(completedStatus.task_result?.style_check as StyleCheckResult | undefined);
          const gateReport = completedStatus.task_result?.gate_report as GateReport | undefined;
          showGateReportNotice(gateReport);
          const latestChapters = await refreshGeneratedChapter();
          const latestChapter = latestChapters.find(chapter => chapter.id === generatedChapterId);
          if (gateReport?.available && editingIdRef.current === generatedChapterId) {
            const latestContent = latestChapter?.content ?? (editorForm.getFieldValue('content') || '');
            applyGateReport(gateReport, latestContent);
          }
          await loadAnalysisTasks(latestChapters);
        },
        async (error) => {
          message.error(t('toast.taskFailedBackground', { error }));
          const latestChapters = await refreshGeneratedChapter();
          await loadAnalysisTasks(latestChapters);
        }
      );

      message.info(t('toast.taskSubmittedBackground'));
      // 通知悬浮任务框刷新
      eventBus.emit('background-task-created');
    } catch {
      message.error(t('toast.createTaskFailedBackground'));
    }
  };
  const getStatusColor = (status: string) => {
    const colors: Record<string, string> = {
      'draft': 'default',
      'pending': 'warning',
      'writing': 'processing',
      'completed': 'success',
    };
    return colors[status] || 'default';
  };

  const getStatusText = (status: string) => {
    const texts: Record<string, string> = {
      'draft': t('status.draft'),
      'pending': t('status.pending'),
      'writing': t('status.writing'),
      'completed': t('status.completed'),
    };
    return texts[status] || status;
  };

  const handleExport = () => {
    if (chapters.length === 0) {
      message.warning(t('toast.exportNoChapters'));
      return;
    }

    modal.confirm({
      title: t('export.confirmTitle'),
      content: t('export.confirmContent', { title: currentProject.title }),
      centered: true,
      okText: t('export.ok'),
      cancelText: t('export.cancel'),
      onOk: () => {
        try {
          projectApi.exportProject(currentProject.id);
          message.success(t('toast.exportStarted'));
        } catch {
          message.error(t('toast.exportFailed'));
        }
      },
    });
  };

  const handleShowAnalysis = (chapterId: string) => {
    setAnalysisChapterId(chapterId);
    setAnalysisVisible(true);
  };

  // 一键按章节顺序分析未分析章节
  const handleBatchAnalyzeUnanalyzed = async () => {
    if (!currentProject?.id) return;

    try {
      setBatchAnalyzingUnanalyzed(true);
      const result = await chapterApi.batchAnalyzeUnanalyzed(currentProject.id);

      if (result.total_started > 0) {
        setAnalysisTasksMap((prev) => ({
          ...prev,
          ...result.started_tasks,
        }));

        Object.keys(result.started_tasks).forEach((chapterId) => {
          startPollingTask(chapterId);
        });

        message.success(
          t('toast.batchAnalyzeQueued', { started: result.total_started, already: result.total_already_completed, running: result.total_skipped_running })
        );
      } else {
        message.info(t('toast.batchAnalyzeNothing'));
      }

      // 刷新一次状态，确保前端与后端一致
      await loadAnalysisTasks();
    } catch (error: unknown) {
      const err = error as Error;
      message.error(t('toast.batchAnalyzeFailed', { error: err.message || t('label.unknownError') }));
    } finally {
      setBatchAnalyzingUnanalyzed(false);
    }
  };

  // 批量生成函数
  const handleBatchGenerate = async (values: {
    startChapterNumber: number;
    count: number;
    enableAnalysis: boolean;
    styleId?: number;
    targetWordCount?: number;
    model?: string;
    content_language?: ContentLanguage;
    enableContractL2?: boolean;
  }) => {
    if (!currentProject?.id) return;

    // 调试日志
    console.log('[batch-generate] form values:', values);
    console.log('[batch-generate] batchSelectedModel:', batchSelectedModel);

    // 使用批量生成对话框中选择的风格和字数，如果没有选择则使用默认值
    const styleId = values.styleId || selectedStyleId;
    const wordCount = values.targetWordCount || targetWordCount;

    // 使用批量生成专用的模型状态
    const model = batchSelectedModel;

    console.log('[batch-generate] final model:', model);

    if (!styleId) {
      message.error(t('toast.selectStyle'));
      return;
    }

    try {
      setBatchGenerating(true);
      setBatchGenerateVisible(false); // 关闭配置对话框，任务进度在悬浮任务框中显示

      const requestBody: {
        start_chapter_number: number;
        count: number;
        enable_analysis: boolean;
        style_id: number;
        target_word_count: number;
        model?: string;
        content_language?: ContentLanguage;
        enable_contract_l2: boolean;
      } = {
        start_chapter_number: values.startChapterNumber,
        count: values.count,
        enable_analysis: values.enableAnalysis,
        style_id: styleId,
        target_word_count: wordCount,
        // AI 生成内容语言（todo16：后端仅接受并存储，注入行为在 todo17/19 接入）
        content_language: values.content_language || 'auto',
        enable_contract_l2: Boolean(values.enableContractL2),
      };

      // 如果有模型参数，添加到请求体中
      if (model) {
        requestBody.model = model;
        console.log('[batch-generate] request body includes model:', model);
      } else {
        console.log('[batch-generate] request body without model, using backend default');
      }

      console.log('[batch-generate] full request body:', JSON.stringify(requestBody, null, 2));

      const response = await fetch(`/api/chapters/project/${currentProject.id}/batch-generate`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(requestBody),
      });

      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.detail || t('toast.batchCreateFailedPlain'));
      }

      const result = await response.json();
      setBatchTaskId(result.batch_id);
      setBatchProgress({
        status: 'running',
        total: result.chapters_to_generate.length,
        completed: 0,
        current_chapter_number: values.startChapterNumber,
        estimated_time_minutes: result.estimated_time_minutes,
      });

      message.success(t('toast.batchCreated', { minutes: result.estimated_time_minutes }));
      // 通知悬浮任务框刷新
      eventBus.emit('background-task-created');

      // 🔔 触发浏览器通知（任务开始）
      showBrowserNotification(
        t('notification.batchStartedTitle'),
        t('notification.batchStartedBody', { n: result.chapters_to_generate.length, minutes: result.estimated_time_minutes }),
        'info'
      );

      // 开始轮询任务状态
      startBatchPolling(result.batch_id);

    } catch (error: unknown) {
      const err = error as Error;
      message.error(t('toast.batchCreateFailed', { error: err.message || t('label.unknownError') }));
      setBatchGenerating(false);
      setBatchGenerateVisible(false);
    }
  };

  // 轮询批量生成任务状态
  const startBatchPolling = (taskId: string) => {
    if (batchPollingIntervalRef.current) {
      clearInterval(batchPollingIntervalRef.current);
    }

    const poll = async () => {
      try {
        const response = await fetch(`/api/chapters/batch-generate/${taskId}/status`);
        if (!response.ok) return;

        const status = await response.json();
        setBatchProgress({
          status: status.status,
          total: status.total,
          completed: status.completed,
          current_chapter_number: status.current_chapter_number,
          failed_chapters: status.failed_chapters || [],
          analysis_failed_chapters: status.analysis_failed_chapters || [],
          error_message: status.error_message || null,
        });

        // 每次轮询时刷新章节列表和分析状态，实时显示新生成的章节和分析进度
        // 使用 await 确保获取最新章节列表后再加载分析任务状态
        if (status.completed > 0) {
          const latestChapters = await refreshChapters();
          await loadAnalysisTasks(latestChapters);

          // 刷新项目信息以实时更新总字数统计
          if (currentProject?.id) {
            const updatedProject = await projectApi.getProject(currentProject.id);
            setCurrentProject(updatedProject);
          }
        }

        // 任务完成或失败，停止轮询
        if (status.status === 'completed' || status.status === 'completed_with_analysis_pending' || status.status === 'failed' || status.status === 'cancelled') {
          if (batchPollingIntervalRef.current) {
            clearInterval(batchPollingIntervalRef.current);
            batchPollingIntervalRef.current = null;
          }

          setBatchGenerating(false);

          // 立即刷新章节列表和分析任务状态（在显示消息前）
          // 使用 refreshChapters 返回的最新章节列表传递给 loadAnalysisTasks
          const finalChapters = await refreshChapters();
          await loadAnalysisTasks(finalChapters);

          // 刷新项目信息以更新总字数统计
          if (currentProject?.id) {
            const updatedProject = await projectApi.getProject(currentProject.id);
            setCurrentProject(updatedProject);
          }

          if (status.status === 'completed') {
            message.success(t('toast.batchDone', { n: status.completed }));
            // issue #254 P2：批量整体文笔一致性提示（若后端在状态中返回）
            showStyleCheckWarning(status.style_check as StyleCheckResult | undefined);
            // 🔔 触发浏览器通知
            showBrowserNotification(
              t('notification.batchDoneTitle'),
              t('notification.batchDoneBody', { project: currentProject?.title || t('notification.projectFallback'), n: status.completed }),
              'success'
            );
          } else if (status.status === 'completed_with_analysis_pending') {
            const pendingCount = Array.isArray(status.analysis_failed_chapters) ? status.analysis_failed_chapters.length : 0;
            message.warning(t('toast.batchAnalysisPending', { completed: status.completed, pending: pendingCount }), 6);
            showStyleCheckWarning(status.style_check as StyleCheckResult | undefined);
            showBrowserNotification(
              t('notification.batchAnalysisPendingTitle'),
              t('notification.batchAnalysisPendingBody', { completed: status.completed, pending: pendingCount }),
              'info'
            );
          } else if (status.status === 'failed') {
            message.error(t('toast.batchFailed', { error: status.error_message || t('label.unknownError') }));
            // 🔔 触发浏览器通知
            showBrowserNotification(
              t('notification.batchFailedTitle'),
              t('notification.batchFailedBody', { error: status.error_message || t('label.unknownError') }),
              'error'
            );
          } else if (status.status === 'cancelled') {
            message.warning(t('toast.batchCancelled'));
          }

          const hasIssues = Boolean(
            (status.analysis_failed_chapters && status.analysis_failed_chapters.length > 0)
            || (status.failed_chapters && status.failed_chapters.length > 0)
          );
          if (hasIssues) {
            if (batchCloseTimerRef.current !== null) {
              clearTimeout(batchCloseTimerRef.current);
              batchCloseTimerRef.current = null;
            }
            setBatchGenerateVisible(true);
          } else if (batchGenerateVisibleRef.current) {
            batchCloseTimerRef.current = window.setTimeout(() => {
              batchCloseTimerRef.current = null;
              setBatchGenerateVisible(false);
              setBatchTaskId(null);
              setBatchProgress(null);
            }, 2000);
          } else {
            setBatchTaskId(null);
            setBatchProgress(null);
          }
        }
      } catch (error) {
        console.error('poll batch generate status failed:', error);
      }
    };

    // 立即执行一次
    poll();

    // 每2秒轮询一次
    batchPollingIntervalRef.current = window.setInterval(poll, 2000);
  };

  // 取消批量生成
  const handleCancelBatchGenerate = async () => {
    if (!batchTaskId) return;

    try {
      const response = await fetch(`/api/chapters/batch-generate/${batchTaskId}/cancel`, {
        method: 'POST',
      });

      if (!response.ok) {
        throw new Error(t('toast.cancelFailed'));
      }

      message.success(t('toast.batchCancelled'));

      // 取消后立即刷新章节列表和分析任务，显示已生成的章节
      await refreshChapters();
      await loadAnalysisTasks();

      // 刷新项目信息以更新总字数统计
      if (currentProject?.id) {
        const updatedProject = await projectApi.getProject(currentProject.id);
        setCurrentProject(updatedProject);
      }
    } catch (error: unknown) {
      const err = error as Error;
      message.error(t('toast.batchCancelFailed', { error: err.message || t('label.unknownError') }));
    }
  };

  // 打开批量生成对话框
  const handleOpenBatchGenerate = async () => {
      if (batchCloseTimerRef.current !== null) {
        clearTimeout(batchCloseTimerRef.current);
        batchCloseTimerRef.current = null;
      }
      setBatchProgress(null);
      setBatchTaskId(null);

    // 找到第一个未生成的章节
    let firstIncompleteChapter = sortedChapters.find(
      ch => !ch.content || ch.content.trim() === ''
    );

    // 只有章节行全都有正文时，才可能「全部写完」；但大纲可能还有没建行的章节
    // （删过章节、或导入只生成了大纲）。此时先按大纲补齐空章节再继续（issue #290）。
    if (!firstIncompleteChapter && currentProject?.id) {
      try {
        const stats = await chapterApi.getChapterStats(currentProject.id);
        if ((stats.missing_from_outlines ?? 0) > 0) {
          await chapterApi.materializeOutlines(currentProject.id);
          const latest = await refreshChapters(currentProject.id);
          firstIncompleteChapter = latest.find(
            ch => !ch.content || ch.content.trim() === ''
          );
        }
      } catch (error) {
        console.error('[open-batch-generate] 按大纲补齐章节失败:', error);
      }
    }

    if (!firstIncompleteChapter) {
      message.info(t('toast.allGenerated'));
      return;
    }

    // 检查该章节是否可以生成
    const firstChapterGate = chapterGenerateGateMap[firstIncompleteChapter.id];
    if (firstChapterGate?.hasIncompletePrevContent) {
      message.warning(firstChapterGate.contentGateReason);
      return;
    }
    const enableAnalysis = canGenerateChapter(firstIncompleteChapter);

    // 打开对话框时加载模型列表，等待完成
    const defaultModel = await loadAvailableModels();

    console.log('[open-batch-generate] defaultModel:', defaultModel);
    console.log('[open-batch-generate] selectedStyleId:', selectedStyleId);

    // 设置批量生成的模型选择状态
    setBatchSelectedModel(defaultModel || undefined);

    // 重置表单并设置初始值（使用缓存的字数）
    batchForm.setFieldsValue({
      startChapterNumber: firstIncompleteChapter.chapter_number,
      count: 5,
      enableAnalysis,
      styleId: selectedStyleId,
      targetWordCount: getCachedWordCount(),
      enableContractL2: false,
    });

    setBatchGenerateVisible(true);
  };

  // 手动创建章节(仅one-to-many模式)
  const showManualCreateChapterModal = (targetVolumeId?: string | null) => {
    // 计算下一个章节号
    const nextChapterNumber = chapters.length > 0
      ? Math.max(...chapters.map(c => c.chapter_number)) + 1
      : 1;

    modal.confirm({
      title: t('manual.title'),
      width: 600,
      centered: true,
      content: (
        <Form
          form={manualCreateForm}
          layout="vertical"
          initialValues={{
            chapter_number: nextChapterNumber,
            status: 'draft',
            volume_id: (targetVolumeId ?? createTargetVolumeId) || undefined,
          }}
          style={{ marginTop: 16 }}
        >
          <Form.Item
            label={t('manual.labelChars')}
            name="chapter_number"
            rules={[{ required: true, message: t('manual.requiredNumber') }]}
            tooltip={t('manual.tooltipNumber')}
          >
            <InputNumber min={1} style={{ width: '100%' }} placeholder={t('manual.phNumber')} />
          </Form.Item>

          {volumes.length > 0 && (
            <Form.Item label={tVolumes('form.volume')} name="volume_id">
              <Select
                allowClear
                placeholder={tVolumes('unassigned')}
                options={[...volumes]
                  .sort((a, b) => a.order_index - b.order_index)
                  .map((volume) => ({
                    value: volume.id,
                    label: tVolumes('group.volume', {
                      number: volume.volume_number,
                      title: volume.title,
                    }),
                  }))}
              />
            </Form.Item>
          )}

          <Form.Item
            label={t('manual.labelTitle')}
            name="title"
            rules={[{ required: true, message: t('manual.requiredTitle') }]}
          >
            <Input placeholder={t('manual.phTitle')} />
          </Form.Item>

          <Form.Item
            label={t('manual.labelOutline')}
            name="outline_id"
            rules={[{ required: true, message: t('manual.requiredOutline') }]}
            tooltip={t('manual.outlineTooltip')}
          >
            <Select placeholder={t('manual.phOutline')}>
              {/* 直接使用 store 中的 outlines 数据，而不是从现有章节中提取 */}
              {[...outlines]
                .sort((a, b) => a.order_index - b.order_index)
                .map(outline => (
                  <Select.Option key={outline.id} value={outline.id}>
                    {t('manual.volumeOption', { order: outline.order_index, title: outline.title })}
                  </Select.Option>
                ))}
            </Select>
          </Form.Item>

          <Form.Item
            label={t('manual.labelSummary')}
            name="summary"
            tooltip={t('manual.summaryTooltip')}
          >
            <TextArea
              rows={4}
              placeholder={t('manual.phSummary')}
            />
          </Form.Item>

          <Form.Item
            label={t('manual.labelStatus')}
            name="status"
          >
            <Select>
              <Select.Option value="draft">{t('status.draft')}</Select.Option>
              <Select.Option value="pending">{t('status.pending')}</Select.Option>
              <Select.Option value="writing">{t('status.writing')}</Select.Option>
              <Select.Option value="completed">{t('status.completed')}</Select.Option>
            </Select>
          </Form.Item>
        </Form>
      ),
      okText: t('manual.create'),
      cancelText: t('manual.cancel'),
      onOk: async () => {
        const values = await manualCreateForm.validateFields();

        // 检查章节序号是否已存在
        const conflictChapter = chapters.find(
          ch => ch.chapter_number === values.chapter_number
        );

        if (conflictChapter) {
          // 显示冲突提示Modal
          modal.confirm({
            title: t('conflict.title'),
            icon: <InfoCircleOutlined style={{ color: token.colorError }} />,
            width: 500,
            centered: true,
            content: (
              <div>
                <p style={{ marginBottom: 12 }}>
                  <Trans ns="chapters" i18nKey="conflict.exists" components={{ strong: <strong /> }} values={{ chapterNumber: values.chapter_number }} />
                </p>
                <div style={{
                  padding: 12,
                  background: token.colorWarningBg,
                  borderRadius: token.borderRadius,
                  border: `1px solid ${token.colorWarningBorder}`,
                  marginBottom: 12
                }}>
                  <div><strong>{t('conflict.fieldTitle')}</strong>{conflictChapter.title}</div>
                  <div><strong>{t('conflict.fieldStatus')}</strong>{getStatusText(conflictChapter.status)}</div>
                  <div><strong>{t('conflict.fieldWords')}</strong>{t('label.wordsSuffix', { n: conflictChapter.word_count || 0 })}</div>
                  {conflictChapter.outline_title && (
                    <div><strong>{t('conflict.fieldOutline')}</strong>{conflictChapter.outline_title}</div>
                  )}
                </div>
                <p style={{ color: token.colorError, marginBottom: 8 }}>
                  {t('conflict.askDelete')}
                </p>
                <p style={{ fontSize: 12, color: token.colorTextSecondary, marginBottom: 0 }}>
                  {t('conflict.deleteWarning')}
                </p>
              </div>
            ),
            okText: t('conflict.deleteAndCreate'),
            okButtonProps: { danger: true },
            cancelText: t('conflict.cancel'),
            onOk: async () => {
              try {
                // 先删除旧章节
                await handleDeleteChapter(conflictChapter.id);

                // 等待一小段时间确保删除完成
                await new Promise(resolve => setTimeout(resolve, 300));

                // 创建新章节
                await chapterApi.createChapter({
                  project_id: currentProject.id,
                  ...values
                });

                message.success(t('toast.conflictResolved'));
                await refreshChapters();

                // 刷新项目信息以更新字数统计
                const updatedProject = await projectApi.getProject(currentProject.id);
                setCurrentProject(updatedProject);

                manualCreateForm.resetFields();
              } catch (error: unknown) {
                const err = error as Error;
                message.error(t('toast.conflictOperateFailed', { error: err.message || t('label.unknownError') }));
                throw error;
              }
            }
          });

          // 阻止外层Modal关闭
          return Promise.reject();
        }

        // 没有冲突，直接创建
        try {
          await chapterApi.createChapter({
            project_id: currentProject.id,
            ...values
          });
          message.success(t('toast.createSuccess'));
          await refreshChapters();

          // 刷新项目信息以更新字数统计
          const updatedProject = await projectApi.getProject(currentProject.id);
          setCurrentProject(updatedProject);

          manualCreateForm.resetFields();
        } catch (error: unknown) {
          const err = error as Error;
          message.error(t('toast.createFailed', { error: err.message || t('label.unknownError') }));
          throw error;
        }
      }
    });
  };

  // 渲染分析状态标签
  const renderAnalysisStatus = (chapterId: string) => {
    const task = analysisTasksMap[chapterId];

    if (!task) {
      return null;
    }

    switch (task.status) {
      case 'pending':
        return (
          <Tag icon={<SyncOutlined spin />} color="processing">
            {t('tag.waitingAnalysis')}
          </Tag>
        );
      case 'running': {
        // 检查是否正在重试（后端会在error_message中包含"重试"信息）
        const isRetrying = task.error_message && task.error_message.includes('重试');
        return (
          <Tag
            icon={<SyncOutlined spin />}
            color={isRetrying ? "warning" : "processing"}
            title={task.error_message || undefined}
          >
            {isRetrying ? t('tag.retrying', { progress: task.progress }) : t('tag.analyzing', { progress: task.progress })}
          </Tag>
        );
      }
      case 'completed':
        return (
          <Tag icon={<CheckCircleOutlined />} color="success">
            {t('tag.analyzed')}
          </Tag>
        );
      case 'failed':
        return (
          <Tag icon={<CloseCircleOutlined />} color="error" title={task.error_message || undefined}>
            {t('tag.analysisFailed')}
          </Tag>
        );
      default:
        return null;
    }
  };

  // 显示展开规划详情
  const showExpansionPlanModal = (chapter: Chapter) => {
    if (!chapter.expansion_plan) return;

    try {
      const planData: ExpansionPlanData = JSON.parse(chapter.expansion_plan);

      modal.info({
        title: (
          <Space style={{ flexWrap: 'wrap' }}>
            <InfoCircleOutlined style={{ color: token.colorPrimary }} />
            <span style={{ wordBreak: 'break-word' }}>{t('plan.title', { number: chapter.chapter_number })}</span>
          </Space>
        ),
        width: isMobile ? 'calc(100vw - 32px)' : 800,
        centered: true,
        style: isMobile ? {
          maxWidth: 'calc(100vw - 32px)',
          margin: '0 auto',
          padding: '0 16px'
        } : undefined,
        styles: {
          body: {
            maxHeight: isMobile ? 'calc(100vh - 200px)' : 'calc(80vh - 110px)',
            overflowY: 'auto'
          }
        },
        content: (
          <div style={{ marginTop: 16 }}>
            <Descriptions
              column={1}
              size="small"
              bordered
              labelStyle={{
                whiteSpace: 'normal',
                wordBreak: 'break-word',
                width: isMobile ? '80px' : '100px'
              }}
              contentStyle={{
                whiteSpace: 'normal',
                wordBreak: 'break-word',
                overflowWrap: 'break-word'
              }}
            >
              <Descriptions.Item label={t('plan.descChapterTitle')}>
                <strong style={{
                  wordBreak: 'break-word',
                  whiteSpace: 'normal',
                  overflowWrap: 'break-word'
                }}>
                  {chapter.title}
                </strong>
              </Descriptions.Item>
              <Descriptions.Item label={t('plan.descEmotion')}>
                <Tag
                  color="blue"
                  style={{
                    whiteSpace: 'normal',
                    wordBreak: 'break-word',
                    height: 'auto',
                    lineHeight: '1.5',
                    padding: '4px 8px'
                  }}
                >
                  {planData.emotional_tone}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label={t('plan.descConflictType')}>
                <Tag
                  color="orange"
                  style={{
                    whiteSpace: 'normal',
                    wordBreak: 'break-word',
                    height: 'auto',
                    lineHeight: '1.5',
                    padding: '4px 8px'
                  }}
                >
                  {planData.conflict_type}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label={t('plan.descWords')}>
                <Tag color="green">{t('label.wordsSuffix', { n: planData.estimated_words })}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label={t('plan.descGoal')}>
                <span style={{
                  wordBreak: 'break-word',
                  whiteSpace: 'normal',
                  overflowWrap: 'break-word'
                }}>
                  {planData.narrative_goal}
                </span>
              </Descriptions.Item>
              <Descriptions.Item label={t('plan.descEvents')}>
                <Space direction="vertical" size="small" style={{ width: '100%' }}>
                  {planData.key_events.map((event, idx) => (
                    <div
                      key={idx}
                      style={{
                        padding: '4px 0',
                        wordBreak: 'break-word',
                        whiteSpace: 'normal',
                        overflowWrap: 'break-word'
                      }}
                    >
                      <Tag color="purple" style={{ flexShrink: 0 }}>{idx + 1}</Tag>{' '}
                      <span style={{
                        wordBreak: 'break-word',
                        whiteSpace: 'normal',
                        overflowWrap: 'break-word'
                      }}>
                        {event}
                      </span>
                    </div>
                  ))}
                </Space>
              </Descriptions.Item>
              <Descriptions.Item label={t('plan.descChars')}>
                <Space wrap style={{ maxWidth: '100%' }}>
                  {planData.character_focus.map((char, idx) => (
                    <Tag
                      key={idx}
                      color="cyan"
                      style={{
                        whiteSpace: 'normal',
                        wordBreak: 'break-word',
                        height: 'auto',
                        lineHeight: '1.5'
                      }}
                    >
                      {char}
                    </Tag>
                  ))}
                </Space>
              </Descriptions.Item>
              {planData.scenes && planData.scenes.length > 0 && (
                <Descriptions.Item label={t('plan.descScenes')}>
                  <Space direction="vertical" size="small" style={{ width: '100%' }}>
                    {planData.scenes.map((scene, idx) => (
                      <Card
                        key={idx}
                        size="small"
                        style={{
                          backgroundColor: token.colorFillQuaternary,
                          maxWidth: '100%',
                          overflow: 'hidden'
                        }}
                      >
                        <div style={{
                          marginBottom: 4,
                          wordBreak: 'break-word',
                          whiteSpace: 'normal',
                          overflowWrap: 'break-word'
                        }}>
                          <strong>{t('plan.sceneLocation')}</strong>
                          <span style={{
                            wordBreak: 'break-word',
                            whiteSpace: 'normal',
                            overflowWrap: 'break-word'
                          }}>
                            {scene.location}
                          </span>
                        </div>
                        <div style={{ marginBottom: 4 }}>
                          <strong>{t('plan.sceneChars')}</strong>
                          <Space
                            size="small"
                            wrap
                            style={{
                              marginLeft: isMobile ? 0 : 8,
                              marginTop: isMobile ? 4 : 0,
                              display: isMobile ? 'flex' : 'inline-flex'
                            }}
                          >
                            {scene.characters.map((char, charIdx) => (
                              <Tag
                                key={charIdx}
                                style={{
                                  whiteSpace: 'normal',
                                  wordBreak: 'break-word',
                                  height: 'auto'
                                }}
                              >
                                {char}
                              </Tag>
                            ))}
                          </Space>
                        </div>
                        <div style={{
                          wordBreak: 'break-word',
                          whiteSpace: 'normal',
                          overflowWrap: 'break-word'
                        }}>
                          <strong>{t('plan.scenePurpose')}</strong>
                          <span style={{
                            wordBreak: 'break-word',
                            whiteSpace: 'normal',
                            overflowWrap: 'break-word'
                          }}>
                            {scene.purpose}
                          </span>
                        </div>
                      </Card>
                    ))}
                  </Space>
                </Descriptions.Item>
              )}
            </Descriptions>
            <Alert
              message={t('plan.alertTitle')}
              description={t('plan.alertDesc')}
              type="info"
              showIcon
              style={{ marginTop: 16 }}
            />
          </div>
        ),
        okText: t('label.close'),
      });
    } catch (error) {
      console.error('parse expansion plan failed:', error);
      message.error(t('toast.planParseError'));
    }
  };

  // 删除章节处理函数
  const handleDeleteChapter = async (chapterId: string) => {
    try {
      await deleteChapter(chapterId);

      // 刷新章节列表
      await refreshChapters();

      // 刷新项目信息以更新总字数统计
      if (currentProject) {
        const updatedProject = await projectApi.getProject(currentProject.id);
        setCurrentProject(updatedProject);
      }

      message.success(t('toast.deleteSuccess'));
    } catch (error: unknown) {
      const err = error as Error;
      message.error(t('toast.deleteChapterFailed', { error: err.message || t('label.unknownError') }));
    }
  };

  // 打开章节拆分向导弹窗
  const handleOpenSplit = (chapter: Chapter) => {
    setSplittingChapter(chapter);
    setSplitModalOpen(true);
  };

  const handleSplitSuccess = async () => {
    setSplitModalOpen(false);
    setSplittingChapter(null);
    await refreshChapters();
    if (currentProject) {
      const updatedProject = await projectApi.getProject(currentProject.id);
      setCurrentProject(updatedProject);
    }
  };

  // 打开规划编辑器
  const handleOpenPlanEditor = (chapter: Chapter) => {
    // 直接打开编辑器,如果没有规划数据则创建新的
    setEditingPlanChapter(chapter);
    setPlanEditorVisible(true);
  };

  // 保存规划信息
  const handleSavePlan = async (planData: ExpansionPlanData) => {
    if (!editingPlanChapter) return;

    try {
      const response = await fetch(`/api/chapters/${editingPlanChapter.id}/expansion-plan`, {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(planData),
      });

      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.detail || t('toast.planUpdateFailed'));
      }

      // 刷新章节列表
      await refreshChapters();

      message.success(t('toast.planUpdateSuccess'));

      // 关闭编辑器
      setPlanEditorVisible(false);
      setEditingPlanChapter(null);
    } catch (error: unknown) {
      const err = error as Error;
      message.error(t('toast.planSaveFailed', { error: err.message || t('label.unknownError') }));
      throw error;
    }
  };

  // 打开阅读器
  const handleOpenReader = (chapter: Chapter) => {
    setReadingChapter(chapter);
    setReaderVisible(true);
  };

  // 阅读器切换章节
  const handleReaderChapterChange = async (chapterId: string) => {
    try {
      const response = await fetch(`/api/chapters/${chapterId}`);
      if (!response.ok) throw new Error(t('toast.fetchChapterFailed'));
      const newChapter = await response.json();
      setReadingChapter(newChapter);
    } catch {
      message.error(t('toast.loadChapterFailed'));
    }
  };

  // 门禁面板一键局部修复：以目标段落为选区打开局部重写弹窗
  const handleGateQuickFix = (target: GatePatchTarget, span: ParagraphSpan) => {
    if (hasUnsavedEditorChanges) {
      message.warning(t('verifyGate.unsavedHint'));
      return;
    }
    setSelectedTextForRegenerate(span.text);
    setSelectionStartPosition(span.start);
    setSelectionEndPosition(span.end);
    setPartialRegenerateMode('rewrite');
    setPartialRegenerateInitialInstructions(buildGateFixInstructions(target));
    setActiveGateTargetKey(getGateTargetKey(target));
    setPartialRegenerateToolbarVisible(false);
    setPartialRegenerateModalVisible(true);
  };

  // 打开局部重写/续写弹窗
  const handleOpenPartialRegenerate = (mode: 'rewrite' | 'continue' = 'rewrite') => {
    setPartialRegenerateMode(mode);
    setPartialRegenerateToolbarVisible(false);
    setPartialRegenerateInitialInstructions('');
    setActiveGateTargetKey(null);
    setPartialRegenerateModalVisible(true);
  };

  // 应用局部重写/续写结果
  const handleApplyPartialRegenerate = (
    newText: string,
    startPos: number,
    endPos: number,
    mode: 'rewrite' | 'continue' = 'rewrite'
  ) => {
    // 获取当前内容
    const currentContent = editorForm.getFieldValue('content') || '';

    // rewrite: 替换选中部分; continue: start == end, 等价于在光标处插入, 后文不受影响
    void mode;
    const newContent = currentContent.substring(0, startPos) + newText + currentContent.substring(endPos);
    
    // 更新表单
    editorForm.setFieldsValue({ content: newContent });
    setLastSyncedEditorContent(newContent);

    // 门禁一键修复：标记已应用并清理指引状态，保留原始段数基准以继续做漂移检测
    if (activeGateTargetKey) {
      const appliedKey = activeGateTargetKey;
      setAppliedGateTargetKeys(prev => {
        const next = new Set(prev);
        next.add(appliedKey);
        return next;
      });
      setActiveGateTargetKey(null);
      setPartialRegenerateInitialInstructions('');
    }
    
    // 关闭弹窗
    setPartialRegenerateModalVisible(false);
    
    message.success(t('toast.partialApplied'));
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      {contextHolder}
      <HealthCheckTriggerBanner projectId={currentProject?.id} style={{ marginBottom: 12 }} />
      <div style={{
        position: 'sticky',
        top: 0,
        zIndex: 10,
        backgroundColor: token.colorBgContainer,
        padding: isMobile ? '12px 0' : '16px 0',
        marginBottom: isMobile ? 12 : 16,
        borderBottom: `1px solid ${token.colorBorderSecondary}`,
        display: 'flex',
        flexDirection: isMobile ? 'column' : 'row',
        gap: isMobile ? 12 : 0,
        justifyContent: 'space-between',
        alignItems: isMobile ? 'stretch' : 'center'
      }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <h2 style={{ margin: 0, fontSize: isMobile ? 18 : 24 }}>
            <BookOutlined style={{ marginRight: 8 }} />
            {t('page.title')}
          </h2>
          <Tag
            color={currentProject.outline_mode === 'one-to-one' ? 'blue' : 'green'}
            style={{ width: 'fit-content' }}
          >
            {currentProject.outline_mode === 'one-to-one'
              ? t('page.modeOneToOne')
              : t('page.modeOneToMany')}
          </Tag>
        </div>
        <Space direction={isMobile ? 'vertical' : 'horizontal'} style={{ width: isMobile ? '100%' : 'auto' }}>
          <Input.Search
            allowClear
            placeholder={t('page.searchPlaceholder')}
            value={chapterSearchKeyword}
            onChange={(e) => {
              setChapterSearchKeyword(e.target.value);
              if (chapterPage !== 1) {
                patchViewState({ page: 1 });
              }
            }}
            style={{ width: isMobile ? '100%' : 280 }}
          />
          {currentProject.outline_mode === 'one-to-many' && (
            <Button
              icon={<PlusOutlined />}
              onClick={() => showManualCreateChapterModal()}
              block={isMobile}
              size={isMobile ? 'middle' : 'middle'}
            >
              {t('page.manualCreate')}
            </Button>
          )}
          <Button
            type="primary"
            icon={<ThunderboltOutlined />}
            onClick={handleBatchAnalyzeUnanalyzed}
            loading={batchAnalyzingUnanalyzed}
            disabled={chapters.length === 0 || batchAnalyzableChapterCount === 0}
            block={isMobile}
            size={isMobile ? 'middle' : 'middle'}
            style={{ background: token.colorWarning, borderColor: token.colorWarning }}
            title={batchAnalyzableChapterCount === 0 ? t('page.batchAnalyzeNone') : t('page.batchAnalyzeCount', { n: batchAnalyzableChapterCount })}
          >
            {t('page.batchAnalyze')}{batchAnalyzableChapterCount > 0 ? ` (${batchAnalyzableChapterCount})` : ''}
          </Button>
          <Button
            type="primary"
            icon={<RocketOutlined />}
            onClick={handleOpenBatchGenerate}
            disabled={chapters.length === 0 || batchGenerating}
            loading={batchGenerating}
            block={isMobile}
            size={isMobile ? 'middle' : 'middle'}
            style={batchGenerating ? {} : { background: token.colorInfo, borderColor: token.colorInfo }}
          >
            {batchGenerating ? t('page.analyzing') : t('page.batchGenerate')}
          </Button>
          <Button
            type="default"
            icon={<DownloadOutlined />}
            onClick={handleExport}
            disabled={chapters.length === 0}
            block={isMobile}
            size={isMobile ? 'middle' : 'middle'}
          >
            {t('page.exportTxt')}
          </Button>
        </Space>
      </div>


      {/* 分卷筛选与操作 */}
      <div style={{ marginBottom: 12 }}>
        <Space wrap>
          <Select
            value={volumeFilter}
            onChange={(value) => patchViewState({ vol: value, page: 1 })}
            style={{ minWidth: 180 }}
            options={volumeFilterOptions}
            aria-label={tVolumes('filter.label')}
          />
          <Button
            icon={<PlusOutlined />}
            onClick={() => { setEditingVolume(null); setVolumeModalOpen(true); }}
          >
            {tVolumes('create')}
          </Button>
          {volumes.length > 0 && (
            <Button onClick={() => setAssignModalOpen(true)}>{tVolumes('assign')}</Button>
          )}
        </Space>
      </div>

      <div ref={listScrollRef} style={{ flex: 1, overflowY: 'auto', minHeight: 0 }}>
        {chapters.length === 0 && volumes.length === 0 ? (
          <Empty description={t('page.emptyNone')} />
        ) : filteredSortedChapters.length === 0 && volumes.length === 0 ? (
          <Empty description={t('page.emptyNoMatch')} />
        ) : currentProject.outline_mode === 'one-to-one' ? (
          // one-to-one 模式：直接显示扁平列表（有分卷时按卷折叠）
          volumes.length === 0 ? (
            <List
              dataSource={pagedSortedChapters}
              renderItem={renderChapterItem}
            />
          ) : (
            <VolumeGroupedList
              items={filteredSortedChapters}
              volumes={volumes}
              pageSize={chapterPageSize}
              persistenceKey={scopeKey ?? undefined}
              renderItem={renderChapterItem}
              unassigned={{
                outlines: 0,
                chapters: filteredSortedChapters.filter((chapter) => !chapter.volume_id).length,
                words: filteredSortedChapters.filter((chapter) => !chapter.volume_id).reduce((sum, chapter) => sum + (chapter.word_count || 0), 0),
              }}
              onEditVolume={(volume) => { setEditingVolume(volume); setVolumeModalOpen(true); }}
              onDeleteVolume={handleDeleteVolume}
              onMoveVolume={handleMoveVolume}
              onCreateInVolume={handleCreateInVolume}
            />
          )
        ) : volumes.length === 0 ? (
          // one-to-many 模式：按大纲分组显示
          renderOutlineGroups(pagedSortedChapters)
        ) : (
          // one-to-many + 分卷：卷内保留按大纲子分组
          <VolumeGroupedList
            items={filteredSortedChapters}
            volumes={volumes}
            pageSize={chapterPageSize}
            persistenceKey={scopeKey ?? undefined}
            renderItem={renderChapterItem}
            renderGroup={renderOutlineGroups}
            unassigned={{
              outlines: 0,
              chapters: filteredSortedChapters.filter((chapter) => !chapter.volume_id).length,
              words: filteredSortedChapters.filter((chapter) => !chapter.volume_id).reduce((sum, chapter) => sum + (chapter.word_count || 0), 0),
            }}
            onEditVolume={(volume) => { setEditingVolume(volume); setVolumeModalOpen(true); }}
            onDeleteVolume={handleDeleteVolume}
            onMoveVolume={handleMoveVolume}
            onCreateInVolume={handleCreateInVolume}
          />
        )}
      </div>

      {filteredSortedChapters.length > 0 && volumes.length === 0 && (
        <div style={{ paddingTop: 12, display: 'flex', justifyContent: 'flex-end' }}>
          <Pagination
            current={chapterPage}
            pageSize={chapterPageSize}
            total={filteredSortedChapters.length}
            showSizeChanger
            pageSizeOptions={['10', '20', '50', '100']}
            onChange={(page, size) => {
              if (size !== chapterPageSize) {
                patchViewState({ pageSize: size, page: 1 });
              } else {
                patchViewState({ page });
              }
            }}
            showTotal={(total) => t('pagination.total', { total })}
            size={isMobile ? 'small' : 'default'}
          />
        </div>
      )}

      <VolumeModal
        open={volumeModalOpen}
        mode={editingVolume ? 'edit' : 'create'}
        volume={editingVolume}
        onCancel={() => { setVolumeModalOpen(false); setEditingVolume(null); }}
        onSubmit={handleSubmitVolume}
      />
      <VolumeAssignModal
        open={assignModalOpen}
        projectId={currentProject.id}
        volumes={volumes}
        target="chapters"
        items={sortedChapters.map((chapter) => ({
          id: chapter.id,
          label: tVolumes('group.outlineLabel', { number: chapter.chapter_number }),
          order: chapter.chapter_number,
        }))}
        onCancel={() => setAssignModalOpen(false)}
        onAssigned={async () => {
          setAssignModalOpen(false);
          await Promise.all([refreshChapters(), refreshVolumes(currentProject.id)]);
        }}
      />

      <Modal
        title={editingId ? t('editModal.editTitle') : t('editModal.addTitle')}
        open={isModalOpen}
        onCancel={() => setIsModalOpen(false)}
        footer={null}
        centered
        width={isMobile ? 'calc(100vw - 32px)' : 520}
        style={isMobile ? {
          maxWidth: 'calc(100vw - 32px)',
          margin: '0 auto',
          padding: '0 16px'
        } : undefined}
        styles={{
          body: {
            maxHeight: isMobile ? 'calc(100vh - 200px)' : 'calc(80vh - 110px)',
            overflowY: 'auto'
          }
        }}
      >
        <Form form={form} layout="vertical" onFinish={handleSubmit}>
          <Form.Item
            label={t('editModal.labelTitle')}
            name="title"
            tooltip={
              currentProject.outline_mode === 'one-to-one'
                ? t('editModal.titleTooltipOneToOne')
                : t('editModal.titleTooltipOneToMany')
            }
            rules={
              currentProject.outline_mode === 'one-to-many'
                ? [{ required: true, message: t('editModal.requiredTitle') }]
                : undefined
            }
          >
            <Input
              placeholder={t('editModal.phTitle')}
              disabled={currentProject.outline_mode === 'one-to-one'}
            />
          </Form.Item>

          <Form.Item
            label={t('editModal.labelNumber')}
            name="chapter_number"
            tooltip={t('editModal.numberTooltip')}
          >
            <Input type="number" placeholder={t('editModal.phNumber')} disabled />
          </Form.Item>

          <Form.Item label={t('editModal.labelStatus')} name="status">
            <Select placeholder={t('editModal.phStatus')}>
              <Select.Option value="draft">{t('status.draft')}</Select.Option>
              <Select.Option value="pending">{t('status.pending')}</Select.Option>
              <Select.Option value="writing">{t('status.writing')}</Select.Option>
              <Select.Option value="completed">{t('status.completed')}</Select.Option>
            </Select>
          </Form.Item>

          <Form.Item>
            <Space style={{ float: 'right' }}>
              <Button onClick={() => setIsModalOpen(false)}>{t('editModal.cancel')}</Button>
              <Button type="primary" htmlType="submit">
                {t('editModal.update')}
              </Button>
            </Space>
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={t('editor.title')}
        open={isEditorOpen}
        onCancel={() => {
          if (isGenerating) {
            message.warning(t('editor.aiCreatingClose'));
            return;
          }
          setIsEditorOpen(false);
          resetGateReportState();
        }}
        closable={!isGenerating}
        maskClosable={false}
        keyboard={!isGenerating}
        width={isMobile ? 'calc(100vw - 32px)' : '85%'}
        centered
        style={isMobile ? {
          maxWidth: 'calc(100vw - 32px)',
          margin: '0 auto',
          padding: '0 16px'
        } : undefined}
        styles={{
          body: {
            maxHeight: isMobile ? 'calc(100vh - 200px)' : 'calc(100vh - 110px)',
            overflowY: 'auto',
            padding: isMobile ? '16px 12px' : '8px'
          }
        }}
        footer={null}
      >
        <Form form={editorForm} layout="vertical" onFinish={handleEditorSubmit}>
          {/* 章节标题和AI创作按钮 */}
          <Form.Item
            label={t('editor.labelTitle')}
            tooltip={t('editor.titleTooltip')}
            style={{ marginBottom: isMobile ? 16 : 12 }}
          >
            <Space.Compact style={{ width: '100%' }}>
              <Form.Item name="title" noStyle>
                <Input disabled style={{ flex: 1 }} />
              </Form.Item>
              {editingId && (() => {
                const currentChapter = chapters.find(c => c.id === editingId);
                const canGenerate = currentChapter ? canGenerateChapter(currentChapter) : false;
                const disabledReason = currentChapter ? getGenerateDisabledReason(currentChapter) : '';

                return (
                  <>
                  <Button
                    type="primary"
                    icon={canGenerate ? <ThunderboltOutlined /> : <LockOutlined />}
                    onClick={() => currentChapter && showGenerateModal(currentChapter)}
                    loading={isContinuing}
                    disabled={!canGenerate}
                    danger={!canGenerate}
                    style={{ fontWeight: 'bold' }}
                    title={!canGenerate ? disabledReason : t('editor.aiTooltip')}
                  >
                    {isMobile ? t('editor.aiShort') : t('editor.aiCreate')}
                  </Button>
                  <Button
                    icon={<RocketOutlined />}
                    onClick={handleBackgroundGenerate}
                    disabled={!canGenerate || isContinuing}
                    style={{ fontWeight: 'bold' }}
                    title={!canGenerate ? disabledReason : t('editor.bgTooltip')}
                  >
                    {isMobile ? t('editor.bgShort') : t('editor.bgGenerate')}
                  </Button>
                  <Button
                    icon={<FileSearchOutlined />}
                    onClick={() => {
                      if (!currentProject || !currentChapter) return;
                      navigate(
                        `/prompt-templates?tab=inspector&projectId=${currentProject.id}` +
                          `&chapterId=${currentChapter.id}&scene=chapter_generation`
                      );
                    }}
                    style={{ fontWeight: 'bold' }}
                    title={t('editor.inspectTooltip')}
                  >
                    {isMobile ? t('editor.inspectShort') : t('editor.inspectPrompt')}
                  </Button>
                  </>
                );
              })()}
            </Space.Compact>
          </Form.Item>

          {/* 门禁原因常驻展示：按钮置灰仅靠 title 提示太隐蔽，容易误判为按钮坏了 */}
          {editorGateReason && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('gate.lockedTitle')}
              description={t('gate.lockedHint', { reason: editorGateReason })}
            />
          )}


          {/* 第一行：写作风格 + 叙事角度 */}
          <div style={{
            display: isMobile ? 'block' : 'flex',
            gap: isMobile ? 0 : 16,
            marginBottom: isMobile ? 0 : 12
          }}>
            <Form.Item
              label={t('editor.labelStyle')}
              tooltip={t('editor.styleTooltip')}
              required
              style={{ flex: 1, marginBottom: isMobile ? 16 : 0 }}
            >
              <Select
                placeholder={t('editor.stylePlaceholder')}
                value={selectedStyleId}
                onChange={setSelectedStyleId}
                disabled={isGenerating}
                status={!selectedStyleId ? 'error' : undefined}
              >
                {writingStyles.map(style => (
                  <Select.Option key={style.id} value={style.id}>
                    {style.name}{style.is_default && t('editor.defaultTag')}
                  </Select.Option>
                ))}
              </Select>
              {!selectedStyleId && (
                <div style={{ color: token.colorError, fontSize: 12, marginTop: 4 }}>{t('editor.styleRequired')}</div>
              )}
            </Form.Item>

            <Form.Item
              label={t('editor.labelPerspective')}
              tooltip={t('editor.perspectiveTooltip')}
              style={{ flex: 1, marginBottom: isMobile ? 16 : 0 }}
            >
              <Select
                placeholder={t('editor.perspectiveDefault', { perspective: getNarrativePerspectiveText(currentProject?.narrative_perspective) })}
                value={temporaryNarrativePerspective}
                onChange={setTemporaryNarrativePerspective}
                allowClear
                disabled={isGenerating}
              >
                <Select.Option value="第一人称">{t('editor.optFirstPerson')}</Select.Option>
                <Select.Option value="第三人称">{t('editor.optThirdPerson')}</Select.Option>
                <Select.Option value="全知视角">{t('editor.optOmniscient')}</Select.Option>
              </Select>
              {temporaryNarrativePerspective && (
                <div style={{ color: token.colorSuccess, fontSize: 12, marginTop: 4 }}>
                  ✓ {getNarrativePerspectiveText(temporaryNarrativePerspective)}
                </div>
              )}
            </Form.Item>
          </div>

          {/* 第二行：目标字数 + AI模型 */}
          <div style={{
            display: isMobile ? 'block' : 'flex',
            gap: isMobile ? 0 : 16,
            marginBottom: isMobile ? 16 : 12
          }}>
            <Form.Item
              label={t('editor.labelWords')}
              tooltip={t('editor.wordsTooltip')}
              style={{ flex: 1, marginBottom: isMobile ? 16 : 0 }}
            >
              <InputNumber
                min={500}
                max={10000}
                step={100}
                value={targetWordCount}
                onChange={(value) => {
                  const newValue = value || DEFAULT_WORD_COUNT;
                  setTargetWordCount(newValue);
                  setCachedWordCount(newValue);
                }}
                disabled={isGenerating}
                style={{ width: '100%' }}
                formatter={(value) => `${value} ${t('unit.words')}`}
                parser={(value) => parseInt(value?.replace(` ${t('unit.words')}`, '') || '0', 10) as unknown as 500}
              />
            </Form.Item>

            <Form.Item
              label={t('editor.labelModel')}
              tooltip={t('editor.modelTooltip')}
              style={{ flex: 1, marginBottom: isMobile ? 16 : 0 }}
            >
              <Select
                placeholder={selectedModel ? t('editor.modelDefault', { model: availableModels.find(m => m.value === selectedModel)?.label || selectedModel }) : t('editor.modelPlaceholder')}
                value={selectedModel}
                onChange={setSelectedModel}
                allowClear
                disabled={isGenerating}
                showSearch
                optionFilterProp="label"
              >
                {availableModels.map(model => (
                  <Select.Option key={model.value} value={model.value} label={model.label}>
                    {model.label}
                  </Select.Option>
                ))}
              </Select>
            </Form.Item>
          </div>

          {/* L2 剧情契约开关（默认关闭）+ 门禁报告面板 */}
          <Form.Item
            label={t('verifyGate.l2SwitchLabel')}
            tooltip={t('verifyGate.l2SwitchTooltip')}
            style={{ marginBottom: isMobile ? 12 : 8 }}
          >
            <Space align="center">
              <Switch checked={enableContractL2} onChange={setEnableContractL2} disabled={isGenerating} />
              <span style={{ fontSize: 12, color: token.colorTextSecondary }}>{t('verifyGate.l2SwitchHint')}</span>
            </Space>
          </Form.Item>

          <ChapterGateReportPanel
            report={chapterGateReport}
            content={watchedEditorContent}
            baselineParagraphCount={gateReportParagraphCount}
            hasUnsavedChanges={hasUnsavedEditorChanges}
            disabled={isGenerating}
            appliedKeys={appliedGateTargetKeys}
            onQuickFix={handleGateQuickFix}
            onDismiss={resetGateReportState}
          />

          <Form.Item label={t('editor.labelContent')} name="content">
            <TextArea
              ref={contentTextAreaRef}
              rows={isMobile ? 12 : 20}
              placeholder={t('editor.contentPlaceholder')}
              style={{ fontFamily: 'monospace', fontSize: isMobile ? 12 : 14 }}
              disabled={isGenerating}
            />
          </Form.Item>

          {/* 局部重写浮动工具栏 */}
          <div data-partial-regenerate-toolbar>
            <PartialRegenerateToolbar
              visible={partialRegenerateToolbarVisible && !isGenerating}
              position={partialRegenerateToolbarPosition}
              selectedText={selectedTextForRegenerate}
              onRegenerate={() => handleOpenPartialRegenerate('rewrite')}
              onContinue={() => handleOpenPartialRegenerate('continue')}
            />
          </div>

          <Form.Item>
            <Space style={{ width: '100%', justifyContent: 'flex-end', flexDirection: isMobile ? 'column' : 'row', alignItems: isMobile ? 'stretch' : 'center' }}>
              <Space style={{ width: isMobile ? '100%' : 'auto' }}>
                <Button
                  onClick={() => {
                    if (isGenerating) {
                      message.warning(t('editor.aiCreatingClose'));
                      return;
                    }
                    setIsEditorOpen(false);
                    resetGateReportState();
                  }}
                  block={isMobile}
                  disabled={isGenerating}
                >
                  {t('editor.cancel')}
                </Button>
                <Button
                  type="primary"
                  htmlType="submit"
                  block={isMobile}
                  disabled={isGenerating}
                >
                  {t('editor.save')}
                </Button>
              </Space>
            </Space>
          </Form.Item>
        </Form>
      </Modal>

      {analysisChapterId && (
        <ChapterAnalysis
          chapterId={analysisChapterId}
          visible={analysisVisible}
          onClose={() => {
            setAnalysisVisible(false);

            // 刷新章节列表以显示最新内容
            refreshChapters();

            // 刷新项目信息以更新字数统计
            if (currentProject) {
              projectApi.getProject(currentProject.id)
                .then(updatedProject => {
                  setCurrentProject(updatedProject);
                })
                .catch(error => {
                  console.error('refresh project info failed:', error);
                });
            }

            // 延迟500ms后批量刷新分析状态，避免单章接口高频调用
            setTimeout(() => {
              loadAnalysisTasks();
            }, 500);

            setAnalysisChapterId(null);
          }}
        />
      )}

      {/* 批量生成对话框 */}
      <Modal
        title={
          <Space>
            <RocketOutlined style={{ color: token.colorInfo }} />
            <span>{t('batch.title')}</span>
          </Space>
        }
        open={batchGenerateVisible}
        onCancel={() => {
          if (batchGenerating) {
            modal.confirm({
              title: t('batch.confirmCancelTitle'),
              content: t('batch.confirmCancelContent'),
              okText: t('batch.okConfirmCancel'),
              cancelText: t('batch.keepGenerating'),
              centered: true,
              onOk: () => {
                handleCancelBatchGenerate();
                setBatchGenerateVisible(false);
              },
            });
          } else {
            if (batchCloseTimerRef.current !== null) {
              clearTimeout(batchCloseTimerRef.current);
              batchCloseTimerRef.current = null;
            }
            setBatchGenerateVisible(false);
            setBatchProgress(null);
            setBatchTaskId(null);
          }
        }}
        footer={batchGenerating ? null : batchProgress ? (
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <Button onClick={() => {
              if (batchCloseTimerRef.current !== null) {
                clearTimeout(batchCloseTimerRef.current);
                batchCloseTimerRef.current = null;
              }
              setBatchGenerateVisible(false);
              setBatchProgress(null);
              setBatchTaskId(null);
            }}>
              {t('batch.closeSummary')}
            </Button>
          </div>
        ) : (
          <Space style={{ width: '100%', justifyContent: 'flex-end', flexWrap: 'wrap' }}>
            <Button onClick={() => setBatchGenerateVisible(false)}>
              {t('batch.cancel')}
            </Button>
            <Button type="primary" icon={<RocketOutlined />} onClick={() => batchForm.submit()}>
              {t('batch.start')}
            </Button>
          </Space>
        )}
        width={isMobile ? 'calc(100vw - 32px)' : 700}
        centered
        closable={!batchGenerating}
        maskClosable={!batchGenerating}
        style={isMobile ? {
          maxWidth: 'calc(100vw - 32px)',
          margin: '0 auto',
          padding: '0 16px'
        } : undefined}
        styles={{
          body: {
            maxHeight: isMobile ? 'calc(100vh - 200px)' : 'calc(100vh - 260px)',
            overflowY: 'auto',
            overflowX: 'hidden'
          }
        }}
      >
        {!batchGenerating && !batchProgress ? (
          <Form
            form={batchForm}
            layout="vertical"
            onFinish={handleBatchGenerate}
            initialValues={{
              startChapterNumber: sortedChapters.find(ch => !ch.content || ch.content.trim() === '')?.chapter_number || 1,
              count: 5,
              enableAnalysis: true,
              styleId: selectedStyleId,
              targetWordCount: getCachedWordCount(),
              model: selectedModel,
              content_language: 'auto',
              enableContractL2: false,
            }}
          >
            <Alert
              message={t('batch.alertMsg')}
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
            />

            {/* 第一行：起始章节 + 生成数量 */}
            <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', gap: isMobile ? 0 : 16 }}>
              <Form.Item
                label={t('batch.labelStart')}
                name="startChapterNumber"
                rules={[{ required: true, message: t('batch.required') }]}
                style={{ flex: 1, marginBottom: 12 }}
              >
                <Select placeholder={t('batch.phStart')}>
                  {sortedChapters
                    .filter(ch => !ch.content || ch.content.trim() === '')
                    .filter(ch => batchEnableAnalysis === false
                      ? !chapterGenerateGateMap[ch.id]?.hasIncompletePrevContent
                      : canGenerateChapter(ch))
                    .map(ch => (
                      <Select.Option key={ch.id} value={ch.chapter_number}>
                        {t('list.chapterTitle', { number: ch.chapter_number, title: ch.title })}
                      </Select.Option>
                    ))}
                </Select>
              </Form.Item>

              <Form.Item
                label={t('batch.labelCount')}
                name="count"
                rules={[{ required: true, message: t('batch.required') }]}
                style={{ marginBottom: 12 }}
              >
                <Radio.Group buttonStyle="solid" size={isMobile ? 'small' : 'middle'}>
                  <Radio.Button value={5}>{t('batch.countOption', { n: 5 })}</Radio.Button>
                  <Radio.Button value={10}>{t('batch.countOption', { n: 10 })}</Radio.Button>
                  <Radio.Button value={15}>{t('batch.countOption', { n: 15 })}</Radio.Button>
                  <Radio.Button value={20}>{t('batch.countOption', { n: 20 })}</Radio.Button>
                </Radio.Group>
              </Form.Item>
            </div>

            {/* 第二行：写作风格 + 目标字数 */}
            <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', gap: isMobile ? 0 : 16 }}>
              <Form.Item
                label={t('batch.labelStyle')}
                name="styleId"
                rules={[{ required: true, message: t('batch.required') }]}
                style={{ flex: 1, marginBottom: 12 }}
              >
                <Select placeholder={t('batch.phStyle')} showSearch optionFilterProp="children">
                  {writingStyles.map(style => (
                    <Select.Option key={style.id} value={style.id}>
                      {style.name}{style.is_default && t('editor.defaultTag')}
                    </Select.Option>
                  ))}
                </Select>
              </Form.Item>

              <Form.Item
                label={t('batch.labelWords')}
                name="targetWordCount"
                rules={[{ required: true, message: t('batch.wordsRequired') }]}
                tooltip={t('batch.wordsTooltip')}
                style={{ flex: 1, marginBottom: 12 }}
              >
                <InputNumber
                  min={500}
                  max={10000}
                  step={100}
                  style={{ width: '100%' }}
                  formatter={(value) => `${value} ${t('unit.words')}`}
                  parser={(value) => parseInt(value?.replace(` ${t('unit.words')}`, '') || '0', 10) as unknown as 500}
                  onChange={(value) => {
                    if (value) {
                      setCachedWordCount(value);
                    }
                  }}
                />
              </Form.Item>
            </div>

            {/* 第三行：AI模型 */}
            <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', gap: isMobile ? 0 : 16 }}>
              <Form.Item
                label={t('batch.labelModel')}
                tooltip={t('batch.modelTooltip')}
                style={{ flex: 1, marginBottom: 12 }}
              >
                <Select
                  placeholder={batchSelectedModel ? t('editor.modelDefault', { model: availableModels.find(m => m.value === batchSelectedModel)?.label || batchSelectedModel }) : t('editor.modelPlaceholder')}
                  value={batchSelectedModel}
                  onChange={setBatchSelectedModel}
                  allowClear
                  showSearch
                  optionFilterProp="label"
                >
                  {availableModels.map(model => (
                    <Select.Option key={model.value} value={model.value} label={model.label}>
                      {model.label}
                    </Select.Option>
                  ))}
                </Select>
              </Form.Item>
            </div>

            {/* 生成内容语言（默认跟随界面语言；todo16 仅透传，注入行为在 todo17/19 接入） */}
            <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', gap: isMobile ? 0 : 16 }}>
              <Form.Item
                label={t('batch.contentLanguage.label')}
                name="content_language"
                style={{ flex: 1, marginBottom: 12 }}
              >
                <Select
                  options={[
                    { value: 'auto', label: t('batch.contentLanguage.auto') },
                    { value: 'zh', label: t('batch.contentLanguage.zh') },
                    { value: 'en', label: t('batch.contentLanguage.en') },
                  ]}
                />
              </Form.Item>
              <Form.Item
                label={t('verifyGate.l2SwitchLabel')}
                name="enableContractL2"
                valuePropName="checked"
                tooltip={t('verifyGate.l2SwitchTooltip')}
                extra={<span style={{ fontSize: 12, color: token.colorTextSecondary }}>{t('verifyGate.l2SwitchHint')}</span>}
                style={{ flex: 1, marginBottom: 12 }}
              >
                <Switch />
              </Form.Item>
            </div>

            {/* 同步分析 */}
            <Form.Item
              label={t('batch.labelSync')}
              name="enableAnalysis"
              tooltip={t('batch.syncTooltip')}
              extra={batchEnableAnalysis === false ? <span style={{ fontSize: 12, color: token.colorWarning }}>{t('batch.syncDisabledWarning')}</span> : undefined}
              style={{ marginBottom: 12 }}
            >
              <Radio.Group>
                <Radio value={true}>
                  <span style={{ fontSize: 12, color: token.colorSuccess }}>{t('batch.syncAutoUpdate')}</span>
                </Radio>
                <Radio value={false}>
                  <span style={{ fontSize: 12, color: token.colorWarning }}>{t('batch.syncSkipOption')}</span>
                </Radio>
              </Radio.Group>
            </Form.Item>
          </Form>
        ) : (
          <div>
            <Alert
              message={t('batch.tipTitle')}
              description={
                <ul style={{ margin: '8px 0 0 0', paddingLeft: 20 }}>
                  <li>{t('batch.tip1')}</li>
                  <li>{t('batch.tip2')}</li>
                  <li>{t('batch.tip3')}</li>
                  {batchProgress?.estimated_time_minutes && batchProgress.completed === 0 && (
                    <li>{t('batch.tipEta', { minutes: batchProgress.estimated_time_minutes })}</li>
                  )}
                </ul>
              }
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
            />

            {batchProgress?.analysis_failed_chapters && batchProgress.analysis_failed_chapters.length > 0 && (
              <Alert
                type="warning"
                showIcon
                message={t('batch.analysisPendingListTitle', { count: batchProgress.analysis_failed_chapters.length })}
                description={(
                  <ul style={{ margin: 0, paddingLeft: 20 }}>
                    {batchProgress.analysis_failed_chapters.map((issue, index) => (
                      <li key={issue.chapter_id || `${issue.chapter_number}-${index}`}>
                        {t('list.chapterTitle', { number: issue.chapter_number, title: issue.title || '' })} — {issue.error}
                      </li>
                    ))}
                  </ul>
                )}
                style={{ marginBottom: 12 }}
              />
            )}

            {batchProgress?.failed_chapters && batchProgress.failed_chapters.length > 0 && (
              <Alert
                type="error"
                showIcon
                message={t('batch.failedListTitle', { count: batchProgress.failed_chapters.length })}
                description={(
                  <ul style={{ margin: 0, paddingLeft: 20 }}>
                    {batchProgress.failed_chapters.map((issue, index) => (
                      <li key={issue.chapter_id || `${issue.chapter_number}-${index}`}>
                        {t('list.chapterTitle', { number: issue.chapter_number, title: issue.title || '' })} — {issue.error}
                      </li>
                    ))}
                  </ul>
                )}
                style={{ marginBottom: 12 }}
              />
            )}

            {batchGenerating && <div style={{ textAlign: 'center' }}>
              <Button
                danger
                icon={<StopOutlined />}
                onClick={() => {
                  modal.confirm({
                    title: t('batch.confirmCancelTitle'),
                    content: t('batch.cancelConfirmContent'),
                    okText: t('batch.okConfirmCancel'),
                    cancelText: t('batch.keepGenerating'),
                    okButtonProps: { danger: true },
                    onOk: handleCancelBatchGenerate,
                  });
                }}
              >
                {t('batch.cancelTask')}
              </Button>
            </div>}
          </div>
        )}
      </Modal>

      {/* 单章节生成进度显示 */}
      <SSELoadingOverlay
        loading={isGenerating}
        progress={singleChapterProgress}
        message={singleChapterProgressMessage}
      />

      {/* 章节阅读器 */}
      {readingChapter && (
        <ChapterReader
          visible={readerVisible}
          chapter={readingChapter}
          onClose={() => {
            setReaderVisible(false);
            setReadingChapter(null);
          }}
          onChapterChange={handleReaderChapterChange}
        />
      )}

      {/* 局部重写弹窗 */}
      {editingId && (
        <PartialRegenerateModal
          visible={partialRegenerateModalVisible}
          chapterId={editingId}
          selectedText={selectedTextForRegenerate}
          startPosition={selectionStartPosition}
          endPosition={selectionEndPosition}
          styleId={selectedStyleId}
          mode={partialRegenerateMode}
          initialInstructions={partialRegenerateInitialInstructions}
          onClose={() => {
            setPartialRegenerateModalVisible(false);
            setPartialRegenerateInitialInstructions('');
            setActiveGateTargetKey(null);
          }}
          onApply={handleApplyPartialRegenerate}
        />
      )}

      {/* 章节拆分向导 */}
      <ChapterSplitModal
        open={splitModalOpen}
        chapter={splittingChapter}
        onClose={() => {
          setSplitModalOpen(false);
          setSplittingChapter(null);
        }}
        onSuccess={() => {
          void handleSplitSuccess();
        }}
      />

      {/* 规划编辑器 */}
      {editingPlanChapter && currentProject && (() => {
        let parsedPlanData = null;
        try {
          if (editingPlanChapter.expansion_plan) {
            parsedPlanData = JSON.parse(editingPlanChapter.expansion_plan);
          }
        } catch (error) {
          console.error('parse plan data failed:', error);
        }

        return (
          <ExpansionPlanEditor
            visible={planEditorVisible}
            planData={parsedPlanData}
            chapterSummary={editingPlanChapter.summary || null}
            projectId={currentProject.id}
            onSave={handleSavePlan}
            onCancel={() => {
              setPlanEditorVisible(false);
              setEditingPlanChapter(null);
            }}
          />
        );
      })()}
    </div>
  );
}
