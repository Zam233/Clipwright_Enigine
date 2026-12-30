"""CLI Bridge HTTP + SSE 传输层与退出码协议（M3-02 · CLI-04）。

配置优先级：命令行参数 `--url`/`--token` > 环境变量 `CLIPWRIGHT_API_URL`/`CLIPWRIGHT_API_TOKEN`
> `~/.clipwright/cli.json` > 默认 `http://localhost:8080`。

标准退出码：
- 0：成功
- 2：参数/用法错误
- 3：鉴权失败或权限拒绝（401 / 403 / dangerous 工具拦截）
- 4：后端不可达或网络超时
- 5：业务/任务失败或等待人工确认（waiting_user）
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx

EXIT_OK = 0
EXIT_INVALID_ARGS = 2
EXIT_AUTH_DENIED = 3
EXIT_CONNECTION_ERROR = 4
EXIT_TASK_FAILED = 5

DEFAULT_API_URL = "http://localhost:8080"


class CliError(Exception):
    """带结构化错误码与退出码的 CLI 异常。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cli_error",
        exit_code: int = EXIT_TASK_FAILED,
        status: int | None = None,
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code
        self.status = status
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.status is not None:
            err["status"] = self.status
        if self.detail is not None:
            err["detail"] = self.detail
        return {"ok": False, "error": err}


@dataclass(frozen=True)
class CliConnectionConfig:
    base_url: str
    token: str = ""
    timeout_sec: float = 120.0


def _load_cli_config_file() -> dict[str, Any]:
    cfg_path = Path.home() / ".clipwright" / "cli.json"
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def resolve_connection(
    *,
    url: str = "",
    token: str = "",
    timeout_sec: float = 120.0,
) -> CliConnectionConfig:
    file_cfg = _load_cli_config_file()
    eff_url = (
        str(url or "").strip()
        or str(os.environ.get("CLIPWRIGHT_API_URL") or "").strip()
        or str(file_cfg.get("url") or file_cfg.get("api_url") or "").strip()
        or DEFAULT_API_URL
    ).rstrip("/")
    eff_token = (
        str(token or "").strip()
        or str(os.environ.get("CLIPWRIGHT_API_TOKEN") or "").strip()
        or str(file_cfg.get("token") or file_cfg.get("api_token") or "").strip()
    )
    return CliConnectionConfig(
        base_url=eff_url,
        token=eff_token,
        timeout_sec=max(1.0, float(timeout_sec or 120.0)),
    )


def load_json_arg(raw: str | None, *, default: Any = None) -> Any:
    """解析 JSON 字符串、`@path/to/file.json` 或 `-`（从 stdin 读取）。"""
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    if text == "-":
        text = sys.stdin.read()
    elif text.startswith("@"):
        file_path = Path(text[1:]).expanduser()
        if not file_path.is_file():
            raise CliError(
                f"JSON 参数文件不存在: {file_path}",
                code="invalid_args",
                exit_code=EXIT_INVALID_ARGS,
            )
        text = file_path.read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(
            f"JSON 参数解析失败: {exc}",
            code="invalid_args",
            exit_code=EXIT_INVALID_ARGS,
        ) from exc


class ClipwrightHttpClient:
    """面向 Clipwright 后端的同步 HTTP + SSE 客户端（支持测试注入 httpx.BaseTransport）。"""

    def __init__(
        self,
        config: CliConnectionConfig,
        *,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.config = config
        headers: dict[str, str] = {"Accept": "application/json"}
        if config.token:
            headers["Authorization"] = f"Bearer {config.token}"
        self._client = httpx.Client(
            base_url=config.base_url,
            headers=headers,
            timeout=config.timeout_sec,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ClipwrightHttpClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _handle_http_error(self, resp: httpx.Response) -> None:
        status = resp.status_code
        detail: Any = None
        try:
            body = resp.json()
            detail = body.get("detail", body) if isinstance(body, dict) else body
        except Exception:  # noqa: BLE001
            detail = (resp.text or "").strip()[:400]

        msg = detail if isinstance(detail, str) and detail else f"HTTP {status}"
        if status in (401, 403):
            raise CliError(
                f"鉴权或权限拒绝 ({status}): {msg}",
                code="auth_denied",
                exit_code=EXIT_AUTH_DENIED,
                status=status,
                detail=detail,
            )
        if status in (400, 422):
            raise CliError(
                f"请求参数错误 ({status}): {msg}",
                code="invalid_args",
                exit_code=EXIT_INVALID_ARGS,
                status=status,
                detail=detail,
            )
        raise CliError(
            f"后端返回错误 ({status}): {msg}",
            code="api_error",
            exit_code=EXIT_TASK_FAILED,
            status=status,
            detail=detail,
        )

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        data: Any = None,
    ) -> Any:
        try:
            resp = self._client.request(
                method.upper(),
                path,
                params=params,
                json=json_body,
                files=files,
                data=data,
            )
        except httpx.TimeoutException as exc:
            raise CliError(
                f"请求超时 ({self.config.base_url}{path}): {exc}",
                code="connection_timeout",
                exit_code=EXIT_CONNECTION_ERROR,
            ) from exc
        except httpx.HTTPError as exc:
            raise CliError(
                f"无法连接 Clipwright 后端 ({self.config.base_url}{path}): {exc}",
                code="connection_error",
                exit_code=EXIT_CONNECTION_ERROR,
            ) from exc

        if resp.status_code >= 400:
            self._handle_http_error(resp)
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text}

    def download_file(self, path: str, dest: Path, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._client.stream("GET", path, params=params) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self._handle_http_error(resp)
                total = 0
                with dest.open("wb") as fh:
                    for chunk in resp.iter_bytes():
                        fh.write(chunk)
                        total += len(chunk)
        except httpx.HTTPError as exc:
            raise CliError(
                f"文件下载失败 ({path}): {exc}",
                code="connection_error",
                exit_code=EXIT_CONNECTION_ERROR,
            ) from exc
        return {"saved_to": str(dest.resolve()), "bytes": total}

    def stream_sse(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """消费后端 SSE 流并逐事件解析为字典（自动忽略 ping/注释行）。"""
        try:
            with self._client.stream(
                "GET",
                path,
                params=params,
                headers={"Accept": "text/event-stream"},
            ) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self._handle_http_error(resp)
                event_name = ""
                data_lines: list[str] = []
                for raw_line in resp.iter_lines():
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        if data_lines:
                            joined = "\n".join(data_lines)
                            try:
                                parsed = json.loads(joined)
                                if isinstance(parsed, dict):
                                    if event_name and "event" not in parsed:
                                        parsed["event"] = event_name
                                    yield parsed
                                else:
                                    yield {"event": event_name or "message", "data": parsed}
                            except json.JSONDecodeError:
                                yield {"event": event_name or "message", "raw": joined}
                        event_name = ""
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:
                    joined = "\n".join(data_lines)
                    try:
                        parsed = json.loads(joined)
                        if isinstance(parsed, dict):
                            yield parsed
                    except json.JSONDecodeError:
                        yield {"event": event_name or "message", "raw": joined}
        except httpx.HTTPError as exc:
            raise CliError(
                f"SSE 流连接失败 ({path}): {exc}",
                code="connection_error",
                exit_code=EXIT_CONNECTION_ERROR,
            ) from exc


__all__ = [
    "EXIT_OK",
    "EXIT_INVALID_ARGS",
    "EXIT_AUTH_DENIED",
    "EXIT_CONNECTION_ERROR",
    "EXIT_TASK_FAILED",
    "DEFAULT_API_URL",
    "CliError",
    "CliConnectionConfig",
    "resolve_connection",
    "load_json_arg",
    "ClipwrightHttpClient",
]
