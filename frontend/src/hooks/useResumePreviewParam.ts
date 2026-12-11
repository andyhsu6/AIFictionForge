import { useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';

const RESUME_PREVIEW_PARAM = 'resumePreview';

/**
 * 任务浮窗「查看差异」→ `/project/:id/characters?resumePreview=<taskId>` 的胶水层。
 *
 * 读到参数后立刻用 replace 把它从 URL 删掉：否则用户刷新页面会再次弹出差异弹窗。
 * 用户已在该页时浮窗跳转不会重挂载组件，所以必须监听 searchParams 而不是只在挂载时读。
 */
export function useResumePreviewParam(): [string | null, () => void] {
  const [searchParams, setSearchParams] = useSearchParams();
  const [taskId, setTaskId] = useState<string | null>(null);

  useEffect(() => {
    const incoming = searchParams.get(RESUME_PREVIEW_PARAM);
    if (!incoming) return;
    setTaskId(incoming);
    const next = new URLSearchParams(searchParams);
    next.delete(RESUME_PREVIEW_PARAM);
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams]);

  return [taskId, () => setTaskId(null)];
}
