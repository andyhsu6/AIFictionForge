# AIFictionForge（灵创）📚✨

<div align="center">

**[English](/README.md) | 中文**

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

### 创作规划与长篇分卷架构
- 🧙 **项目创建向导与书架**：AI 根据简短描述一键生成大纲、角色与世界观，书架支持自定义上传封面图与创作进度展示。
- 🗂️ **大纲与长篇分卷（Volume）管理**：支持 **1-1 / 1-N** 双大纲模式与结构化分场大纲兼容；支持按卷组织大纲与章节（提供分卷视图），生成时自动注入卷级剧情弧、时间跨度与边界约束，在 RAG 检索中优先保留本卷记忆，并支持大纲导入/导出。
- 🌐 **世界观设定与硬红线约束**：维护世界背景与证据溯源的原子化世界事实，自动提取世界观规则 `<hard_limits>` 护栏并注入全章生成、续写与局部重写链路。

### 章节生成、文风与批量工作流
- 📖 **单章精写、批量生成与阅读器**：支持流式生成、后台生成与稳健的批量自动生成（写锁隔离、心跳看门狗、单章分析失败独立重试与前置门禁提示）；支持整章/局部重新生成与润色、能力驱动输出预算、草稿断点、推理预算控制、章尾收束衔接、已有专名清单与单章新名预算，并内置独立章节阅读器。
- ✍️ **文笔画像 v2 与去 AI 味链路**：基于全书量化统计自动提取文笔画像，识别作者高频语感词与稀有 AI 异物，提供高近因单点原文语感锚点、写作规格尾块提醒与生成后文笔一致性自检。
- 🧩 **自定义风格与提示词工坊**：支持管理可复用的自定义写作风格；提示词模板按「核心创作 / 系统契约」双区展示，提供基座漂移对比、变量校验与渲染预览，并支持按项目添加增量规则块。新增零 Token **实发 Prompt 透视台**：复用真实组装链展示精确的 system/user prompt、按来源分块占比，并对空块、超预算单块、跨块重复与来源未注入给出告警。

### 零 Token 质检、词库与确定性门禁
- 🛡️ **词库与禁词规则全栈子系统（`/lexicons` 与项目级 `/lexicon-config`）**：基于 `chinese-fiction-lexicons`（`cfl`）零 Token 引擎，支持内置与写时复制自定义词库、DAG 禁词规则、项目级覆盖与豁免词、在线试测扫描、单章/全书批量扫描与简繁纯度检查（严守「零词条进生成 Prompt」红线）。
- 🚦 **确定性门禁与局部外科自愈（`ChapterVerifyGate` L1/L2）**：零 Token、毫秒级 L1 门禁，整合项目级 `cfl` 词库/简繁扫描、通用 AI 套话与结构标记双阈值检测（含破折号独立阈值校准与原作者高频语感词自动豁免）及中英文跨章 N-gram 复读检测（自动豁免角色、别名、组织与地点专名），并支持可选 L2 轻量剧情契约核对（`enable_contract_l2`，默认关闭）；在后台与批量生成中于写锁外执行落库前自然段级局部外科自愈（硬上限 1 轮 + 5ms L1 复验 + 安全回退），在单章流式生成中推送 SSE `gate_result` 事件。
- 🩺 **写作体检与大白话调教（`/project/:id/health-check`）**：面向非技术作者把零 Token 体检聚合成红/黄/绿灯白话卡片（题材违和词、简繁混用、出场人物漏配、写作禁区容量、提示词内重复与未注入设定），每条非绿灯卡片都带可核对的章节 / 词条 / 提示词块证据，并可一键跳到对应修改位置；工程诊断折叠进「技术详情」区、不参与总览灯色，未配置模型也可用；可选手动触发深度冲突体检（规则互相打架、要求过于笼统，最多 2 次 AI 调用含解析重试）。作者可用日常语言提意见，单轮拆成最多 4 条定向变更（禁词 / 本书放行 / 写作禁区 / 写作规范 / 文风），在确认卡勾选与微调后原子落库并自动复查；开书、导入旧书、每写 5–10 章与连续重写四个节点提供非阻塞提醒。
- 🔎 **章节审校与约束体检（`/chapter-analysis`）**：硬审维度升级，整合 `cfl` 词库扫描、世界规则 `<hard_limits>` 独立只读体检与剧情分析。

### 设定体系、拆书与故事记忆
- 👥 **角色与组织**：角色与组织统一管理，支持证据溯源档案事实（provenance）与增量档案同步、存活状态常驻只读徽章与两级校准闭环、「习惯与偏好（preferences）」一等字段、人物关系表与可视化关系图谱。
- 📚 **拆书导入与伏笔追踪**：导入既有书稿逐章分析拆解，支持受控并发抽取（`BOOK_IMPORT_LLM_MAX_CONCURRENCY`，默认 2、上限 3）、世界观全书无截断抽取后的同步水位去重、失败步骤持久化与重启后按项目恢复重试；预览阶段可对残章执行删除或合并到上下章并实时查看拆书健康度摘要，存在质量告警时取消自动跳转并提供手动前往项目入口；全周期追踪伏笔、提醒未回收线索并提供伏笔时间线。
- 🧠 **长期故事记忆与语义检索**：基于 ChromaDB 与本地 ONNX Embedding 维护项目长期记忆，提供语义检索及数据一致性检查与修复。

### 智能代理、扩展与轻量化部署
- 🧭 **随身责编（项目 AI 助手）**：面向小说作者的对话式创作顾问，支持检索全书设定、人物、大纲、伏笔与章节一致性，并通过可视化预览确认卡安全执行轻量设定微调。
- 🛠️ **本地 stdio MCP Server**：提供零常驻后台的本地 `stdio` MCP Server（`python -m app.mcp_server`，详见 [docs/mcp-server.md](docs/mcp-server.md)），向外部 AI 编程客户端开放项目读写工具。
- 🤖 **多 AI 服务商、国际化与部署**：支持 OpenAI、Gemini、Claude 及任意 OpenAI 兼容端点（仅指协议兼容；所配置的模型仍需具备 >=900,000 token 上下文窗口）；中英双语 UI 与 `content_language` 生成语言控制；支持本地、邮箱或 LinuxDO OAuth 登录；支持项目（含分卷）及角色/组织卡片导入导出；SQLite 唯一数据库 + 后端 8008 单端口服务 + `frontend/package.json` 单一版本真源（详见[发版指南](docs/releasing.md)）。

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
│   ├── alembic/            # SQLite 数据库迁移脚本
│   ├── app/                # api/, models/, services/, mcp_server/, middleware/
│   ├── embedding/onnx/     # 本地 ONNX Embedding 模型文件
│   ├── tests/              # 后端单元与集成测试套件
│   └── requirements.txt
├── frontend/               # React + TypeScript 应用
│   ├── src/                # pages/, components/, services/, store/, locales/
│   └── package.json        # 应用版本号单一真源
├── docs/                   # 贡献、国际化、模型要求与发版指南
├── scripts/                # 版本一致性校验与发版脚本
├── aistoryforge.sh         # 本机前后端开发服务管理脚本
├── CHANGELOG.md
└── README.md
```

## 🛠️ 技术栈

**后端**：FastAPI • SQLite • SQLAlchemy • Alembic • ChromaDB • ONNX Runtime • `chinese-fiction-lexicons`（`cfl`）• OpenAI / Anthropic / OpenAI 兼容 SDK

**前端**：React 18 • TypeScript • Ant Design • Zustand • i18next • Vite

## 📖 使用指南

1. **登录并配置模型**：使用本地、邮箱或 LinuxDO 账户登录，在**设置**中配置具备 >=900,000 token 上下文窗口的模型（保存时自动针对端点实测）。
2. **创建或拆书导入项目**：使用「向导创建」生成初始设定（支持上传自定义封面），或通过「拆书导入」逐章分析既有书稿。
3. **规划分卷、大纲与世界观**：按分卷组织大纲与章节（支持 1-1 / 1-N 模式），完善角色（含存活状态与习惯偏好）、组织、关系与世界观规则（`<hard_limits>`）。
4. **配置文笔风格与词库规则**：提取**文笔画像 v2** 与原文语感锚点，并在**词库管理**或项目**词库配置**中定制禁词规则、豁免词与简繁纯度检查。
5. **单章精写、批量生成与阅读**：按目标字数与推理预算执行单章生成或批量自动生成，并在内置章节阅读器中审阅成稿。
6. **质检审校与协同迭代**：查看**章节分析**、零 Token `cfl` 扫描与 `ChapterVerifyGate` L1 门禁报告（硬禁词、套话密度、跨章复读），追踪伏笔，或借助**项目 AI 助手**与外部 MCP 客户端协作演进。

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
- [docs/releasing.md](docs/releasing.md) - 单一版本号真源与两段式人工发版流程
