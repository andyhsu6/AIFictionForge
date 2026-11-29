# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
The frontend reads this file and shows it in the in-app changelog dialog.

## [Unreleased]

## [1.6.0] - 2026-11-29

### Added

- 长篇分卷（Volume）管理：新增独立分卷表与 `outlines.volume_id` / `chapters.volume_id` 可空归属，支持分卷 CRUD、排序、批量/区间归卷；存量项目自动归入「未分卷」，无需数据迁移。(#322)
- 卷级 AI 上下文注入：章节生成、大纲生成与大纲展开会注入 `<volume_context>`（卷纲、时间跨度、主题弧光、边界约束、卷内进度），写到卷首章节时附带上一卷收束摘要与末章衔接。(#322)
- 本卷优先的 RAG 分层融合：向量召回后按 SQLite 本卷章节集合分层，本卷记忆 7 条配额 + 跨卷伏笔/高重要度记忆 3 条保底；超预算全书注入优先把预算留给当前卷，已完成卷退化为卷纲 + 章节摘要链。(#322)
- 大纲页与章节页按卷折叠分组（卷内独立分页）、按卷筛选与批量归卷；文笔画像页支持按项目分卷区间一键填充。(#322)

### Changed

- one-to-many 模式下大纲序号文案统一为「第 N 纲」，与「第 N 卷」区分。(#322)
- 项目 JSON 导入导出增量携带分卷数据（格式版本保持 `1.4.0`，旧备份包照常导入）。(#322)

### Notes

- 全文文笔画像、语感锚点与 System Prompt 风格块零改动；整章重写/局部重写链路本期不注入分卷上下文。

### Added

- Internationalization of the whole app: all user-facing UI strings moved into `zh`/`en` locale files, with an in-app language switcher (`zh` remains the product default). (#27)
- User setting for content language: AI generation (outlines, characters, chapters, world settings) can produce output in a user-chosen language. (#27)
- Content-language injection into generation prompts and the skill loader, plus a per-generation language override that takes precedence over the account default. (#27)
- Backend error codes mapped to localized, human-readable messages through a registry and locale files. (#27)
- Community files: `CONTRIBUTING.md` (+ `CONTRIBUTING.zh-CN.md`), `CODE_OF_CONDUCT.md`, `SECURITY.md`, PR template, and bilingual issue templates. (#27)

### Changed

- **Breaking: the backing model must now have a context window of at least 900,000 tokens.** The window is measured against your own endpoint (a metadata read, then a server-side `max_tokens` bound probe) whenever the model a request is about to dispatch has no verdict on file; the verdict is then reused indefinitely, with no automatic periodic re-check. A model measured below the floor is rejected both on save and on dispatch with no override checkbox; a model the probe cannot judge is rejected until you declare its window as at or above the floor in the settings form. Note that the tier-2 probe records the scale it accepted rather than the model's real window, and the whole-book budget is that number × 0.6 — a real 1,000,000-token model now records 900,000 and budgets 540,000 characters instead of 600,000 (−10%), which errs on the safe side. (#55)
- **Breaking: the tiered context degradation is removed.** Chapter generation no longer silently swaps whole-book injection for recent-chapter summaries plus retrieval, and book deconstruction no longer falls back to truncated per-chapter excerpts just because a model name was unrecognized. Over-budget splitting (a book that is simply too large) is unaffected and stays. (#55)
- **Breaking: there is no implicit default model any more**, and the `DEFAULT_MODEL` environment variable is no longer read by the backend. An account with no configured model gets an explicit `validation.ai_model_not_configured` error instead of a system-chosen default; configure the model per account under Settings. (#55)
- Accounts that already had a smaller model configured are not migrated silently: their next AI request is refused with `validation.ai_model_below_minimum` and the app guides them to Settings, where the model form shows the measured window, the declared window and the budget actually adopted side by side from the cached verdict. (#55)
- README (both languages) gained a "Model Requirements" section and a top-of-file breaking-change notice, including the two blind spots the probe still has: a gateway that truncates instead of erroring can pass the wired probes, and a gateway that swaps or downgrades the model stays admitted under the stale verdict indefinitely until one of the (provider, base URL, model name) triple changes or you run the manual Re-check. (#55)

## [1.5.4] - 2026-08-29

### Added

- Project renamed to AIFictionForge (灵创).

### Changed

- Removed upstream sponsorship links, QQ/WeChat groups, and the cloud announcement entry.
- The in-app changelog now reads a local `CHANGELOG.md` file.

### Fixed

- Embedding model download source switched to the official Hugging Face repository.

<details>
<summary>历史条目（中文原文）</summary>

> 以下为 2026-08-29 版本的原始中文更新日志，保留备查。

## 2026-08-29

- 新增：项目更名为 AIFictionForge / 灵创。
- 变更：移除上游赞助、QQ/WX 群和云端公告入口。
- 变更：更新日志改为本地文件。
- 修复：Embedding 下载源改为 Hugging Face 官方仓库。

</details>
