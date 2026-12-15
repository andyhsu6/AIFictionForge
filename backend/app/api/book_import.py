"""拆书导入 API"""
from __future__ import annotations

import asyncio
from typing import AsyncGenerator, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from app.core.errors import ApiError, exc_status, sse_code_for_exception
from app.logger import get_logger
from app.schemas.common import ContentLanguageLiteral
from app.schemas.book_import import (
    BookImportApplyRequest,
    BookImportApplyResponse,
    BookImportPreviewResponse,
    BookImportRetryRequest,
    BookImportTaskCreateResponse,
    BookImportTaskCreateRequest,
    BookImportTaskStatusResponse,
)
from app.services.book_import_service import book_import_service
from app.utils.sse_response import SSEResponse, create_sse_response

router = APIRouter(prefix="/book-import", tags=["拆书导入"])
logger = get_logger(__name__)

MAX_TXT_SIZE = 50 * 1024 * 1024  # 50MB


@router.post("/tasks", response_model=BookImportTaskCreateResponse, summary="创建拆书任务（上传TXT）")
async def create_book_import_task(
    request: Request,
    file: UploadFile = File(..., description="TXT 文件"),
    project_id: str | None = Form(default=None, description="兼容参数：当前版本固定新建项目，不支持传入"),
    create_new_project: bool = Form(default=True, description="兼容参数：当前版本仅支持 true"),
    import_mode: str = Form(default="append", description="导入模式：append/overwrite"),
    extract_mode: str = Form(default="tail", description="解析范围：tail=截取末章，full=整本"),
    tail_chapter_count: int = Form(default=10, description="当 extract_mode=tail 时，截取末尾章节数，需为5的倍数；超过50按整本拆处理"),
    content_language: Optional[ContentLanguageLiteral] = Form(
        default=None,
        description="AI 生成内容语言：None/auto 跟随用户偏好链，zh/en 为本次导入生成内容的语言覆盖（todo 17）",
    ),
):
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    if not file.filename or not file.filename.lower().endswith(".txt"):
        raise ApiError(code="validation.txt_only")

    if import_mode not in {"append", "overwrite"}:
        raise ApiError(code="validation.book_import_mode")

    if extract_mode not in {"tail", "full"}:
        raise ApiError(code="validation.book_import_extract_mode")
    if tail_chapter_count < 5:
        raise ApiError(code="validation.tail_chapter_count")
    if tail_chapter_count % 5 != 0:
        raise ApiError(code="validation.tail_chapter_count", detail="tail_chapter_count 必须是 5 的倍数")

    if tail_chapter_count > 50:
        extract_mode = "full"

    if project_id:
        raise ApiError(code="validation.book_import_new_project")
    if not create_new_project:
        raise ApiError(code="validation.book_import_new_project", detail="当前仅支持新建项目导入")

    create_payload = BookImportTaskCreateRequest(
        extract_mode=extract_mode,
        tail_chapter_count=tail_chapter_count,
        content_language=content_language,
    )

    content = await file.read()
    if len(content) > MAX_TXT_SIZE:
        raise ApiError(code="validation.file_too_large", detail="文件大小超过 50MB 限制", params={"max_mb": 50})

    task = await book_import_service.create_task(
        user_id=user_id,
        filename=file.filename,
        file_content=content,
        project_id=None,
        create_new_project=True,
        import_mode=import_mode,
        extract_mode=create_payload.extract_mode,
        tail_chapter_count=create_payload.tail_chapter_count,
        content_language=create_payload.content_language,
    )
    return task


@router.get("/tasks/active", summary="查询当前用户未完成的拆书任务")
async def get_active_book_import_task(request: Request):
    """返回最近一个未应用（或仍有失败步骤）的导入任务，供前端在丢失本地
    taskId 后找回进度。必须定义在 /tasks/{task_id} 之前，否则会被路径参数吞掉。
    """
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    return await book_import_service.get_active_task(user_id=user_id)


@router.get("/tasks/{task_id}", response_model=BookImportTaskStatusResponse, summary="查询拆书任务状态")
async def get_book_import_task_status(task_id: str, request: Request):
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    return await book_import_service.get_task_status(task_id=task_id, user_id=user_id)


@router.get("/tasks/{task_id}/preview", response_model=BookImportPreviewResponse, summary="获取拆书预览")
async def get_book_import_preview(task_id: str, request: Request):
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    return await book_import_service.get_preview(task_id=task_id, user_id=user_id)


@router.post("/tasks/{task_id}/apply", response_model=BookImportApplyResponse, summary="确认并导入")
async def apply_book_import(
    task_id: str,
    payload: BookImportApplyRequest,
    request: Request,
):
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    return await book_import_service.apply_import(
        task_id=task_id,
        user_id=user_id,
        payload=payload,
        db=None,
    )


@router.delete("/tasks/{task_id}", summary="取消拆书任务")
async def cancel_book_import_task(task_id: str, request: Request):
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    return await book_import_service.cancel_task(task_id=task_id, user_id=user_id)


@router.post("/tasks/{task_id}/apply-stream", summary="确认并导入（SSE流式进度）")
async def apply_book_import_stream(
    task_id: str,
    payload: BookImportApplyRequest,
    request: Request,
):
    """
    SSE 流式接口：执行基础导入后，分步生成世界观/职业/角色并实时推送进度。
    使用 asyncio.Queue 在服务与 SSE 生成器之间传递进度消息。
    """
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    # 使用 asyncio.Queue 实现实时进度推送
    progress_queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def _progress_callback(
        message: str,
        progress: int,
        status: str = "processing",
        code: Optional[str] = None,
        params: Optional[dict] = None,
    ) -> None:
        """进度回调：放入队列供 SSE 生成器消费（i18n 双通道透传，payload 契约
        唯一来源为 SSEResponse.send_progress）"""
        await progress_queue.put(
            await SSEResponse.send_progress(message, progress, status, code=code, params=params)
        )

    async def _run_import() -> None:
        """在后台任务中执行导入并通过队列推送进度"""
        try:
            result = await book_import_service.apply_import_stream(
                task_id=task_id,
                user_id=user_id,
                payload=payload,
                db=None,
                progress_callback=_progress_callback,
                ai_service=None,
            )

            # 发送结果
            await progress_queue.put(await SSEResponse.send_result({
                "success": result.success,
                "project_id": result.project_id,
                "statistics": result.statistics,
                "skipped_chapters": result.skipped_chapters,
            }))
            await progress_queue.put(await SSEResponse.send_progress("导入完成！", 100, "success", code="progress.import_done", raw="导入完成！"))
            await progress_queue.put(await SSEResponse.send_done())
        except (HTTPException, ApiError) as exc:
            error_code, error_params = sse_code_for_exception(exc)
            if error_code:
                await progress_queue.put(await SSEResponse.send_error(
                    error=exc.detail, code=error_code, params=error_params or None, raw=exc.detail
                ))
            else:
                await progress_queue.put(await SSEResponse.send_error(exc.detail, exc_status(exc)))
        except Exception as exc:
            logger.error(f"拆书SSE导入失败: {exc}", exc_info=True)
            await progress_queue.put(await SSEResponse.send_error(str(exc), 500))
        finally:
            # 发送终止信号
            await progress_queue.put(None)

    async def _streaming_generator() -> AsyncGenerator[str, None]:
        yield await SSEResponse.send_progress("开始导入拆书数据...", 0, "processing", code="progress.import_start", raw="开始导入拆书数据...")

        # 启动后台导入任务
        import_task = asyncio.create_task(_run_import())

        try:
            while True:
                msg = await progress_queue.get()
                if msg is None:
                    break
                yield msg
        except GeneratorExit:
            import_task.cancel()
        except Exception as exc:
            logger.error(f"SSE生成器异常: {exc}", exc_info=True)
            yield await SSEResponse.send_error(str(exc), 500)

    return create_sse_response(_streaming_generator())


@router.post("/tasks/{task_id}/retry-stream", summary="重试失败的生成步骤（SSE流式进度）")
async def retry_failed_steps_stream(
    task_id: str,
    payload: BookImportRetryRequest,
    request: Request,
):
    """
    SSE 流式接口：仅重试之前导入过程中失败的AI生成步骤（世界观/职业/角色）。
    """
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    progress_queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def _progress_callback(
        message: str,
        progress: int,
        status: str = "processing",
        code: Optional[str] = None,
        params: Optional[dict] = None,
    ) -> None:
        """进度回调：放入队列供 SSE 生成器消费（i18n 双通道透传，payload 契约
        唯一来源为 SSEResponse.send_progress）"""
        await progress_queue.put(
            await SSEResponse.send_progress(message, progress, status, code=code, params=params)
        )

    async def _run_retry() -> None:
        try:
            result = await book_import_service.retry_failed_steps_stream(
                task_id=task_id,
                user_id=user_id,
                steps_to_retry=payload.steps,
                db=None,
                progress_callback=_progress_callback,
                ai_service=None,
                allow_overwrite_edited=payload.overwrite_style_profile,
            )

            await progress_queue.put(await SSEResponse.send_result(result))

            if result.get("still_failed"):
                await progress_queue.put(await SSEResponse.send_progress(
                    f"重试完成，仍有 {len(result['still_failed'])} 个步骤失败",
                    100,
                    "warning",
                    code="progress.import_retry_partial",
                    params={"still_failed_count": len(result["still_failed"])},
                    raw=f"重试完成，仍有 {len(result['still_failed'])} 个步骤失败",
                ))
            else:
                await progress_queue.put(await SSEResponse.send_progress("所有步骤重试成功！", 100, "success", code="progress.import_retry_all_done", raw="所有步骤重试成功！"))

            await progress_queue.put(await SSEResponse.send_done())
        except (HTTPException, ApiError) as exc:
            error_code, error_params = sse_code_for_exception(exc)
            if error_code:
                await progress_queue.put(await SSEResponse.send_error(
                    error=exc.detail, code=error_code, params=error_params or None, raw=exc.detail
                ))
            else:
                await progress_queue.put(await SSEResponse.send_error(exc.detail, exc_status(exc)))
        except Exception as exc:
            logger.error(f"拆书SSE重试失败: {exc}", exc_info=True)
            await progress_queue.put(await SSEResponse.send_error(str(exc), 500))
        finally:
            await progress_queue.put(None)

    async def _streaming_generator() -> AsyncGenerator[str, None]:
        yield await SSEResponse.send_progress("开始重试失败的生成步骤...", 0, "processing", code="progress.import_retry_start", raw="开始重试失败的生成步骤...")

        retry_task = asyncio.create_task(_run_retry())

        try:
            while True:
                msg = await progress_queue.get()
                if msg is None:
                    break
                yield msg
        except GeneratorExit:
            retry_task.cancel()
        except Exception as exc:
            logger.error(f"SSE重试生成器异常: {exc}", exc_info=True)
            yield await SSEResponse.send_error(str(exc), 500)

    return create_sse_response(_streaming_generator())

@router.get("/projects/{project_id}/failed-steps", summary="获取项目持久化的失败待重试步骤")
async def get_project_failed_steps(project_id: str, request: Request):
    """读取项目列持久化的失败步骤（重启后无内存任务也能恢复重试入口）。"""
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    return await book_import_service.get_project_failed_steps(
        project_id=project_id,
        user_id=user_id,
        db=None,
    )


@router.post("/projects/{project_id}/retry-stream", summary="按项目重试失败步骤（SSE流式进度）")
async def retry_project_failed_steps_stream(
    project_id: str,
    payload: BookImportRetryRequest,
    request: Request,
):
    """SSE 流式接口：重启后无内存任务时按项目持久化失败步骤重试。"""
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")

    progress_queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def _progress_callback(
        message: str,
        progress: int,
        status: str = "processing",
        code: Optional[str] = None,
        params: Optional[dict] = None,
    ) -> None:
        await progress_queue.put(
            await SSEResponse.send_progress(message, progress, status, code=code, params=params)
        )

    async def _run_retry() -> None:
        try:
            result = await book_import_service.retry_project_failed_steps_stream(
                project_id=project_id,
                user_id=user_id,
                steps_to_retry=payload.steps,
                db=None,
                progress_callback=_progress_callback,
                allow_overwrite_edited=payload.overwrite_style_profile,
            )

            await progress_queue.put(await SSEResponse.send_result(result))

            if result.get("still_failed"):
                await progress_queue.put(await SSEResponse.send_progress(
                    f"重试完成，仍有 {len(result['still_failed'])} 个步骤失败",
                    100,
                    "warning",
                    code="progress.import_retry_partial",
                    params={"still_failed_count": len(result["still_failed"])},
                    raw=f"重试完成，仍有 {len(result['still_failed'])} 个步骤失败",
                ))
            else:
                await progress_queue.put(await SSEResponse.send_progress(
                    "所有步骤重试成功！", 100, "success",
                    code="progress.import_retry_all_done", raw="所有步骤重试成功！",
                ))
            await progress_queue.put(await SSEResponse.send_done())
        except (HTTPException, ApiError) as exc:
            error_code, error_params = sse_code_for_exception(exc)
            if error_code:
                await progress_queue.put(await SSEResponse.send_error(
                    error=exc.detail, code=error_code, params=error_params or None, raw=exc.detail
                ))
            else:
                await progress_queue.put(await SSEResponse.send_error(exc.detail, exc_status(exc)))
        except Exception as exc:
            logger.error(f"拆书项目级SSE重试失败: {exc}", exc_info=True)
            await progress_queue.put(await SSEResponse.send_error(str(exc), 500))
        finally:
            await progress_queue.put(None)

    async def _streaming_generator() -> AsyncGenerator[str, None]:
        yield await SSEResponse.send_progress(
            "开始重试失败的生成步骤...", 0, "processing",
            code="progress.import_retry_start", raw="开始重试失败的生成步骤...",
        )

        retry_task = asyncio.create_task(_run_retry())

        try:
            while True:
                msg = await progress_queue.get()
                if msg is None:
                    break
                yield msg
        except GeneratorExit:
            retry_task.cancel()
        except Exception as exc:
            logger.error(f"SSE项目级重试生成器异常: {exc}", exc_info=True)
            yield await SSEResponse.send_error(str(exc), 500)

    return create_sse_response(_streaming_generator())

