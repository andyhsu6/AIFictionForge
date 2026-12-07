/**
 * Issue #359 Task B: call-site tests for the two SSE consumers migrated onto
 * the shared parser (`consumeSSEStream`). Each case pushes real byte chunks
 * through a mocked fetch so the framing rules — CRLF blank lines, frames split
 * mid-line, and a trailing frame with no blank line — are exercised end to end
 * rather than re-asserted against the parser alone.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../i18n';
import { projectAgentApi } from '../services/api';
import { ssePost } from './sseClient';

const encoder = new TextEncoder();

function streamFromChunks(chunks: string[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

/** 按字节偏移把原始 SSE 文本拆成多段，用于制造跨 chunk 的半帧。 */
function splitAt(raw: string, cuts: number[]): string[] {
  const bounds = Array.from(new Set(cuts))
    .filter((cut) => cut > 0 && cut < raw.length)
    .sort((a, b) => a - b);
  const chunks: string[] = [];
  let start = 0;
  for (const cut of [...bounds, raw.length]) {
    chunks.push(raw.slice(start, cut));
    start = cut;
  }
  return chunks;
}

function mockFetchWithStream(chunks: string[]) {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(streamFromChunks(chunks), {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
    })
  );
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

beforeEach(async () => {
  await i18n.changeLanguage('zh');
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('ssePost (POST SSE client)', () => {
  it('assembles CRLF frames split mid-line and flushes the tail frame at EOF', async () => {
    const raw =
      'data: {"type":"progress","message":"占位进度文案","progress":40,"status":"processing"}\r\n\r\n' +
      'data: {"type":"chunk","content":"占位片段一"}\r\n\r\n' +
      'data: {"type":"result","data":{"ok":true}}\r\n\r\n' +
      'data: {"type":"done"}';

    // 切在 `data:` 行内部、正文 JSON 值内部，以及 CRLF 的 \r 与 \n 之间。
    mockFetchWithStream(
      splitAt(raw, [
        raw.indexOf('data:') + 3,
        raw.indexOf('占位片段一') + 2,
        raw.indexOf('\r\n') + 1,
      ])
    );

    const onProgress = vi.fn();
    const onChunk = vi.fn();
    const onResult = vi.fn();
    const onComplete = vi.fn();

    const result = await ssePost('/api/placeholder-stream', { prompt: '占位输入' }, {
      onProgress,
      onChunk,
      onResult,
      onComplete,
    });

    expect(onProgress).toHaveBeenCalledWith('占位进度文案', 40, 'processing', undefined);
    expect(onChunk).toHaveBeenCalledWith('占位片段一');
    expect(onResult).toHaveBeenCalledWith({ ok: true });
    expect(onComplete).toHaveBeenCalledTimes(1);
    expect(result).toEqual({ ok: true });
  });

  it('routes an SSE error frame to onError and rejects', async () => {
    const raw =
      'data: {"type":"error","error":"占位失败文案","code":503,"error_code":"task.failed"}\r\n\r\n';

    mockFetchWithStream(splitAt(raw, [raw.indexOf('data:') + 4]));

    const onError = vi.fn();
    await expect(
      ssePost('/api/placeholder-stream', { prompt: '占位输入' }, { onError })
    ).rejects.toThrow();

    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError.mock.calls[0][1]).toBe(503);
  });
});

describe('projectAgentApi.chatStream', () => {
  it('parses CRLF frames split across reads and flushes the tail block', async () => {
    const raw =
      'data: {"type":"conversation","data":{"conversation_id":"conv-1","title":"占位标题"}}\r\n\r\n' +
      'data: {"type":"chunk","content":"占位助手片段"}\r\n\r\n' +
      'data: {"type":"final_chunk","content":"占位最终片段"}\r\n\r\n' +
      'data: {"type":"result","data":{"conversation_id":"conv-1","message_id":"msg-1","status":"ok"}}';

    mockFetchWithStream(
      splitAt(raw, [
        raw.indexOf('data:') + 2,
        raw.indexOf('占位助手片段') + 1,
        raw.indexOf('\r\n') + 1,
        raw.indexOf('"final_chunk"') + 4,
      ])
    );

    const onConversation = vi.fn();
    const onChunk = vi.fn();
    const onFinalChunk = vi.fn();
    const onResult = vi.fn();

    await projectAgentApi.chatStream('proj-1', { message: '占位消息' }, {
      onConversation,
      onChunk,
      onFinalChunk,
      onResult,
    });

    expect(onConversation).toHaveBeenCalledWith({
      conversation_id: 'conv-1',
      title: '占位标题',
    });
    expect(onChunk).toHaveBeenCalledWith('占位助手片段');
    expect(onFinalChunk).toHaveBeenCalledWith('占位最终片段');
    expect(onResult).toHaveBeenCalledWith({
      conversation_id: 'conv-1',
      message_id: 'msg-1',
      status: 'ok',
    });
  });

  it('propagates an SSE error frame through onError and the rejected promise', async () => {
    const raw =
      'data: {"type":"error","error":"占位错误文案","error_code":"task.failed"}\r\n\r\n';

    mockFetchWithStream(splitAt(raw, [raw.indexOf('data:') + 5]));

    const onError = vi.fn();
    await expect(
      projectAgentApi.chatStream('proj-1', { message: '占位消息' }, { onError })
    ).rejects.toThrow();

    expect(onError).toHaveBeenCalledTimes(1);
  });
});
