"""FastAPI应用主入口"""
from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, FileResponse
from contextlib import asynccontextmanager
from pathlib import Path
import asyncio
import sys

from app.config import settings as config_settings
from app.core.errors import ApiError, envelope, register_exception_handlers
from app.core.health_status import count_active_tasks, get_http_proxy_mode
from app.core.static_mime import get_static_media_type, register_static_mime_types
from app.database import close_db, _session_stats
from app.logger import setup_logging, get_logger
from app.middleware import RequestIDMiddleware
from app.middleware.auth_middleware import AuthMiddleware

setup_logging(
    level=config_settings.log_level,
    log_to_file=config_settings.log_to_file,
    log_file_path=config_settings.log_file_path,
    max_bytes=config_settings.log_max_bytes,
    backup_count=config_settings.log_backup_count,
    message_max_chars=config_settings.log_message_max_chars,
)
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    # 配置自检：DATABASE_URL 不是 SQLite 时立刻拒绝启动。
    # 下面的表检查包在宽 except 里（旧部署没跑迁移也要能启动），若不在这里先验一次，
    # 配错方言会被降级成一条「不影响启动」的告警，然后每个请求 500。
    try:
        from app.database import get_engine

        await get_engine("system")
    except RuntimeError as exc:
        logger.error(f"数据库配置无效，拒绝启动: {exc}")
        raise

    # 安全保障：确保后台任务表存在（兼容未执行Alembic迁移的旧部署）
    try:
        await _sweep_interrupted_tasks()
        logger.info("后台任务表检查完成")
    except Exception as e:
        logger.warning(f"后台任务表检查失败（不影响启动）: {e}")

    from app.api.chapters import start_batch_live_patrol, stop_batch_live_patrol

    batch_patrol_task = start_batch_live_patrol()

    logger.info("应用启动完成")

    yield

    # issue #331：停止批量任务存活巡检
    await stop_batch_live_patrol(batch_patrol_task)

    # 清理HTTP客户端池
    from app.services.ai_service import cleanup_http_clients
    await cleanup_http_clients()
    
    # 关闭数据库连接
    await close_db()
    
    logger.info("应用已关闭")


async def _sweep_interrupted_tasks(engine=None) -> int:
    """启动期把上一进程遗留的运行中/待跑任务及创作助手步骤统一判失败。

    返回被标记为 failed 的 BackgroundTask 行数（供日志与测试断言）。
    """
    from app.database import get_engine
    from app.models.analysis_task import AnalysisTask
    from app.models.background_task import BackgroundTask
    from app.models.batch_generation_task import BatchGenerationTask
    from app.models.project_agent import (
        AgentExecutionStep,
        AgentToolCall,
        _naive_utc_now,
    )
    from app.models.project_prompt_overlay import ProjectPromptOverlay
    from sqlalchemy import text
    from sqlalchemy import update as sql_update

    if engine is None:
        engine = await get_engine("system")
    # naive UTC：三张表的 created_at 都是 server_default=func.now()(UTC)，收尾戳必须同基准。
    interrupted_at = _naive_utc_now()
    async with engine.begin() as conn:
        # 仅创建 background_tasks 表（如果不存在），不影响其他表
        await conn.run_sync(
            lambda sync_conn: BackgroundTask.__table__.create(sync_conn, checkfirst=True)
        )
        # 补齐 i18n 结构化状态列（无迁移框架，旧库 ALTER ADD COLUMN，存量行保持 NULL）
        existing_cols = {
            row[1] for row in await conn.execute(text("PRAGMA table_info(background_tasks)"))
        }
        for col, decl in (("status_code", "VARCHAR(100)"), ("status_params", "JSON")):
            if col not in existing_cols:
                await conn.execute(text(f"ALTER TABLE background_tasks ADD COLUMN {col} {decl}"))
                logger.info(f"background_tasks 表已补列: {col}")

        # Phase 3：项目级增量规则块表（新表幂等创建）与 prompt_templates 基座哈希列
        # （旧库无迁移框架时 ALTER ADD COLUMN，存量行保持 NULL）
        await conn.run_sync(
            lambda sync_conn: ProjectPromptOverlay.__table__.create(
                sync_conn, checkfirst=True
            )
        )
        prompt_template_cols = {
            row[1]
            for row in await conn.execute(text("PRAGMA table_info(prompt_templates)"))
        }
        if prompt_template_cols and "base_content_hash" not in prompt_template_cols:
            await conn.execute(
                text("ALTER TABLE prompt_templates ADD COLUMN base_content_hash VARCHAR(32)")
            )
            logger.info("prompt_templates 表已补列: base_content_hash")

        swept_bg = await conn.execute(
            sql_update(BackgroundTask)
            .where(BackgroundTask.status.in_(["pending", "running"]))
            .values(
                status="failed",
                error_message="服务重启，后台任务已中断",
                status_message="服务重启，任务已中断，请重新发起",
                completed_at=interrupted_at,
                updated_at=interrupted_at,
            )
        )
        await conn.execute(
            sql_update(BatchGenerationTask)
            .where(BatchGenerationTask.status.in_(["pending", "running"]))
            .values(
                status="failed",
                error_message="服务重启，批量生成任务已中断",
                completed_at=interrupted_at,
            )
        )
        await conn.execute(
            sql_update(AnalysisTask)
            .where(AnalysisTask.status.in_(["pending", "running"]))
            .values(
                status="failed",
                error_message="服务重启，章节分析任务已中断",
                progress=0,
                completed_at=interrupted_at,
            )
        )
        # issue #257：清扫上一进程遗留的全部 running 创作助手步骤，避免界面打开会话时无限转圈。
        stale_turn_steps = await conn.execute(
            sql_update(AgentExecutionStep)
            .where(AgentExecutionStep.status == "running")
            .values(
                status="failed",
                content="本次执行已中断（服务重启），请重新发起。",
                updated_at=interrupted_at,
            )
        )
        if stale_turn_steps.rowcount:
            logger.info(
                f"启动期中断创作助手步骤: {stale_turn_steps.rowcount} 条 running 步骤已标记为 failed"
            )
        await conn.execute(
            sql_update(AgentToolCall)
            .where(AgentToolCall.status == "executing")
            .values(
                status="failed",
                error_message="服务重启，工具调用已中断",
                executed_at=interrupted_at,
            )
        )
    return int(swept_bg.rowcount or 0)


# 静态资源的 MIME 类型显式注册（issue #367）：必须在任何 StaticFiles/FileResponse
# 之前生效，避免 Windows 注册表把 .js/.mjs 当成 text/plain 导致 ESM 前端白屏。
register_static_mime_types()

app = FastAPI(
    title=config_settings.app_name,
    version=config_settings.app_version,
    description="AI写小说工具 - 智能小说创作助手",
    lifespan=lifespan
)

register_exception_handlers(app)

app.add_middleware(RequestIDMiddleware)
app.add_middleware(AuthMiddleware)

if config_settings.debug:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _git_info() -> dict:
    """服务代码身份（分支+commit），供验收前核对端口上跑的是哪个 checkout。"""
    import subprocess
    try:
        root = Path(__file__).resolve().parents[1]
        branch = subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, text=True, timeout=5).stdout.strip()
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, timeout=5).stdout.strip()
        return {"branch": branch or "unknown", "commit": commit or "unknown"}
    except Exception:
        return {"branch": "unknown", "commit": "unknown"}


GIT_INFO = _git_info()


def _health_engine():
    """测试注入点：返回 None 表示按生产路径自取 system 引擎。"""
    return None


@app.get("/health")
async def health_check():
    """健康检查"""
    # 计数必须有界：本端点被 aistoryforge.sh 以 curl -m 2 轮询，慢库不能拖住就绪判断。
    async def _bounded_count(label: str, coro):
        try:
            return await asyncio.wait_for(coro, timeout=1.0)
        except Exception as e:  # noqa: BLE001 —— 超时/查询失败一律降级为 None
            logger.warning(f"/health 统计{label}失败（忽略）: {e}")
            return None

    active_tasks = await _bounded_count("活跃任务", count_active_tasks(engine=_health_engine()))
    http_proxy_mode = get_http_proxy_mode()
    return {
        "status": "ok",
        "branch": GIT_INFO["branch"],
        "commit": GIT_INFO["commit"],
        "active_tasks": active_tasks,
        "http_proxy_mode": http_proxy_mode,
    }


@app.get("/health/db-sessions")
async def db_session_stats(request: Request):
    """
    数据库会话统计（监控连接泄漏）
    
    返回：
    - created: 总创建会话数
    - closed: 总关闭会话数
    - active: 当前活跃会话数（应该接近0）
    - errors: 错误次数
    - generator_exits: SSE断开次数
    - last_check: 最后检查时间
    """
    if not getattr(request.state, "is_admin", False):
        raise ApiError(code="auth.admin_required")
    return {
        "status": "ok",
        "session_stats": _session_stats,
        "warning": "活跃会话数过多" if _session_stats["active"] > 10 else None
    }


from app.api import (
    projects, outlines, outline_transfer, characters, chapters,
    wizard_stream, relationships, organizations,
    auth, users, settings, writing_styles, memories,
    admin, prompt_templates,
    changelog, foreshadows, book_import,
    project_covers, project_agent, tasks, style_consistency,
    volumes, lexicons, lexicon_rules, project_lexicons,
    project_prompt_overlays, prompt_inspector, health_check,
)

app.include_router(auth.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(settings.router, prefix="/api")
app.include_router(admin.router, prefix="/api")

app.include_router(projects.router, prefix="/api")
app.include_router(project_covers.router, prefix="/api")
app.include_router(project_agent.router, prefix="/api")
app.include_router(wizard_stream.router, prefix="/api")
app.include_router(outlines.router, prefix="/api")
app.include_router(volumes.router, prefix="/api")  # 分卷（Volume）管理
app.include_router(outline_transfer.router, prefix="/api")
app.include_router(characters.router, prefix="/api")
app.include_router(chapters.router, prefix="/api")
app.include_router(relationships.router, prefix="/api")
app.include_router(organizations.router, prefix="/api")
app.include_router(writing_styles.router, prefix="/api")
app.include_router(style_consistency.router, prefix="/api")  # 文笔画像一致性自检（issue #254 P2）
app.include_router(memories.router)  # 记忆管理API (已包含/api前缀)
app.include_router(foreshadows.router)  # 伏笔管理API (已包含/api前缀)
app.include_router(prompt_templates.router, prefix="/api")  # 提示词模板管理API
app.include_router(changelog.router, prefix="/api")  # 更新日志API
app.include_router(book_import.router, prefix="/api")  # 拆书导入API
app.include_router(tasks.router, prefix="/api")  # 后台任务API
app.include_router(lexicons.router, prefix="/api")  # 词库管理API
app.include_router(lexicon_rules.router, prefix="/api")  # 禁词规则管理API
app.include_router(project_lexicons.router, prefix="/api")  # 项目词库配置与体检API
app.include_router(project_prompt_overlays.router, prefix="/api")  # 项目级提示词增量规则API
app.include_router(prompt_inspector.router, prefix="/api")  # 实发 Prompt 透视台（Phase 4）
app.include_router(health_check.router, prefix="/api")  # 写作体检与白话调教

if getattr(sys, "frozen", False):
    static_dir = Path(sys._MEIPASS) / "backend" / "static"
    generated_assets_root_dir = Path(sys.executable).parent / "storage"
else:
    static_dir = Path(__file__).parent.parent / "static"
    generated_assets_root_dir = Path(__file__).parent.parent / "storage"
generated_covers_dir = generated_assets_root_dir / "generated_covers"
generated_covers_dir.mkdir(parents=True, exist_ok=True)
if static_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(static_dir / "assets")), name="assets")
    app.mount("/generated-assets/covers", StaticFiles(directory=str(generated_covers_dir)), name="generated-covers")
    
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """服务单页应用，所有非API路径返回index.html"""
        if full_path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content=envelope("API路径不存在", "not_found.api_route")
            )
        
        file_path = static_dir / full_path
        try:
            resolved_file = file_path.resolve()
            resolved_static = static_dir.resolve()
            resolved_file.relative_to(resolved_static)
        except ValueError:
            return JSONResponse(
                status_code=404,
                content=envelope("页面不存在", "not_found.frontend_route")
            )

        if resolved_file.is_file():
            return FileResponse(
                resolved_file,
                media_type=get_static_media_type(resolved_file),
            )

        index_file = static_dir / "index.html"
        if index_file.exists():
            return FileResponse(
                index_file,
                media_type=get_static_media_type(index_file),
            )
        
        return JSONResponse(
            status_code=404,
            content=envelope("页面不存在", "not_found.frontend_route")
        )
else:
    logger.warning("静态文件目录不存在，请先构建前端: cd frontend && npm run build")
    
    @app.get("/")
    async def root():
        return {
            "message": "欢迎使用AIFictionForge",
            "version": config_settings.app_version,
            "docs": "/docs",
            "notice": "请先构建前端: cd frontend && npm run build"
        }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=config_settings.app_host,
        port=config_settings.app_port,
        reload=config_settings.debug
    )
