"""项目管理页智能体 API。"""
import asyncio
import json
from typing import AsyncGenerator
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError, DYNAMIC_DETAIL_CODE, sse_code_for_exception
from app.config import settings
from app.database import get_db
from app.logger import get_logger
from app.api.common import verify_project_access
from app.api.settings import get_user_ai_service
from app.models.project_agent import (
    AgentConversation,
    AgentExecutionStep,
    AgentMessage,
    AgentToolCall,
    _naive_utc_now,
)
from app.models.chapter import Chapter
from app.models.character import Character
from app.schemas.project_agent import (
    AgentChatRequest,
    AgentConversationCreate,
    AgentConversationDetail,
    AgentConversationResponse,
    AgentConversationUpdate,
    AgentToolCallResponse,
    AgentToolDecisionResponse,
)
from app.services.ai_service import AIService
from app.services import agent_turn_registry
from app.services.project_agent_service import (
    AgentTurnCancelled,
    AgentTurnTimeout,
    ProjectAgentService,
    build_mcp_tool_preview,
    execute_mcp_tool_call,
    finalize_interrupted_turn_detached,
    reconcile_stale_turns,
    resolve_provider_tool_call_id,
    save_tool_response,
)
from app.services.project_agent_tools import ProjectAgentToolRegistry, normalize_tool_preview
from app.services.import_export_service import ImportExportService
from app.services.outline_transfer_service import OutlineTransferService
from app.utils.sse_response import SSEResponse


router = APIRouter(prefix="/projects/{project_id}/agent", tags=["灵创创作助手"])
logger = get_logger(__name__)


def _user_id(request: Request) -> str:
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        raise ApiError(code="auth.unauthorized")
    return user_id


@router.get("/exports/{export_type}", summary="下载灵创创作助手导出的项目数据")
async def download_agent_export(
    project_id: str,
    export_type: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """通过可点击 GET 地址导出数据，避免把大文件塞进模型工具上下文。"""
    user_id = _user_id(request)
    project = await verify_project_access(project_id, user_id, db)
    safe_title = "".join(
        char for char in project.title if char.isalnum() or char in (" ", "-", "_")
    ) or "project"

    if export_type == "project":
        document = await ImportExportService.export_project(
            project_id=project.id,
            db=db,
            include_generation_history=True,
            include_writing_styles=True,
            include_careers=True,
            include_memories=True,
            include_plot_analysis=True,
        )
        content = document.model_dump_json(indent=2, exclude_none=True, by_alias=True).encode("utf-8")
        filename = f"project_{safe_title}.json"
        media_type = "application/json; charset=utf-8"
    elif export_type == "outlines":
        document = await OutlineTransferService.export_outlines(project, None, db)
        content = document.model_dump_json(indent=2, exclude_none=True).encode("utf-8")
        filename = f"outlines_{safe_title}.json"
        media_type = "application/json; charset=utf-8"
    elif export_type == "chapters":
        chapters = (await db.execute(
            select(Chapter).where(Chapter.project_id == project.id).order_by(Chapter.chapter_number)
        )).scalars().all()
        text = "\n\n".join(
            f"第{chapter.chapter_number}章 {chapter.title}\n\n{chapter.content or ''}"
            for chapter in chapters
        )
        content = text.encode("utf-8")
        filename = f"chapters_{safe_title}.txt"
        media_type = "text/plain; charset=utf-8"
    elif export_type == "characters":
        character_ids = list((await db.execute(select(Character.id).where(
            Character.project_id == project.id
        ))).scalars().all())
        if character_ids:
            document = await ImportExportService.export_characters(character_ids, db)
        else:
            document = {
                "version": ImportExportService.CURRENT_VERSION,
                "export_type": "characters",
                "count": 0,
                "data": [],
            }
        content = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"characters_{safe_title}.json"
        media_type = "application/json; charset=utf-8"
    else:
        raise ApiError(code="validation.export_type_unsupported")

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


async def _get_conversation(
    db: AsyncSession,
    *,
    conversation_id: str,
    project_id: str,
    user_id: str,
) -> AgentConversation:
    result = await db.execute(
        select(AgentConversation).where(
            AgentConversation.id == conversation_id,
            AgentConversation.project_id == project_id,
            AgentConversation.user_id == user_id,
        )
    )
    conversation = result.scalar_one_or_none()
    if conversation is None:
        raise ApiError(code="not_found.agent_conversation")
    return conversation


@router.get("/conversations", response_model=list[AgentConversationResponse])
async def list_conversations(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    result = await db.execute(
        select(AgentConversation)
        .where(
            AgentConversation.project_id == project_id,
            AgentConversation.user_id == user_id,
            AgentConversation.status == "active",
        )
        .order_by(AgentConversation.last_message_at.desc())
        .limit(100)
    )
    return result.scalars().all()


@router.post("/conversations", response_model=AgentConversationResponse)
async def create_conversation(
    project_id: str,
    payload: AgentConversationCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    has_explicit_title = bool(payload.title)
    conversation = AgentConversation(
        user_id=user_id,
        project_id=project_id,
        title=payload.title or "新对话",
        # 显式命名的会话不允许自动标题覆盖（issue #262）。
        title_user_edited=has_explicit_title,
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return conversation


@router.patch("/conversations/{conversation_id}", response_model=AgentConversationResponse)
async def rename_conversation(
    project_id: str,
    conversation_id: str,
    payload: AgentConversationUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """用户重命名会话；标记 title_user_edited，自动标题不再覆盖（issue #262）。"""
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    conversation = await _get_conversation(
        db, conversation_id=conversation_id, project_id=project_id, user_id=user_id
    )
    conversation.title = payload.title
    conversation.title_user_edited = True
    await db.commit()
    await db.refresh(conversation)
    return conversation


@router.get("/conversations/{conversation_id}", response_model=AgentConversationDetail)
async def get_conversation_detail(
    project_id: str,
    conversation_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    conversation = await _get_conversation(
        db, conversation_id=conversation_id, project_id=project_id, user_id=user_id
    )
    # issue #257：打开会话时自愈上一进程/上一次失败回合残留的 running 步骤，
    # 否则界面永远转圈且无处可点。只有本进程没有在跑的回合时才会动手。
    repaired = await reconcile_stale_turns(
        db, conversation_id=conversation.id, min_age_seconds=2.0
    )
    if repaired:
        conversation = await _get_conversation(
            db,
            conversation_id=conversation_id,
            project_id=project_id,
            user_id=user_id,
        )
    messages = (
        await db.execute(
            select(AgentMessage)
            .where(AgentMessage.conversation_id == conversation.id)
            .order_by(AgentMessage.created_at)
        )
    ).scalars().all()
    tool_calls = (
        await db.execute(
            select(AgentToolCall)
            .where(AgentToolCall.conversation_id == conversation.id)
            .order_by(AgentToolCall.created_at)
        )
    ).scalars().all()
    execution_steps = (
        await db.execute(
            select(AgentExecutionStep)
            .where(AgentExecutionStep.conversation_id == conversation.id)
            .order_by(AgentExecutionStep.created_at, AgentExecutionStep.sequence)
        )
    ).scalars().all()
    tool_call_responses = []
    for tool_call in tool_calls:
        response = AgentToolCallResponse.model_validate(tool_call).model_dump()
        response["preview"] = normalize_tool_preview(tool_call.preview, tool_call.arguments)
        tool_call_responses.append(response)
    return {
        **AgentConversationResponse.model_validate(conversation).model_dump(),
        "messages": messages,
        "tool_calls": tool_call_responses,
        "execution_steps": execution_steps,
    }


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(
    project_id: str,
    conversation_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    conversation = await _get_conversation(
        db, conversation_id=conversation_id, project_id=project_id, user_id=user_id
    )
    await db.delete(conversation)
    await db.commit()


@router.post("/chat-stream")
async def chat_stream(
    project_id: str,
    payload: AgentChatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ai_service: AIService = Depends(get_user_ai_service),
):
    user_id = _user_id(request)
    project = await verify_project_access(project_id, user_id, db)
    service = ProjectAgentService(
        db=db,
        ai_service=ai_service,
        project=project,
        user_id=user_id,
    )

    async def event_stream() -> AsyncGenerator[str, None]:
        async def _finalize(
            reason: str,
            *,
            cancelled: bool,
            content: str | None = None,
        ) -> None:
            """收尾跑在异常/取消分支里，必须活下来（issue #257）。

            浏览器断开时 Starlette 的取消作用域会让直接 `await` 立刻再抛
            `CancelledError`，收尾就丢了 ⇒ 步骤永远 running。shield 到独立 task：
            当前作用域等不到就让它后台跑完，不阻塞取消传播。
            """
            # 收尾一律优先用独立会话：路由的异常/取消分支里，客户端可能同时断开，
            # 请求作用域的 AsyncSession 会被 FastAPI 关闭或并发使用，收尾会随之中断。
            # 先释放请求会话的写事务，否则独立会话在 SQLite 单写者下会等锁自锁。
            await service.release_turn_transaction()
            if service.active_conversation_id and service.active_user_message_id:
                finalize_coro = finalize_interrupted_turn_detached(
                    user_id=user_id,
                    conversation_id=service.active_conversation_id,
                    user_message_id=service.active_user_message_id,
                    reason=reason,
                    cancelled=cancelled,
                    content=content,
                )
            else:
                finalize_coro = service.finalize_interrupted_turn(
                    reason, cancelled=cancelled, content=content
                )
            task = asyncio.ensure_future(finalize_coro)

            def _on_done(finished: "asyncio.Future") -> None:
                # 收尾落盘后才置「已结算」：取消接口等的是 DB 真写完，不是
                # 生成器退出（两者之间隔着一次 rollback+commit）。
                service.mark_turn_settled()
                try:
                    finished.exception()
                except BaseException:  # noqa: BLE001
                    pass

            task.add_done_callback(_on_done)
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # 作用域已被取消：收尾 task 在后台继续跑，完成时由 _on_done 结算。
                pass
            except Exception:  # noqa: BLE001 —— 收尾本身已兜底，这里只保险
                logger.warning("创作助手收尾任务失败", exc_info=True)

        try:
            async for event in service.stream_chat(
                conversation_id=payload.conversation_id,
                message=payload.message,
                page_context=payload.page_context,
                auto_approve=payload.auto_approve,
            ):
                yield SSEResponse.format_sse(event)
            yield await SSEResponse.send_done()
        except (asyncio.CancelledError, GeneratorExit):
            await _finalize("连接已中断", cancelled=True)
            raise
        except AgentTurnCancelled:
            content = "本次执行已由用户停止。"
            await _finalize("用户停止", cancelled=True, content=content)
            yield SSEResponse.format_sse({"type": "cancelled", "content": content})
            yield await SSEResponse.send_done()
        except AgentTurnTimeout:
            minutes = max(1, int(round(settings.agent_turn_timeout_seconds / 60)))
            content = f"本次执行已超过 {minutes} 分钟上限，已自动停止。请缩小问题范围后重试。"
            await _finalize("单回合超时", cancelled=True, content=content)
            yield SSEResponse.format_sse({"type": "cancelled", "content": content})
            yield await SSEResponse.send_done()
        except ValueError as exc:
            await _finalize(str(exc), cancelled=False)
            yield await SSEResponse.send_error(str(exc), 400)
            yield await SSEResponse.send_done()
        except Exception as exc:
            await _finalize(str(exc), cancelled=False)
            # 泛型收尾不得吞掉实发模型守卫的码（评审第 2 项）：`generate_text_stream` 是
            # 异步生成器，守卫在首次 `__anext__` 才抛，正好落进本 `except Exception`。
            # 写死 internal.agent_execution_failed 会让不合格模型的用户只看到一句通用失败、
            # 拿不到通往设置页的码——创作助手是核心 AI 功能，这条路径不能例外。
            # ApiError 自带码时沿用它，只有真正无法归类的异常才退回本站点通用码。
            code, params = sse_code_for_exception(exc)
            raw = f"灵创创作助手执行失败：{exc}"
            yield await SSEResponse.send_error(
                error=raw,
                code=code or "internal.agent_execution_failed",
                params=params or {"error": str(exc)},
                raw=raw,
            )
            yield await SSEResponse.send_done()
        finally:
            # 无论正常结束、异常还是生成器关闭，必须注销登记：取消接口与
            # 卡死自愈都靠它判断「还有没有回合在跑」。
            service.close_turn()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/conversations/{conversation_id}/cancel", summary="停止创作助手当前回合")
async def cancel_conversation_turn(
    project_id: str,
    conversation_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """服务端取消出口（issue #257）。

    前端停止按钮会同时 abort 本地流并调本接口：只 abort 做不到可靠停止——浏览器
    断开不一定传到 ASGI（代理/后台标签页），且回合已崩在半路时连接早断了。
    本接口置取消标记后短暂等待收尾（最长 5s），再把「没有运行中回合」的残留
    running 步骤一并自愈，保证接口返回时界面已能看到停止后的状态。
    """
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    await _get_conversation(
        db, conversation_id=conversation_id, project_id=project_id, user_id=user_id
    )

    handle = agent_turn_registry.request_cancel(conversation_id)
    settled = False
    if handle is not None:
        try:
            await asyncio.wait_for(handle.finished_event.wait(), timeout=5.0)
            settled = True
        except asyncio.TimeoutError:
            # 模型调用正在被取消：收尾稍后由回合自己的 finally 完成，不阻塞接口。
            settled = False

    repaired = await reconcile_stale_turns(
        db, conversation_id=conversation_id, min_age_seconds=2.0
    )
    if handle is not None:
        message = "已请求停止本次执行"
    elif repaired:
        message = f"已清理 {repaired} 条中断的残留步骤"
    else:
        message = "当前没有正在执行的回合"
    return {
        "conversation_id": conversation_id,
        "cancelled": handle is not None,
        "settled": settled,
        "repaired_steps": repaired,
        "message": message,
    }


async def _claim_tool_call(
    db: AsyncSession,
    *,
    tool_call_id: str,
    project_id: str,
    user_id: str,
    claimed_status: str,
) -> AgentToolCall:
    """通过条件 UPDATE 原子抢占请求，兼容 SQLite 不支持行锁的情况。"""
    now = _naive_utc_now()
    result = await db.execute(
        update(AgentToolCall)
        .where(
            AgentToolCall.id == tool_call_id,
            AgentToolCall.project_id == project_id,
            AgentToolCall.user_id == user_id,
            AgentToolCall.status == "waiting_confirmation",
        )
        .values(
            status=claimed_status,
            confirmed_at=now if claimed_status == "executing" else None,
            error_message=None,
        )
    )
    if result.rowcount != 1:
        await db.rollback()
        existing = (await db.execute(select(AgentToolCall.id).where(
            AgentToolCall.id == tool_call_id,
            AgentToolCall.project_id == project_id,
            AgentToolCall.user_id == user_id,
        ))).scalar_one_or_none()
        if existing is None:
            raise ApiError(code="not_found.agent_tool_call")
        raise ApiError(code="conflict.agent_modification_state")
    await db.commit()
    tool_call = (await db.execute(select(AgentToolCall).where(
        AgentToolCall.id == tool_call_id,
        AgentToolCall.project_id == project_id,
        AgentToolCall.user_id == user_id,
    ))).scalar_one()
    await _get_conversation(
        db, conversation_id=tool_call.conversation_id,
        project_id=project_id, user_id=user_id,
    )
    return tool_call


async def _restore_waiting_tool_call(
    db: AsyncSession, tool_call: AgentToolCall, *, error: str | None = None
) -> None:
    tool_call.status = "waiting_confirmation"
    tool_call.confirmed_at = None
    tool_call.error_message = error
    await db.commit()


@router.post("/tool-calls/{tool_call_id}/confirm", response_model=AgentToolDecisionResponse)
async def confirm_tool_call(
    project_id: str,
    tool_call_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _user_id(request)
    project = await verify_project_access(project_id, user_id, db)
    tool_call = await _claim_tool_call(
        db, tool_call_id=tool_call_id, project_id=project_id,
        user_id=user_id, claimed_status="executing",
    )
    registry = ProjectAgentToolRegistry(project, db, profile="web_advisor")
    is_mcp = False
    try:
        registry.get(tool_call.tool_name)
    except ValueError:
        is_mcp = bool(
            tool_call.requires_confirmation
            and isinstance(tool_call.preview, dict)
            and tool_call.preview.get("entity_type") == "mcp_tool"
        )
        if not is_mcp:
            await _restore_waiting_tool_call(db, tool_call, error="工具已不再可用")
            raise ApiError(code="conflict.agent_tool_unavailable")
        from app.services.mcp_tools_loader import mcp_tools_loader

        available_mcp_tools = await mcp_tools_loader.get_user_tools(
            user_id, db, use_cache=False, force_refresh=True
        )
        available_names = {
            item.get("function", {}).get("name") for item in (available_mcp_tools or [])
        }
        if tool_call.tool_name not in available_names:
            await _restore_waiting_tool_call(db, tool_call, error="MCP 工具已禁用或不可用")
            raise ApiError(code="conflict.agent_tool_unavailable", detail="MCP 工具已禁用或不可用")

    try:
        current_preview = (
            build_mcp_tool_preview(tool_call.tool_name, tool_call.arguments)
            if is_mcp
            else await registry.preview(tool_call.tool_name, tool_call.arguments)
        )
    except ValueError as exc:
        await _restore_waiting_tool_call(db, tool_call, error=str(exc))
        raise ApiError(
            code="conflict.agent_preview_stale",
            detail=f"修改目标已变化：{exc}",
            params={"error": str(exc)},
        ) from exc

    stored_preview = normalize_tool_preview(tool_call.preview, tool_call.arguments)
    if current_preview != stored_preview:
        tool_call.preview = current_preview
        await _restore_waiting_tool_call(db, tool_call, error="数据已发生变化")
        raise ApiError(code="conflict.agent_preview_stale")
    if tool_call.preview != current_preview:
        tool_call.preview = current_preview

    try:
        if is_mcp:
            result = await execute_mcp_tool_call(
                user_id, tool_call.tool_name, tool_call.arguments, tool_call.id
            )
            if not result.get("success"):
                raise RuntimeError(result.get("error") or "MCP 工具调用失败")
        else:
            result = await registry.execute(tool_call.tool_name, tool_call.arguments)
        tool_call.status = "executed"
        tool_call.result = result
        tool_call.before_snapshot = result.get("before")
        tool_call.after_snapshot = result.get("after")
        tool_call.error_message = None
        tool_call.executed_at = _naive_utc_now()
        await db.execute(
            update(AgentExecutionStep)
            .where(AgentExecutionStep.tool_call_id == tool_call.id)
            .values(
                status="completed",
                content="修改已由用户确认并执行。",
                updated_at=_naive_utc_now(),
            )
        )
        await db.execute(
            update(AgentConversation)
            .where(AgentConversation.id == tool_call.conversation_id)
            .values(last_message_at=_naive_utc_now())
        )
        result_message = result.get("message") or (
            "MCP 工具已确认并执行。" if is_mcp else "修改已确认并执行。"
        )
        # issue #68：确认路径此前只落 assistant 散文行，下一轮历史里提案那条
        # assistant(tool_calls) 永远配不到结果行 ⇒ 用户批准的写入结果对模型不可见。
        # 复用 in-loop 的落库形态补一条配对行；id 必须取自提案消息里的 provider id，
        # 拿行主键去写就是一条永远配不上对的孤儿行。
        await save_tool_response(
            db,
            conversation_id=tool_call.conversation_id,
            tool_call_id=await resolve_provider_tool_call_id(db, tool_call),
            tool_name=tool_call.tool_name,
            result=result,
        )
        message = AgentMessage(
            conversation_id=tool_call.conversation_id,
            role="assistant",
            content=result_message,
        )
        db.add(message)
        await db.commit()
        await db.refresh(tool_call)
        return {
            "success": True,
            "message": result_message,
            "tool_call": tool_call,
            "resources": result.get("resources") or [],
        }
    except (HTTPException, ApiError):
        raise
    except Exception as exc:
        await db.rollback()
        refreshed = (await db.execute(select(AgentToolCall).where(
            AgentToolCall.id == tool_call_id
        ))).scalar_one_or_none()
        if refreshed is not None and refreshed.status == "executing":
            await _restore_waiting_tool_call(db, refreshed, error=str(exc))
        detail = f"执行修改失败：{exc}"
        raise ApiError(code=DYNAMIC_DETAIL_CODE, detail=detail, status=400, raw=detail) from exc


@router.post("/tool-calls/{tool_call_id}/reject", response_model=AgentToolDecisionResponse)
async def reject_tool_call(
    project_id: str,
    tool_call_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user_id = _user_id(request)
    await verify_project_access(project_id, user_id, db)
    tool_call = await _claim_tool_call(
        db, tool_call_id=tool_call_id, project_id=project_id,
        user_id=user_id, claimed_status="rejecting",
    )
    tool_call.status = "rejected"
    await db.execute(
        update(AgentExecutionStep)
        .where(AgentExecutionStep.tool_call_id == tool_call.id)
        .values(
            status="rejected",
            content="用户已取消本次修改，项目数据没有变化。",
            updated_at=_naive_utc_now(),
        )
    )
    await db.execute(
        update(AgentConversation)
        .where(AgentConversation.id == tool_call.conversation_id)
        .values(last_message_at=_naive_utc_now())
    )
    message = AgentMessage(
        conversation_id=tool_call.conversation_id,
        role="assistant",
        content="已取消这次修改，项目数据没有变化。",
    )
    db.add(message)
    await db.commit()
    await db.refresh(tool_call)
    return {
        "success": True,
        "message": "已取消修改",
        "tool_call": tool_call,
        "resources": [],
    }
