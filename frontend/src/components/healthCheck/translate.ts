/**
 * 动态 i18n 键的集中收口。
 *
 * 后端返回的是结构化 `code`（如 `lexicon.genre_hits`），i18n 键只能在运行时拼出来；
 * 本项目的 `t()` 由 `resources.d.ts` 强类型约束，模板字符串键无法直接通过类型检查。
 * 这里把必要的类型断言收敛到一处，且不收窄命名空间（各调用点自己传 `t`）。
 *
 * 契约：键缺失时由 i18next 走 `fallbackLng` 与 missingKey 告警（CI 断言零 missingKey），
 * 因此新增后端 code 必须同时补齐 `zh` / `en` 两份文案。
 */
type TranslateLike = (key: string, options?: Record<string, unknown>) => unknown;

export function tDynamic(
  t: unknown,
  key: string,
  options?: Record<string, unknown>,
): string {
  const translate = t as TranslateLike;
  const value = translate(key, options);
  const text = typeof value === 'string' ? value : String(value ?? '');
  if (text === key) {
    // 静态键由 CI 的 missingKey 门禁兜底；动态键只能在这里暴露漏配（新增后端 code 时）。
    console.warn(`[i18n] missing healthCheck key: ${key}`);
  }
  return text;
}
