/**
 * Issue #359 Task A: boundary tests for the shared SSE frame parser.
 * These pin the byte-level behaviour every SSE call site depends on —
 * chunk splits, blank-line framing, and error routing — without touching
 * fetch or React.
 */
import { describe, expect, it } from 'vitest';
import {
  consumeSSEStream,
  parseSSEBlock,
  splitSSEBlocks,
  type ParsedSSEJsonFrame,
} from './sseParser';

function bytes(text: string): Uint8Array {
  return new TextEncoder().encode(text);
}

function streamOf(chunks: Uint8Array[]): ReadableStreamDefaultReader<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(chunk);
      }
      controller.close();
    },
  }).getReader();
}

async function collectFrames(
  chunks: Uint8Array[],
): Promise<ParsedSSEJsonFrame<Record<string, unknown>>[]> {
  const frames: ParsedSSEJsonFrame<Record<string, unknown>>[] = [];
  await consumeSSEStream(streamOf(chunks), {
    onFrame: (frame) => {
      frames.push(frame);
    },
  });
  return frames;
}

describe('splitSSEBlocks', () => {
  it('splits on LF blank lines and keeps the trailing partial block as rest', () => {
    const { blocks, rest } = splitSSEBlocks('data: {"n":1}\n\ndata: {"n":2}\n\ndata: {"n"');
    expect(blocks).toEqual(['data: {"n":1}', 'data: {"n":2}']);
    expect(rest).toBe('data: {"n"');
  });

  it('splits on CRLF blank lines', () => {
    const { blocks, rest } = splitSSEBlocks('data: {"n":1}\r\n\r\ndata: {"n":2}\r\n\r\ndata: {"n":3}');
    expect(blocks).toEqual(['data: {"n":1}', 'data: {"n":2}']);
    expect(rest).toBe('data: {"n":3}');
  });

  it('accepts mixed line endings in the same buffer', () => {
    const { blocks } = splitSSEBlocks('data: {"n":1}\n\ndata: {"n":2}\r\n\r\ndata: {"n":3}\n\r\ndata: {"n":4}');
    expect(blocks).toEqual(['data: {"n":1}', 'data: {"n":2}', 'data: {"n":3}']);
  });

  it('treats a trailing separator as an empty rest, not a phantom block', () => {
    const { blocks, rest } = splitSSEBlocks('data: {"n":1}\n\n');
    expect(blocks).toEqual(['data: {"n":1}']);
    expect(rest).toBe('');
  });
});

describe('parseSSEBlock', () => {
  it('returns null for blank and whitespace-only blocks', () => {
    expect(parseSSEBlock('')).toBeNull();
    expect(parseSSEBlock('   \n\t')).toBeNull();
  });

  it('returns null for a block with no data line', () => {
    expect(parseSSEBlock(': keep-alive')).toBeNull();
    expect(parseSSEBlock('event: token\n: keep-alive')).toBeNull();
  });

  it('joins multiple data lines with newlines and keeps the event name', () => {
    const parsed = parseSSEBlock('event: token\ndata: {"a":\ndata: 1}\n: note');
    expect(parsed).toEqual({ event: 'token', data: '{"a":\n1}' });
  });

  it('defaults the event name to an empty string when none is given', () => {
    expect(parseSSEBlock('data: {"a":1}')).toEqual({ event: '', data: '{"a":1}' });
  });

  it('strips at most one leading space after data:', () => {
    expect(parseSSEBlock('data:  two spaces')).toEqual({ event: '', data: ' two spaces' });
    expect(parseSSEBlock('data:{"a":1}')).toEqual({ event: '', data: '{"a":1}' });
  });

  it('parses CRLF blocks line by line', () => {
    expect(parseSSEBlock('event: token\r\ndata: {"a":1}\r\ndata: {"b":2}')).toEqual({
      event: 'token',
      data: '{"a":1}\n{"b":2}',
    });
  });
});

describe('consumeSSEStream framing', () => {
  it('dispatches LF-framed frames across multiple reads', async () => {
    const frames = await collectFrames([
      bytes('data: {"id":1}\n\n'),
      bytes('data: {"id":2}\n\n'),
    ]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }]);
    expect(frames[0].rawData).toBe('{"id":1}');
  });

  it('dispatches CRLF-framed frames in one read', async () => {
    const frames = await collectFrames([
      bytes('event: a\r\ndata: {"id":1}\r\n\r\nevent: b\r\ndata: {"id":2}\r\n\r\n'),
    ]);
    expect(frames.map((frame) => frame.event)).toEqual(['a', 'b']);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }]);
  });

  it('dispatches mixed line endings in order', async () => {
    const frames = await collectFrames([
      bytes('data: {"id":1}\n\ndata: {"id":2}\r\n\r\ndata: {"id":3}\n\r\n'),
    ]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }, { id: 3 }]);
  });

  it('reassembles a frame split in the middle of a data line', async () => {
    const frames = await collectFrames([
      bytes('data: {"id":1}\n\ndata: {"id"'),
      bytes(':2}\n\n'),
    ]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }]);
  });

  it('reassembles a frame split between the CRLF and its blank line LF', async () => {
    const frames = await collectFrames([
      bytes('data: {"id":1}\r\n\r'),
      bytes('\ndata: {"id":2}\r\n\r\n'),
    ]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }]);
  });

  it('reassembles a multi-byte character split across chunk bytes', async () => {
    const payload = 'data: {"name":"中文测试"}\n\n';
    const encoded = bytes(payload);
    const textStart = bytes('data: {"name":"').length;
    // Cut one byte into the first three-byte character.
    const frames = await collectFrames([
      encoded.slice(0, textStart + 1),
      encoded.slice(textStart + 1),
    ]);
    expect(frames).toHaveLength(1);
    expect(frames[0].data).toEqual({ name: '中文测试' });
  });

  it('joins multi-line data into one JSON payload', async () => {
    const frames = await collectFrames([bytes('event: token\ndata: {"id":\ndata: 7}\n\n')]);
    expect(frames).toEqual([{ event: 'token', data: { id: 7 }, rawData: '{"id":\n7}' }]);
  });

  it('ignores comment-only and blank blocks between frames', async () => {
    const frames = await collectFrames([
      bytes(': keep-alive\n\ndata: {"id":1}\n\n\n\ndata: {"id":2}\n\n: keep-alive\n\n'),
    ]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }]);
  });

  it('flushes a tail frame that has no trailing blank line', async () => {
    const frames = await collectFrames([bytes('data: {"id":1}\n\ndata: {"id":2}')]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 1 }, { id: 2 }]);
  });

  it('flushes a tail frame split across reads without a trailing blank line', async () => {
    const frames = await collectFrames([bytes('data: {"id"'), bytes(':9}')]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 9 }]);
  });
});

describe('consumeSSEStream error handling', () => {
  it('reports malformed JSON and keeps dispatching later frames', async () => {
    const errors: { error: unknown; rawBlock: string }[] = [];
    const frames: ParsedSSEJsonFrame<Record<string, unknown>>[] = [];

    await consumeSSEStream(streamOf([bytes('data: {not json}\n\ndata: {"id":2}\n\n')]), {
      onFrame: (frame) => {
        frames.push(frame);
      },
      onParseError: (error, rawBlock) => {
        errors.push({ error, rawBlock });
      },
    });

    expect(errors).toHaveLength(1);
    expect(errors[0].error).toBeInstanceOf(SyntaxError);
    expect(errors[0].rawBlock).toContain('{not json}');
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 2 }]);
  });

  it('keeps going when malformed JSON arrives without an onParseError handler', async () => {
    const frames = await collectFrames([bytes('data: nope\n\ndata: {"id":3}\n\n')]);
    expect(frames.map((frame) => frame.data)).toEqual([{ id: 3 }]);
  });

  it('stops reading and propagates the exact error thrown by onFrame', async () => {
    const businessError = new Error('handler refused the frame');
    const delivered: number[] = [];
    let reads = 0;

    const reader = {
      read: async () => {
        reads += 1;
        if (reads === 1) {
          return { done: false, value: bytes('data: {"id":1}\n\ndata: {"id":2}\n\ndata: {"id":3}\n\n') };
        }
        return { done: false, value: bytes('data: {"id":4}\n\n') };
      },
    } as unknown as ReadableStreamDefaultReader<Uint8Array>;

    await expect(
      consumeSSEStream<{ id: number }>(reader, {
        onFrame: (frame) => {
          delivered.push(frame.data.id);
          if (frame.data.id === 2) {
            throw businessError;
          }
        },
      }),
    ).rejects.toBe(businessError);

    expect(delivered).toEqual([1, 2]);
    // The first read already held frame 3; the loop must not continue to it.
    expect(reads).toBe(1);
  });
});
