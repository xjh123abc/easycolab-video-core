"""Run the native ComfyUI frontend against EasyColab from a loopback-only workspace."""
from __future__ import annotations

import argparse
import hashlib
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
sys.path[:0] = [str(PROJECT / "本地中转桥" / "核心程序"), str(PROJECT / "scripts"), str(PROJECT)]

from account import ColabAccount, LoginError, LOGIN_TTL
from bridge_server import ComfyLocalBridge, _proxy_for_url
from cloud_discovery import build_upstream_headers
from mcp_bridge import ComfyPilotBridge
import gpu_protection_ops as protection
from fresh_runtime import provision

STATIC = {"index.html", "studio.css", "studio.js", "login.js"}
AUTH_ACTIONS = {"auth-start", "auth-complete", "auth-cancel"}
LOGIN_COOKIE = "easycolab_workbench_login"
MODEL = re.compile(r"\b(G4|H100|A100|L4|T4|V100|P100)\b", re.IGNORECASE)
TEXT = re.compile(r"^[a-zA-Z0-9_./ -]{1,90}$")
TUNNEL_DOMAINS = (".trycloudflare.com", ".gradio.live", ".ngrok-free.app", ".ngrok.io")
RUNTIME_ACTIONS = {
    "apply-four": lambda: protection.start_poll_allocator(target=4),
    "allocator-stop": protection.stop_poll_allocator,
    "heartbeat-start": protection.start_heartbeat_daemon,
    "heartbeat-stop": protection.stop_heartbeat_daemon,
}
ACTION_LABELS = {
    "apply-four": ("四卡申请已启动", "未能启动四卡申请"),
    "allocator-stop": ("已停止后台申请", "未能停止后台申请"),
    "heartbeat-start": ("心跳保活已开启", "未能开启心跳保活"),
    "heartbeat-stop": ("心跳保活已停止", "未能停止心跳保活"),
    "release": ("已处理释放请求，请刷新核对", "释放未完成，请刷新查看云卡状态"),
}


class ActionError(ValueError):
    """Message explicitly written for the workbench UI."""


def workbench_id(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()[:12]


def gpu_label(value: str) -> str:
    match = MODEL.search(str(value or ""))
    return match.group().upper() if match else "云端 GPU"


def allocation_state() -> dict:
    try:
        state = json.loads(protection.POLL_STATUS_JSON.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def tunnel_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    hostname = parsed.hostname or ""
    if (parsed.scheme != "https" or not hostname.endswith(TUNNEL_DOMAINS) or parsed.username
            or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ActionError("请输入 EasyColab 的 HTTPS 云端地址。")
    return value.strip().rstrip("/")


class WorkbenchMcpBridge(ComfyPilotBridge):
    def __init__(self) -> None:
        super().__init__()
        self.last_canvas_poll = 0.0

    def synced(self) -> bool:
        return bool(self.available and self.current_workflow.get("workflow")
                    and time.monotonic() - self.last_canvas_poll < 8)

    async def handle_extension_js(self, request: web.Request) -> web.StreamResponse:
        if not self.available or self.js_path is None:
            return await super().handle_extension_js(request)
        source = self.js_path.read_text(encoding="utf-8")
        opening = 'name: "comfy.claude-code",\n\n    async setup() {'
        closing = "\n    },\n});"
        if opening not in source or "function startWorkflowSync()" not in source:
            return await super().handle_extension_js(request)
        before, _, tail = source.partition(opening)
        _, delimiter, after = tail.partition(closing)
        if not delimiter:
            return await super().handle_extension_js(request)
        # The embedded canvas uses graph commands, while the workbench provides the MCP UI.
        # Start sync directly so an optional third-party terminal dependency cannot block it.
        script = before + opening + "\n        startWorkflowSync();" + delimiter + after
        return web.Response(text=script, content_type="text/javascript", headers={"Cache-Control": "no-cache"})

    async def handle_graph_command(self, request: web.Request) -> web.Response:
        if request.method == "GET" and request.headers.get("Sec-Fetch-Site") == "same-origin":
            self.last_canvas_poll = time.monotonic()
        return await super().handle_graph_command(request)

    async def handle_mcp_status(self, _request: web.Request) -> web.Response:
        return web.json_response({"connected": self.synced(), "frontend_script": self.available})


class Studio(ComfyLocalBridge):
    def __init__(self, port: int, cache: Path, outputs: Path, mcp: Path | None) -> None:
        super().__init__(port_override=port, cache_dir_override=cache,
                         output_dir_override=outputs, auto_discover_override=False)
        self.host = "127.0.0.1"
        self.origin = f"http://{self.host}:{self.port}"
        self.mcp_entry = mcp if mcp and mcp.is_file() else None
        self.mcp_bridge = WorkbenchMcpBridge()
        self.action_lock = asyncio.Lock()
        self.render_lock = asyncio.Lock()
        self.auto_task: asyncio.Task | None = None
        self.auto_note = ""
        self.allocation_target: int | None = None
        self.cloud: dict | None = None
        self.mcp_tools: list[str] = []
        self.ephemeral_server: tuple[str, str] | None = None
        self.account = ColabAccount()

    @web.middleware
    async def gate(self, request: web.Request, handler):
        if request.host != f"{self.host}:{self.port}":
            raise web.HTTPForbidden()
        origin = request.headers.get("Origin")
        top_level_studio = (
            request.method == "GET" and request.path == "/_studio/"
            and request.headers.get("Sec-Fetch-Mode") == "navigate"
            and request.headers.get("Sec-Fetch-Dest") == "document"
        )
        if ((origin and origin != self.origin)
                or (request.headers.get("Sec-Fetch-Site") == "cross-site" and not top_level_studio)):
            raise web.HTTPForbidden()
        is_studio_action = request.path == "/_studio/api/action"
        if is_studio_action and request.method == "POST":
            if origin != self.origin or request.content_type != "application/json":
                raise web.HTTPForbidden()
        if request.path.startswith("/_bridge/") and request.method not in ("GET", "HEAD"):
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response

    async def shutdown_actions(self, _app: web.Application) -> None:
        if self.auto_task and not self.auto_task.done():
            self.auto_task.cancel()
            await asyncio.gather(self.auto_task, return_exceptions=True)

    def build_app(self) -> web.Application:
        app = super().build_app()
        app.middlewares.append(self.gate)
        app.on_shutdown.append(self.shutdown_actions)
        app.router.add_get("/_studio/", self.page)
        app.router.add_get(r"/_studio/{name:studio\.css|studio\.js|login\.js}", self.page)
        app.router.add_get("/_studio/api/status", self.status)
        app.router.add_get("/_studio/api/account", self.account_status)
        app.router.add_post("/_studio/api/action", self.action)
        return app

    async def page(self, request: web.Request) -> web.FileResponse:
        name = request.match_info.get("name", "index.html")
        if name not in STATIC:
            raise web.HTTPNotFound()
        return web.FileResponse(HERE / name, headers={"Cache-Control": "no-cache", "Referrer-Policy": "no-referrer"})

    def _inject_bridge_widget_if_html(self, path: str, content_type: str, body: bytes) -> bytes:
        # The workbench owns the connection UI around the native canvas.
        return body

    async def handle_proxy(self, request: web.Request) -> web.StreamResponse:
        if request.method == "POST" and request.path in ("/prompt", "/api/prompt"):
            async with self.render_lock:
                return await super().handle_proxy(request)
        return await super().handle_proxy(request)

    async def _request_json(self, method: str, base: str, path: str, auth: str, **kwargs) -> dict:
        assert self.client_session is not None
        url = base + path
        headers = build_upstream_headers(base, {}, auth)
        try:
            async with self.client_session.request(
                method, url, headers=headers, proxy=_proxy_for_url(url),
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=8), **kwargs
            ) as response:
                if response.status != 200:
                    return {}
                result = await response.json(content_type=None)
                return result if isinstance(result, dict) else {}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return {}

    async def queue(self) -> dict | None:
        target = self.target
        if not target or not target.online:
            return None
        payload = await self._request_json("GET", target.url, "/queue", target.auth_header)
        running, pending = payload.get("queue_running"), payload.get("queue_pending")
        if isinstance(running, list) and isinstance(pending, list):
            return {"running": len(running), "pending": len(pending)}
        return None

    async def status(self, _request: web.Request) -> web.Response:
        local = await asyncio.to_thread(protection.get_protection_status, False)
        allocation = await asyncio.to_thread(allocation_state) if local.get("poll_running") else {}
        target = self.target
        linked = bool(target and target.online)
        # The queue endpoint is also used by the official canvas. Query only while a target is active.
        queue = await self.queue() if linked else None
        return web.json_response({
            "frontend": self.local_frontend_root is not None, "connected": linked,
            "workbenchId": workbench_id(PROJECT.parent),
            "gpu": gpu_label(target.gpu_name) if linked else None,
            "queue": queue, "cloud": self.cloud,
            "heartbeat": bool(local.get("heartbeat_running")),
            "allocator": bool(local.get("poll_running")),
            "allocationTarget": allocation.get("target_total", self.allocation_target),
            "allocationCount": allocation.get("active_count"),
            "allocationStopped": self._allocation_message(local.get("poll_meta") or {}),
            "autoRunning": bool(self.auto_task and not self.auto_task.done()),
            "autoNote": self.auto_note,
            "account": self.account.public(),
            "mcp": {"available": self.mcp_entry is not None, "tools": self.mcp_tools,
                    "extension": self.mcp_bridge.available, "sync": self.mcp_bridge.synced()},
        }, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _allocation_message(meta: dict) -> str:
        reason = str(meta.get("stop_reason") or "")
        if reason.startswith("STOP_HTTP_") and reason.removeprefix("STOP_HTTP_") in {"403", "412", "429"}:
            return "Google Colab 暂停了申请，后台已停止。"
        if reason.startswith(("reached_target_", "already_at_target_")):
            return "已达到申请目标。"
        return ""

    async def read_cloud(self) -> dict:
        raw = await asyncio.to_thread(protection.get_protection_status, True)
        listed = raw.get("gpus") or []
        cards = [gpu_label(card.get("accelerator")) for card in listed
                 if card.get("accelerator") not in ("NONE", "V5E1", "V6E1")]
        self.cloud = {
            "loggedIn": bool(raw.get("logged_in")),
            "unavailable": bool(raw.get("cloud_error")) or int(raw.get("active_assignments") or 0) > len(listed),
            "count": len(cards),
            "cards": cards,
        }
        if self.cloud["loggedIn"]:
            self.account.set_state("signed-in", str(raw.get("email_masked") or ""))
        elif not self.cloud["unavailable"]:
            self.account.set_state("signed-out")
        return self.cloud

    async def account_status(self, _request: web.Request) -> web.Response:
        status = await self.account.refresh()
        return web.json_response(
            {"ok": True, "loggedIn": status["state"] == "signed-in", **status},
            headers={"Cache-Control": "no-store"},
        )

    async def handle_auth(self, name: str, value: dict, request: web.Request) -> web.Response:
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        cookie = request.cookies.get(LOGIN_COOKIE, "")
        try:
            if name == "auth-start":
                result, key = await self.account.start()
                response = web.json_response(result, headers=headers)
                if key:
                    response.set_cookie(LOGIN_COOKIE, key, path="/_studio/", max_age=LOGIN_TTL,
                                        httponly=True, samesite="Strict")
                return response
            if name == "auth-complete":
                local = await asyncio.to_thread(protection.get_protection_status, False)
                # The heartbeat schedules a fresh process for each pulse and can stay running.
                if local.get("poll_running") or (self.auto_task and not self.auto_task.done()):
                    raise LoginError("auth-busy", "算力正在申请，等这轮结束后再完成登录。")
                result = await self.account.complete(cookie, value.get("code"))
                self.cloud = None
            else:
                self.account.cancel(cookie)
                result = {"ok": True}
            response = web.json_response(result, headers=headers)
            response.del_cookie(LOGIN_COOKIE, path="/_studio/")
            return response
        except LoginError as error:
            return web.json_response({"ok": False, "message": str(error), "errorCode": error.code},
                                     status=409, headers=headers)
        except Exception:
            return web.json_response({"ok": False, "message": "暂时无法完成登录，请重试。",
                                      "errorCode": "auth-unavailable"}, status=502, headers=headers)

    async def connect_existing(self) -> bool:
        if self.target and self.target.online:
            # A bridge instance is pinned while any work may be in flight.
            if await self.queue() is not None:
                return True
            raise ActionError("当前渲染连接无法核对队列，保留现有连接。请先核对云端运行状态。")
        target = await asyncio.to_thread(self.discovery.discover, 5.0)
        if target and target.online:
            tunnel_url(target.url)
            self.target = target
            return True
        return False

    async def manual_connect(self, value: dict) -> str:
        if self.auto_task and not self.auto_task.done():
            raise ActionError("自动跑卡正在处理连接，请等待完成。")
        if self.target and self.target.online:
            raise ActionError("工作台已经绑定一张云卡。切换前，请等当前卡上的工作流跑完。")
        url = tunnel_url(str(value.get("url") or ""))
        password = str(value.get("password") or "")
        if len(password) > 512:
            raise ActionError("访问密码格式无效。")
        target = await asyncio.to_thread(self.discovery.set_manual_target, url, password, "工作台")
        if not target.online:
            raise ActionError("没有连上云端 ComfyUI，请核对地址、访问密码和云端运行状态。")
        self.target = target
        return "已连接云端 ComfyUI。"

    async def _find_managed_server(self) -> tuple[str, str, dict] | None:
        if self.ephemeral_server:
            base, auth = self.ephemeral_server
            status = await self._request_json("GET", base, "/minimax_api/status?touch=0", auth)
            if status.get("ok") and isinstance(status.get("comfyui"), dict):
                return base, auth, status
        base, passwords = await asyncio.to_thread(self.discovery._load_easycolab_settings)
        try:
            base = tunnel_url(base)
        except ValueError:
            return None
        if not (urlsplit(base).hostname or "").endswith(".gradio.live"):
            return None
        password = self.discovery._match_password_for_url(base, passwords)
        auth = self.discovery._make_basic_auth(password)
        status = await self._request_json("GET", base, "/minimax_api/status?touch=0", auth)
        if status.get("ok") and isinstance(status.get("comfyui"), dict):
            return base, auth, status
        return None

    async def _start_managed_comfy(self, base: str, auth: str, status: dict) -> str:
        comfy = status["comfyui"]
        if not comfy.get("is_running") and not comfy.get("is_starting"):
            if (status.get("any_model_loaded") or status.get("loaded_model_ids")
                    or status.get("is_downloading") or status.get("is_loading_vram")
                    or comfy.get("queue_running") or comfy.get("queue_pending")
                    or comfy.get("is_downloading_weight") or comfy.get("installing_pack_id")):
                return "已有云卡正在用模型或处理任务。请在 EasyColab 核对后再启动 ComfyUI。"
            self.auto_note = "正在启动这张云卡的 ComfyUI…"
            reply = await self._request_json(
                "POST", base, "/minimax_api/comfyui/start", auth,
                json={"unload_existing": False, "force_restart": False},
            )
            if not reply.get("ok"):
                return "启动请求尚未确认。请在 EasyColab 查看云端部署状态。"
        else:
            self.auto_note = "正在等待云端 ComfyUI 就绪…"
        for _ in range(36):
            await asyncio.sleep(5)
            outcome = await self._request_json("GET", base, "/minimax_api/status?touch=0", auth)
            state = outcome.get("comfyui") or {}
            if state.get("is_running") and state.get("public_url") and not state.get("is_starting"):
                url = tunnel_url(str(state["public_url"]))
                target = await asyncio.to_thread(
                    self.discovery.probe_comfy_target, url=url, auth_header=auth,
                    source_label="EasyColab 工作台", gpu_name=str(outcome.get("gpu_name") or ""),
                )
                if target.online:
                    self.target = target
                    return "云端 ComfyUI 已就绪。"
        return "云端 ComfyUI 仍未就绪。请在 EasyColab 查看部署进度。"

    async def _wait_for_owned_vm(self, pids: set[int]) -> tuple[str | None, str]:
        deadline = time.monotonic() + 900
        last_seen = time.monotonic()
        while time.monotonic() < deadline:
            state = await asyncio.to_thread(allocation_state)
            if state.get("pid") in pids and state.get("target_total") == 1:
                last_seen = time.monotonic()
                status = str(state.get("status") or "")
                reason = self._allocation_message(state)
                if status == "completed":
                    owned = next((item.get("endpoint") for item in state.get("newly_acquired") or []
                                  if item.get("note") == "assigned_by_allocator"), None)
                    return owned, reason
                if status.startswith("stopped"):
                    return None, reason or "单卡申请已结束，可以在保护中心查看。"
                alive = await asyncio.to_thread(lambda: any(protection._is_pid_running(pid) for pid in pids))
                if not alive:
                    return None, "单卡申请已停止。"
            if time.monotonic() - last_seen > 25:
                return None, "单卡申请已停止。"
            await asyncio.sleep(4)
        return None, "仍在等云端算力。后台申请状态可在保护中心查看。"

    async def _deploy_owned_vm(self, endpoint: str) -> str:
        self.auto_note = "已拿到云卡，正在部署 EasyColab 和 ComfyUI…"
        base, password = await asyncio.to_thread(provision, endpoint)
        base = tunnel_url(base)
        auth = self.discovery._make_basic_auth(password)
        self.ephemeral_server = (base, auth)
        for _ in range(8):
            status = await self._request_json("GET", base, "/minimax_api/status?touch=0", auth)
            if status.get("ok") and isinstance(status.get("comfyui"), dict):
                return await self._start_managed_comfy(base, auth, status)
            await asyncio.sleep(3)
        return "EasyColab 已部署，暂时读不到云端状态。请重试自动跑卡。"

    async def auto_connect(self) -> None:
        try:
            if await self.connect_existing():
                self.auto_note = "云端 ComfyUI 已连接。"
                return
            existing = await self._find_managed_server()
            if existing:
                self.auto_note = await self._start_managed_comfy(*existing)
                return
            account = await self.read_cloud()
            if account["unavailable"]:
                self.auto_note = "暂时无法核对云卡。请确认账号状态后刷新云卡。"
            elif not account["loggedIn"]:
                self.auto_note = "请在工作台登录 Google Colab 后再申请算力。"
            elif account["count"]:
                self.auto_note = "账号已有云卡。请在 EasyColab 为选定的卡部署云端服务，再点「连接已有云端」。"
            else:
                async with self.action_lock:
                    result = await asyncio.to_thread(protection.start_poll_allocator, 1)
                    if result.get("ok") and not result.get("already_running"):
                        self.allocation_target = 1
                if result.get("already_running"):
                    self.auto_note = "后台已有申请任务。可去算力卡保护中心查看。"
                elif result.get("ok"):
                    self.auto_note = "正在申请 1 张云卡。拿到后会启动云端 ComfyUI。"
                    endpoint, note = await self._wait_for_owned_vm(set(result.get("pids") or []))
                    self.auto_note = await self._deploy_owned_vm(endpoint) if endpoint else (
                        note or "发现已有云卡。请在 EasyColab 检查它的部署状态。"
                    )
                else:
                    self.auto_note = "未能启动单卡申请，请在保护中心检查。"
        except (ValueError, OSError, RuntimeError):
            self.auto_note = "自动跑卡暂未完成，请刷新云卡列表并检查 EasyColab 部署状态。"

    async def release(self, value: dict) -> dict:
        if value.get("confirm") is not True:
            raise ActionError("请先确认释放。")
        async with self.render_lock:
            queue = await self.queue()
            syncing = self.enable_auto_archive and bool(self.submitted_workflows.keys() - self.synced_prompts)
            busy = self.target and (queue is None or queue["running"] or queue["pending"] or syncing)
            if busy or (self.auto_task and not self.auto_task.done()):
                raise ActionError("正在生成、归档或读不到队列状态。释放已暂停。")
            result = await asyncio.to_thread(protection.release_all_and_stop_protection)
            if result.get("ok"):
                self.target = None
                self.cloud = None
                self.ephemeral_server = None
                self.allocation_target = None
                self.mcp_bridge.current_workflow.update(workflow=None, workflow_api=None, timestamp=None)
            return {"ok": bool(result.get("ok")), "message": ACTION_LABELS["release"][0 if result.get("ok") else 1]}

    def inspect_mcp(self) -> list[str]:
        if self.mcp_entry is None:
            return []
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "EasyColab Workbench", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        proc = subprocess.run(
            [sys.executable, "-B", str(self.mcp_entry)],
            env={**os.environ, "COMFYUI_URL": self.origin, "PYTHONUTF8": "1"},
            input="".join(json.dumps(line) + "\n" for line in requests),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode:
            return []
        replies = {line.get("id"): line for line in map(json.loads, proc.stdout.splitlines())}
        if not replies.get(1, {}).get("result", {}).get("serverInfo"):
            return []
        tools = replies.get(2, {}).get("result", {}).get("tools") or []
        return [tool["name"] for tool in tools if TEXT.fullmatch(str(tool.get("name") or ""))]

    async def execute(self, name: str, value: dict) -> dict:
        if name == "release":
            return await self.release(value)
        if name in RUNTIME_ACTIONS:
            if name == "apply-four":
                current = await asyncio.to_thread(protection.get_protection_status, False)
                if current.get("poll_running") and self.allocation_target == 1:
                    raise ActionError("单卡申请正在运行。已拿到卡后再补到 4 张，或在保护中心先停止当前申请。")
                if not current.get("poll_running"):
                    cloud = await self.read_cloud()
                    if cloud["unavailable"]:
                        raise ActionError("暂时无法核对云卡，请检查网络后重试。")
                    if not cloud["loggedIn"]:
                        raise LoginError("auth-required", "请先登录 Google Colab，再申请算力。")
                    if cloud["count"] >= 4:
                        return {"ok": True, "message": "已有 4 张或更多已分配的云卡。"}
            result = await asyncio.to_thread(RUNTIME_ACTIONS[name])
            ok = bool(result.get("ok"))
            if name == "apply-four" and ok and not result.get("already_running"):
                self.allocation_target = 4
            if name == "allocator-stop" and ok:
                self.allocation_target = None
            success, failure = ACTION_LABELS[name]
            message = success if ok else failure
            if result.get("already_running") and name == "apply-four":
                message = "后台已有申请任务。"
            return {"ok": ok, "message": message}
        if name == "auto":
            if not self.auto_task or self.auto_task.done():
                if not self.target and (await self.account.refresh())["state"] == "signed-out":
                    raise LoginError("auth-required", "请先登录 Google Colab，再启动自动跑卡。")
                self.auto_note = "正在查找可用的 EasyColab 算力…"
                self.auto_task = asyncio.create_task(self.auto_connect())
            return {"ok": True, "message": self.auto_note}
        if name == "discover":
            if self.auto_task and not self.auto_task.done():
                raise ActionError("自动跑卡正在处理连接。")
            found = await self.connect_existing()
            return {"ok": found, "message": "已连接云端 ComfyUI。" if found else "未找到已就绪的云端 ComfyUI。"}
        if name == "connect":
            return {"ok": True, "message": await self.manual_connect(value)}
        if name == "cloud":
            cloud = await self.read_cloud()
            if not cloud["unavailable"] and not cloud["loggedIn"]:
                raise LoginError("auth-required", "请先登录 Google Colab，再查询云卡。")
            return {"ok": True, "cloud": cloud}
        if name == "desktop":
            os.startfile(str(PROJECT / "start_easycolab.bat"))
            return {"ok": True, "message": "正在打开 EasyColab。"}
        if name == "mcp-check":
            self.mcp_tools = await asyncio.to_thread(self.inspect_mcp)
            return {"ok": bool(self.mcp_tools), "tools": self.mcp_tools,
                    "message": "MCP Server 握手成功。" if self.mcp_tools else "MCP Server 未就绪。"}
        if name == "workflow-read":
            workflow = self.mcp_bridge.current_workflow.get("workflow")
            if not self.mcp_bridge.synced() or not isinstance(workflow, dict):
                raise ActionError("尚未同步工作流。请打开原生 ComfyUI 画布。")
            return {"ok": True, "message": f"已读到当前画布，共 {len(workflow.get('nodes') or [])} 个节点。"}
        if name == "mcp-config":
            if self.mcp_entry is None:
                raise ActionError("未发现已安装的 ComfyUI MCP Server。")
            return {"ok": True, "config": {"mcpServers": {"easycolab-comfyui": {
                "command": sys.executable, "args": ["-B", str(self.mcp_entry)],
                "env": {"COMFYUI_URL": self.origin, "PYTHONUTF8": "1"},
            }}}}
        if name == "outputs":
            return {"ok": True, "files": [Path(record["local_path"]).name
                                         for record in self.organizer.list_recent_outputs(16)
                                         if record.get("local_path")]}
        if name == "open-outputs":
            os.startfile(str(self.organizer.output_root))
            return {"ok": True}
        raise web.HTTPNotFound()

    async def action(self, request: web.Request) -> web.Response:
        if request.content_length is None or request.content_length > 8192:
            raise web.HTTPRequestEntityTooLarge(max_size=8192, actual_size=request.content_length or 0)
        try:
            value = await request.json()
        except (json.JSONDecodeError, UnicodeError):
            return web.json_response({"ok": False, "message": "无效的请求。"}, status=400)
        if not isinstance(value, dict):
            return web.json_response({"ok": False, "message": "无效的请求。"}, status=400)
        name = value.get("action")
        if not isinstance(name, str):
            return web.json_response({"ok": False, "message": "无效的操作。"}, status=400)
        try:
            async with self.action_lock:
                if name in AUTH_ACTIONS:
                    return await self.handle_auth(name, value, request)
                result = await self.execute(name, value)
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except LoginError as error:
            return web.json_response({"ok": False, "message": str(error), "errorCode": error.code},
                                     status=409, headers={"Cache-Control": "no-store"})
        except ActionError as error:
            return web.json_response({"ok": False, "message": str(error)}, status=409)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            return web.json_response({"ok": False, "message": "操作未完成，请检查本机服务。"}, status=502)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8290)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--outputs", type=Path, required=True)
    parser.add_argument("--mcp", type=Path)
    args = parser.parse_args()
    studio = Studio(args.port, args.cache, args.outputs, args.mcp)
    if studio.local_frontend_root is None:
        parser.error("当前 Python 缺少 comfyui-frontend-package")
    web.run_app(studio.build_app(), host=studio.host, port=studio.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
