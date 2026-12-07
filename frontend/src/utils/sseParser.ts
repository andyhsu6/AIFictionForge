/**
 * Shared SSE frame parser (issue #359 Task A).
 *
 * Reads `text/event-stream` bodies from a fetch reader, splits them into
 * complete event blocks, and hands out each frame's JSON payload. Kept
 * React-free and transport-agnostic so every SSE call site can share the
 * same line/block boundary rules.
 */

export interface ParsedSSEBlock {
  event: string;
  data: string;
}

export interface ParsedSSEJsonFrame<T = unknown> {
  event: string;
  data: T;
  rawData: string;
}

export interface ConsumeSSEStreamOptions<T = unknown> {
  onFrame: (frame: ParsedSSEJsonFrame<T>) => void | Promise<void>;
  onParseError?: (error: unknown, rawBlock: string) => void;
}

const BLOCK_SEPARATOR = /\r?\n\r?\n/;
const LINE_SEPARATOR = /\r?\n/;

const EVENT_PREFIX = 'event:';
const DATA_PREFIX = 'data:';

/**
 * Split a raw buffer into complete event blocks plus the trailing partial
 * block. A block ends at a blank line (`\n\n` or `\r\n\r\n`).
 */
export function splitSSEBlocks(buffer: string): { blocks: string[]; rest: string } {
  const parts = buffer.split(BLOCK_SEPARATOR);
  const rest = parts.pop() ?? '';
  return { blocks: parts, rest };
}

/**
 * Parse one event block into its `event` name and joined `data` lines.
 * Returns `null` for blank blocks, comment-only blocks, and blocks without
 * any `data:` line.
 */
export function parseSSEBlock(block: string): ParsedSSEBlock | null {
  if (block.trim() === '') {
    return null;
  }

  let event = '';
  const dataLines: string[] = [];

  for (const rawLine of block.split(LINE_SEPARATOR)) {
    if (rawLine.trim() === '') {
      continue;
    }
    if (rawLine.startsWith(':')) {
      continue;
    }
    if (rawLine.startsWith(EVENT_PREFIX)) {
      event = rawLine.slice(EVENT_PREFIX.length).trim();
      continue;
    }
    if (rawLine.startsWith(DATA_PREFIX)) {
      // Per the SSE spec only a single leading space is stripped, so payload
      // indentation beyond it survives into the JSON text.
      dataLines.push(rawLine.slice(DATA_PREFIX.length).replace(/^ /, ''));
    }
  }

  if (dataLines.length === 0) {
    return null;
  }

  return { event, data: dataLines.join('\n') };
}

async function dispatchBlocks<T>(
  blocks: string[],
  options: ConsumeSSEStreamOptions<T>,
): Promise<void> {
  for (const block of blocks) {
    const parsed = parseSSEBlock(block);
    if (!parsed) {
      continue;
    }

    let data: T;
    try {
      data = JSON.parse(parsed.data) as T;
    } catch (error) {
      // A malformed frame is reported and skipped; the stream keeps going.
      options.onParseError?.(error, block);
      continue;
    }

    // Awaiting here means a rejection from `onFrame` propagates out of this
    // function immediately, aborting the read loop.
    await options.onFrame({ event: parsed.event, data, rawData: parsed.data });
  }
}

/**
 * Consume an SSE response body, decoding UTF-8 across chunk boundaries and
 * dispatching every complete JSON frame in order.
 *
 * - Blocks may be split mid-line or mid-multibyte-character across reads.
 * - A final block without a trailing blank line is still flushed at EOF.
 * - `onParseError` is advisory: bad JSON never stops the stream.
 * - Errors thrown by `onFrame` propagate unchanged and stop reading.
 */
export async function consumeSSEStream<T = unknown>(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  options: ConsumeSSEStreamOptions<T>,
): Promise<void> {
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();

    if (done) {
      // Flush any residual bytes a streaming decode withheld at the tail.
      buffer += decoder.decode();
      const { blocks, rest } = splitSSEBlocks(buffer);
      await dispatchBlocks(blocks, options);
      if (rest.trim() !== '') {
        await dispatchBlocks([rest], options);
      }
      return;
    }

    buffer += decoder.decode(value, { stream: true });
    const { blocks, rest } = splitSSEBlocks(buffer);
    buffer = rest;
    await dispatchBlocks(blocks, options);
  }
}
