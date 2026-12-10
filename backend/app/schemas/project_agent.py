"""灵创创作助手 API 模型。"""
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints


def _collapse_whitespace(value: str) -> str:
    """标题输入统一口径：内部空白折叠 + 去首尾（issue #262）。

    用 BeforeValidator 而不是自定义 field_validator：后者抛出的 ValueError
    会让 422 错误序列化失败；折叠后空白标题变空串，交给标准 min_length 报错。
    """
    return " ".join(value.split()) if isinstance(value, str) else value


#: 创建/重命名共用的标题约束（折叠空白、非空、<=200）。
ConversationTitle = Annotated[
    str,
    BeforeValidator(_collapse_whitespace),
    StringConstraints(min_length=1, max_length=200),
]


class AgentConversationCreate(BaseModel):
    title: Optional[ConversationTitle] = None


class AgentConversationUpdate(BaseModel):
    """用户重命名会话（issue #262）。"""

    title: ConversationTitle


class AgentConversationResponse(BaseModel):
    id: str
    user_id: str
    project_id: str
    title: str
    summary: Optional[str] = None
    status: str
    last_message_at: datetime
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentMessageResponse(BaseModel):
    id: str
    conversation_id: str
    role: Literal["user", "assistant", "tool", "system"]
    content: str
    model: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    # agent_messages.tool_calls（TEXT，JSON 字符串）原样透传：前端
    # AgentMessage.tool_calls?: string 由 countToolCalls 自行 JSON.parse，
    # 解析失败按 0 处理。工具轮 content==""，丢掉该列会让历史消息被误判为
    # 流式中而永久转圈。NULL/空串/非法 JSON 一律透传，不做后端解析。
    tool_calls: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentToolCallResponse(BaseModel):
    id: str
    conversation_id: str
    message_id: Optional[str] = None
    tool_name: str
    arguments: dict[str, Any]
    risk_level: int
    requires_confirmation: bool
    status: str
    preview: Optional[dict[str, Any]] = None
    result: Optional[dict[str, Any]] = None
    error_message: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentExecutionStepResponse(BaseModel):
    id: str
    conversation_id: str
    user_message_id: Optional[str] = None
    assistant_message_id: Optional[str] = None
    tool_call_id: Optional[str] = None
    sequence: int
    step_type: str
    category: str
    title: str
    content: Optional[str] = None
    status: str
    detail: Optional[dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentConversationDetail(AgentConversationResponse):
    messages: list[AgentMessageResponse] = Field(default_factory=list)
    tool_calls: list[AgentToolCallResponse] = Field(default_factory=list)
    execution_steps: list[AgentExecutionStepResponse] = Field(default_factory=list)


class AgentChatRequest(BaseModel):
    conversation_id: Optional[str] = None
    message: str = Field(..., min_length=1, max_length=20000)
    page_context: dict[str, Any] = Field(default_factory=dict)
    auto_approve: bool = False


class AgentToolDecisionResponse(BaseModel):
    success: bool
    message: str
    tool_call: AgentToolCallResponse
    resources: list[str] = Field(default_factory=list)
