"""Server-Sent Events (SSE) 响应工具类"""
import json
import asyncio
from enum import Enum
from typing import AsyncGenerator, Dict, Any, Optional, Callable
from dataclasses import dataclass
from fastapi.responses import StreamingResponse
from app.logger import get_logger, summarize_log_value

logger = get_logger(__name__)


class ProgressStage(Enum):
    """标准化进度阶段枚举"""
    # 初始化阶段 (0-5%)
    INIT = "init"
    # 加载数据阶段 (5-15%)
    LOADING = "loading"
    # 准备提示词阶段 (15-20%)
    PREPARING = "preparing"
    # AI生成阶段 (20-85%)
    GENERATING = "generating"
    # 解析数据阶段 (85-92%)
    PARSING = "parsing"
    # 保存数据阶段 (92-98%)
    SAVING = "saving"
    # 完成阶段 (100%)
    COMPLETE = "complete"


@dataclass
class StageConfig:
    """阶段配置"""
    start: int  # 起始进度
    end: int    # 结束进度
    default_message: str  # 默认消息


# 标准进度阶段配置
STAGE_CONFIGS: Dict[ProgressStage, StageConfig] = {
    ProgressStage.INIT: StageConfig(0, 5, "开始处理..."),
    ProgressStage.LOADING: StageConfig(5, 15, "加载数据中..."),
    ProgressStage.PREPARING: StageConfig(15, 20, "准备AI提示词..."),
    ProgressStage.GENERATING: StageConfig(20, 85, "AI生成中..."),
    ProgressStage.PARSING: StageConfig(85, 92, "解析数据..."),
    ProgressStage.SAVING: StageConfig(92, 98, "保存到数据库..."),
    ProgressStage.COMPLETE: StageConfig(100, 100, "完成!"),
}


class WizardProgressTracker:
    """
    向导进度追踪器 - 标准化管理SSE进度推送
    
    使用示例:
        tracker = WizardProgressTracker("世界观")
        yield await tracker.start()
        yield await tracker.loading("加载项目信息")
        yield await tracker.preparing()
        async for chunk in ai_stream:
            yield await tracker.generating_chunk(chunk, len(accumulated))
        yield await tracker.parsing()
        yield await tracker.saving("保存世界观数据")
        yield await tracker.complete()
    """
    
    def __init__(self, task_name: str = "任务"):
        """
        初始化进度追踪器
        
        Args:
            task_name: 任务名称，用于消息前缀
        """
        self.task_name = task_name
        self.current_stage = ProgressStage.INIT
        self.current_progress = 0
        self._last_generating_progress = 20  # 生成阶段的最后进度值
    
    def _get_stage_progress(
        self,
        stage: ProgressStage,
        sub_progress: float = 0.0
    ) -> int:
        """
        计算阶段内的进度值
        
        Args:
            stage: 当前阶段
            sub_progress: 阶段内子进度 (0.0-1.0)
        
        Returns:
            总进度值 (0-100)
        """
        config = STAGE_CONFIGS[stage]
        if sub_progress <= 0:
            return config.start
        if sub_progress >= 1:
            return config.end
        return config.start + int((config.end - config.start) * sub_progress)
    
    async def start(self, message: str = None, code: Optional[str] = None, params: Optional[Dict[str, Any]] = None) -> str:
        """开始阶段。

        code 缺省且未传自定义 message 时，自动走 `progress.wizard.start`
        （stage 作为参数，中文只在 zh 模板里插入）。
        """
        self.current_stage = ProgressStage.INIT
        self.current_progress = 0
        msg = message or f"开始生成{self.task_name}..."
        if code is None and message is None:
            code, params = "progress.wizard.start", {"stage": self.task_name}
        return await SSEResponse.send_progress(
            msg, 0, "processing", code=code, params=params, raw=msg if code else None
        )
    
    async def loading(self, message: str = None, sub_progress: float = 0.5, code: Optional[str] = None, params: Optional[Dict[str, Any]] = None) -> str:
        """加载数据阶段"""
        self.current_stage = ProgressStage.LOADING
        progress = self._get_stage_progress(ProgressStage.LOADING, sub_progress)
        self.current_progress = progress
        msg = message or STAGE_CONFIGS[ProgressStage.LOADING].default_message
        return await SSEResponse.send_progress(
            msg, progress, "processing", code=code, params=params, raw=msg if code else None
        )
    
    async def preparing(self, message: str = None, code: Optional[str] = None, params: Optional[Dict[str, Any]] = None) -> str:
        """准备提示词阶段"""
        self.current_stage = ProgressStage.PREPARING
        progress = self._get_stage_progress(ProgressStage.PREPARING, 0.5)
        self.current_progress = progress
        msg = message or STAGE_CONFIGS[ProgressStage.PREPARING].default_message
        return await SSEResponse.send_progress(
            msg, progress, "processing", code=code, params=params, raw=msg if code else None
        )
    
    async def generating(
        self,
        current_chars: int = 0,
        estimated_total: int = 5000,
        message: str = None,
        retry_count: int = 0,
        max_retries: int = 3,
        code: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        AI生成阶段进度更新
        
        code 缺省且未传自定义 message 时，自动走 `progress.wizard.generating`
        （stage/current_chars 作为参数）。
        """
        self.current_stage = ProgressStage.GENERATING
        
        # 计算生成进度 (0.0-1.0)
        sub_progress = min(current_chars / max(estimated_total, 1), 1.0)
        progress = self._get_stage_progress(ProgressStage.GENERATING, sub_progress)
        
        # 确保进度单调递增
        if progress < self._last_generating_progress:
            progress = self._last_generating_progress
        else:
            self._last_generating_progress = progress
        
        self.current_progress = progress
        
        # 构建消息
        retry_suffix = f" (重试 {retry_count}/{max_retries})" if retry_count > 0 else ""
        if message:
            msg = f"{message}{retry_suffix}"
        else:
            msg = f"生成{self.task_name}中... ({current_chars}字符){retry_suffix}"
        
        if code is None and message is None:
            code, params = "progress.wizard.generating", {"stage": self.task_name, "current_chars": current_chars}
        if code is not None:
            # 重试后缀只进 zh 模板（en 模板不含该参数），保证 zh 渲染逐字节不变
            params = {**(params or {}), "retry_suffix": retry_suffix}
        
        return await SSEResponse.send_progress(
            msg, progress, "processing", code=code, params=params, raw=msg if code else None
        )
    
    async def generating_chunk(self, chunk: str) -> str:
        """发送生成的内容块"""
        return await SSEResponse.send_chunk(chunk)
    
    async def parsing(self, message: str = None, sub_progress: float = 0.5, code: Optional[str] = None, params: Optional[Dict[str, Any]] = None) -> str:
        """解析数据阶段"""
        self.current_stage = ProgressStage.PARSING
        progress = self._get_stage_progress(ProgressStage.PARSING, sub_progress)
        self.current_progress = progress
        msg = message or f"解析{self.task_name}数据..."
        return await SSEResponse.send_progress(
            msg, progress, "processing", code=code, params=params, raw=msg if code else None
        )
    
    async def saving(self, message: str = None, sub_progress: float = 0.5, code: Optional[str] = None, params: Optional[Dict[str, Any]] = None) -> str:
        """保存数据阶段"""
        self.current_stage = ProgressStage.SAVING
        progress = self._get_stage_progress(ProgressStage.SAVING, sub_progress)
        self.current_progress = progress
        msg = message or f"保存{self.task_name}到数据库..."
        return await SSEResponse.send_progress(
            msg, progress, "processing", code=code, params=params, raw=msg if code else None
        )
    
    async def complete(
        self,
        message: str = None,
        code: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> str:
        """完成阶段。

        task i18n todo13：code 设置时走结构化通道（message_code/message_params），
        旧 message 文案字节不变；缺省时 payload 形状与旧版完全一致。
        code 缺省且未传自定义 message 时自动走 `progress.wizard.complete`。
        """
        self.current_stage = ProgressStage.COMPLETE
        self.current_progress = 100
        msg = message or f"{self.task_name}生成完成!"
        if code is None and message is None:
            code, params = "progress.wizard.complete", {"stage": self.task_name}
        return await SSEResponse.send_progress(
            msg, 100, "success", code=code, params=params, raw=msg if code else None
        )

    async def warning(
        self,
        message: str,
        code: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> str:
        """发送警告消息（保持当前进度）。

        code 设置时追加 message_code/message_params（旧 message 文本不变，
        raw 回填未包装的 message 与 tracker.error 语义一致）。
        """
        return await SSEResponse.send_progress(
            f"⚠️ {message}",
            self.current_progress,
            "warning",
            code=code,
            params=params,
            raw=message if code else None,
        )

    async def retry(
        self,
        retry_count: int,
        max_retries: int,
        reason: str = "准备重试",
        code: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> str:
        """发送重试消息。

        code 设置时追加 message_code/message_params（旧 message 文本不变，
        raw 回填未包装的 reason；动态 reason 调用点不传 code 保持旧形状）。
        """
        return await SSEResponse.send_progress(
            f"⚠️ {reason}... ({retry_count}/{max_retries})",
            self.current_progress,
            "warning",
            code=code,
            params=params,
            raw=reason if code else None,
        )
    
    async def error(
        self,
        error_message: str,
        code: int = 500,
        error_code: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        raw: Optional[str] = None,
    ) -> str:
        """发送错误消息。

        task 14a：error_code 设置时走结构化通道（raw 缺省回填 error_message，
        现场 error_message 即诊断原文）；未设置时保持旧 (str, int) 形状不变。
        注意默认为 opt-in（error_code=None），与 TaskProgressTracker.error 的默认
        task.failed 相反；error_code 设置时旧 int code 参数被忽略（改发 registry 默认 status）。
        """
        if error_code is not None:
            return await SSEResponse.send_error(
                error=error_message,
                code=error_code,
                params=params,
                raw=raw or error_message,
            )
        return await SSEResponse.send_error(error_message, code)

    async def error_from_exception(
        self,
        exc: BaseException,
        message: Optional[str] = None,
        fallback_code: str = "internal.generation_failed",
    ) -> str:
        """泛型失败收尾：**不吞掉**用户可自助修正的 ApiError 错误码（#55 步骤 3b）。

        为什么需要这个方法：`AIService.generate_text_stream` 是异步生成器，实发模型
        守卫（`validation.ai_model_not_configured` / `validation.ai_model_below_minimum`）
        在**首次 `__anext__`** 才抛，也就是落在 handler 的 `except Exception` 里。各站点
        硬编码 `internal.generation_failed` 后，用户只看到一句通用失败，拿不到通往
        设置页的码——正是本需求要根除的「静默失败」形态。

        规则复用 `sse_code_for_exception`（registry 既有映射器）：ApiError/HTTPException
        自带码就沿用它，只有真正无法归类的异常才退回 `fallback_code`。
        `message` 保留站点自己的诊断前缀（进 raw 通道，不参与选文案）。
        """
        from app.core.errors import sse_code_for_exception

        code, params = sse_code_for_exception(exc)
        detail = message if message is not None else (getattr(exc, "detail", None) or str(exc))
        if code is None:
            return await self.error(str(detail), error_code=fallback_code, params={"error": str(exc)})
        return await self.error(str(detail), error_code=code, params=params or None)

    async def result(self, data: Dict[str, Any]) -> str:
        """发送结果数据"""
        return await SSEResponse.send_result(data)
    
    async def done(self) -> str:
        """发送完成信号"""
        return await SSEResponse.send_done()
    
    async def heartbeat(self) -> str:
        """发送心跳"""
        return await SSEResponse.send_heartbeat()
    
    def reset_generating_progress(self):
        """重置生成阶段进度（用于重试时）"""
        self._last_generating_progress = 20


class SSEResponse:
    """SSE响应构建器"""
    
    @staticmethod
    def format_sse(data: Dict[str, Any], event: Optional[str] = None) -> str:
        """
        格式化SSE消息
        
        Args:
            data: 要发送的数据字典
            event: 事件类型(可选)
            
        Returns:
            格式化后的SSE消息字符串
        """
        try:
            message = ""
            if event:
                message += f"event: {event}\n"
            message += f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
            return message
        except Exception as e:
            logger.error(f"❌ SSE格式化失败: {type(e).__name__}: {e}")
            logger.error(f"   data类型: {type(data)}")
            logger.error(f"   data摘要: {summarize_log_value(data)}")
            # 返回错误消息而不是崩溃
            error_message = ""
            if event:
                error_message += f"event: {event}\n"
            error_message += f'data: {{"type": "error", "error": "SSE格式化失败: {str(e)}", "code": 500}}\n\n'
            return error_message
    
    @staticmethod
    async def send_progress(
        message: str,
        progress: int,
        status: str = "processing",
        code: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        raw: Optional[str] = None,
    ) -> str:
        """
        发送进度消息

        Args:
            message: 进度消息
            progress: 进度百分比(0-100)
            status: 状态(processing/success/error)
            code: 结构化消息码（可选，i18n 机制；缺省时 payload 形状与旧版完全一致）
            params: 结构化消息参数（可选，配合 code 供前端模板化翻译）
            raw: 原始诊断文案（可选，task 14a 双通道；真值时追加 message_raw）
        """
        payload: Dict[str, Any] = {
            "type": "progress",
            "message": message,
            "progress": progress,
            "status": status
        }
        if code is not None:
            payload["message_code"] = code
            payload["message_params"] = params or {}
        if raw:
            payload["message_raw"] = raw
        return SSEResponse.format_sse(payload)
    
    @staticmethod
    async def send_chunk(content: str) -> str:
        """
        发送内容块(用于流式输出AI生成内容)
        
        Args:
            content: 内容块
        """
        return SSEResponse.format_sse({
            "type": "chunk",
            "content": content
        })
    
    @staticmethod
    async def send_result(data: Dict[str, Any]) -> str:
        """
        发送最终结果
        
        Args:
            data: 结果数据
        """
        return SSEResponse.format_sse({
            "type": "result",
            "data": data
        })
    
    @staticmethod
    async def send_event(event: str, data: Dict[str, Any]) -> str:
        """
        发送自定义事件类型的SSE消息
        
        Args:
            event: 事件类型名称
            data: 事件数据
        """
        return SSEResponse.format_sse(data, event=event)
    
    @staticmethod
    async def send_error(
        error: Optional[str] = None,
        code: Any = 500,
        params: Optional[Dict[str, Any]] = None,
        raw: Optional[str] = None,
    ) -> str:
        """
        发送错误消息

        双模式（i18n envelope 契约，机制先行，调用点后续 todo 迁移）:
        - 旧模式: send_error("中文描述", 500) → {type, error, code} 不变
        - 结构化模式: send_error(code="not_found.chapter", params={...}) →
          追加 error_code/error_params 字段，同时保留旧字段形状（error 回填默认 detail，
          code 回填 registry 默认 status），旧客户端不受影响。
        - raw（task 14a 双通道）: 结构化模式下真值 raw 追加 error_raw 字段；
          前端对未注册 code 只显示本地化通用文案，原文仅调试界面使用。
          旧 `error` 字段保持原样，旧客户端仍能拿到文本。
        """
        payload: Dict[str, Any] = {"type": "error"}
        if isinstance(code, str):
            from app.core.errors import ERROR_REGISTRY
            default_detail, default_status = ERROR_REGISTRY.get(code, ("", 500))
            payload["error"] = error if error is not None else default_detail
            payload["code"] = default_status
            payload["error_code"] = code
            payload["error_params"] = params or {}
            if raw:
                payload["error_raw"] = raw
        else:
            payload["error"] = error or ""
            payload["code"] = code
        return SSEResponse.format_sse(payload)
    
    @staticmethod
    async def send_done() -> str:
        """发送完成消息"""
        return SSEResponse.format_sse({
            "type": "done"
        })
    
    @staticmethod
    async def send_heartbeat() -> str:
        """发送心跳消息(保持连接活跃)"""
        return ": heartbeat\n\n"


async def create_sse_generator(
    async_gen: AsyncGenerator[str, None],
    show_progress: bool = True
) -> AsyncGenerator[str, None]:
    """
    创建SSE生成器包装器
    
    Args:
        async_gen: 异步生成器
        show_progress: 是否显示进度
        
    Yields:
        格式化的SSE消息
    """
    try:
        if show_progress:
            yield await SSEResponse.send_progress("开始生成...", 0, code="progress.start", raw="开始生成...")
        
        # 累积内容用于进度计算
        accumulated_content = ""
        chunk_count = 0
        
        async for chunk in async_gen:
            chunk_count += 1
            accumulated_content += chunk
            
            # 发送内容块
            yield await SSEResponse.send_chunk(chunk)
            
            # 每10个块发送一次心跳
            if chunk_count % 10 == 0:
                yield await SSEResponse.send_heartbeat()
        
        if show_progress:
            yield await SSEResponse.send_progress("生成完成", 100, "success", code="progress.done", raw="生成完成")
        
        # 发送完成信号
        yield await SSEResponse.send_done()
        
    except Exception as e:
        logger.error(f"SSE生成器错误: {str(e)}")
        # 同上：泛型包装器也不得抹掉 ApiError 自带的码（#55 步骤 3b）
        from app.core.errors import sse_code_for_exception

        code, params = sse_code_for_exception(e)
        if code is None:
            yield await SSEResponse.send_error(str(e), "internal.generation_failed", {"error": str(e)})
        else:
            yield await SSEResponse.send_error(str(e), code, params or None)


class _HeartbeatSentinel:
    """心跳哨兵对象，用于标识心跳事件（非AI内容）"""
    pass

HEARTBEAT = _HeartbeatSentinel()


async def wrap_stream_with_heartbeat(
    async_gen: AsyncGenerator,
    heartbeat_interval: float = 15.0
) -> AsyncGenerator:
    """
    包装异步生成器，在等待数据时产生心跳哨兵，防止连接超时断开。
    
    用法：
        async for chunk in wrap_stream_with_heartbeat(
            ai_service.generate_text_stream(prompt), 
            heartbeat_interval=15
        ):
            if chunk is HEARTBEAT:
                yield await tracker.heartbeat()
                continue
            # chunk 是原始AI数据

    注意：心跳超时不会取消底层迭代器。旧实现用 asyncio.wait_for(ait.__anext__())
    在超时时 cancel 挂起的 __anext__，会终结底层 async generator 并丢失后续
    数据/异常；现改为持久 task + asyncio.wait 轮询，超时仅发心跳、继续等待。
    """
    ait = async_gen.__aiter__()
    pending: Optional[asyncio.Task] = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(ait.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=heartbeat_interval)
            if not done:
                # 等待超时，产生心跳哨兵；底层 __anext__ task 继续挂起等待
                yield HEARTBEAT
                continue
            try:
                item = await pending
            except StopAsyncIteration:
                pending = None
                return
            pending = None
            yield item
    finally:
        # 消费者提前退出（GeneratorExit/取消）时清理挂起的 __anext__ task，避免泄漏
        if pending is not None and not pending.done():
            pending.cancel()
            # gather(return_exceptions=True) 吞掉取消/停止/底层异常，
            # 避免阻断后续显式 aclose() 或掩盖外层 GeneratorExit
            await asyncio.gather(pending, return_exceptions=True)
        # 显式关闭底层异步迭代器（#365）：消费者在两个 item 之间 aclose（pending 为 None）
        # 时不会经过上面的取消分支，若不显式关闭，底层流的 finally/资源释放永不执行。
        close = getattr(ait, "aclose", None)
        if callable(close):
            try:
                await close()
            except (GeneratorExit, asyncio.CancelledError, Exception):
                pass


def create_sse_response(generator: AsyncGenerator[str, None]) -> StreamingResponse:
    """
    创建SSE StreamingResponse - 兼容HTTP/2协议
    
    Args:
        generator: SSE消息生成器
        
    Returns:
        StreamingResponse对象
    
    注意：
    - HTTP/2不支持Connection头，已移除
    - 明确指定charset=utf-8以确保编码正确
    - 添加CORS头以支持跨域请求
    """
    async def wrapper():
        """包装生成器以捕获StreamingResponse初始化时的GeneratorExit"""
        try:
            async for chunk in generator:
                yield chunk
        except GeneratorExit:
            # StreamingResponse在初始化时会进行类型检查，导致GeneratorExit
            # 这是正常行为，不需要记录警告
            pass
    
    return StreamingResponse(
        wrapper(),
        media_type="text/event-stream; charset=utf-8",  # 明确指定charset
        headers={
            "Cache-Control": "no-cache, no-transform",  # 禁用缓存和转换
            # 移除 Connection: keep-alive (HTTP/2不兼容)
            "X-Accel-Buffering": "no",  # 禁用nginx缓冲
            "Access-Control-Allow-Origin": "*",  # CORS支持
            "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
        }
    )
