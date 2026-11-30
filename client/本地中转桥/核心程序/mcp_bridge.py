#!/usr/bin/env python3
"""ComfyUI MCP (comfy-pilot) 本地画布操控桥接模块。

职责：
1. 在本地中转桥 (127.0.0.1:8189) 原生提供 `/claude-code/*` 通信路由，
   无需在每次新开的 Colab 云端显卡上重复安装 `comfy-pilot` 插件；
2. 直接托管本地 `comfy-pilot/js/claude-code.js` 前端脚本，并在代理 `/extensions`
   返回列表时自动注入，让云端 ComfyUI 画布开箱即支持 MCP 实时读取、改节点、连线与运行。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

COMFY_PILOT_EXT_URL = "/extensions/comfy-pilot/claude-code.js"

# 随交付包携带的 comfy-pilot 前端脚本
_DEFAULT_JS_CANDIDATES = (
    Path(__file__).resolve().parent / "vendor" / "comfy-pilot" / "claude-code.js",
)


def _locate_frontend_js() -> Path | None:
    for p in _DEFAULT_JS_CANDIDATES:
        if p.is_file():
            return p
    return None


class ComfyPilotBridge:
    """在本地中转桥内存中承载 MCP <-> 浏览器画布的实时指令通道。"""

    def __init__(self) -> None:
        self.js_path: Path | None = _locate_frontend_js()
        self.current_workflow: dict[str, Any] = {
            "workflow": None,
            "workflow_api": None,
            "timestamp": None,
        }
        self.pending_commands: list[dict[str, Any]] = []
        self.command_results: dict[str, Any] = {}

    @property
    def available(self) -> bool:
        return self.js_path is not None and self.js_path.is_file()

    def inject_extension_list(self, path: str, data: bytes) -> bytes:
        """在 `/extensions` 或 `/api/extensions` 返回的数组中自动追加 comfy-pilot 前端扩展。"""
        if path not in ("/extensions", "/api/extensions") or not self.available:
            return data
        try:
            items = json.loads(data.decode("utf-8"))
            if isinstance(items, list) and COMFY_PILOT_EXT_URL not in items:
                items.append(COMFY_PILOT_EXT_URL)
                return json.dumps(items, ensure_ascii=False).encode("utf-8")
        except Exception:
            pass
        return data

    async def handle_extension_js(self, _request: web.Request) -> web.StreamResponse:
        if not self.available or self.js_path is None:
            return web.Response(status=404, text="// comfy-pilot frontend script not found locally")
        return web.FileResponse(
            path=self.js_path,
            headers={
                "Content-Type": "application/javascript; charset=utf-8",
                "Cache-Control": "no-cache",
                "X-Bridge-MCP": "LOCAL-INJECTED",
            },
        )

    async def handle_workflow(self, request: web.Request) -> web.Response:
        if request.method == "POST":
            try:
                data = await request.json()
                self.current_workflow = {
                    "workflow": data.get("workflow"),
                    "workflow_api": data.get("workflow_api"),
                    "timestamp": data.get("timestamp") or int(time.time() * 1000),
                }
                return web.json_response({"status": "ok"})
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(self.current_workflow)

    async def handle_graph_command(self, request: web.Request) -> web.Response:
        if request.method == "GET":
            if self.pending_commands:
                return web.json_response({"command": self.pending_commands.pop(0)})
            return web.json_response({"command": None})

        try:
            data = await request.json()
            if "result" in data:
                cmd_id = str(data.get("command_id") or "")
                if cmd_id:
                    self.command_results[cmd_id] = data.get("result")
                return web.json_response({"status": "ok"})

            cmd_id = str(uuid.uuid4())
            self.pending_commands.append({
                "id": cmd_id,
                "action": data.get("action"),
                "params": data.get("params") or {},
            })

            deadline = time.monotonic() + 5.0
            while cmd_id not in self.command_results and time.monotonic() < deadline:
                await asyncio.sleep(0.08)

            if cmd_id in self.command_results:
                return web.json_response(self.command_results.pop(cmd_id))
            return web.json_response(
                {"error": "等待画布执行指令超时：请确认浏览器已打开 02-canvas.cmd 启动的本地 ComfyUI 画布"},
                status=504,
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def handle_mcp_status(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "connected": True,
            "tools": 10,
            "bridge": "easycolab-local-bridge-8189",
            "frontend_script": self.available,
        })

    async def handle_terminal_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_str(
            "o\r\n[EasyColab Bridge] 云端 ComfyUI MCP 实时操控桥接已就绪。\r\n"
            "[EasyColab Bridge] 请直接在 Antigravity 中用自然语言修改并运行当前云端画布。\r\n"
        )
        async for _ in ws:
            pass
        return ws

    def register_routes(self, app: web.Application) -> None:
        app.router.add_get(COMFY_PILOT_EXT_URL, self.handle_extension_js)
        app.router.add_get("/claude-code/workflow", self.handle_workflow)
        app.router.add_post("/claude-code/workflow", self.handle_workflow)
        app.router.add_get("/claude-code/graph-command", self.handle_graph_command)
        app.router.add_post("/claude-code/graph-command", self.handle_graph_command)
        app.router.add_get("/claude-code/mcp-status", self.handle_mcp_status)
        app.router.add_get("/ws/claude-terminal", self.handle_terminal_ws)
