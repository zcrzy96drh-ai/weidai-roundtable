"""
请求模型（审计修复#23：从 server.py 拆出，供 server 与 routers 共用，避免循环导入）
"""
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

# 第十一轮修复（P0-1）：消息入口限长——安全扫描与群聊链路的正则回溯防护第一道闸
_MESSAGE_MAX_CHARS = 65536


class ChatRequest(BaseModel):
    message: str
    active_models: list[str] = []   # 空默认：由前端从已配置模型动态加载
    moderator: str = ""             # 空默认：无硬编码品牌，由前端/后端从已配置模型选择
    max_rounds: int = 60
    mode: str = "normal"  # "normal" | "dispatch"
    strategy: dict = {}            # 协作策略：moderator_interval/moderator_max/max_turns_per_agent/max_total_messages
    include_history: bool = True   # 继续已有会话时注入历史摘要

    @field_validator("message")
    @classmethod
    def _limit_message_len(cls, v):
        # 第十一轮修复（P0-1）：上限 64KB——超长文本请走文件上传（文件路径有独立隔离）
        if len(v or "") > _MESSAGE_MAX_CHARS:
            raise ValueError("消息过长（上限 64KB），超长文本请改用文件上传")
        return v


class SessionCreate(BaseModel):
    name: str = ""
    active_models: list[str] = []   # 空默认：由前端从已配置模型动态加载
    moderator: str = ""             # 空默认：无硬编码品牌


class InterjectRequest(BaseModel):
    message: str
    directive: bool = False   # P1-5：true = 最高优先级指令，立即分发
    # N9/N20：引用追问 / 定向追问。二者共用同一条插话通道，只在服务端组合文案时
    # 分叉（N9 带引用块锚定「那条消息」，N20 只锚定「那个人」），故字段可选、
    # 不传时行为与既有插话完全一致（向后兼容）。
    ref_mid: Optional[str] = None   # N9：被引用的消息 id（messages.id）
    target: Optional[str] = None    # N20：追问对象（前端消息 speaker 字段：匿名 alias / backend id / 显示名）

    @field_validator("message")
    @classmethod
    def _limit_interject_len(cls, v):
        if len(v or "") > _MESSAGE_MAX_CHARS:  # 第十一轮修复（P0-1）：与 /api/chat 同限
            raise ValueError("消息过长（上限 64KB），超长文本请改用文件上传")
        return v


class RetryAgentRequest(BaseModel):
    speaker: str            # N4：要重试的成员 backend id（前端从 agent_error 帧带回）


class SessionPatch(BaseModel):
    """N10：会话重命名 / 置顶。两者都是可选字段，不传 = 不改（部分更新语义）。"""
    name: Optional[str] = None
    pinned: Optional[bool] = None


class TaskPatch(BaseModel):
    # 第十一轮修复（P2-3）：非法值此前被 task_manager 静默忽略（PATCH 返回 200）——
    # 改 Literal 校验，非法值直接 422
    status: Optional[Literal["pending", "in_progress", "done", "failed"]] = None
    assignee: Optional[str] = None
    priority: Optional[Literal["high", "medium", "low"]] = None


class MessagePatch(BaseModel):
    # P1-5：编辑 Agent 消息；2026-10-06 审查修复：补输入上限（此前绕过 64KB 闸门）
    content: str = Field(max_length=65536)


class TaskCreate(BaseModel):
    """N23：手动创建任务（来源可以是「从总结生成」确认后的候选，也可以是手输）"""
    title: str
    description: str = ""
    assignee: str = ""
    priority: str = "medium"   # high|medium|low
    depends_on: list[int] = []


class KnowledgeDeleteRequest(BaseModel):
    """知识库管理：按落库 key 批量删除已生成条目（前端「知识库管理」多选删除）"""
    keys: list[str]   # kb_summaries.session_id，形如 sel-<sha1>

    @field_validator("keys")
    @classmethod
    def _limit_keys(cls, v):
        if not v:
            raise ValueError("未指定要删除的知识库条目")
        if len(v) > 200:
            raise ValueError("单次最多删除 200 条")
        return v


class SelectionSummarizeRequest(BaseModel):
    session_ids: list[str]  # 知识库勾选总结：要一起总结的会话 id 列表
    force: bool = False     # 第十一轮修复（P3-10）：已有完成总结时不重复烧 LLM（「重新生成」传 true）

    @field_validator("session_ids")
    @classmethod
    def _limit_session_ids(cls, v):
        # 第十轮 UX 修复（甲-2）：与 knowledge.KB_SELECTION_MAX_SESSIONS=60 对齐——
        # 此前 200 与路由层 60 两个数字互相矛盾，61~200 个绕过这里到路由才报 400
        if len(v) > 60:
            raise ValueError("单次勾选会话数不超过 60")
        return v
