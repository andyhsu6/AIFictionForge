# AIFictionForge（灵创）📚✨

<div align="center">

**English | [中文](/README.zh-CN.md)**

**基于 AI 的智能小说创作助手**

[特性](#-特性) • [模型要求](#-模型要求) • [快速开始](#-快速开始) • [配置说明](#%EF%B8%8F-配置说明) • [项目结构](#-项目结构)

</div>

---

> 本项目 fork 自 [xiamuceer-j/MuMuAINovel](https://github.com/xiamuceer-j/MuMuAINovel)。
> 这是基于上游源码的本地化与去上游化衍生版本，不是独立原创项目。
> 感谢原作者与所有贡献者。代码遵循 GPL-3.0，详见 [LICENSE](LICENSE)。

---

> **⚠️ 破坏性变更**（`v1.5.5` 之后 / 自 `v1.6.0` 起）：**不再支持 PostgreSQL 与 Docker 部署。** 数据库只保留 SQLite，Docker / Docker Compose 部署路径已移除。原本用 PostgreSQL 或 Docker 部署的用户请停留在 `v1.5.5`，或先自行导出数据再升级；新安装请本地运行，或使用 8008 单端口构建。

---

## 🧠 模型要求

| 上下文窗口 | 状态 |
|---|---|
| >= 900,000 token | ✅ 支持 |
| 实测低于下限 | ❌ 保存时被拒，每一次要派发该模型的请求也会被拒 |
| 探测给不出结论 | ❌ 同样被拒：未确认一律视为不合格，直到你在设置里声明 `context_window_tokens >= 900,000` |

- 所有 AI 功能都要求底座模型的上下文窗口**至少 900,000 token**。低于这条下限的模型，保存时会被拒绝，每一次真正要派发该模型的请求也会被拒。
- **没有隐式兜底模型**，也没有「128K 模式」之类的分级降级。全新安装在**设置**里添加模型之前没有任何可用的 AI 模型，窗口会在那里针对你自己的端点实测。
- `DEFAULT_MODEL` 已废弃，后端不再读取。请在应用内按账户配置模型。
- 窗口的实测方式与探测仍然存在的盲区，见 [docs/model-requirements.md](docs/model-requirements.md)。

> **盲区一：会静默截断的网关能通过。** 不少兼容中转不会对超长请求报错，而是直接把内容截掉；这种端点会像「接受了探测规模」一样被记录为合格。tier 3（needle 实测）本轮未接线，所以没有任何手段能区分「端点接受了请求」和「模型真的读完了窗口」。如果输出质量明显差于标称窗口，请怀疑网关，而不是模型名。

> **盲区二：过期结论不会自动重测。** 结论按 (provider, base URL, model name) 三元组缓存，不会自动刷新——既不在 UTC 自然日重测，也不在派发时重测。只要你没改动三元组中的任一项、或没手动点「重新探测」，请求就会一直按过期结论放行，网关侧的降级也就一直看不见。

> **一个正确的结论也说明不了什么**：接受探测规模，不等于窗口被用得好。长篇的中程一致性仍取决于具体模型，换新模型前请先用自己的文本验收。

> **本页没有声称的事**：支持某种 API 协议不等于满足窗口要求——Tech Stack 里列的 SDK 只说明传输兼容。这也不代表任何情况下它都不会被绕过：静默截断的网关或过期结论，都可能放进一个实际更小的窗口，上面之所以要写出盲区，正是为此。

---

## ✨ 特性

- 🤖 **多 AI 服务商**：支持 OpenAI、Gemini、Claude 及任意 OpenAI 兼容端点（仅指协议兼容；所配置的模型仍需具备 >=900,000 token 上下文窗口）。
- 🧙 **项目创建向导**：AI 根据简短描述生成大纲、角色和世界观，支持书架自定义上传封面图。
- 🗂️ **长篇分卷管理**：按卷组织大纲与章节，生成时自动注入卷级剧情、时间跨度与边界约束，并在 RAG 检索中优先保留本卷记忆。
- 📖 **章节工作流**：创建、编辑、整章或局部重新生成、润色，支持目标字数、草稿断点、推理预算控制、章尾收束衔接、世界观 `<hard_limits>` 硬红线护栏（覆盖全章与局部重写/续写），以及结构化分场大纲兼容。
- 📚 **拆书**：导入既有文本并逐章分析，支持职业等级体系按需提取。
- 🧵 **伏笔追踪**：追踪剧情伏笔、提醒未回收线索，并提供伏笔时间线。
- 👥 **角色与组织**：角色和组织管理（含存活状态追踪与两级校准、「习惯与偏好」一等字段）、关系图谱，以及可自定义的职业等级体系（修仙境界、魔法等级等）。
- 🌐 **世界观设定**：构建完整的故事背景、世界观规则与硬红线约束。
- 🛡️ **词库与禁词规则管理**：内置零 Token 单章/全书扫描（`chinese-fiction-lexicons` 引擎），支持自定义词库与禁词规则、项目级豁免词与简繁纯度检查（严守零词条进生成 Prompt 红线）。
- 💡 **灵感模式**：生成创作灵感和方向。
- ✍️ **自定义写作风格**：定义并复用你自己的 AI 写作风格，支持高近因单点语感锚点、核心文风近因提醒与去 AI 味校验优化。
- 🧩 **提示词模板编辑**：在界面中可视化编辑提示词模板。
- 🧠 **故事记忆与一致性**：按项目维护长期故事记忆，并提供数据一致性检查与修复。
- 🛠️ **Skills 与 MCP 插件**：内置写作技能（扫描、分析、写作、去 AI 味）与 MCP 插件管理。
- 🧭 **计划执行器**：批准多步计划后由服务端连续执行。详见[计划执行器语义](docs/plan-runner-semantics.md)。
- 🔍 **记忆搜索**：按语义检索项目的故事记忆。
- 🌍 **国际化**：zh/en 界面，`content_language` 控制 AI 输出语言。
- 🔐 **登录**：本地账户或 LinuxDO OAuth（自动创建账号）。
- 📦 **导入 / 导出**：项目数据（含分卷信息），以及角色和组织卡片，支持跨项目共享。
- 💾 **部署与版本**：由后端以单端口 8008 提供构建产物，数据库仅支持 SQLite；以 `frontend/package.json` 作为唯一版本号真源（详见[发版指南](docs/releasing.md)）。

## 📸 项目预览

<details>
<summary>多图预警</summary>

| 登录 | 主界面 | 项目管理 |
|:--:|:--:|:--:|
| ![登录](images/1.png) | ![主界面](images/2.png) | ![项目管理](images/3.png) |
| ![登录（备选）](images/1-1.png) | ![主界面（暗色）](images/2-1.png) | ![项目管理（备选）](images/3-1.png) |

</details>

## 💻 硬件配置要求

| 场景 | CPU | 内存 | 存储 | 网络 |
|------|------|------|------|------|
| 最低配置（个人使用 / 开发） | 2 核 | 2 GB RAM | 10 GB 可用空间 | 稳定互联网连接（用于调用 AI API） |
| 推荐配置（小型团队 / 生产） | 4 核 | 8 GB RAM | 20 GB SSD | 稳定互联网连接 |
| 高并发配置（80-150 用户） | 8 核 | 16 GB RAM | 50 GB+ SSD | 高带宽连接 |

> **📌 说明**
> - **Embedding 模型**：ONNX Runtime 模型（`model.onnx` + `tokenizer.json`），约占 457 MB 磁盘空间，运行时加载到内存。
> - 不需要本地 GPU；本项目依赖外部 AI API。

## 🚀 快速开始

**前置要求**：Python 3.12 与 Node.js（前端），以及至少一个 AI 服务的 API Key（OpenAI / Gemini / Claude / 任意 OpenAI 兼容中转），且该模型需具备 >=900,000 token 上下文窗口。无需外部数据库：数据存放在本地 SQLite 文件中。

### 克隆与配置

```bash
git clone https://github.com/andyhsu6/AIFictionForge.git && cd AIFictionForge
cp backend/.env.example .env          # 然后填入必要配置
```

数据存放在 `backend/data/mumuai_novel.db`（SQLite，首次启动时自动创建）——无需安装数据库服务，也没有需要手动执行的迁移步骤。

从这一步开始最快的方式：`./aistoryforge.sh start`（后端 8008、前端开发服务器 5173；另有 `status` / `stop` / `restart` / `verify`）。

### 本地开发 / 从源码构建

先准备 ONNX embedding 模型（约 457 MB，放在 `backend/embedding/onnx/paraphrase-multilingual-MiniLM-L12-v2/`）。首次启动时会从 Hugging Face 自动下载，也可手动从 <https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2> 获取 `onnx/model.onnx` 与 `tokenizer.json`（离线环境可设 `ONNX_EMBEDDING_OFFLINE=1`）。

```bash
# 后端 —— 从仓库根目录启动，`.env` 与 SQLite 文件都在根目录解析
python3.12 -m venv backend/.venv && source backend/.venv/bin/activate   # Windows: backend\.venv\Scripts\activate
pip install -r backend/requirements.txt
PYTHONPATH=backend python -m uvicorn app.main:app --host localhost --port 8008 --reload

# 前端
cd frontend
npm install
npm run dev    # 开发模式
npm run build  # 生产构建（产物输出至 backend/static/）
```

不设置 `DATABASE_URL` 时，后端使用 `backend/data/mumuai_novel.db`；只有在需要指向另一个 SQLite 文件时才设置它（`sqlite+aiosqlite:///<路径>`）。

> **📌 端口说明**：前端开发服务器运行在 **5173**（Vite，代理 `/api` 与 `/generated-assets` 到 `http://localhost:8008`）；后端监听 **8008**。执行 `npm run build` 后，构建产物由后端以单端口 **8008** 入口提供访问。

## ⚙️ 配置说明

`.env` 必需项（`DATABASE_URL` 不是必填项——见上文，不设置时用内置 SQLite 默认值）：

```bash
OPENAI_API_KEY=your_openai_key
OPENAI_BASE_URL=https://api.openai.com/v1
DEFAULT_AI_PROVIDER=openai
LOCAL_AUTH_ENABLED=true
LOCAL_AUTH_USERNAME=admin
LOCAL_AUTH_PASSWORD=your_password
# DEFAULT_MODEL 已废弃：后端不再读取该变量，系统也不提供任何默认模型。
# 请在应用内按账户配置具备 >=900,000 token 窗口的模型（设置页）。
```

任何 OpenAI 兼容中转都可用：把 `OPENAI_BASE_URL` 指向中转地址，并把密钥填到 `OPENAI_API_KEY`。完整清单（含小米 MiMo 适配）见 [`backend/.env.example`](backend/.env.example)。

常用可选项：

```bash
LINUXDO_CLIENT_ID=your_client_id             # LinuxDO OAuth
LINUXDO_CLIENT_SECRET=your_client_secret
LINUXDO_REDIRECT_URI=http://localhost:8008/api/auth/callback
LINUXDO_PROXY_URL=http://127.0.0.1:7890      # 仅 OAuth 专用代理
SESSION_COOKIE_SECURE=true                   # HTTP 部署登录 Cookie 不保存时设为 false
# ONNX_EMBEDDING_OFFLINE=1                   # 预先放置模型后离线运行，跳过在线下载
# ALLOW_PRIVATE_AI_ENDPOINTS=true            # 本地 / 私有网络 LLM
# ALLOWED_AI_HOSTS=127.0.0.1,localhost
```

> **📌 说明**：HTTPS 部署保持 `SESSION_COOKIE_SECURE=true`（HTTP 部署下浏览器不保存登录 Cookie 时设为 `false`）。如果只有 LinuxDO 登录不可达，优先设置 `LINUXDO_PROXY_URL`，不要配置全局 `HTTP_PROXY` / `HTTPS_PROXY`；它不影响 AI、SMTP 和数据库调用。本地和私有网络 LLM 端点（如 Ollama、llama.cpp）默认被拒（SSRF 防护），可用 `ALLOW_PRIVATE_AI_ENDPOINTS=true` 开启，或把主机名加入 `ALLOWED_AI_HOSTS`；链路本地地址仍然会被拒绝。

## 📁 项目结构

```
AIFictionForge/
├── backend/                 # FastAPI 服务
│   ├── app/                # api/, models/, services/, skills/, middleware/
│   ├── embedding/onnx/     # 本地 ONNX Embedding 模型文件
│   └── requirements.txt
├── frontend/               # React + TypeScript 应用
│   ├── src/                # pages/, components/, services/, store/, locales/
│   └── package.json        # 应用版本号单一真源
├── docs/                   # 贡献、模型要求、计划执行器与发版指南
├── scripts/                # 版本一致性校验与发版脚本
├── aistoryforge.sh         # 本机前后端开发服务管理脚本
├── CHANGELOG.md
└── README.md
```

## 🛠️ 技术栈

**后端**：FastAPI • SQLite • SQLAlchemy • ChromaDB • ONNX Runtime • OpenAI / Anthropic / OpenAI 兼容 SDK

**前端**：React 18 • TypeScript • Ant Design • Zustand • Vite

## 📖 使用指南

1. **登录系统**：使用本地账户或 LinuxDO 账户。
2. **创建项目**：选择「使用向导创建」，让 AI 起草大纲、角色和世界观（支持书架上传自定义封面）。
3. **完善设定与分卷**：管理角色、组织、关系、职业等级、世界观与长篇分卷。
4. **生成与编辑章节**：生成、重新生成或润色章节，设置目标字数并定制写作风格。
5. **分析**：运行拆书、章节分析和一致性检查，追踪伏笔。
6. **扩展**：安装写作技能、接入 MCP 插件，或为代理执行器批准多步计划。

### API 文档

- Swagger UI：`http://localhost:8008/docs`
- ReDoc：`http://localhost:8008/redoc`

## 📝 许可证

本项目采用 [GNU General Public License v3.0](LICENSE)。

**GPL v3 意味着**：可自由使用、修改和分发；可用于商业目的；修改版本与衍生作品必须以 GPL v3 保持开源，并保留原作者版权。

## 🙏 致谢

- 上游项目 [xiamuceer-j/MuMuAINovel](https://github.com/xiamuceer-j/MuMuAINovel) 及所有贡献者
- [FastAPI](https://fastapi.tiangolo.com/) - Python Web 框架
- [React](https://react.dev/) - 前端框架
- [Ant Design](https://ant.design/) - UI 组件库
- [SQLite](https://www.sqlite.org/) - 数据库

## 📚 更多文档

- [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md) / [CONTRIBUTING.md](CONTRIBUTING.md) - 如何参与贡献
- [docs/i18n.md](docs/i18n.md) - 国际化指南
- [docs/model-requirements.md](docs/model-requirements.md) - 上下文窗口实测与盲区
- [docs/plan-runner-semantics.md](docs/plan-runner-semantics.md) - 计划执行器的并发、时序与中断
- [docs/releasing.md](docs/releasing.md) - 单一版本号真源与两段式人工发版流程
