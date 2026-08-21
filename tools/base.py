"""
工具基类定义
所有自定义工具都继承自 LangChain 的 BaseTool
"""
import logging
from abc import abstractmethod
from typing import Any

from langchain_core.tools import BaseTool as LangChainBaseTool

from .results import (
    ToolError,
    ToolErrorCode,
    ToolResult,
    ToolTransientError,
)

logger = logging.getLogger(__name__)

# 用于兜底分类的暂时性故障异常名，避免依赖具体第三方库
_TRANSIENT_EXCEPTION_NAMES = {
    "Timeout",
    "ConnectTimeout",
    "ReadTimeout",
    "ConnectionError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "TimeoutError",
    "OperationalError",
}


class BaseTool(LangChainBaseTool):
    """
    工具基类，扩展了 LangChain BaseTool

    子类需要实现：
    - name: 工具名称
    - description: 工具描述
    - _execute: 具体的业务逻辑，返回 str 或 ToolResult；失败时抛出 ToolError 子类
    - args_schema: Pydantic 参数模型（可选）

    错误处理约定：
    - 失败不再返回普通字符串，而是统一封装为 ToolResult(success=False)
    - Observation 文本带显式失败标记，避免 LLM 把错误当作有效数据
    - 调用方可用 execute_structured() 拿到结构化结果做判断与审计
    """

    def execute_structured(self, *args: Any, **kwargs: Any) -> ToolResult:
        """执行工具并返回结构化结果，供 Planner、Reflection 与审计使用"""
        try:
            outcome = self._execute(*args, **kwargs)
        except ToolError as e:
            logger.warning(
                "工具 %s 执行失败: code=%s message=%s", self.name, e.code, e.message
            )
            return e.to_result(tool_name=self.name)
        except Exception as e:
            result = self._classify_unexpected(e).to_result(tool_name=self.name)
            # 未预期异常保留堆栈用于排障，对外只暴露脱敏后的摘要
            logger.error(
                "工具 %s 出现未预期异常: code=%s", self.name, result.code, exc_info=True
            )
            return result

        if isinstance(outcome, ToolResult):
            if outcome.tool_name is None:
                outcome = outcome.model_copy(update={"tool_name": self.name})
            return outcome
        return ToolResult.ok(data=outcome, tool_name=self.name)

    def _classify_unexpected(self, error: Exception) -> ToolError:
        """把未预期异常归类，网络与超时类判为可重试"""
        if type(error).__name__ in _TRANSIENT_EXCEPTION_NAMES:
            return ToolTransientError(f"{self.name} 依赖服务暂时不可用: {error}")
        wrapped = ToolError(f"{self.name} 执行出错: {error}")
        wrapped.code = ToolErrorCode.SYSTEM_ERROR
        return wrapped

    def _run(self, *args: Any, **kwargs: Any) -> str:
        """LangChain 调用入口，返回渲染后的 Observation 文本"""
        return self.execute_structured(*args, **kwargs).render()

    async def _arun(self, *args: Any, **kwargs: Any) -> str:
        """异步执行（默认调用同步方法）"""
        return self._run(*args, **kwargs)

    @abstractmethod
    def _execute(self, *args, **kwargs) -> Any:
        """子类实现具体的工具逻辑，返回 str 或 ToolResult"""
        pass
