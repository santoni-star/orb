"""MCP plugin: pure-Python JSON-RPC 2.0 stdio client for Model Context Protocol servers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any


class StdioMcpClient:
    """Minimal JSON-RPC 2.0 over stdio client for an MCP server."""

    def __init__(self, name: str, command: str, args: list[str] | None = None, env: dict[str, str] | None = None) -> None:
        self.name = name
        self.command = command
        self.args = args or []
        self.env = env or {}
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self.tools: list[dict[str, Any]] = []

    def start(self) -> None:
        merged_env = os.environ.copy()
        merged_env.update(self.env)
        resolved_cmd = shutil.which(self.command) or self.command
        self._proc = subprocess.Popen(
            [resolved_cmd, *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=merged_env,
        )
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "orb", "version": "0.1"},
            },
        )
        self._notify("notifications/initialized", {})
        resp = self._request("tools/list", {})
        self.tools = list((resp or {}).get("tools") or [])

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any]) -> Any:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError(f"MCP server '{self.name}' is not running")
        req_id = self._next_id
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        while True:
            line = self._proc.stdout.readline()
            if not line:
                stderr = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"MCP server '{self.name}' closed stdout: {stderr[:300]}")
            line = line.strip()
            if not line:
                continue
            payload = json.loads(line)
            if payload.get("id") == req_id:
                if "error" in payload and payload["error"] is not None:
                    raise RuntimeError(f"MCP error: {payload['error']}")
                return payload.get("result")

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        result = self._request("tools/call", {"name": tool_name, "arguments": arguments})
        content = (result or {}).get("content") or []
        texts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
        if texts:
            return "\n".join(texts)
        return json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            self._proc.terminate()
            self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        finally:
            self._proc = None


def load_mcp_configs(workdir: Path) -> dict[str, dict[str, Any]]:
    servers: dict[str, dict[str, Any]] = {}
    candidates = [
        Path(__file__).resolve().parent.parent / "obert_config.json",
        Path(__file__).resolve().parent.parent / "mcp.json",
        workdir / "mcp.json",
    ]
    for cfg_path in candidates:
        if not cfg_path.exists():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        raw = data.get("mcp_servers") or data.get("mcpServers") or {}
        if isinstance(raw, dict):
            for name, spec in raw.items():
                if isinstance(spec, dict) and spec.get("command"):
                    servers[name] = spec
    return servers


class McpPlugin:
    name = "mcp"
    provides = ["mcp"]
    requires: list[str] = []

    def setup(self, ctx: Any) -> None:
        self._clients: dict[str, StdioMcpClient] = {}
        self._registered_tools: list[str] = []

        configs = getattr(ctx, "mcp_servers", None)
        if configs is None:
            configs = load_mcp_configs(ctx.workdir)

        for srv_name, spec in configs.items():
            client = StdioMcpClient(
                name=srv_name,
                command=str(spec["command"]),
                args=list(spec.get("args") or []),
                env=dict(spec.get("env") or {}),
            )
            try:
                client.start()
            except Exception as exc:
                ctx.logger.log("system", "mcp_error", f"mcp {srv_name}", str(exc))
                continue

            self._clients[srv_name] = client
            for tool in client.tools:
                raw_tool_name = str(tool.get("name", ""))
                if not raw_tool_name:
                    continue
                svc_name = f"mcp__{srv_name}__{raw_tool_name}"
                schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
                desc = str(tool.get("description") or f"MCP tool {raw_tool_name} from {srv_name}")

                def _make_caller(c: StdioMcpClient, t_name: str):
                    def _call(**kwargs: Any) -> str:
                        return c.call_tool(t_name, kwargs)
                    _call.__name__ = svc_name
                    return _call

                ctx.services[svc_name] = _make_caller(client, raw_tool_name)
                ctx.tool_schemas[svc_name] = {
                    "description": desc,
                    "parameters": schema,
                }
                self._registered_tools.append(svc_name)

        ctx.services["mcp"] = {
            "servers": list(self._clients.keys()),
            "tools": list(self._registered_tools),
            "call": lambda server, tool, **kw: self._clients[server].call_tool(tool, kw),
        }

    def teardown(self, ctx: Any) -> None:
        for svc_name in self._registered_tools:
            ctx.services.pop(svc_name, None)
            ctx.tool_schemas.pop(svc_name, None)
        for client in self._clients.values():
            client.close()
        self._clients.clear()
        self._registered_tools.clear()
        ctx.services.pop("mcp", None)
