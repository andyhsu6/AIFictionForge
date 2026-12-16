# AIFictionForge (灵创) 📚✨

<div align="center">

**[中文](/README.zh-CN.md) | English**

**An AI-powered intelligent novel creation assistant**

[Features](#-features) • [Model Requirements](#-model-requirements) • [Quick Start](#-quick-start) • [Configuration](#%EF%B8%8F-configuration) • [Project Structure](#-project-structure)

</div>

---

> This project is forked from [xiamuceer-j/MuMuAINovel](https://github.com/xiamuceer-j/MuMuAINovel).
> It is a localized, de-upstreamed derivative built on the upstream source, not an original standalone project.
> Thanks to the original author and all contributors. The code is licensed under GPL-3.0, see [LICENSE](LICENSE).

---

> **⚠️ Breaking change** (after `v1.5.5` / since `v1.6.0`): **PostgreSQL and Docker deployments are no longer supported.** SQLite is the only database, and the Docker / Docker Compose path has been removed. If you deployed with PostgreSQL or Docker, stay on `v1.5.5` or export your data yourself before upgrading; new installs run locally or use the single-port build on port 8008.

---

## 🧠 Model Requirements

| Context window | Status |
|---|---|
| >= 900,000 tokens | ✅ Supported |
| Measured below the floor | ❌ Rejected on save, and on every request that would dispatch that model |
| Probe could not reach a verdict | ❌ Also rejected: unknown counts as unqualified, until you declare `context_window_tokens >= 900,000` |

- Every AI feature requires a backing model with a context window of **at least 900,000 tokens**. Below that floor the model is refused when you save it and on every request that would dispatch it.
- There is **no implicit fallback model** and no tiered "128K mode". A fresh install has no usable AI model until you add one in **Settings**, where its window is probed against your own endpoint.
- `DEFAULT_MODEL` is retired and no longer read by the backend. Configure the model per account in the app.
- For how the window is measured, and the blind spots the probe still has, see [docs/model-requirements.md](docs/model-requirements.md).

> **Blind spot 1: a silent-truncating gateway can pass.** Compatibility relays often do not error on an oversized request, they just cut it down; such an endpoint answers the probe as if it accepted the scale and is recorded as qualified. The needle tier (tier 3) is not wired up in this iteration, so nothing separates "the endpoint accepted the request" from "the model really read the window". If output quality is worse than the reported window suggests, suspect the gateway, not the model name.

> **Blind spot 2: a stale verdict is never re-checked.** Verdicts are cached per (provider, base URL, model name) triple and are not refreshed automatically — not on a UTC schedule, not on dispatch. Requests keep being admitted under the stale verdict, and a gateway-side downgrade stays invisible, until you change one of the three triple parts or run the manual Re-check.

> **What even a correct verdict cannot tell you**: accepting the probe scale is not the same as using the window well. Long-range consistency in the middle of a novel stays a per-model property, so judge a new model on your own text before committing to it.

> **What this page does not claim**: supporting an API protocol is not the same as meeting the window requirement — the SDKs listed under Tech Stack describe transport compatibility only. Nor is it true that the floor can never be bypassed: a silent-truncating relay or a stale verdict can still admit a smaller window, which is why the blind spots above are written down.

---

## ✨ Features

### Planning & Multi-Volume Architecture
- 🧙 **Project creation wizard & bookshelf**: generate initial outlines, characters, and worldbuilding from a short brief, and organize works on the bookshelf with custom cover uploads.
- 🗂️ **Outlines & multi-volume management**: support both **1-to-1** and **1-to-many** outline modes plus structured scene-slot outlines; organize outlines and chapters by volume (with volume-grouped views), inject volume-level arcs, time spans, and boundary constraints into AI context, prioritize current-volume memories in RAG retrieval, and import/export outlines.
- 🌐 **Worldbuilding & hard limits**: build story backgrounds, evidence-grounded atomic world facts, and world-rule `<hard_limits>` guardrails injected across full-chapter, continuation, and partial-rewrite paths.

### Chapter Generation, Style & Batch Workflow
- 📖 **Chapter workflow, batch engine & reader**: write via streaming, background tasks, or resilient batch generation (write-lock isolation, heartbeat watchdog, independent analysis retry, and prerequisite-gate hints); support whole-chapter/partial regeneration and polishing, capability-driven output budgets, draft checkpoints, reasoning-budget control, ending-style continuation, established-name lists with per-chapter new-name budgets, and a built-in chapter reader.
- ✍️ **Writing Style Profile v2 & de-slop**: measure whole-corpus quantitative metrics, identify author signature words and rare AI artifacts, apply single-copy high-recency literary style anchors and style spec tails, and run post-generation style-consistency checks.
- 🧩 **Custom styles & prompt workshop**: manage reusable writing styles; prompt templates are split into core-writing and system-contract tiers with base-drift diffing, variable validation, rendered previews, and project-level overlay rules. A zero-token **live prompt inspector** replays the real assembly chain to show the exact system/user prompts, per-source block shares, and alerts for empty blocks, over-budget blocks, cross-block duplicates, and sources that never reached the prompt.

### Zero-Token QA, Lexicons & Deterministic Verify Gate
- 🛡️ **Lexicon & ban-rule management (`/lexicons` & project `/lexicon-config`)**: powered by `chinese-fiction-lexicons` (`cfl`), supporting built-in and copy-on-write custom lexicons, DAG ban rules, project-level overrides and exemptions, interactive test scanning, single-chapter/whole-book zero-token scans, and simplified/traditional script-purity checks (strictly kept out of generation prompts).
- 🚦 **Verify Gate & Surgical Self-Heal (`ChapterVerifyGate` L1/L2)**: zero-token, millisecond-level L1 gate combining project `cfl` lexicon/script scanning, dual-threshold cliche & structural-AI-marker alerts (with independent em-dash threshold calibration and automatic author signature-word exemption), and cross-chapter Chinese/English N-gram repetition detection (exempting character, alias, organization, and location names), plus an optional L2 lightweight plot-contract check (`enable_contract_l2`, off by default); runs pre-commit paragraph-level surgical self-heal (hard cap 1 round + 5ms L1 recheck + safe rollback, outside the DB write lock) in background and batch generation, and pushes SSE `gate_result` events in streaming generation.
- 🩺 **Writing health check & plain-language tuning (`/project/:id/health-check`)**: turns the zero-token checks into plain red/yellow/green cards for non-technical authors (off-genre words, mixed scripts, missing cast, writing-bounds capacity, duplicated or un-injected setup), each non-green card carrying inspectable evidence (chapter, term or prompt block) and a one-click route to the exact fix, with engineering diagnostics folded into a collapsible technical-details section that does not affect the overall light; usable without any model configured; an optional deep rule-conflict check (contradictory rules, vague requirements; at most two AI calls including a parse retry). Authors describe what they want in everyday language and get up to four targeted changes (forbidden words / book-level exemptions / writing bounds / writing rules / style), previewed and edited before being saved atomically, followed by an automatic re-check; non-blocking prompts appear after setup, after importing an old book, every 5–10 chapters, and on repeated rewrites.
- 🔎 **Chapter analysis & constraint check (`/chapter-analysis`)**: upgraded hard-audit dimensions combining `cfl` scans, read-only world-rule `<hard_limits>` checks, and plot analysis.

### World Entities, Book Import & Story Memory
- 👥 **Characters & organizations**: unified character/organization management with evidence-grounded profile facts (provenance), incremental profile sync, persistent read-only survival-status badges & two-tier calibration, first-class character preferences, relationship tables & visual relationship graph.
- 📚 **Book deconstruction & foreshadowing**: import existing manuscripts for chapter-by-chapter analysis with controlled concurrent extraction (`BOOK_IMPORT_LLM_MAX_CONCURRENCY`, default 2, capped at 3), worldbuilding sync-watermark deduplication after untruncated full-book extraction, persisted failed steps that can be recovered and retried per project after restart, preview short-chapter deletion or merging into neighboring chapters, and an import health summary; when quality alerts exist the auto-redirect is paused and a manual "Go to Project" action is offered; track plot threads with unrecovered reminders and a foreshadowing timeline across the whole lifecycle.
- 🧠 **Story memory & semantic search**: per-project long-term memory backed by ChromaDB and local ONNX embeddings, with semantic search and data-consistency check/repair.

### Project Agent, Extensibility & Deployment
- 🧭 **Project Creative Advisor (Project Agent)**: conversational story editor & lore advisor for querying chapters, outlines, characters, worldbuilding, foreshadowing, and consistency, with manual confirmation cards for lightweight lore edits.
- 🛠️ **Local stdio MCP Server**: zero-daemon local `stdio` MCP Server (`python -m app.mcp_server`, see [docs/mcp-server.md](docs/mcp-server.md)) exposing project read/write tools to external AI coding clients.
- 🤖 **Multiple AI providers, i18n & lightweight deployment**: OpenAI, Gemini, Claude, and any OpenAI-compatible endpoint (protocol compatibility only; the model you configure still needs a >=900,000 token window); zh/en UI with `content_language` control; local, email, or LinuxDO OAuth login; project (including volumes) and character/organization card import/export; SQLite-only single-port (8008) deployment with `frontend/package.json` as the single version source (see [releasing guide](docs/releasing.md)).

## 📸 Project Preview

<details>
<summary>Multiple images ahead</summary>

| Login | Main interface | Project management |
|:--:|:--:|:--:|
| ![Login](images/1.png) | ![Main interface](images/2.png) | ![Project management](images/3.png) |
| ![Login (alt)](images/1-1.png) | ![Main interface (dark)](images/2-1.png) | ![Project management (alt)](images/3-1.png) |

</details>

## 💻 Hardware Requirements

| Setup | CPU | Memory | Storage | Network |
|------|------|------|------|------|
| Minimum (personal / development) | 2 cores | 2 GB RAM | 10 GB free | Stable internet for AI API calls |
| Recommended (small team / production) | 4 cores | 8 GB RAM | 20 GB SSD | Stable internet |
| High concurrency (80-150 users) | 8 cores | 16 GB RAM | 50 GB+ SSD | High bandwidth |

> **📌 Notes**
> - **Embedding model**: ONNX Runtime model (`model.onnx` + `tokenizer.json`), about 457 MB of disk space, loaded into memory at runtime.
> - No local GPU is required; the project depends on external AI APIs.

## 🚀 Quick Start

**Prerequisites**: Python 3.12 and Node.js (for the frontend), plus at least one AI service API key (OpenAI / Gemini / Claude / any OpenAI-compatible relay) for a model with a >=900,000 token context window. No external database is required: data lives in a local SQLite file.

### Clone and Configure

```bash
git clone https://github.com/andyhsu6/AIFictionForge.git && cd AIFictionForge
cp backend/.env.example .env          # then fill in the required config
```

Data is stored in `backend/data/mumuai_novel.db` (SQLite, created on first startup) — there is no database server to install and no migration step to run by hand.

Shortest path from here: `./aistoryforge.sh start` (backend on 8008, frontend dev server on 5173; also supports `status` / `stop` / `restart` / `verify`).

### Local Development / Building from Source

Prepare the ONNX embedding model first (about 457 MB, stored under `backend/embedding/onnx/paraphrase-multilingual-MiniLM-L12-v2/`). It is downloaded automatically from Hugging Face on first startup, or you can fetch `onnx/model.onnx` and `tokenizer.json` manually from <https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2> (and set `ONNX_EMBEDDING_OFFLINE=1` when running offline).

```bash
# Backend — run from the repository root, so that `.env` and the SQLite file resolve there
python3.12 -m venv backend/.venv && source backend/.venv/bin/activate   # Windows: backend\.venv\Scripts\activate
pip install -r backend/requirements.txt
PYTHONPATH=backend python -m uvicorn app.main:app --host localhost --port 8008 --reload

# Frontend
cd frontend
npm install
npm run dev    # development mode
npm run build  # production build (outputs to backend/static/)
```

If you leave `DATABASE_URL` unset the backend uses `backend/data/mumuai_novel.db`; set it only to point at another SQLite file (`sqlite+aiosqlite:///<path>`).

> **📌 Ports**: the frontend dev server runs on **5173** (Vite, proxying `/api` and `/generated-assets` to `http://localhost:8008`); the backend listens on **8008**. After `npm run build`, the built frontend is served by the backend as a single-port entry on **8008**.

## ⚙️ Configuration

Required in `.env` (`DATABASE_URL` is optional — see above, the built-in SQLite default is used when it is unset):

```bash
OPENAI_API_KEY=your_openai_key
OPENAI_BASE_URL=https://api.openai.com/v1
DEFAULT_AI_PROVIDER=openai
LOCAL_AUTH_ENABLED=true
LOCAL_AUTH_USERNAME=admin
LOCAL_AUTH_PASSWORD=your_password
# DEFAULT_MODEL is retired: the backend no longer reads it and there is no system
# default. Configure a >=900,000 token model per account in the app (Settings).
```

Any OpenAI-compatible relay works: point `OPENAI_BASE_URL` at the relay and set its key as `OPENAI_API_KEY`. See [`backend/.env.example`](backend/.env.example) for the full list, including the Xiaomi MiMo adapter.

Useful optional keys:

```bash
LINUXDO_CLIENT_ID=your_client_id             # LinuxDO OAuth
LINUXDO_CLIENT_SECRET=your_client_secret
LINUXDO_REDIRECT_URI=http://localhost:8008/api/auth/callback
LINUXDO_PROXY_URL=http://127.0.0.1:7890      # OAuth-only proxy
SESSION_COOKIE_SECURE=true                   # set false for plain-HTTP login cookies
# ONNX_EMBEDDING_OFFLINE=1                   # skip Hugging Face download when model is pre-staged
# ALLOW_PRIVATE_AI_ENDPOINTS=true            # local / private-network LLM
# ALLOWED_AI_HOSTS=127.0.0.1,localhost
```

> **📌 Notes**: keep `SESSION_COOKIE_SECURE=true` on HTTPS (set `false` on HTTP if the browser does not persist the login cookie). If only LinuxDO login is unreachable, set `LINUXDO_PROXY_URL` rather than a global `HTTP_PROXY` / `HTTPS_PROXY`; it does not affect AI, SMTP, or database calls. Local and private-network LLM endpoints (e.g. Ollama, llama.cpp) are blocked by default (SSRF protection); enable them with `ALLOW_PRIVATE_AI_ENDPOINTS=true` or allowlist the host in `ALLOWED_AI_HOSTS`. Link-local addresses stay blocked.

## 📁 Project Structure

```
AIFictionForge/
├── backend/                 # FastAPI service
│   ├── alembic/            # SQLite schema migrations
│   ├── app/                # api/, models/, services/, mcp_server/, middleware/
│   ├── embedding/onnx/     # Local ONNX embedding model files
│   ├── tests/              # Backend unit & integration test suite
│   └── requirements.txt
├── frontend/               # React + TypeScript app
│   ├── src/                # pages/, components/, services/, store/, locales/
│   └── package.json        # Single source of truth for app version
├── docs/                   # Contributor, i18n, model, and release guides
├── scripts/                # Version consistency checker and release scripts
├── aistoryforge.sh         # Local backend/frontend dev service manager
├── CHANGELOG.md
└── README.md
```

## 🛠️ Tech Stack

**Backend**: FastAPI • SQLite • SQLAlchemy • Alembic • ChromaDB • ONNX Runtime • `chinese-fiction-lexicons` (`cfl`) • OpenAI / Anthropic / OpenAI-compatible SDK

**Frontend**: React 18 • TypeScript • Ant Design • Zustand • i18next • Vite

## 📖 Usage Guide

1. **Sign in & configure model**: sign in with a local, email, or LinuxDO account, then add a >=900,000-token model in **Settings** (probed against your endpoint on save).
2. **Create or import a project**: use **Create with Wizard** to draft initial settings (with optional custom cover), or use **Book Deconstruction** to import and analyze an existing manuscript.
3. **Plan volumes, outlines & worldbuilding**: organize outlines and chapters into volumes (1-to-1 or 1-to-many), refine characters (survival status, preferences), organizations, relationships, and world rules (`<hard_limits>`).
4. **Configure writing style & lexicons**: extract a **Writing Style Profile v2** with literary anchors, and customize lexicons, ban rules, exemptions, and script-purity settings under **Lexicons** or project **Lexicon Config**.
5. **Generate, batch-write & read**: generate single chapters or run batch generation with target length and reasoning-budget controls, then review in the built-in chapter reader.
6. **Audit & iterate**: inspect **Chapter Analysis**, zero-token `cfl` scans, and `ChapterVerifyGate` L1 reports (ban hits, cliche density, cross-chapter repetitions), track foreshadowing, or collaborate via **Project Agent** and external MCP clients.

### API Documentation

- Swagger UI: `http://localhost:8008/docs`
- ReDoc: `http://localhost:8008/redoc`

## 📝 License

This project is licensed under the [GNU General Public License v3.0](LICENSE).

**What GPL v3 means:** free to use, modify, and distribute; usable for commercial purposes; modified and derivative versions must stay open source under GPL v3 and preserve the original author's copyright.

## 🙏 Acknowledgments

- Upstream project [xiamuceer-j/MuMuAINovel](https://github.com/xiamuceer-j/MuMuAINovel) and all its contributors
- [FastAPI](https://fastapi.tiangolo.com/) - Python web framework
- [React](https://react.dev/) - Frontend framework
- [Ant Design](https://ant.design/) - UI component library
- [SQLite](https://www.sqlite.org/) - Database

## 📚 More Docs

- [CONTRIBUTING.md](CONTRIBUTING.md) - how to contribute
- [docs/i18n.md](docs/i18n.md) - internationalization guide
- [docs/model-requirements.md](docs/model-requirements.md) - context-window measurement and blind spots
- [docs/releasing.md](docs/releasing.md) - single-source versioning and two-step manual release flow
