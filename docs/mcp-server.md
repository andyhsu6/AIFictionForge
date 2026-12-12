# AIFictionForge 本地 MCP Server 使用指南

AIFictionForge 提供零常驻后台的本地 `stdio` MCP Server（`python -m app.mcp_server`），让外部智能体客户端（如 Claude Code、Cursor、Antigravity、OpenCode 等）直接调用项目域读写工具，与本地 8008 Web 服务通过 SQLite WAL 并发协同。

## 快速接入（`mcpServers` 配置）

在你的 MCP 客户端配置文件中添加如下条目（将 `<AIFICTIONFORGE_ROOT>` 替换为本仓库实际路径）：

```json
{
  "mcpServers": {
    "aifictionforge": {
      "command": "<AIFICTIONFORGE_ROOT>/backend/.venv/bin/python",
      "args": ["-m", "app.mcp_server"],
      "env": {
        "PYTHONPATH": "<AIFICTIONFORGE_ROOT>/backend",
        "ONNX_EMBEDDING_OFFLINE": "1"
      }
    }
  }
}
```

- 默认数据库路径为 `<AIFICTIONFORGE_ROOT>/backend/data/mumuai_novel.db`（按包位置自动推导，不依赖启动时的当前工作目录或 `.env`）。
- 建议显式设置 `ONNX_EMBEDDING_OFFLINE=1` 以避免在离线环境下触发远程模型探测。

## CLI 参数与环境变量

CLI 参数优先级高于环境变量，环境变量优先级高于默认值：

| CLI 参数 | 环境变量 | 说明 | 默认值 |
| --- | --- | --- | --- |
| `--database-url` | `DATABASE_URL` | SQLite 异步连接串（`sqlite+aiosqlite:///...`） | `sqlite+aiosqlite:///<AIFICTIONFORGE_ROOT>/backend/data/mumuai_novel.db` |
| `--user-id` | `AIFICTIONFORGE_MCP_USER_ID` | 显式指定活动用户 `user_id`（优先于 `username`） | 空（单活动用户时自动绑定） |
| `--username` | `AIFICTIONFORGE_MCP_USERNAME` | 显式指定活动用户 `username` | 空（单活动用户时自动绑定） |
| `--project-id` | `AIFICTIONFORGE_MCP_PROJECT_ID` | 可选默认项目 ID；配置后调用项目工具可省略 `project_id` | 空（调用时必传 `project_id`） |
| `--read-only` | `AIFICTIONFORGE_MCP_READ_ONLY` | 只读模式（`1`/`true`/`yes`/`on`）；仅暴露 31 个只读工具并在运行期拦截写入 | `false` |

## 安全用法配方

### 1. 只读审校模式（推荐用于长文分析、伏笔排查、一致性检查）

```json
{
  "mcpServers": {
    "aifictionforge-readonly": {
      "command": "<AIFICTIONFORGE_ROOT>/backend/.venv/bin/python",
      "args": ["-m", "app.mcp_server", "--read-only"],
      "env": {
        "PYTHONPATH": "<AIFICTIONFORGE_ROOT>/backend",
        "AIFICTIONFORGE_MCP_READ_ONLY": "1",
        "ONNX_EMBEDDING_OFFLINE": "1"
      }
    }
  }
}
```

### 2. 写前预览（`dry_run=true`）

所有写工具均支持可选布尔参数 `dry_run`：
- 传入 `"dry_run": true` 时，服务端仅执行 `preview()` 并返回 `{"dry_run": true, "preview": {...}}`，不会提交数据库事务。
- 确认差异无误后，再以 `"dry_run": false`（或省略 `dry_run`）提交真实修改。
- 写工具调用前建议先用 `list_projects` 获取目标 `project_id`。

### 3. 多用户数据库配置

如果本地 SQLite 中存在 2 个及以上启用用户（`trust_level != -1`），MCP Server 会拒绝猜测身份并列出可用 `username`。请在配置中显式指定 `AIFICTIONFORGE_MCP_USERNAME`（或 `--username` / `--user-id`）：

```json
{
  "env": {
    "PYTHONPATH": "<AIFICTIONFORGE_ROOT>/backend",
    "AIFICTIONFORGE_MCP_USERNAME": "your_username"
  }
}
```

## 工具边界与注意事项

- **工具总数**：完整本地模式暴露 **47 个工具**（`list_projects` + `mcp_local` 目录中的 46 个项目工具）；`--read-only` 模式暴露 **31 个只读工具**。
- **刻意不开放的工具**：`start_project_task`（依赖 Web 进程内 LLM 编排与后台协程）与 `manage_project_cover`（依赖 Web 文件路由/静态存储）不在本地 MCP 目录中暴露。
- **`manage_background_task` 取消语义**：在 MCP 中取消后台任务采用数据库状态协作式取消，实际任务进程由 8008 Web 服务轮询感知并中止。
- **`get_project_export_links`**：返回的导出链接需要浏览器中有效的 8008 Web 登录会话才能下载。
- **并发与事务**：每次工具调用使用独立短事务并启用 SQLite WAL（`busy_timeout=30000`），可与 8008 Web 服务同时运行；如在 Web 端禁用某用户（`trust_level = -1`），下一次 MCP 工具调用会立即生效并拒绝访问。

## 常见问题排查

- **提示“数据库中没有可用用户”**：请先启动本地 Web 应用并完成一次账号初始化/登录，再调用 MCP 工具。
- **提示“检测到多个可用用户，拒绝猜测身份”**：按错误信息中的用户名列表，在 `env` 中配置 `AIFICTIONFORGE_MCP_USERNAME`。
- **提示“缺少 project_id”**：先调用 `list_projects` 获取项目 ID，或在启动配置中设置 `AIFICTIONFORGE_MCP_PROJECT_ID`。
- **客户端报 JSON-RPC 解析错误**：确认直接通过 `<AIFICTIONFORGE_ROOT>/backend/.venv/bin/python -m app.mcp_server` 启动，勿在包装脚本中向 `stdout` 输出欢迎语或日志。
