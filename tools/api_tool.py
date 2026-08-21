"""
企业内部API调用工具
支持OA/CRM系统的流程审批、状态查询等功能
执行模式由服务端配置决定：mock 用于开发联调，real 用于生产
"""
import json
import requests
from enum import Enum
from typing import Optional, Type, Dict, Any, List
from urllib.parse import quote
from pydantic import BaseModel, Field
import logging
from datetime import datetime

from config.settings import settings
from .base import BaseTool
from .results import (
    ToolBusinessError,
    ToolPermissionError,
    ToolResourceNotFoundError,
    ToolSystemError,
    ToolTransientError,
    ToolUnknownActionError,
    ToolValidationError,
)

logger = logging.getLogger(__name__)

# 有副作用的操作：失败时必须明确告知“未提交成功”，不能让调用方误以为已发起
_WRITE_ACTIONS = {"process_approval"}

# 真实接口返回体进入日志与 Observation 前的截断长度
_MAX_DETAIL_LENGTH = 200


class APIToolMode(str, Enum):
    """API 执行模式

    MOCK: 开发与自动化测试，返回结构化模拟数据；
    REAL: 生产真实调用，失败明确返回失败，不做任何模拟兜底。
    """

    MOCK = "mock"
    REAL = "real"


class APIToolInput(BaseModel):
    """API工具输入参数模式

    这里不接收模式开关：Mock 与 Real 的选择属于部署决策，交给模型意味着它可以
    把一次真实审批换成模拟数据。
    """
    action: str = Field(description="操作类型: process_approval, get_system_status, get_user_info, query_approval_status")
    system: str = Field(description="目标系统: OA 或 CRM")
    approval_type: Optional[str] = Field("leave", description="审批类型: leave, expense, contract, purchase 等")
    user_id: Optional[str] = Field(None, description="用户ID")
    params: Optional[Dict[str, Any]] = Field(None, description="额外参数")


class ApprovalRecord:
    """审批记录"""
    def __init__(self, approval_id: str, approval_type: str, system: str, status: str, create_time: str, **kwargs):
        self.approval_id = approval_id
        self.approval_type = approval_type
        self.system = system
        self.status = status
        self.create_time = create_time
        self.extra_data = kwargs

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "approval_type": self.approval_type,
            "system": self.system,
            "status": self.status,
            "create_time": self.create_time,
            **self.extra_data
        }


class APITool(BaseTool):
    """
    企业内部API调用工具

    功能：
    1. 发起OA/CRM流程审批（请假、报销、合同、采购等）
    2. 查询系统状态
    3. 获取用户信息
    4. 查询审批状态
    5. 按服务端配置在 Mock 与 Real 模式间切换，生产固定 Real
    """

    name: str = "api_tool"
    description: str = """
    企业内部系统API调用工具，用于与OA、CRM系统交互。
    支持的操作：
    - process_approval: 发起审批流程，需指定 system 和 approval_type
    - get_system_status: 查询系统运行状态，需指定 system
    - get_user_info: 获取用户信息，需指定 system 和 user_id
    - query_approval_status: 查询审批状态，需指定 approval_id
    调用真实系统还是模拟数据由系统配置决定，不能在参数中指定。
    调用失败时会明确返回失败，写操作失败表示请求未提交成功，不要当作已完成。
    """
    args_schema: Type[BaseModel] = APIToolInput

    _mock_approvals: Dict[str, ApprovalRecord] = {}
    _mock_users: Dict[str, Dict[str, Dict[str, Any]]] = {
        "OA": {
            "001": {"name": "张三", "department": "人事部", "position": "经理", "email": "zhangsan@company.com"},
            "002": {"name": "李四", "department": "财务部", "position": "主管", "email": "lisi@company.com"},
            "003": {"name": "王五", "department": "技术部", "position": "总监", "email": "wangwu@company.com"},
        },
        "CRM": {
            "001": {"name": "赵六", "department": "销售部", "position": "总监", "email": "zhaoliu@company.com"},
            "002": {"name": "钱七", "department": "市场部", "position": "专员", "email": "qianqi@company.com"},
        }
    }

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})

    def _execute(self, action: str, system: str, approval_type: Optional[str] = "leave",
                 user_id: Optional[str] = None, params: Optional[Dict[str, Any]] = None,
                 **kwargs) -> str:
        """执行API调用"""
        if "use_mock" in kwargs:
            logger.warning(
                "忽略入参 use_mock=%s，执行模式只由 API_TOOL_MODE 决定", kwargs.pop("use_mock")
            )
        if kwargs:
            logger.warning("忽略 api_tool 不支持的入参: %s", sorted(kwargs))

        system = (system or "").upper()
        if system not in ["OA", "CRM"]:
            raise ToolValidationError(f"不支持的系统: {system}，请使用 OA 或 CRM")

        mode = self._resolve_mode()
        if mode is APIToolMode.MOCK:
            logger.info("[Mock] %s 系统执行 %s", system, action)
            return self._mock_execute(action, system, approval_type, user_id, params)
        return self._real_execute(action, system, approval_type, user_id, params)

    @staticmethod
    def _resolve_mode() -> APIToolMode:
        """执行模式只来自服务端配置

        原实现在真实接口探测失败时自动转 Mock，于是 OA 宕机也能返回“审批成功”，
        但真实系统里没有任何单据。生产因此固定 REAL，调用失败就是失败。
        另外去掉了每次调用前的 /health 探测：它给每个请求增加一次往返，而探测
        成功也不能证明具体业务接口和当前用户权限可用。
        """
        raw = (settings.API_TOOL_MODE or "").strip().lower()
        try:
            mode = APIToolMode(raw)
        except ValueError as e:
            raise ToolSystemError(
                f"API_TOOL_MODE 配置非法: {settings.API_TOOL_MODE}，可选 mock 或 real"
            ) from e

        if settings.is_production and mode is not APIToolMode.REAL:
            raise ToolSystemError("生产环境禁止使用 Mock 模式，请设置 API_TOOL_MODE=real")
        return mode

    def _mock_execute(self, action: str, system: str, approval_type: str,
                      user_id: Optional[str], params: Optional[Dict]) -> str:
        """模拟执行API调用"""
        if action == "process_approval":
            return self._mock_process_approval(system, approval_type, params)
        elif action == "get_system_status":
            return self._mock_get_system_status(system)
        elif action == "get_user_info":
            return self._mock_get_user_info(system, user_id)
        elif action == "query_approval_status":
            approval_id = params.get("approval_id") if params else None
            return self._mock_query_approval_status(approval_id)
        else:
            raise ToolUnknownActionError(
                f"未知操作: {action}，支持: process_approval, get_system_status, get_user_info, query_approval_status"
            )

    def _mock_process_approval(self, system: str, approval_type: str, params: Optional[Dict]) -> str:
        """模拟发起审批流程"""
        approval_id = f"AP{datetime.now().strftime('%Y%m%d%H%M%S')}{hash(approval_type) % 1000:03d}"

        approval = ApprovalRecord(
            approval_id=approval_id,
            approval_type=approval_type,
            system=system,
            status="pending",
            create_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            applicant=params.get("applicant", "当前用户") if params else "当前用户",
            reason=params.get("reason", "未填写") if params else "未填写",
        )

        self._mock_approvals[approval_id] = approval

        logger.info(f"[模拟] 发起{approval_type}审批: {approval_id}")

        result = {
            "status": "success",
            "message": f"已成功在{system}系统发起{approval_type}审批流程",
            "approval_id": approval_id,
            "approval_type": approval_type,
            "system": system,
            "create_time": approval.create_time,
            "estimated_time": "2个工作日",
            "mode": "mock"
        }
        return json.dumps(result, ensure_ascii=False, indent=2)

    def _mock_get_system_status(self, system: str) -> str:
        """模拟获取系统状态"""
        status_data = {
            "OA": {
                "status": "online",
                "version": "2.3.1",
                "uptime": "15天",
                "active_users": 156,
                "pending_approvals": 23,
                "mode": "mock"
            },
            "CRM": {
                "status": "online",
                "version": "4.1.0",
                "uptime": "30天",
                "active_users": 89,
                "pending_tasks": 15,
                "mode": "mock"
            }
        }
        result = status_data.get(system, {})
        result["message"] = f"{system}系统运行正常"
        return json.dumps(result, ensure_ascii=False, indent=2)

    def _mock_get_user_info(self, system: str, user_id: Optional[str]) -> str:
        """模拟获取用户信息"""
        if not user_id:
            raise ToolValidationError("请提供 user_id 参数")

        user_info = self._mock_users.get(system, {}).get(user_id)
        if user_info:
            result = {"user_id": user_id, "system": system, **user_info, "mode": "mock"}
            return json.dumps(result, ensure_ascii=False, indent=2)
        else:
            raise ToolResourceNotFoundError(f"未找到用户 {user_id} 在 {system} 系统中的信息")

    def _mock_query_approval_status(self, approval_id: Optional[str]) -> str:
        """模拟查询审批状态"""
        if not approval_id:
            raise ToolValidationError("请提供 approval_id 参数")

        approval = self._mock_approvals.get(approval_id)
        if approval:
            result = approval.to_dict()
            result["mode"] = "mock"
            return json.dumps(result, ensure_ascii=False, indent=2)
        else:
            raise ToolResourceNotFoundError(f"未找到审批记录 {approval_id}")

    def _real_execute(self, action: str, system: str, approval_type: str,
                     user_id: Optional[str], params: Optional[Dict]) -> str:
        """真实API执行，失败一律上报，不做模拟兜底"""
        base_url = self._base_url(system)

        try:
            if action == "process_approval":
                payload = {
                    "approval_type": approval_type,
                    **(params or {})
                }
                response = self._session.post(f"{base_url}/approvals", json=payload, timeout=10)

            elif action == "get_system_status":
                response = self._session.get(f"{base_url}/status", timeout=5)

            elif action == "get_user_info":
                if not user_id:
                    raise ToolValidationError("请提供 user_id")
                response = self._session.get(f"{base_url}/users/{quote(str(user_id), safe='')}", timeout=5)

            elif action == "query_approval_status":
                approval_id = params.get("approval_id") if params else None
                if not approval_id:
                    raise ToolValidationError("请提供 approval_id")
                response = self._session.get(
                    f"{base_url}/approvals/{quote(str(approval_id), safe='')}", timeout=5
                )

            else:
                raise ToolUnknownActionError(
                    f"未知操作: {action}，支持: process_approval, get_system_status, get_user_info, query_approval_status"
                )

        except requests.exceptions.RequestException as e:
            logger.error(f"{system} 系统调用失败: {e}")
            raise ToolTransientError(
                f"{system} 系统调用失败: {e}{self._failure_hint(action)}",
                data={"system": system, "action": action},
            ) from e

        self._check_response(response, system, action)
        return self._decode_json(response, system, action)

    @staticmethod
    def _base_url(system: str) -> str:
        """获取目标系统地址，地址来自服务端配置而不是工具入参"""
        raw = settings.OA_API_BASE_URL if system == "OA" else settings.CRM_API_BASE_URL
        base_url = (raw or "").strip().rstrip("/")
        if not base_url:
            raise ToolSystemError(f"未配置 {system} 系统地址，无法执行真实调用")
        if settings.is_production and ("localhost" in base_url or "127.0.0.1" in base_url):
            raise ToolSystemError(
                f"{system} 系统地址仍指向本地开发环境: {base_url}，生产环境必须配置真实地址"
            )
        return base_url

    def _check_response(self, response: requests.Response, system: str, action: str) -> None:
        """按状态码分类错误

        原来统一走 raise_for_status，401/403 也会被归为可重试的暂时性故障，
        触发无意义的重试。这里按“调用方应该怎么处理”区分。
        """
        status = response.status_code
        if status < 400:
            return

        detail = self._response_detail(response)
        hint = self._failure_hint(action)
        error_data = {"system": system, "action": action, "status_code": status}

        if status in (401, 403):
            raise ToolPermissionError(
                f"{system} 系统拒绝访问（HTTP {status}）：{detail}{hint}", data=error_data
            )
        if status == 404:
            raise ToolResourceNotFoundError(
                f"{system} 系统未找到目标资源（HTTP 404）：{detail}", data=error_data
            )
        if status in (408, 429, 502, 503, 504):
            retry_after = response.headers.get("Retry-After")
            wait_hint = f"，请在 {retry_after}s 后重试" if retry_after else ""
            raise ToolTransientError(
                f"{system} 系统暂时不可用（HTTP {status}）：{detail}{wait_hint}{hint}",
                data={**error_data, "retry_after": retry_after},
            )
        if status < 500:
            raise ToolBusinessError(
                f"{system} 系统拒绝了该请求（HTTP {status}）：{detail}{hint}", data=error_data
            )
        raise ToolSystemError(
            f"{system} 系统内部错误（HTTP {status}）：{detail}{hint}", data=error_data
        )

    def _decode_json(self, response: requests.Response, system: str, action: str) -> str:
        """解析真实接口响应，非 JSON 视为对接异常而不是成功"""
        try:
            payload = response.json()
        except ValueError as e:
            raise ToolSystemError(
                f"{system} 系统返回内容不是合法 JSON：{self._response_detail(response)}",
                data={"system": system, "action": action},
            ) from e
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _response_detail(response: requests.Response) -> str:
        """截断响应体，避免把大段内容或敏感信息带进 Observation 与日志"""
        text = (response.text or "").strip().replace("\n", " ")
        if len(text) > _MAX_DETAIL_LENGTH:
            return text[:_MAX_DETAIL_LENGTH] + "..."
        return text or "无响应内容"

    @staticmethod
    def _failure_hint(action: str) -> str:
        if action in _WRITE_ACTIONS:
            return "；该请求未提交成功，真实系统中没有产生单据，不要当作已发起"
        return "；本次查询未取得结果"

    def list_approval_types(self, system: str) -> List[str]:
        """获取支持的审批类型"""
        common_types = ["leave", "expense", "contract", "purchase", "travel", "overtime"]
        if system.upper() == "OA":
            return common_types + ["resign", "training"]
        else:
            return common_types + ["contract_sign", "customer_visit"]
