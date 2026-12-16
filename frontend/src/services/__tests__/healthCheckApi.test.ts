import { beforeEach, describe, expect, it, vi } from 'vitest';

const postMock = vi.hoisted(() => vi.fn());

vi.mock('../api', () => ({ default: { post: postMock, get: vi.fn() } }));

import { HEALTH_CHECK_AI_TIMEOUT_MS, healthCheckApi, isRequestTimeoutError } from '../healthCheckApi';

describe('healthCheckApi timeout handling', () => {
  beforeEach(() => {
    postMock.mockReset();
    postMock.mockResolvedValue({});
  });

  it('passes the 300s timeout to deep and tunePlan requests', async () => {
    expect(HEALTH_CHECK_AI_TIMEOUT_MS).toBe(300000);

    await healthCheckApi.deep('p1', 'zh');
    expect(postMock).toHaveBeenNthCalledWith(
      1,
      '/projects/p1/health-check/deep',
      { ui_language: 'zh' },
      { timeout: 300000 },
    );

    await healthCheckApi.tunePlan('p1', '少用套话', { uiLanguage: 'zh' });
    expect(postMock).toHaveBeenNthCalledWith(
      2,
      '/projects/p1/health-check/tune/plan',
      { feedback: '少用套话', context_hint: null, ui_language: 'zh' },
      { timeout: 300000 },
    );
  });

  it('detects request timeout errors without misclassifying other failures', () => {
    expect(isRequestTimeoutError({ code: 'ECONNABORTED' })).toBe(true);
    expect(isRequestTimeoutError(new Error('timeout of 120000ms exceeded'))).toBe(true);
    expect(isRequestTimeoutError(new Error('Network Error'))).toBe(false);
    expect(
      isRequestTimeoutError({ code: 'ERR_BAD_RESPONSE', message: 'Request failed with status code 500' }),
    ).toBe(false);
    expect(isRequestTimeoutError(null)).toBe(false);
  });

  it('sends cleanup action with dry_run defaulting to true', async () => {
    await healthCheckApi.cleanup('p1', 'compact_world_facts');
    expect(postMock).toHaveBeenNthCalledWith(
      1,
      '/projects/p1/health-check/cleanup',
      { action: 'compact_world_facts', dry_run: true },
    );

    await healthCheckApi.cleanup('p1', 'compact_world_facts', true);
    expect(postMock).toHaveBeenNthCalledWith(
      2,
      '/projects/p1/health-check/cleanup',
      { action: 'compact_world_facts', dry_run: true },
    );
  });
});
