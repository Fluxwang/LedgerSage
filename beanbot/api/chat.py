"""对话 SSE 接口。"""

from collections.abc import AsyncIterable

from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field

from beanbot.api.auth import CurrentUser
from beanbot.exceptions import NotFound

router = APIRouter(prefix="/chat")


class ChatRequest(BaseModel):
    """前端发送对话消息或回复追问的请求体"""

    message: str = Field(
        min_length=1,
        max_length=4000,
        description="用户本轮输入的消息(新记账/查询/预算指令, 或对上一次追问的答复)",
    )
    thread_id: str = Field(
        min_length=1,
        max_length=128,
        description="对话会话标识(由前端生成, 同一对话窗口复用同一个 thread_id 以关联历史和追问恢复)",
    )


class PendingEdit(BaseModel):
    """修改待确认写入中某一笔交易的账户(一条待确认记录可能包含多笔交易)"""

    transaction_index: int = Field(
        ge=0, description="要修改的交易在本次待确认列表中的下标(从0开始)"
    )
    from_account: str | None = Field(
        default=None, min_length=1, description="新的资金流出账户; 不传表示不修改"
    )
    to_account: str | None = Field(
        default=None, min_length=1, description="新的资金流入账户; 不传表示不修改"
    )


# 改账户
@router.patch("/pending/{pending_id}")
async def edit_pending(
    pending_id: str, body: PendingEdit, request: Request, user: CurrentUser
):
    return request.app.state.pending.edit(
        user,
        pending_id,
        body.transaction_index,
        body.model_dump(
            exclude={"transaction_index"}, exclude_none=True
        ),  # 使用exclude_none 剔除掉None字段, 避免覆盖
    )


async def ensure_thread_alive(
    body: ChatRequest, request: Request, user: CurrentUser
) -> None:
    # 当前用户传来的 thread_id 是不是一个已经被软删除的对话, 如果是直接抛NotFound
    if request.app.state.db.rows(
        "SELECT id FROM sessions WHERE user_id=? AND thread_id=? AND deleted_at IS NOT NULL",
        (user["id"], body.thread_id),
    ):
        raise NotFound("对话不存在")


@router.post(
    "/stream",
    response_class=EventSourceResponse,
    dependencies=[Depends(ensure_thread_alive)],
)
async def chat_stream(
    body: ChatRequest,
    request: Request,
    user: CurrentUser,
) -> AsyncIterable[ServerSentEvent]:
    try:
        # 取出在app.py 创建的那个 ChatService
        async for event in request.app.state.chat.stream(
            user, body.thread_id, body.message
        ):
            yield ServerSentEvent(event=event["type"], data=event)
    except Exception as exc:
        yield ServerSentEvent(event="error", data={"type": "error", "detail": str(exc)})


@router.post("/pending/{pending_id}/confirm")
async def confirm_pending(
    pending_id: str,
    request: Request,
    user: CurrentUser,
):
    """把 Agent 产出的 diff 真正写进账本（ADR 0012）。"""
    return await request.app.state.pending.confirm(user, pending_id)


@router.post("/pending/{pending_id}/reject")
async def reject_pending(
    pending_id: str,
    request: Request,
    user: CurrentUser,
):
    return request.app.state.pending.reject(user, pending_id)
