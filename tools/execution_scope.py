"""
工具层可信上下文绑定

LangChain 只把 LLM 生成的参数交给工具，因此工具不能从入参读取租户、用户和
会话：LLM 可以伪造，Planner 也可能整个漏传。调用方在执行工具前把服务端鉴权层
构造的 ExecutionContext 绑定到当前执行流，工具只从这里获取身份。

使用 contextvars 而不是工具实例属性：ContextVar 的值按线程与 asyncio 任务隔离，
注册中心里的共享工具单例不会在并发请求之间互相覆盖身份。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Iterator, Optional

from .results import ToolSystemError

if TYPE_CHECKING:
    # 仅用于类型标注，避免 tools 与 agent_core 之间产生运行时循环导入
    from agent_core.context import ExecutionContext

_current_context: ContextVar[Optional["ExecutionContext"]] = ContextVar(
    "tool_execution_context", default=None
)


@contextmanager
def bind_execution_context(context: "ExecutionContext") -> Iterator["ExecutionContext"]:
    """绑定当前执行流的上下文，退出时恢复原值以支持步骤级嵌套绑定"""
    token = _current_context.set(context)
    try:
        yield context
    finally:
        _current_context.reset(token)


def current_execution_context() -> Optional["ExecutionContext"]:
    """获取当前绑定的上下文，未绑定时返回 None"""
    return _current_context.get()


def require_execution_context() -> "ExecutionContext":
    """获取当前上下文

    未绑定说明调用方接线有误。此时直接失败，而不是退回到所有请求共用的默认
    身份——后者会让不同用户的数据落进同一个作用域。
    """
    context = _current_context.get()
    if context is None:
        raise ToolSystemError(
            "工具执行缺少可信上下文，调用方需先使用 bind_execution_context 绑定 ExecutionContext"
        )
    return context
