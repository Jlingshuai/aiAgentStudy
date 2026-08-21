"""
执行上下文
由服务端鉴权层创建，贯穿 Router、Planner、ReAct、Tool、Memory、Audit 全链路

安全约束：上下文中的身份、租户与权限字段一律不接受 LLM 或用户请求体的输入，
只能由可信调用方（API 鉴权、后台任务、测试夹具）显式构造。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, FrozenSet, Iterable, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings

DEFAULT_TENANT_ID = "default"
ANONYMOUS_USER_ID = "anonymous"

# 工具与业务动作所需权限
PERM_KNOWLEDGE_READ = "knowledge:read"
PERM_DATA_ANALYZE = "data:analyze"
PERM_DOCUMENT_WRITE = "document:write"
PERM_SYSTEM_QUERY = "system:query"
PERM_APPROVAL_SUBMIT = "approval:submit"

# 未接入企业 SSO/RBAC 之前的默认授权集合，仅包含只读与本地产物类操作
DEFAULT_PERMISSIONS: FrozenSet[str] = frozenset(
    {
        PERM_KNOWLEDGE_READ,
        PERM_DATA_ANALYZE,
        PERM_DOCUMENT_WRITE,
        PERM_SYSTEM_QUERY,
    }
)


class ContextPermissionError(PermissionError):
    """上下文缺少所需权限"""

    def __init__(self, permission: str, context: "ExecutionContext"):
        self.permission = permission
        self.execution_id = context.execution_id
        super().__init__(f"缺少权限: {permission}")


class BudgetExceededError(RuntimeError):
    """执行预算耗尽（时间 / 工具调用次数 / Token）"""

    def __init__(self, kind: str, limit: Any, used: Any):
        self.kind = kind
        self.limit = limit
        self.used = used
        super().__init__(f"{kind} 预算已耗尽: 上限 {limit}, 已使用 {used}")


class ExecutionContext(BaseModel):
    """单次 Agent 执行的可信上下文"""

    model_config = ConfigDict(frozen=True)

    execution_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tenant_id: str = DEFAULT_TENANT_ID
    user_id: str = ANONYMOUS_USER_ID
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    permissions: FrozenSet[str] = DEFAULT_PERMISSIONS
    idempotency_key: str = Field(default_factory=lambda: str(uuid.uuid4()))
    started_at: datetime = Field(default_factory=datetime.now)
    deadline: Optional[datetime] = None
    token_budget: int = 0
    tool_budget: int = 0
    step_id: Optional[str] = None

    @classmethod
    def create(
        cls,
        *,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        permissions: Optional[Iterable[str]] = None,
        request_id: Optional[str] = None,
        max_seconds: Optional[int] = None,
        token_budget: Optional[int] = None,
        tool_budget: Optional[int] = None,
    ) -> "ExecutionContext":
        """由可信调用方构造上下文，未显式给出的预算取配置默认值"""
        started_at = datetime.now()
        seconds = max_seconds if max_seconds is not None else settings.MAX_EXECUTION_SECONDS
        return cls(
            request_id=request_id or str(uuid.uuid4()),
            tenant_id=tenant_id or DEFAULT_TENANT_ID,
            user_id=user_id or ANONYMOUS_USER_ID,
            session_id=session_id or str(uuid.uuid4()),
            permissions=frozenset(permissions) if permissions is not None else DEFAULT_PERMISSIONS,
            started_at=started_at,
            # 0 表示不限制执行时间；负值视为已过期，便于测试与强制中止
            deadline=started_at + timedelta(seconds=seconds) if seconds != 0 else None,
            token_budget=token_budget if token_budget is not None else settings.MAX_TOKENS_PER_EXECUTION,
            tool_budget=tool_budget if tool_budget is not None else settings.MAX_TOOL_CALLS,
        )

    def for_step(self, step_id: str) -> "ExecutionContext":
        """派生步骤级上下文，幂等键随步骤唯一化以避免重试产生重复副作用"""
        return self.model_copy(
            update={
                "step_id": step_id,
                "idempotency_key": f"{self.execution_id}:{step_id}",
            }
        )

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def require_permission(self, permission: str) -> None:
        if not self.has_permission(permission):
            raise ContextPermissionError(permission, self)

    def remaining_seconds(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return (self.deadline - datetime.now()).total_seconds()

    def is_expired(self) -> bool:
        remaining = self.remaining_seconds()
        return remaining is not None and remaining <= 0

    def audit_fields(self) -> Dict[str, Any]:
        """写入日志与审计记录的字段，不包含权限明细"""
        return {
            "execution_id": self.execution_id,
            "request_id": self.request_id,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "step_id": self.step_id,
        }


class BudgetTracker:
    """按执行累计工具调用与 Token 消耗，超出上下文预算即中止"""

    def __init__(self, context: ExecutionContext):
        self._context = context
        self.tool_calls = 0
        self.tokens = 0

    def check_deadline(self) -> None:
        if self._context.is_expired():
            raise BudgetExceededError(
                "执行时间",
                f"{settings.MAX_EXECUTION_SECONDS}s (截止 {self._context.deadline:%H:%M:%S})",
                f"超出 {abs(self._context.remaining_seconds()):.1f}s",
            )

    def consume_tool_call(self, count: int = 1) -> None:
        self.check_deadline()
        limit = self._context.tool_budget
        if limit > 0 and self.tool_calls + count > limit:
            raise BudgetExceededError("工具调用次数", limit, self.tool_calls + count)
        self.tool_calls += count

    def consume_tokens(self, count: int) -> None:
        limit = self._context.token_budget
        if limit > 0 and self.tokens + count > limit:
            raise BudgetExceededError("Token", limit, self.tokens + count)
        self.tokens += count

    def snapshot(self) -> Dict[str, int]:
        return {"tool_calls": self.tool_calls, "tokens": self.tokens}
