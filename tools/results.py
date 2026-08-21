"""
工具执行结果与错误分类

设计目标：工具失败不能再以普通字符串返回，否则 ReAct 与 Planner 会把错误
当成一次正常的 Observation，导致失败被记录为成功。所有工具统一返回
ToolResult，失败带明确 code 与 retryable，供 Reflection 与审计判断。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class ToolErrorCode:
    """工具错误码

    分类依据是“调用方应该怎么处理”，而不是异常类型本身。
    """

    # 参数与输入问题：修正参数后可重试一次
    INVALID_PARAMS = "INVALID_PARAMS"
    UNKNOWN_ACTION = "UNKNOWN_ACTION"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    MISSING_PRECONDITION = "MISSING_PRECONDITION"

    # 资源问题：不应盲目重试，需要用户补充或确认
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"

    # 权限问题：不可重试
    PERMISSION_DENIED = "PERMISSION_DENIED"

    # 业务规则拒绝：不可重试
    BUSINESS_REJECTED = "BUSINESS_REJECTED"

    # 暂时性故障：可退避重试
    TRANSIENT_ERROR = "TRANSIENT_ERROR"

    # 系统与未知故障：默认不自动重试
    SYSTEM_ERROR = "SYSTEM_ERROR"


class ToolResult(BaseModel):
    """工具统一返回结构"""

    success: bool
    code: str = "OK"
    message: str = ""
    data: Optional[Any] = None
    retryable: bool = False
    tool_name: Optional[str] = None
    execution_id: Optional[str] = None
    step_id: Optional[str] = None

    @classmethod
    def ok(cls, message: str = "", data: Any = None, **kwargs: Any) -> "ToolResult":
        return cls(success=True, code="OK", message=message, data=data, **kwargs)

    @classmethod
    def fail(cls, code: str, message: str, retryable: bool = False, **kwargs: Any) -> "ToolResult":
        return cls(success=False, code=code, message=message, retryable=retryable, **kwargs)

    def render(self) -> str:
        """渲染为交给 LLM 的 Observation 文本

        成功时直接给出内容，失败时带显式错误标记，避免模型把错误当作有效数据继续推理。
        """
        if self.success:
            if isinstance(self.data, str) and self.data:
                return self.data
            if self.data is not None:
                return json.dumps(self.data, ensure_ascii=False, indent=2)
            return self.message
        retry_hint = "可重试" if self.retryable else "不可重试"
        return f"[工具执行失败 code={self.code} {retry_hint}] {self.message}"

    def audit_fields(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "code": self.code,
            "tool_name": self.tool_name,
            "execution_id": self.execution_id,
            "step_id": self.step_id,
        }


class ToolError(Exception):
    """工具异常基类，携带错误码与可重试标记"""

    code: str = ToolErrorCode.SYSTEM_ERROR
    retryable: bool = False

    def __init__(self, message: str, *, data: Any = None):
        super().__init__(message)
        self.message = message
        self.data = data

    def to_result(self, tool_name: Optional[str] = None) -> ToolResult:
        return ToolResult.fail(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            data=self.data,
            tool_name=tool_name,
        )


class ToolValidationError(ToolError):
    """参数非法或缺少前置条件"""

    code = ToolErrorCode.INVALID_PARAMS


class ToolUnknownActionError(ToolError):
    """请求了工具不支持的操作"""

    code = ToolErrorCode.UNKNOWN_ACTION


class ToolPreconditionError(ToolError):
    """缺少前置步骤，例如未先读取数据"""

    code = ToolErrorCode.MISSING_PRECONDITION


class ToolResourceNotFoundError(ToolError):
    """目标文件、记录或对象不存在"""

    code = ToolErrorCode.RESOURCE_NOT_FOUND


class ToolUnsupportedFormatError(ToolError):
    """不支持的文件或数据格式"""

    code = ToolErrorCode.UNSUPPORTED_FORMAT


class ToolPermissionError(ToolError):
    """缺少执行该操作的权限"""

    code = ToolErrorCode.PERMISSION_DENIED


class ToolBusinessError(ToolError):
    """业务规则拒绝，例如审批状态不允许"""

    code = ToolErrorCode.BUSINESS_REJECTED


class ToolTransientError(ToolError):
    """暂时性故障，例如超时、限流、连接中断"""

    code = ToolErrorCode.TRANSIENT_ERROR
    retryable = True


class ToolSystemError(ToolError):
    """工具内部或依赖系统故障"""

    code = ToolErrorCode.SYSTEM_ERROR
