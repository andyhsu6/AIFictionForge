import { describe, expect, it } from 'vitest';
import type { GatePatchTarget } from '../types';
import {
  buildGateFixInstructions,
  getGateTargetKey,
  locateParagraphForPatch,
  splitParagraphsWithOffsets,
} from './chapterParagraphs';

// 中性占位正文：混合 \n / \r\n、双空行与纯空白行（空格 / Tab）。
const MIXED_TEXT =
  'Alpha paragraph.\r\nBeta paragraph.\n\nGamma paragraph.  \n\t\nDelta paragraph.';

function target(overrides: Partial<GatePatchTarget> = {}): GatePatchTarget {
  return {
    paragraph_index: 0,
    source: 'repetition',
    severity: 'high',
    reason: 'reason text',
    fix_hint: 'fix hint text',
    ...overrides,
  };
}

describe('splitParagraphsWithOffsets', () => {
  it('skips blank and whitespace-only lines, numbers paragraphs 0-based and keeps slices exact', () => {
    const spans = splitParagraphsWithOffsets(MIXED_TEXT);

    expect(spans.map((span) => span.text)).toEqual([
      'Alpha paragraph.',
      'Beta paragraph.',
      'Gamma paragraph.  ',
      'Delta paragraph.',
    ]);
    expect(spans.map((span) => span.index)).toEqual([0, 1, 2, 3]);
    for (const span of spans) {
      expect(MIXED_TEXT.slice(span.start, span.end)).toBe(span.text);
    }
  });

  it('returns [] for empty and whitespace-only text', () => {
    expect(splitParagraphsWithOffsets('')).toEqual([]);
    expect(splitParagraphsWithOffsets('   \n\t\r\n  ')).toEqual([]);
  });
});

describe('locateParagraphForPatch', () => {
  const body = 'Alpha paragraph.\nBeta paragraph.\nGamma paragraph.';

  it('returns the paragraph at a valid 0-based index', () => {
    const span = locateParagraphForPatch(body, 1);

    expect(span).not.toBeNull();
    expect(span?.index).toBe(1);
    expect(span?.text).toBe('Beta paragraph.');
    expect(body.slice(span!.start, span!.end)).toBe('Beta paragraph.');
  });

  it('returns null for negative, fractional, NaN, out-of-range indexes and empty body', () => {
    expect(locateParagraphForPatch(body, -1)).toBeNull();
    expect(locateParagraphForPatch(body, 1.5)).toBeNull();
    expect(locateParagraphForPatch(body, Number.NaN)).toBeNull();
    expect(locateParagraphForPatch(body, 3)).toBeNull();
    expect(locateParagraphForPatch('', 0)).toBeNull();
    expect(locateParagraphForPatch('   \n\t', 0)).toBeNull();
  });

  it('rejects a drifted paragraph count and accepts a matching one', () => {
    expect(
      locateParagraphForPatch(body, 0, { expectedParagraphCount: 4 }),
    ).toBeNull();
    expect(
      locateParagraphForPatch(body, 2, { expectedParagraphCount: 3 })?.text,
    ).toBe('Gamma paragraph.');
    expect(locateParagraphForPatch(body, 0, { expectedParagraphCount: null })?.text).toBe(
      'Alpha paragraph.',
    );
  });

  it('rejects when matchedText is absent from the target paragraph and accepts when present', () => {
    expect(locateParagraphForPatch(body, 1, { matchedText: 'Alpha' })).toBeNull();
    expect(locateParagraphForPatch(body, 1, { matchedText: 'Beta' })?.text).toBe(
      'Beta paragraph.',
    );
    expect(locateParagraphForPatch(body, 1, { matchedText: '' })?.text).toBe('Beta paragraph.');
    expect(locateParagraphForPatch(body, 1, {})?.text).toBe('Beta paragraph.');
  });
});

describe('getGateTargetKey', () => {
  it('is stable for identical targets', () => {
    expect(getGateTargetKey(target())).toBe(getGateTargetKey(target()));
    expect(getGateTargetKey(target())).toBe('0:repetition::reason text');
  });

  it('differs by paragraph_index, source, matched_text and reason', () => {
    const base = target({ matched_text: 'Beta' });
    const keys = new Set([
      getGateTargetKey(base),
      getGateTargetKey({ ...base, paragraph_index: 1 }),
      getGateTargetKey({ ...base, source: 'lexicon' }),
      getGateTargetKey({ ...base, matched_text: 'Gamma' }),
      getGateTargetKey({ ...base, reason: 'other reason' }),
    ]);

    expect(keys.size).toBe(5);
  });

  it('treats an omitted matched_text as empty', () => {
    expect(getGateTargetKey(target({ matched_text: undefined }))).toBe(
      getGateTargetKey(target({ matched_text: '' })),
    );
  });
});

describe('buildGateFixInstructions', () => {
  it('joins reason and fix_hint with a newline', () => {
    expect(buildGateFixInstructions(target())).toBe('reason text\nfix hint text');
  });

  it('trims each part and keeps only non-empty ones', () => {
    expect(
      buildGateFixInstructions(target({ reason: '  reason text  ', fix_hint: '' })),
    ).toBe('reason text');
    expect(
      buildGateFixInstructions(target({ reason: '   ', fix_hint: '  fix hint text ' })),
    ).toBe('fix hint text');
  });

  it('returns an empty string when both parts are blank', () => {
    expect(buildGateFixInstructions(target({ reason: '', fix_hint: '' }))).toBe('');
    expect(buildGateFixInstructions(target({ reason: '  ', fix_hint: '\t\n ' }))).toBe('');
  });
});
