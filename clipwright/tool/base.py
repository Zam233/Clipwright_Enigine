"""工具基类和接口定义。

所有 BaseTool 子类须实现 execute() 并设置 name/description。
ToolRegistry 通过 name 进行注册和分发。

LLM 工具调用支持：
- to_llm_tool(): 将工具转换为 Anthropic/OpenAI tool schema
- AgentToolkit: 编译一组工具供 Agent 使用
"""

from __future__ import annotations

import os
import shutil
from abc import ABC, abstractmethod
from typing import Any, Optional

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.utils.type_utils import infer_parameters_from_signature


def _json_type(py_type: str) -> str:
    """Python 类型名 → JSON Schema 类型名。"""
    mapping = {
        "str": "string", "string": "string",
        "int": "integer", "integer": "integer",
        "float": "number", "number": "number",
        "bool": "boolean", "boolean": "boolean",
        "list": "array", "tuple": "array", "array": "array",
        "dict": "object", "object": "object",
    }
    return mapping.get(py_type.lower(), "string") if isinstance(py_type, str) else "string"


def normalize_agent_target(agent_name: str) -> str:
    """将 Agent 名称/角色变体归一化为统一标识（供插件 `supported_agents` 声明匹配）。

    示例：
    - ``"material_agent"`` / ``"stage:material"`` / ``"material"`` → ``"material"``
    - ``"scene:A01"`` / ``"scene_subagent"`` → ``"scene"``
    - ``"master_agent"`` / ``"main"`` / ``"master"`` → ``"master"``
    - ``"*"`` / ``"all"`` → ``"*"``
    """
    raw = str(agent_name or "").strip().lower()
    if not raw:
        return ""
    if raw in ("*", "all"):
        return "*"
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        if prefix == "scene":
            return "scene"
        if prefix == "stage" and rest:
            raw = rest
        elif prefix:
            raw = prefix
    if raw.endswith("_agent"):
        raw = raw[: -len("_agent")]
    if raw in ("main", "coordinator"):
        return "master"
    if raw.startswith("scene"):
        return "scene"
    return raw


class BaseTool(ABC):
    """原子能力工具基类。"""

    name: str = ""
    description: str = ""
    # 工具依赖的外部命令（如 ffmpeg），用于可用性检测
    dependencies: list[str] = []
    # 是否可被 Agent 的 LLM tool-use 调用。
    # 插件注册工具时若希望 Agent 能主动调用（如 ai_image_generate），
    # 置为 True；纯编排路径工具（如 video_trim）保持默认 False。
    agent_callable: bool = False
    #: 语义能力名（见 ``clipwright.tool.capabilities``）。声明后该工具自动成为
    #: 该能力的候选，Agent 无需知道工具叫什么——插件因此可以"接管"一个能力，
    #: 而不必修改 Agent 源码。空串 = 不参与能力解析（只能按名字调用）。
    capability: str = ""
    #: 同能力的候选优先级（大的优先；同档按注册顺序）。
    capability_priority: int = 0
    #: **权限档位自声明**（2026-10-31 用户裁定：能力/工具必须可插拔，不能写死在 engine）。
    #:
    #: 取值：``read`` / ``write_local`` / ``costly`` / ``dangerous``（PRD F2 四级）。
    #: 声明后 `capability_matrix` 直接采用它，**不需要**再去引擎里的
    #: `capability_matrix.TIER_MAP` 手工裁档位——旧实现里"新增工具忘了改 TIER_MAP"
    #: 会让整个主 agent 工具面构建失败（`CapabilityMatrixError`），那正是写死的代价。
    #: 空串 = 回落到 `TIER_MAP`（内置工具的历史覆盖表）；两者都没有按原策略处理
    #: （内置漏档位仍硬失败、插件工具降级不出现在工具面）。
    permission_tier: str = ""
    #: 该工具支持 `dry_run` 结构预检（预览模式下降级为只读校验）。
    dry_run_capable: bool = False
    #: **插件工具主动声明支持的 Agent 列表**（反向控制白名单，取代在 Agent 源码写死插件工具名）。
    #:
    #: 约定：标准 Agent/角色名，如 ``("master", "material", "animation", "scene")``
    #: （兼容 ``*_agent`` 后缀；``"*"`` 表示全部满足权限档位的 Agent）。
    #: Engine 层 Agent 的 ``tool_whitelist`` 只写内置引擎工具，插件工具通过本字段在插件端
    #: 主动宣告「我服务哪些 Agent」，装卸即时生效。
    supported_agents: tuple[str, ...] = ()

    def supports_agent(self, agent_name: str) -> bool:
        """判断本工具是否声明支持指定 Agent（按归一化角色名匹配）。"""
        declared = getattr(self, "supported_agents", ()) or ()
        if not declared:
            return False
        target = normalize_agent_target(agent_name)
        if not target:
            return False
        norm_declared = {normalize_agent_target(a) for a in declared if str(a or "").strip()}
        return "*" in norm_declared or target in norm_declared

    @abstractmethod
    async def execute(self, **kwargs: Any) -> Any:
        """执行工具操作。"""
        ...

    def is_available(self) -> bool:
        """检查工具在当前环境是否可用（依赖是否满足）。

        ffmpeg/ffprobe 用工具层同一套解析（配置项 → PATH → WinGet 等安装目录），
        与 `resolve_ffmpeg()`/`resolve_ffprobe()` 保持一致——旧实现只看
        `shutil.which`，配置/非 PATH 安装时工具会被误判为不可用（审计 P2）。
        """
        if not self.dependencies:
            return True
        for cmd in self.dependencies:
            if cmd in ("ffmpeg", "ffprobe"):
                try:
                    from clipwright.tool.video import resolve_ffmpeg, resolve_ffprobe

                    path = resolve_ffmpeg() if cmd == "ffmpeg" else resolve_ffprobe()
                    if (os.path.isabs(path) and os.path.exists(path)) or shutil.which(path):
                        continue
                    return False
                except Exception:  # noqa: BLE001 — 解析失败按缺失处理
                    return False
            if shutil.which(cmd) is None:
                return False
        return True

    def to_llm_tool(self, fmt: str = "anthropic") -> dict[str, Any]:
        """将工具定义转换为 LLM API 可识别的 tool schema。

        Args:
            fmt: "anthropic" | "openai"

        Returns:
            Anthropic Messages API tool 格式或 OpenAI tool 格式的 dict。
        """
        params = self._infer_parameters()
        # 插件工具常把参数声明在类属性 `parameters_schema` 上（execute 是
        # `**kwargs` 签名，推断不出来）。旧实现完全忽略它 → 模型看到的是
        # `properties: {}`，付费生成类工具连 prompt 都传不进来（审计 P1）。
        declared = getattr(self, "parameters_schema", None)
        if isinstance(declared, dict) and (declared.get("properties") or declared.get("required")):
            input_schema: dict[str, Any] = {
                "type": "object",
                "properties": dict(declared.get("properties") or {}),
            }
            if declared.get("required"):
                input_schema["required"] = list(declared["required"])
        else:
            input_schema = {
                "type": "object",
                "properties": {},
            }
            required: list[str] = []
            for pname, pinfo in params.items():
                if pname in ("kwargs", "self"):
                    continue
                ptype = pinfo.get("type", "string")
                input_schema["properties"][pname] = {
                    "type": _json_type(ptype),
                    "description": pinfo.get("description", ""),
                }
                if pinfo.get("required", False):
                    required.append(pname)
            if required:
                input_schema["required"] = required

        if fmt == "openai":
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": input_schema,
                },
            }

        # Anthropic 默认格式
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": input_schema,
        }

    def _infer_parameters(self) -> dict[str, dict[str, Any]]:
        """从 execute() 方法签名推断参数信息（带缓存）。"""
        if not hasattr(self, "_param_cache"):
            self._param_cache: dict[str, dict[str, Any]] | None = None
        if self._param_cache is None:
            self._param_cache = infer_parameters_from_signature(self.execute)
        return self._param_cache


class AgentToolkit:
    """Agent 工具包 — 编译一组工具供 LLM Agent 使用。

    封装 ToolRegistry 的查询 + 执行，暴露给 LLM Agent 的 execute() 方法。
    """

    def __init__(
        self,
        tool_names: list[str],
        fmt: str = "anthropic",
    ) -> None:
        """初始化工具包。

        Args:
            tool_names: 要包含的工具名列表（来自 ToolRegistry）
            fmt: llm tool schema 格式
        """
        from clipwright.tool.registry import ToolRegistry

        self._tools: dict[str, BaseTool] = {}
        for name in tool_names:
            tool = ToolRegistry.get(name)
            if tool is not None and tool.is_available():
                self._tools[name] = tool
        self._fmt = fmt

    @property
    def llm_tools(self) -> list[dict[str, Any]]:
        """获取 LLM API 可用的 tool schemas。"""
        return [t.to_llm_tool(self._fmt) for t in self._tools.values()]

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    @property
    def available(self) -> bool:
        return len(self._tools) > 0

    async def execute_tool_call(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> ToolExecResult:
        """执行来自 LLM tool_call 的工具请求。"""
        from clipwright.tool.registry import ToolRegistry

        return await ToolRegistry.execute(tool_name, **tool_input)
