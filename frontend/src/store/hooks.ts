/**
 * Store Hooks - 提供数据获取和自动同步功能
 * 这些 hooks 封装了数据获取逻辑，并自动更新 store
 */

import { useCallback } from 'react';
import { App } from 'antd';
import { useStore } from './index';
import { projectApi, outlineApi, characterApi, chapterApi, volumeApi } from '../services/api';
import { mapErrorPayload, mapSSEError } from '../services/errorMapper';
import { maybeShowModelGateGuidance } from '../services/modelGateGuidance';
import type { ContentLanguage } from '../utils/languageSync';
import type {
  PaginationResponse,
  Outline,
  Character,
  Chapter,
  Project,
  ProjectCreate,
  ProjectUpdate,
  OutlineCreate,
  OutlineUpdate,
  ChapterCreate,
  ChapterUpdate,
  GenerateOutlineRequest,
  GenerateCharacterRequest,
  StyleCheckResult,
  Volume,
  VolumeListResponse,
  GateReport,
} from '../types';

/**
 * 项目数据同步 Hook
 */
export function useProjectSync() {
  const { message } = App.useApp();
  const { setProjects, setLoading, addProject, updateProject, removeProject } = useStore();

  // 刷新项目列表
  const refreshProjects = useCallback(async () => {
    try {
      setLoading(true);
      const data = await projectApi.getProjects();
      const projects = Array.isArray(data) ? data : (data as PaginationResponse<Project>).items || [];
      setProjects(projects);
      return projects;
    } catch (error) {
      console.error('刷新项目列表失败:', error);
      message.error('刷新项目列表失败');
      return [];
    } finally {
      setLoading(false);
    }
  }, [setProjects, setLoading, message]);

  // 创建项目（带同步）
  const createProject = useCallback(async (data: ProjectCreate) => {
    try {
      const created = await projectApi.createProject(data);
      addProject(created);
      return created;
    } catch (error) {
      console.error('创建项目失败:', error);
      throw error;
    }
  }, [addProject]);

  // 更新项目（带同步）
  const updateProjectSync = useCallback(async (id: string, data: ProjectUpdate) => {
    try {
      const updated = await projectApi.updateProject(id, data);
      updateProject(id, updated);
      return updated;
    } catch (error) {
      console.error('更新项目失败:', error);
      throw error;
    }
  }, [updateProject]);

  // 删除项目（带同步）
  const deleteProject = useCallback(async (id: string) => {
    try {
      await projectApi.deleteProject(id);
      removeProject(id);
    } catch (error) {
      console.error('删除项目失败:', error);
      throw error;
    }
  }, [removeProject]);

  return {
    refreshProjects,
    createProject,
    updateProject: updateProjectSync,
    deleteProject,
  };
}

/**
 * 角色数据同步 Hook
 */
export function useCharacterSync() {
  const { message } = App.useApp();
  const { currentProject, setCharacters, addCharacter, removeCharacter } = useStore();

  // 刷新角色列表
  const refreshCharacters = useCallback(async (projectId?: string) => {
    const id = projectId || currentProject?.id;
    if (!id) return [];

    try {
      const data = await characterApi.getCharacters(id);
      const characters = Array.isArray(data) ? data : (data as PaginationResponse<Character>).items || [];
      setCharacters(characters);
      return characters;
    } catch (error) {
      console.error('刷新角色列表失败:', error);
      message.error('刷新角色列表失败');
      return [];
    }
  }, [currentProject?.id, setCharacters, message]);

  // 删除角色（带同步）
  const deleteCharacter = useCallback(async (id: string) => {
    try {
      await characterApi.deleteCharacter(id);
      removeCharacter(id);
    } catch (error) {
      console.error('删除角色失败:', error);
      throw error;
    }
  }, [removeCharacter]);

  // AI生成角色（带同步）
  const generateCharacter = useCallback(async (data: GenerateCharacterRequest) => {
    try {
      const generated = await characterApi.generateCharacter(data);
      addCharacter(generated);
      return generated;
    } catch (error) {
      console.error('AI生成角色失败:', error);
      throw error;
    }
  }, [addCharacter]);

  return {
    refreshCharacters,
    deleteCharacter,
    generateCharacter,
  };
}

/**
 * 大纲数据同步 Hook
 */
export function useOutlineSync() {
  const { message } = App.useApp();
  const { currentProject, setOutlines, addOutline, updateOutline, removeOutline } = useStore();

  // 刷新大纲列表
  const refreshOutlines = useCallback(async (projectId?: string) => {
    const id = projectId || currentProject?.id;
    if (!id) return [];

    try {
      const data = await outlineApi.getOutlines(id);
      const outlines = Array.isArray(data) ? data : (data as PaginationResponse<Outline>).items || [];
      setOutlines(outlines);
      return outlines;
    } catch (error) {
      console.error('刷新大纲列表失败:', error);
      message.error('刷新大纲列表失败');
      return [];
    }
  }, [currentProject?.id, setOutlines, message]); // 添加 currentProject?.id 到依赖数组

  // 创建大纲（带同步）
  const createOutline = useCallback(async (data: OutlineCreate) => {
    try {
      const created = await outlineApi.createOutline(data);
      addOutline(created);
      return created;
    } catch (error) {
      console.error('创建大纲失败:', error);
      throw error;
    }
  }, [addOutline]);

  // 更新大纲（带同步）
  const updateOutlineSync = useCallback(async (id: string, data: OutlineUpdate) => {
    try {
      const updated = await outlineApi.updateOutline(id, data);
      updateOutline(id, updated);
      return updated;
    } catch (error) {
      console.error('更新大纲失败:', error);
      throw error;
    }
  }, [updateOutline]);

  // 删除大纲（带同步）
  const deleteOutline = useCallback(async (id: string) => {
    try {
      await outlineApi.deleteOutline(id);
      removeOutline(id);
    } catch (error) {
      console.error('删除大纲失败:', error);
      throw error;
    }
  }, [removeOutline]);

  // AI生成大纲（带同步）
  const generateOutlines = useCallback(async (data: GenerateOutlineRequest) => {
    try {
      const result = await outlineApi.generateOutline(data);
      const outlines = Array.isArray(result) ? result : (result as PaginationResponse<Outline>).items || [];
      outlines.forEach((outline: Outline) => addOutline(outline));
      return outlines;
    } catch (error) {
      console.error('AI生成大纲失败:', error);
      throw error;
    }
  }, [addOutline]);

  return {
    refreshOutlines,
    createOutline,
    updateOutline: updateOutlineSync,
    deleteOutline,
    generateOutlines,
  };
}

/**
 * 章节数据同步 Hook
 */
export function useChapterSync() {
  const { message } = App.useApp();
  const { currentProject, setChapters, addChapter, updateChapter, removeChapter } = useStore();

  // 刷新章节列表
  const refreshChapters = useCallback(async (projectId?: string) => {
    const id = projectId || currentProject?.id;
    if (!id) return [];

    try {
      const data = await chapterApi.getChapters(id);
      const chapters = Array.isArray(data) ? data : (data as PaginationResponse<Chapter>).items || [];
      setChapters(chapters);
      return chapters;
    } catch (error) {
      console.error('刷新章节列表失败:', error);
      message.error('刷新章节列表失败');
      return [];
    }
  }, [currentProject?.id, setChapters, message]); // 添加 currentProject?.id 到依赖数组

  // 创建章节（带同步）
  const createChapter = useCallback(async (data: ChapterCreate) => {
    try {
      const created = await chapterApi.createChapter(data);
      addChapter(created);
      return created;
    } catch (error) {
      console.error('创建章节失败:', error);
      throw error;
    }
  }, [addChapter]);

  // 更新章节（带同步）
  const updateChapterSync = useCallback(async (id: string, data: ChapterUpdate) => {
    try {
      const updated = await chapterApi.updateChapter(id, data);
      updateChapter(id, updated);
      return updated;
    } catch (error) {
      console.error('更新章节失败:', error);
      throw error;
    }
  }, [updateChapter]);

  // 删除章节（带同步）
  const deleteChapter = useCallback(async (id: string) => {
    try {
      await chapterApi.deleteChapter(id);
      removeChapter(id);
    } catch (error) {
      console.error('删除章节失败:', error);
      throw error;
    }
  }, [removeChapter]);

  // AI流式生成章节内容（带同步）
  const generateChapterContentStream = useCallback(async (
    chapterId: string,
    onProgress?: (content: string) => void,
    styleId?: number,
    targetWordCount?: number,
    onProgressUpdate?: (message: string, progress: number) => void,
    model?: string,
    narrativePerspective?: string,
    skillKey?: string,
    contentLanguage?: ContentLanguage,
    enableContractL2?: boolean
  ) => {
    try {
      // 使用fetch处理流式响应
      const response = await fetch(`/api/chapters/${chapterId}/generate-stream`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          style_id: styleId,
          target_word_count: targetWordCount,
          model: model,
          narrative_perspective: narrativePerspective,
          skill_key: skillKey,
          // AI 生成内容语言（todo16：后端仅接受并存储，注入行为在 todo17/19 接入）
          content_language: contentLanguage,
          enable_contract_l2: Boolean(enableContractL2)
        }),
      });

      if (!response.ok) {
        let body: { detail?: string; code?: string; params?: Record<string, unknown>; raw?: string } | null = null;
        try {
          body = await response.json();
        } catch {
          // 响应非 JSON 时按状态码兜底
        }
        maybeShowModelGateGuidance(body?.code);
        throw new Error(
          mapErrorPayload({
            detail: typeof body?.detail === 'string' ? body.detail : null,
            code: typeof body?.code === 'string' ? body.code : null,
            params: body?.params && typeof body.params === 'object' ? body.params : null,
            raw: typeof body?.raw === 'string' ? body.raw : null,
            status: response.status,
          })
        );
      }

      const reader = response.body?.getReader();
      const decoder = new TextDecoder();

      if (!reader) {
        throw new Error('无法获取响应流');
      }

      let buffer = '';
      let fullContent = '';
      let analysisTaskId: string | undefined;
      let styleCheck: StyleCheckResult | undefined;
      let hasResult = false;
      let gateReport: GateReport | undefined;

      const processSSEBlock = async (block: string) => {
        if (!block || block.trim() === '') {
          return;
        }

        let eventName = '';
        const dataLines: string[] = [];

        for (const rawLine of block.split(/\r?\n/)) {
          if (rawLine.trim() === '' || rawLine.startsWith(':')) {
            continue;
          }
          if (rawLine.startsWith('event:')) {
            eventName = rawLine.slice('event:'.length).trim();
          } else if (rawLine.startsWith('data:')) {
            // 支持多行 data:，按行以 \n 拼接
            dataLines.push(rawLine.slice('data:'.length).replace(/^ /, ''));
          }
        }

        if (dataLines.length === 0) {
          return;
        }

        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        let message: any;
        try {
          message = JSON.parse(dataLines.join('\n'));
        } catch (parseError) {
          console.error('解析SSE消息失败:', parseError);
          return;
        }

        if (eventName === 'gate_result' && message && typeof message === 'object' && message.type !== 'error') {
          // 后端 SSEResponse.send_event(event="gate_result", data=gate_report)
          // 发出的 JSON 顶层即 GateReport，无 type、无 .data 包装
          gateReport = message as GateReport;
        } else if (message && typeof message === 'object' && message.type === 'gate_result') {
          gateReport = (message.data ?? message) as GateReport;
        }

        if (eventName === 'analysis_started' || message.type === 'analysis_started') {
          analysisTaskId = message.task_id ?? message.data?.task_id;
          if (onProgressUpdate) {
            onProgressUpdate('章节分析已开始...', 100);
          }
        } else if (eventName === 'analysis_queued' || message.type === 'analysis_queued') {
          analysisTaskId = message.task_id ?? message.data?.task_id;
        }

        if (message.type === 'start') {
          if (onProgressUpdate) {
            onProgressUpdate(message.message || '开始生成...', 0);
          }
        } else if (message.type === 'progress') {
          if (onProgressUpdate) {
            onProgressUpdate(
              message.message || '生成中...',
              message.progress || 0
            );
          }
        } else if ((message.type === 'content' || message.type === 'chunk') && message.content) {
          fullContent += message.content;
          if (onProgress) {
            onProgress(fullContent);
          }
        } else if (message.type === 'error') {
          maybeShowModelGateGuidance(message.error_code);
          throw new Error(mapSSEError(message));
        } else if (message.type === 'result') {
          hasResult = true;
          if (message.data?.analysis_task_id) {
            analysisTaskId = message.data.analysis_task_id;
          }
          if (message.data?.style_check) {
            styleCheck = message.data.style_check;
          }
          if (onProgressUpdate) {
            onProgressUpdate('生成完成', 100);
          }
        } else if (message.type === 'done') {
          await refreshChapters();
        }
      };

      while (true) {
        const { done, value } = await reader.read();

        if (done) {
          if (buffer.trim()) {
            await processSSEBlock(buffer);
          }
          break;
        }

        buffer += decoder.decode(value, { stream: true });

        // 处理缓冲区中的完整消息块（兼容代理层 CRLF 换行）
        const blocks = buffer.split(/\r?\n\r?\n/);
        buffer = blocks.pop() || '';

        for (const block of blocks) {
          await processSSEBlock(block);
        }
      }

      if (!hasResult && !fullContent.trim()) {
        throw new Error(mapErrorPayload({ status: null }));
      }

      return {
        content: fullContent,
        analysis_task_id: analysisTaskId,
        style_check: styleCheck,
        gate_report: gateReport
      };
    } catch (error) {
      console.error('AI流式生成章节内容失败:', error);
      throw error;
    }
  }, [refreshChapters]);

  return {
    refreshChapters,
    createChapter,
    updateChapter: updateChapterSync,
    deleteChapter,
    generateChapterContentStream,
  };
}


/**
 * 分卷数据同步 Hook
 *
 * `refreshVolumes` 返回完整 `VolumeListResponse`：调用方既能拿 `items` 渲染折叠分组，
 * 也能用 `unassigned_*` 展示「未分卷」组的统计。
 */
export function useVolumeSync() {
  const { message } = App.useApp();
  const { currentProject, setVolumes } = useStore();

  const refreshVolumes = useCallback(async (projectId?: string): Promise<VolumeListResponse | null> => {
    const id = projectId || currentProject?.id;
    if (!id) return null;

    try {
      const data = await volumeApi.getVolumes(id);
      const volumes: Volume[] = data.items || [];
      setVolumes(volumes);
      return data;
    } catch (error) {
      console.error('刷新分卷列表失败:', error);
      message.error('刷新分卷列表失败');
      return null;
    }
  }, [currentProject?.id, setVolumes, message]);

  return { refreshVolumes };
}
