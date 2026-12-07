import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import { App } from 'antd';
import React from 'react';
import { useChapterSync } from './hooks';
import { useStore } from './index';
import '../i18n';

function createSSEStream(events: Array<Record<string, unknown>>): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const evt of events) {
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(evt)}\n\n`));
      }
      controller.close();
    },
  });
}

const wrapper: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <App>{children}</App>
);

/** 用原始 SSE 文本构造流，便于覆盖命名事件与 CRLF 换行。 */
function createRawSSEStream(raw: string): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(raw));
      controller.close();
    },
  });
}

/** 按给定字节偏移把原始 SSE 文本拆成多次 enqueue，覆盖半帧切分。 */
function createSegmentedSSEStream(raw: string, cuts: number[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  const bounds = Array.from(new Set(cuts))
    .filter((cut) => cut > 0 && cut < raw.length)
    .sort((a, b) => a - b);
  return new ReadableStream({
    start(controller) {
      let start = 0;
      for (const cut of [...bounds, raw.length]) {
        controller.enqueue(encoder.encode(raw.slice(start, cut)));
        start = cut;
      }
      controller.close();
    },
  });
}

const sampleGateReport = {
  available: true,
  passed: false,
  level: 'high',
  hard_hit_count: 2,
  script_hit_count: 1,
  cliche_alert_count: 0,
  repetition_hit_count: 3,
  contract_l2_hit_count: 1,
  patch_targets: [
    {
      paragraph_index: 3,
      source: 'contract_l2',
      severity: 'high',
      reason: '占位原因文本',
      fix_hint: '占位修复建议文本',
      matched_text: '占位匹配文本',
      source_chapters: [1, 2],
    },
  ],
  elapsed_ms: 1234,
  error: null,
  self_heal: {
    attempted: true,
    patched_blocks: 1,
    patched_paragraphs: [3],
    rolled_back: false,
    rollback_reason: null,
    before_high_hits: 2,
    after_high_hits: 0,
    l2_reverified: true,
  },
};

describe('useChapterSync.generateChapterContentStream', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    useStore.setState({
      currentProject: { id: 'proj-1', title: 'Test' } as never,
      chapters: [],
    });
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it('rejects instead of swallowing SSE error events', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(
        createSSEStream([
          { type: 'progress', message: '开始生成章节...', progress: 0, status: 'processing' },
          {
            type: 'error',
            error: '第58章生成被截断（正文 0 字 / 目标 4000 字）',
            code: 500,
            error_code: 'task.failed',
          },
        ]),
        { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
      )
    );

    const { result } = renderHook(() => useChapterSync(), { wrapper });

    await expect(
      result.current.generateChapterContentStream('ch-58', undefined, 1, 4000)
    ).rejects.toThrow();
  });

  it('rejects when stream closes with empty content and no result', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(
        createSSEStream([
          { type: 'progress', message: '开始生成章节...', progress: 0, status: 'processing' },
        ]),
        { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
      )
    );

    const { result } = renderHook(() => useChapterSync(), { wrapper });

    await expect(
      result.current.generateChapterContentStream('ch-58', undefined, 1, 4000)
    ).rejects.toThrow();
  });

  it('resolves with content and analysis_task_id on valid stream', async () => {
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(
          createSSEStream([
            { type: 'chunk', content: '第一章正文' },
            {
              type: 'result',
              data: { word_count: 5, analysis_task_id: 'task-1' },
            },
            { type: 'done' },
          ]),
          { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
        );
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    const res = await result.current.generateChapterContentStream('ch-1', undefined, 1, 4000);

    expect(res.content).toBe('第一章正文');
    expect(res.analysis_task_id).toBe('task-1');
  });

  it('parses named gate_result event with CRLF framing into gate_report', async () => {
    const raw =
      'event: gate_result\r\ndata: ' + JSON.stringify(sampleGateReport) + '\r\n\r\n' +
      'data: {"type":"result","data":{}}\r\n\r\n';

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(createRawSSEStream(raw), {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        });
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    const res = await result.current.generateChapterContentStream('ch-1', undefined, 1, 4000);

    expect(res.gate_report).toBeDefined();
    expect(res.gate_report?.passed).toBe(false);
    expect(res.gate_report?.contract_l2_hit_count).toBe(1);
    expect(res.gate_report?.patch_targets).toHaveLength(1);
    expect(res.gate_report?.patch_targets[0].paragraph_index).toBe(3);
    expect(res.gate_report?.self_heal?.after_high_hits).toBe(0);
  });

  it('unwraps legacy message.type === gate_result with .data payload', async () => {
    const raw =
      'data: ' +
      JSON.stringify({ type: 'gate_result', data: sampleGateReport }) +
      '\n\n' +
      'data: ' +
      JSON.stringify({ type: 'chunk', content: '正文' }) +
      '\n\n' +
      'data: ' + JSON.stringify({ type: 'done' }) + '\n\n';

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(createRawSSEStream(raw), {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        });
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    const res = await result.current.generateChapterContentStream('ch-1', undefined, 1, 4000);

    expect(res.gate_report?.level).toBe('high');
    expect(res.gate_report?.repetition_hit_count).toBe(3);
  });

  it('captures analysis_task_id from named analysis_started event', async () => {
    const raw =
      'event: analysis_started\ndata: ' +
      JSON.stringify({ task_id: 't-1', message: '章节分析已开始' }) +
      '\n\n' +
      'data: ' + JSON.stringify({ type: 'chunk', content: '正文' }) + '\n\n' +
      'data: ' + JSON.stringify({ type: 'done' }) + '\n\n';

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(createRawSSEStream(raw), {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        });
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    const res = await result.current.generateChapterContentStream('ch-1', undefined, 1, 4000);

    expect(res.analysis_task_id).toBe('t-1');
  });

  it('sends enable_contract_l2 in POST body when flag provided', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(
          createSSEStream([{ type: 'chunk', content: '正文' }, { type: 'done' }]),
          { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
        );
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
    globalThis.fetch = fetchMock;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    await result.current.generateChapterContentStream(
      'ch-1', undefined, 1, 4000, undefined, undefined, undefined, undefined, undefined, true
    );

    const streamCall = fetchMock.mock.calls.find(([input]) =>
      String(input).includes('/generate-stream')
    );
    expect(streamCall).toBeDefined();
    const body = JSON.parse((streamCall?.[1] as RequestInit).body as string);
    expect(body.enable_contract_l2).toBe(true);
  });

  it('sends enable_contract_l2 false when flag omitted', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(
          createSSEStream([{ type: 'chunk', content: '正文' }, { type: 'done' }]),
          { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
        );
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
    globalThis.fetch = fetchMock;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    await result.current.generateChapterContentStream('ch-1', undefined, 1, 4000);

    const streamCall = fetchMock.mock.calls.find(([input]) =>
      String(input).includes('/generate-stream')
    );
    expect(streamCall).toBeDefined();
    const body = JSON.parse((streamCall?.[1] as RequestInit).body as string);
    expect(body.enable_contract_l2).toBe(false);
  });

  it('assembles frames split across multiple reader.read() chunks (named gate_result, CRLF)', async () => {
    const raw =
      'event: analysis_started\r\ndata: ' +
      JSON.stringify({ task_id: 'task-split' }) +
      '\r\n\r\n' +
      'event: gate_result\r\ndata: ' +
      JSON.stringify(sampleGateReport) +
      '\r\n\r\n' +
      'data: ' +
      JSON.stringify({ type: 'chunk', content: '半帧占位正文' }) +
      '\r\n\r\n' +
      'data: ' + JSON.stringify({ type: 'done' }) + '\r\n\r\n';

    const cuts = [
      1,
      raw.indexOf('event: gate_result') + 7, // 切在命名事件行内部
      raw.indexOf('"contract_l2_hit_count"') + 5, // 切在 JSON 键内部
      raw.indexOf('半帧占位正文') + 2, // 切在正文 JSON 值内部
      raw.indexOf('\r\n\r\n') + 1, // 切在 CRLF 的 \r 与 \n 之间
      Math.floor(raw.length * 0.75),
    ];

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/generate-stream')) {
        return new Response(createSegmentedSSEStream(raw, cuts), {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        });
      }
      return new Response(JSON.stringify({ total: 0, items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { result } = renderHook(() => useChapterSync(), { wrapper });
    let streamedContent = '';
    const res = await result.current.generateChapterContentStream(
      'ch-1',
      (content) => {
        streamedContent = content;
      },
      1,
      4000,
    );

    expect(streamedContent).toBe('半帧占位正文');
    expect(res.content).toBe('半帧占位正文');
    expect(res.analysis_task_id).toBe('task-split');
    expect(res.gate_report?.passed).toBe(false);
    expect(res.gate_report?.contract_l2_hit_count).toBe(1);
  });
});
