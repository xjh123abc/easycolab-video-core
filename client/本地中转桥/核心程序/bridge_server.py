#!/usr/bin/env python3
"""EasyColab 本地 ComfyUI 丝滑中转桥核心服务。

核心能力：
1. 前端静态资源永久本地硬盘缓存（0.5 秒秒开画布，跨卡换域名不失效）；
2. 节点表 (/object_info) 与模型列表秒开缓存 + 后台静默刷新；
3. 全双工 WebSocket (/ws) 中继，自动适配 EasyColab runtime_auth 鉴权与 Origin 校验；
4. 监听任务完成事件，自动将云端生成的图片/视频/音频与工作流按中文规范归档到 D 盘；
5. 本地 /view 极速回源：已落盘到 D 盘的成品直接从本地 SSD 秒播（支持视频 Range 拖动）；
6. 内置中文控制中心 (/_bridge/) 与可折叠左下角状态浮标，一键切换云端算力或打开 D 盘出片目录。
"""

from __future__ import annotations

import asyncio
import hashlib
from importlib.util import find_spec
import json
import mimetypes
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp import web

# 确保可导入同级模块
CORE_DIR = Path(__file__).resolve().parent
BRIDGE_ROOT = CORE_DIR.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from cloud_discovery import CloudDiscovery, CloudTarget, build_upstream_headers
from mcp_bridge import ComfyPilotBridge
from output_organizer import OutputOrganizer, load_bridge_config

# 静态资源后缀与路径前缀（命中后永久缓存到本地硬盘）
STATIC_EXTENSIONS = (
    ".js", ".mjs", ".css", ".woff", ".woff2", ".ttf", ".otf",
    ".svg", ".ico", ".png", ".jpg", ".jpeg", ".webp", ".wasm", ".map",
)
STATIC_PREFIXES = (
    "/assets/", "/scripts/", "/locales/", "/templates/", "/extensions/", "/lib/", "/web/",
)
# 元数据接口：支持秒开缓存 + 后台静默刷新 (Stale-While-Revalidate)
SWR_JSON_PATHS = {
    "/object_info",
    "/api/object_info",
    "/embeddings",
    "/api/embeddings",
    "/models",
    "/api/models",
    "/extensions",
    "/api/extensions",
    "/workflow_templates",
    "/api/workflow_templates",
}

HOP_BY_HOP_RESP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-encoding",
    "content-length", "access-control-allow-origin",
}

# 注入到 ComfyUI 首页的轻量中文浮标（默认顶部居中、可拖拽、可一键隐藏，绝不挡左下角菜单）
BRIDGE_FLOATING_WIDGET = """
<!-- EasyColab 本地丝滑中转桥状态浮标 -->
<style>
#ec-bridge-pill {
  position: fixed;
  top: 8px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 2147483000;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 12px;
  border-radius: 999px;
  background: rgba(18, 22, 32, 0.90);
  color: #eef2ff;
  border: 1px solid rgba(99, 179, 237, 0.45);
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.38);
  font: 12px/1.3 "Microsoft YaHei", "PingFang SC", sans-serif;
  backdrop-filter: blur(8px);
  user-select: none;
  cursor: move;
}
#ec-bridge-pill .ec-dot {
  width: 8px; height: 8px; border-radius: 50%;
  background: #22c55e; box-shadow: 0 0 8px #22c55e;
  flex-shrink: 0;
}
#ec-bridge-pill.offline .ec-dot {
  background: #f59e0b; box-shadow: 0 0 8px #f59e0b;
}
#ec-bridge-pill button, #ec-bridge-pill a {
  background: rgba(255,255,255,0.10);
  color: #e2e8f0;
  border: 1px solid rgba(255,255,255,0.15);
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 11px;
  cursor: pointer;
  text-decoration: none;
}
#ec-bridge-pill a.ec-primary {
  background: rgba(59,130,246,0.45);
  border-color: rgba(96,165,250,0.65);
  color: #fff;
  font-weight: 600;
}
#ec-bridge-pill button:hover, #ec-bridge-pill a:hover {
  background: rgba(59,130,246,0.65);
  color: #fff;
}
#ec-bridge-pill.minimized .ec-extra { display: none; }
#ec-bridge-pill.hidden-pill { display: none; }
</style>
<div id="ec-bridge-pill" title="按住空白处可随意拖动；点 × 隐藏（按 Alt+B 重新显示）">
  <span class="ec-dot"></span>
  <span id="ec-bridge-label">EasyColab 中转桥</span>
  <a class="ec-extra ec-primary" href="/_bridge/" target="_blank">切换云端算力</a>
  <button class="ec-extra" id="ec-open-dir" type="button">D盘出片</button>
  <button id="ec-toggle-pill" type="button" title="收起/展开">—</button>
  <button id="ec-hide-pill" type="button" title="隐藏浮条（按 Alt+B 恢复显示）">×</button>
</div>
<script>
(function(){
  const pill = document.getElementById('ec-bridge-pill');
  const lbl = document.getElementById('ec-bridge-label');
  const btnDir = document.getElementById('ec-open-dir');
  const btnMin = document.getElementById('ec-toggle-pill');
  const btnHide = document.getElementById('ec-hide-pill');
  if (!pill) return;

  // 恢复上次拖动的位置与隐藏状态
  try {
    const pos = JSON.parse(localStorage.getItem('ec_bridge_pill_pos') || 'null');
    if (pos && typeof pos.x === 'number' && typeof pos.y === 'number') {
      pill.style.left = Math.max(8, Math.min(window.innerWidth - 120, pos.x)) + 'px';
      pill.style.top = Math.max(8, Math.min(window.innerHeight - 40, pos.y)) + 'px';
      pill.style.transform = 'none';
    }
    if (localStorage.getItem('ec_bridge_pill_hidden') === '1') {
      pill.classList.add('hidden-pill');
    }
  } catch (e) {}

  // 支持鼠标自由拖动到屏幕任意角落
  let dragging = false, startX = 0, startY = 0, origL = 0, origT = 0;
  pill.addEventListener('mousedown', function(e){
    if (e.target.closest('button, a')) return;
    dragging = true;
    const rect = pill.getBoundingClientRect();
    origL = rect.left; origT = rect.top;
    startX = e.clientX; startY = e.clientY;
    pill.style.transform = 'none';
    pill.style.left = origL + 'px';
    pill.style.top = origT + 'px';
    e.preventDefault();
  });
  window.addEventListener('mousemove', function(e){
    if (!dragging) return;
    const nx = Math.max(4, Math.min(window.innerWidth - pill.offsetWidth - 4, origL + e.clientX - startX));
    const ny = Math.max(4, Math.min(window.innerHeight - pill.offsetHeight - 4, origT + e.clientY - startY));
    pill.style.left = nx + 'px';
    pill.style.top = ny + 'px';
  });
  window.addEventListener('mouseup', function(){
    if (!dragging) return;
    dragging = false;
    try {
      const rect = pill.getBoundingClientRect();
      localStorage.setItem('ec_bridge_pill_pos', JSON.stringify({x: rect.left, y: rect.top}));
    } catch (e) {}
  });

  btnMin.onclick = function(){
    pill.classList.toggle('minimized');
    btnMin.textContent = pill.classList.contains('minimized') ? '+' : '—';
  };
  btnHide.onclick = function(){
    pill.classList.add('hidden-pill');
    try { localStorage.setItem('ec_bridge_pill_hidden', '1'); } catch (e) {}
  };
  window.addEventListener('keydown', function(e){
    if (e.altKey && (e.key === 'b' || e.key === 'B')) {
      pill.classList.toggle('hidden-pill');
      try { localStorage.setItem('ec_bridge_pill_hidden', pill.classList.contains('hidden-pill') ? '1' : '0'); } catch (err) {}
    }
  });
  btnDir.onclick = function(){
    fetch('/_bridge/api/open_outputs', {method: 'POST'}).catch(()=>{});
  };
  async function refreshBadge(){
    try {
      const r = await fetch('/_bridge/api/health');
      if (!r.ok) return;
      const d = await r.json();
      const t = d.target;
      if (t && t.online) {
        pill.classList.remove('offline');
        const gpu = t.gpu_name ? (' · ' + t.gpu_name.replace('NVIDIA ', '').slice(0, 20)) : '';
        lbl.textContent = (t.source_label || '已连云端') + gpu;
      } else {
        pill.classList.add('offline');
        lbl.textContent = '未连云端(点切换云端算力)';
      }
    } catch (e) {}
  }
  refreshBadge();
  setInterval(refreshBadge, 12000);
})();
</script>
"""


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    print(f"[本地中转桥 {_now_str()}] {msg}", flush=True)


def _proxy_for_url(url: str) -> Optional[str]:
    """云端地址自动复用 Windows 系统代理（如 127.0.0.1:7890），本机回环地址直连。"""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return None
        proxies = urllib.request.getproxies()
        scheme = "https" if parsed.scheme in ("https", "wss") else "http"
        p = proxies.get(scheme) or proxies.get("all") or proxies.get("http")
        if p and not p.startswith(("http://", "https://")):
            p = "http://" + p
        return p or None
    except Exception:
        return None


def _extract_task_label(prompt_payload: Any) -> str:
    """从提交的工作流 JSON 里尽量提取一个有意义的中文/英文任务标签（如模型名或保存前缀）。"""
    if not isinstance(prompt_payload, dict):
        return ""
    graph = prompt_payload.get("prompt") if isinstance(prompt_payload.get("prompt"), dict) else prompt_payload
    if not isinstance(graph, dict):
        return ""
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        ins = node.get("inputs") or {}
        if not isinstance(ins, dict):
            continue
        if "Save" in ct and ins.get("filename_prefix"):
            pref = str(ins["filename_prefix"]).strip().replace("/", "_").replace("\\", "_")
            if pref and pref.lower() not in ("comfyui", "video/comfyui"):
                return pref[:28]
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        if "MiniMaxH3" in ct:
            return "MiniMaxH3"
        if "Wan" in ct:
            return "Wan22"
        if "SeedVR2" in ct:
            return "SeedVR2放大"
    return ""


class ComfyLocalBridge:
    """本地缓存 + 双向代理 + D盘自动中文归档引擎。"""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        port_override: Optional[int] = None,
        cache_dir_override: Optional[Path] = None,
        output_dir_override: Optional[Path] = None,
        auto_discover_override: Optional[bool] = None,
    ) -> None:
        self.cfg = load_bridge_config(config_path)
        self.host: str = str(self.cfg.get("本地监听地址") or "127.0.0.1")
        self.port: int = int(port_override if port_override is not None else (self.cfg.get("本地端口") or 8189))
        self.timeout_s: float = float(self.cfg.get("云端连接超时秒数") or 30)
        if auto_discover_override is not None:
            self.cfg["自动连接EasyColab云端"] = bool(auto_discover_override)

        self.enable_static_cache: bool = bool(self.cfg.get("开启静态资源本地永久缓存", True))
        frontend = find_spec("comfyui_frontend_package")
        static_root = Path(frontend.origin).parent / "static" if frontend and frontend.origin else None
        self.local_frontend_root = static_root.resolve() if static_root and (static_root / "index.html").is_file() else None
        self.enable_swr_cache: bool = bool(self.cfg.get("开启节点表秒开缓存", True))
        self.enable_auto_archive: bool = bool(self.cfg.get("开启出片自动归档到D盘", True))
        self.enable_workflow_backup: bool = bool(self.cfg.get("开启工作流自动备份", True))

        self.cache_root = Path(cache_dir_override) if cache_dir_override is not None else (BRIDGE_ROOT / "缓存目录")
        self.static_cache_dir = self.cache_root / "前端静态缓存"
        self.meta_cache_dir = self.cache_root / "节点元数据缓存"
        self.static_cache_dir.mkdir(parents=True, exist_ok=True)
        self.meta_cache_dir.mkdir(parents=True, exist_ok=True)

        out_root = (
            Path(output_dir_override)
            if output_dir_override is not None
            else Path(str(self.cfg.get("输出根目录") or r"D:\EasyColab_Outputs\ComfyUI出片"))
        )
        self.organizer = OutputOrganizer(
            output_root=out_root,
            backup_workflow=self.enable_workflow_backup,
        )
        self.discovery = CloudDiscovery(self.cache_root)
        self.target: Optional[CloudTarget] = None

        self.client_session: Optional[aiohttp.ClientSession] = None
        self.swr_mem: dict[str, tuple[float, bytes, str]] = {}
        self.swr_refreshing: set[str] = set()
        self.submitted_workflows: dict[str, tuple[dict, str]] = {}
        self.synced_prompts: set[str] = set()
        self.mcp_bridge = ComfyPilotBridge()

        self.stats: dict[str, int] = {
            "static_disk_hits": 0,
            "static_upstream_fetches": 0,
            "swr_fast_hits": 0,
            "local_media_hits": 0,
            "auto_archived_files": 0,
            "ws_active": 0,
        }
        self.started_at = _now_str()

    def _target_fingerprint(self) -> str:
        if not self.target:
            return "none"
        return hashlib.sha1(self.target.url.encode("utf-8")).hexdigest()[:12]

    def _static_cache_paths(self, path_qs: str) -> tuple[Path, Path]:
        # 入口 HTML 按后端区分缓存（防止切换本地/云端版本不一致导致白屏）；
        # 带哈希的静态 JS/CSS/字体跨卡永久复用！
        key = f"{self._target_fingerprint()}::{path_qs}" if path_qs in ("/", "/index.html") else path_qs
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return (
            self.static_cache_dir / f"{digest}.bin",
            self.static_cache_dir / f"{digest}.meta.json",
        )

    def _meta_cache_paths(self, path_qs: str) -> tuple[Path, Path]:
        key = f"{self._target_fingerprint()}::{path_qs}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return (
            self.meta_cache_dir / f"{digest}.bin",
            self.meta_cache_dir / f"{digest}.meta.json",
        )

    def _is_static_path(self, path: str) -> bool:
        if path in ("/", "/index.html", "/favicon.ico", "/manifest.json"):
            return True
        low = path.lower()
        if any(low.startswith(p) for p in STATIC_PREFIXES):
            return True
        if any(low.endswith(ext) for ext in STATIC_EXTENSIONS):
            # 排除实时媒体预览 /view 与用户自定义接口
            if low.startswith(("/view", "/api/view", "/api/userdata")):
                return False
            return True
        return False

    async def startup(self, _app: web.Application) -> None:
        connector = aiohttp.TCPConnector(limit=64, ttl_dns_cache=300, ssl=False)
        timeout = aiohttp.ClientTimeout(total=max(self.timeout_s, 120.0), connect=12.0)
        self.client_session = aiohttp.ClientSession(connector=connector, timeout=timeout, auto_decompress=True)
        _log(f"中转桥启动：http://{self.host}:{self.port}")
        _log(f"D盘中文出片目录：{self.organizer.output_root}")

        if bool(self.cfg.get("自动连接EasyColab云端", True)):
            # 后台异步探测云端，绝不阻塞本地 8189 端口 0.1 秒秒起！
            asyncio.create_task(self.refresh_target_async())

    async def cleanup(self, _app: web.Application) -> None:
        if self.client_session and not self.client_session.closed:
            await self.client_session.close()
        _log("中转桥已安全关闭。")

    async def refresh_target_async(self, preserve_active: bool = True) -> Optional[CloudTarget]:
        loop = asyncio.get_running_loop()
        prev_target = self.target if preserve_active else None
        found = await loop.run_in_executor(
            None,
            lambda: self.discovery.discover(timeout_s=5.0, active_target=prev_target),
        )
        if found and found.online:
            changed = (self.target is None) or (self.target.url != found.url) or (not self.target.online)
            self.target = found
            if changed:
                _log(f"已自动连接算力后端：{found.source_label} ({found.gpu_name or 'GPU'})")
                asyncio.create_task(self._prewarm_metadata())
            return found

        # 若原有连接仍在线，额外复测一次避免因外部覆写 settings.json 或隧道瞬时抖动误断连
        if prev_target and prev_target.online and prev_target.url:
            still_alive = await loop.run_in_executor(
                None,
                lambda: self.discovery.probe_comfy_target(
                    url=prev_target.url,
                    auth_header=prev_target.auth_header,
                    source_label=prev_target.source_label or "EasyColab 自动发现",
                    gpu_name=prev_target.gpu_name,
                    timeout_s=8.0,
                ),
            )
            if still_alive.online:
                self.target = still_alive
                return still_alive

        fallback_url = str(self.cfg.get("本地回退测试地址") or "").strip()
        if fallback_url:
            fb = await loop.run_in_executor(None, lambda: self.discovery.probe_local_fallback(fallback_url))
            if fb and fb.online:
                self.target = fb
                _log(f"未检测到在线云端卡，已按配置连接测试后端：{fb.url}")
                return fb
        self.target = found
        _log("当前未检测到在线的 EasyColab 云端 ComfyUI，请在控制台 /_bridge/ 中连接或先在 EasyColab 启动 ComfyUI。")
        return self.target

    async def _prewarm_metadata(self) -> None:
        """连接成功后后台悄悄预热 /object_info，确保用户打开画布立即秒出节点。"""
        if not self.target or not self.target.online:
            return
        for p in ("/api/object_info", "/object_info"):
            try:
                await self._fetch_and_store_swr(p)
                break
            except Exception:
                continue

    def _inject_bridge_widget_if_html(self, path: str, content_type: str, body: bytes) -> bytes:
        if path not in ("/", "/index.html"):
            return body
        if "text/html" not in (content_type or "").lower():
            return body
        try:
            html = body.decode("utf-8", errors="ignore")
            if "ec-bridge-pill" in html:
                return body
            idx = html.lower().rfind("</body>")
            if idx != -1:
                html = html[:idx] + BRIDGE_FLOATING_WIDGET + html[idx:]
            else:
                html = html + BRIDGE_FLOATING_WIDGET
            return html.encode("utf-8")
        except Exception:
            return body

    async def _fetch_and_store_swr(self, path_qs: str) -> tuple[int, bytes, str]:
        assert self.client_session is not None
        assert self.target is not None
        upstream_url = f"{self.target.url}{path_qs}"
        headers = build_upstream_headers(self.target.url, {}, self.target.auth_header)
        proxy = _proxy_for_url(upstream_url)
        async with self.client_session.get(upstream_url, headers=headers, proxy=proxy) as resp:
            data = await resp.read()
            ctype = resp.headers.get("Content-Type", "application/json; charset=utf-8")
            if resp.status == 200 and data:
                self.swr_mem[f"{self._target_fingerprint()}::{path_qs}"] = (time.time(), data, ctype)
                bin_p, meta_p = self._meta_cache_paths(path_qs)
                try:
                    tmp_b = bin_p.with_suffix(".tmp")
                    tmp_b.write_bytes(data)
                    os.replace(tmp_b, bin_p)
                    meta_p.write_text(json.dumps({"content_type": ctype, "ts": time.time()}, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
            return resp.status, data, ctype

    async def _bg_refresh_swr(self, path_qs: str) -> None:
        key = f"{self._target_fingerprint()}::{path_qs}"
        if key in self.swr_refreshing:
            return
        self.swr_refreshing.add(key)
        try:
            await self._fetch_and_store_swr(path_qs)
        except Exception:
            pass
        finally:
            self.swr_refreshing.discard(key)

    async def _handle_swr_json(self, request: web.Request) -> web.StreamResponse:
        path_qs = request.rel_url.raw_path_qs
        mem_key = f"{self._target_fingerprint()}::{path_qs}"

        # 1. 内存秒命中 (< 2 ms)
        cached = self.swr_mem.get(mem_key)
        if cached is not None:
            ts, data, ctype = cached
            self.stats["swr_fast_hits"] += 1
            if time.time() - ts > 45:
                asyncio.create_task(self._bg_refresh_swr(path_qs))
            out_data = self.mcp_bridge.inject_extension_list(request.path, data)
            return web.Response(
                body=out_data,
                status=200,
                headers={"Content-Type": ctype, "X-Bridge-Cache": "HIT-MEM-SWR"},
            )

        # 2. 本地磁盘缓存秒命中 (< 10 ms)
        bin_p, meta_p = self._meta_cache_paths(path_qs)
        if bin_p.is_file() and meta_p.is_file():
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                data = bin_p.read_bytes()
                ctype = str(meta.get("content_type") or "application/json")
                self.swr_mem[mem_key] = (float(meta.get("ts") or 0), data, ctype)
                self.stats["swr_fast_hits"] += 1
                asyncio.create_task(self._bg_refresh_swr(path_qs))
                out_data = self.mcp_bridge.inject_extension_list(request.path, data)
                return web.Response(
                    body=out_data,
                    status=200,
                    headers={"Content-Type": ctype, "X-Bridge-Cache": "HIT-DISK-SWR"},
                )
            except Exception:
                pass

        # 3. 首次从云端拉取并落盘缓存
        status, data, ctype = await self._fetch_and_store_swr(path_qs)
        out_data = self.mcp_bridge.inject_extension_list(request.path, data) if status == 200 else data
        return web.Response(
            body=out_data,
            status=status,
            headers={"Content-Type": ctype, "X-Bridge-Cache": "MISS-FETCH"},
        )

    def _serve_installed_frontend(self, request: web.Request) -> Optional[web.StreamResponse]:
        root = self.local_frontend_root
        if root is None or request.method not in ("GET", "HEAD"):
            return None
        path = request.path
        headers = {"X-Bridge-Frontend": "LOCAL-INSTALLED"}
        if path in ("/", "/index.html"):
            data = (root / "index.html").read_bytes()
            data = self._inject_bridge_widget_if_html(path, "text/html", data)
            return web.Response(body=data, content_type="text/html", headers={**headers, "Cache-Control": "no-cache"})
        if not (
            path.startswith(("/assets/", "/cursor/", "/extensions/", "/fonts/", "/oauth/", "/scripts/"))
            or path in ("/build-manifest.json", "/materialdesignicons.min.css")
        ):
            return None
        local_file = (root / path.lstrip("/")).resolve()
        if local_file.is_relative_to(root) and local_file.is_file():
            return web.FileResponse(local_file, headers=headers)
        return None

    async def _handle_static_cached(self, request: web.Request) -> web.StreamResponse:
        assert self.client_session is not None
        assert self.target is not None
        path = request.path
        path_qs = request.rel_url.raw_path_qs
        bin_p, meta_p = self._static_cache_paths(path_qs)

        # 命中本地永久硬盘缓存（0ms 秒出，跨卡复用）
        if self.enable_static_cache and bin_p.is_file() and meta_p.is_file():
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                data = bin_p.read_bytes()
                ctype = str(meta.get("content_type") or mimetypes.guess_type(path)[0] or "application/octet-stream")
                data = self._inject_bridge_widget_if_html(path, ctype, data)
                self.stats["static_disk_hits"] += 1
                cache_hdr = "no-cache" if path in ("/", "/index.html") else "public, max-age=86400"
                return web.Response(
                    body=data,
                    status=200,
                    headers={
                        "Content-Type": ctype,
                        "Cache-Control": cache_hdr,
                        "X-Bridge-Cache": "HIT-DISK",
                    },
                )
            except Exception:
                pass

        # 首次跨国拉取并永久写入本地缓存目录
        upstream_url = f"{self.target.url}{path_qs}"
        headers = build_upstream_headers(self.target.url, dict(request.headers), self.target.auth_header)
        proxy = _proxy_for_url(upstream_url)
        async with self.client_session.get(upstream_url, headers=headers, proxy=proxy) as resp:
            data = await resp.read()
            ctype = resp.headers.get("Content-Type") or mimetypes.guess_type(path)[0] or "application/octet-stream"
            self.stats["static_upstream_fetches"] += 1
            if resp.status == 200 and self.enable_static_cache and data:
                try:
                    tmp_b = bin_p.with_suffix(".tmp")
                    tmp_b.write_bytes(data)
                    os.replace(tmp_b, bin_p)
                    meta_p.write_text(
                        json.dumps({"content_type": ctype, "path": path_qs, "ts": time.time()}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            out_body = self._inject_bridge_widget_if_html(path, ctype, data) if resp.status == 200 else data
            return web.Response(
                body=out_body,
                status=resp.status,
                headers={"Content-Type": ctype, "X-Bridge-Cache": "MISS-FETCH"},
            )

    async def _handle_view_fastpath(self, request: web.Request) -> Optional[web.StreamResponse]:
        """如果成品已经自动归档到本地 D 盘，直接从本地 SSD 秒播，绝不再跨国二次下载！"""
        filename = request.query.get("filename", "").strip()
        subfolder = request.query.get("subfolder", "").strip()
        media_type = request.query.get("type", "output").strip() or "output"
        if not filename or media_type != "output":
            return None
        local_path = self.organizer.find_local_file(filename, subfolder=subfolder, media_type=media_type)
        if local_path and local_path.is_file():
            self.stats["local_media_hits"] += 1
            resp = web.FileResponse(path=local_path)
            resp.headers["X-Bridge-Cache"] = "HIT-LOCAL-DDRIVE"
            return resp
        return None

    def _backup_submitted_workflow(self, prompt_id: str) -> None:
        entry = self.submitted_workflows.get(prompt_id)
        if not entry or not self.enable_workflow_backup:
            return
        payload, task_label = entry
        try:
            self.organizer.save_workflow_json(prompt_id, payload, task_label=task_label)
        except Exception as exc:
            _log(f"工作流备份跳过 ({prompt_id[:8]}): {exc}")

    async def _archive_prompt_outputs(self, prompt_id: str, node_output: Optional[dict] = None) -> None:
        """后台自动下载云端刚生成的成品，按中文规范落盘到 D 盘并备份工作流。"""
        if not self.enable_auto_archive or not self.target or not self.client_session:
            return
        if not prompt_id:
            return

        wf_entry = self.submitted_workflows.get(prompt_id)
        task_label = wf_entry[1] if wf_entry else ""
        if wf_entry:
            self._backup_submitted_workflow(prompt_id)

        items: list[dict] = []
        if isinstance(node_output, dict):
            for key in ("images", "videos", "gifs", "audio"):
                vals = node_output.get(key)
                if isinstance(vals, list):
                    for it in vals:
                        if isinstance(it, dict) and it.get("filename"):
                            items.append(it)

        # 若 WS 事件未携带明细，则查 /history/{prompt_id}
        if not items and prompt_id not in self.synced_prompts:
            try:
                u = f"{self.target.url}/history/{urllib.parse.quote(prompt_id)}"
                h = build_upstream_headers(self.target.url, {}, self.target.auth_header)
                async with self.client_session.get(u, headers=h, proxy=_proxy_for_url(u)) as r:
                    if r.status == 200:
                        hist = await r.json()
                        entry = hist.get(prompt_id) if isinstance(hist, dict) else None
                        outs = (entry or {}).get("outputs") or {}
                        for nd in outs.values():
                            if not isinstance(nd, dict):
                                continue
                            for key in ("images", "videos", "gifs", "audio"):
                                vals = nd.get(key)
                                if isinstance(vals, list):
                                    for it in vals:
                                        if isinstance(it, dict) and it.get("filename"):
                                            items.append(it)
            except Exception as exc:
                _log(f"查询云端任务记录失败 ({prompt_id[:8]}): {exc}")

        for it in items:
            fn = str(it.get("filename") or "").strip()
            sub = str(it.get("subfolder") or "").strip()
            mtype = str(it.get("type") or "output").strip() or "output"
            if not fn or mtype == "temp":
                continue
            if self.organizer.find_local_file(fn, subfolder=sub, media_type=mtype):
                continue
            try:
                qs = urllib.parse.urlencode({"filename": fn, "subfolder": sub, "type": mtype})
                u = f"{self.target.url}/view?{qs}"
                h = build_upstream_headers(self.target.url, {}, self.target.auth_header)
                async with self.client_session.get(u, headers=h, proxy=_proxy_for_url(u)) as r:
                    if r.status == 200:
                        raw = await r.read()
                        rec = self.organizer.save_media_bytes(
                            remote_filename=fn,
                            subfolder=sub,
                            media_type=mtype,
                            data=raw,
                            task_label=task_label,
                            prompt_id=prompt_id,
                        )
                        self.stats["auto_archived_files"] += 1
                        _log(f"已自动归档至 D 盘 [{rec.get('category')}]: {rec.get('local_path')}")
            except Exception as exc:
                _log(f"自动拉取成品失败 ({fn}): {exc}")

        self.synced_prompts.add(prompt_id)
        if not wf_entry:
            self._backup_submitted_workflow(prompt_id)

    async def _watch_prompt_until_done(self, prompt_id: str, max_wait_s: float = 1800.0) -> None:
        """无浏览器 WS 时兜底轮询 /history/{prompt_id}，确保 MCP 直提任务出片同样自动回传 D 盘。"""
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            if prompt_id in self.synced_prompts:
                return
            if not self.target or not self.target.online or not self.client_session:
                return
            await asyncio.sleep(3.0)
            if prompt_id in self.synced_prompts:
                return
            try:
                u = f"{self.target.url}/history/{urllib.parse.quote(prompt_id)}"
                h = build_upstream_headers(self.target.url, {}, self.target.auth_header)
                async with self.client_session.get(u, headers=h, proxy=_proxy_for_url(u)) as r:
                    if r.status == 200:
                        hist = await r.json()
                        entry = hist.get(prompt_id) if isinstance(hist, dict) else None
                        if isinstance(entry, dict) and (entry.get("outputs") or (entry.get("status") or {}).get("completed")):
                            await self._archive_prompt_outputs(prompt_id)
                            return
            except Exception:
                pass

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        """全双工 WebSocket 中继 (/ws)，兼做云端完成事件监听。"""
        if not self.target or not self.target.online or not self.client_session:
            return web.Response(status=503, text="云端算力尚未连接，请先打开 /_bridge/ 控制台。")

        ws_browser = web.WebSocketResponse(heartbeat=20.0, max_msg_size=64 * 1024 * 1024)
        await ws_browser.prepare(request)

        ws_scheme = "wss" if self.target.url.startswith("https://") else "ws"
        host_part = self.target.url.split("://", 1)[1]
        upstream_ws_url = f"{ws_scheme}://{host_part}{request.rel_url.raw_path_qs}"
        headers = build_upstream_headers(self.target.url, dict(request.headers), self.target.auth_header, is_ws=True)

        self.stats["ws_active"] += 1
        try:
            async with self.client_session.ws_connect(
                upstream_ws_url,
                headers=headers,
                proxy=_proxy_for_url(upstream_ws_url),
                heartbeat=20.0,
                max_msg_size=64 * 1024 * 1024,
            ) as ws_cloud:

                async def browser_to_cloud() -> None:
                    async for msg in ws_browser:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await ws_cloud.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await ws_cloud.send_bytes(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            break

                async def cloud_to_browser() -> None:
                    async for msg in ws_cloud:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            if self.enable_auto_archive and '"executed"' in msg.data:
                                try:
                                    ev = json.loads(msg.data)
                                    if ev.get("type") == "executed":
                                        ed = ev.get("data") or {}
                                        pid = str(ed.get("prompt_id") or "")
                                        out = ed.get("output")
                                        if pid:
                                            asyncio.create_task(self._archive_prompt_outputs(pid, out))
                                except Exception:
                                    pass
                            await ws_browser.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await ws_browser.send_bytes(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            break

                t1 = asyncio.create_task(browser_to_cloud())
                t2 = asyncio.create_task(cloud_to_browser())
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                for d in done:
                    d.exception() if not d.cancelled() else None
        except Exception as exc:
            _log(f"WebSocket 中继断开: {type(exc).__name__}: {str(exc)[:140]}")
        finally:
            self.stats["ws_active"] = max(0, self.stats["ws_active"] - 1)
            if not ws_browser.closed:
                await ws_browser.close()
        return ws_browser

    async def handle_proxy(self, request: web.Request) -> web.StreamResponse:
        """统一代理入口：优先本地缓存 / D盘直出，自动识别任意路径 WebSocket 升级。"""
        # 自动识别任意插件的 WebSocket 升级请求（如 /ws、/agent/events 等）
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self.handle_ws(request)

        # 未连接云端时，首页直接引导至中文控制中心
        if not self.target or not self.target.online:
            if request.path in ("/", "/index.html"):
                raise web.HTTPFound("/_bridge/")
            return web.json_response(
                {"error": "尚未连接云端 ComfyUI 算力，请先访问 /_bridge/ 控制台进行连接。"},
                status=503,
            )

        assert self.client_session is not None
        path = request.path

        installed_frontend = self._serve_installed_frontend(request)
        if installed_frontend is not None:
            return installed_frontend

        # 1. 本地 D 盘极速直出 (/view)
        if request.method == "GET" and path in ("/view", "/api/view"):
            fast = await self._handle_view_fastpath(request)
            if fast is not None:
                return fast

        # 2. 元数据秒开缓存 (/object_info 等)
        if request.method == "GET" and self.enable_swr_cache and path in SWR_JSON_PATHS:
            try:
                return await self._handle_swr_json(request)
            except Exception as exc:
                _log(f"元数据拉取失败 ({path}): {exc}")

        # 3. 前端静态资源永久本地缓存
        if request.method == "GET" and self._is_static_path(path):
            try:
                return await self._handle_static_cached(request)
            except Exception as exc:
                _log(f"静态资源拉取失败 ({path}): {exc}")

        # 4. 拦截 /prompt 保存提交的工作流（用于出片后自动归档到 04_工作流备份）
        body_bytes: Optional[bytes] = None
        parsed_prompt_payload: Optional[dict] = None
        if request.method == "POST" and path in ("/prompt", "/api/prompt"):
            body_bytes = await request.read()
            try:
                parsed_prompt_payload = json.loads(body_bytes.decode("utf-8"))
            except Exception:
                parsed_prompt_payload = None
        elif request.method in ("POST", "PUT", "PATCH"):
            body_bytes = await request.read()

        # 5. 透明转发给云端 ComfyUI（保留 %2F 编码，避免 /api/userdata/workflows%2F... 404/405）
        upstream_url = f"{self.target.url}{request.rel_url.raw_path_qs}"
        fwd_headers = build_upstream_headers(self.target.url, dict(request.headers), self.target.auth_header)

        try:
            async with self.client_session.request(
                request.method,
                upstream_url,
                headers=fwd_headers,
                data=body_bytes,
                proxy=_proxy_for_url(upstream_url),
                allow_redirects=False,
            ) as resp:
                resp_headers = {
                    k: v for k, v in resp.headers.items()
                    if k.lower() not in HOP_BY_HOP_RESP_HEADERS
                }

                # /prompt 返回 prompt_id 时记录工作流对应关系
                if parsed_prompt_payload is not None and resp.status == 200:
                    raw = await resp.read()
                    try:
                        rj = json.loads(raw.decode("utf-8"))
                        pid = str(rj.get("prompt_id") or "")
                        if pid:
                            label = _extract_task_label(parsed_prompt_payload)
                            self.submitted_workflows[pid] = (parsed_prompt_payload, label)
                            # 仅保留最近 100 条内存记录
                            if len(self.submitted_workflows) > 100:
                                oldest = next(iter(self.submitted_workflows))
                                self.submitted_workflows.pop(oldest, None)
                            if self.enable_auto_archive:
                                # A short task can finish over WebSocket before its POST response arrives.
                                if pid in self.synced_prompts:
                                    self._backup_submitted_workflow(pid)
                                elif self.stats.get("ws_active", 0) <= 0:
                                    asyncio.create_task(self._watch_prompt_until_done(pid))
                    except Exception:
                        pass
                    return web.Response(body=raw, status=resp.status, headers=resp_headers)

                # 若本次是 /view 且为 output 文件，下载完顺手归档到 D 盘
                if request.method == "GET" and path in ("/view", "/api/view") and resp.status == 200:
                    raw = await resp.read()
                    fn = request.query.get("filename", "").strip()
                    sub = request.query.get("subfolder", "").strip()
                    mtype = request.query.get("type", "output").strip() or "output"
                    if self.enable_auto_archive and fn and mtype == "output" and raw:
                        try:
                            if not self.organizer.find_local_file(fn, subfolder=sub, media_type=mtype):
                                self.organizer.save_media_bytes(fn, sub, mtype, raw)
                                self.stats["auto_archived_files"] += 1
                        except Exception:
                            pass
                    return web.Response(body=raw, status=resp.status, headers=resp_headers)

                # 流式透传普通响应
                stream_resp = web.StreamResponse(status=resp.status, headers=resp_headers)
                await stream_resp.prepare(request)
                async for chunk in resp.content.iter_chunked(65536):
                    await stream_resp.write(chunk)
                await stream_resp.write_eof()
                return stream_resp
        except Exception as exc:
            _log(f"代理转发失败 [{request.method} {path}]: {type(exc).__name__}: {str(exc)[:160]}")
            return web.json_response(
                {"error": f"云端连接异常：{type(exc).__name__}", "hint": "请打开 /_bridge/ 检查云端显卡是否在线"},
                status=502,
            )

    # ─── 中文控制台与管理 API (/_bridge/...) ──────────────────────────────────

    async def api_health(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "started_at": self.started_at,
            "local_url": f"http://{self.host}:{self.port}",
            "target": self.target.to_safe_dict() if self.target else None,
            "mcp_bridge": self.mcp_bridge.available,
            "local_frontend_installed": self.local_frontend_root is not None,
            "stats": self.stats,
            "outputs": self.organizer.get_stats(),
        })

    async def api_discover(self, _request: web.Request) -> web.Response:
        loop = asyncio.get_running_loop()
        # 仅清除手动锁定以便发现新云端卡，但不清空内存中已认证的在线目标，防止误掉线
        self.discovery.clear_manual_target(clear_last_online=False)
        found = await self.refresh_target_async(preserve_active=True)
        live_gpus = await loop.run_in_executor(None, self.discovery.list_live_colab_gpus)
        local_fb = await loop.run_in_executor(None, self.discovery.probe_local_fallback)
        return web.json_response({
            "ok": bool(found and found.online),
            "target": found.to_safe_dict() if found else None,
            "live_colab_gpus": live_gpus,
            "local_fallback_available": bool(local_fb and local_fb.online),
            "local_fallback_gpu": (local_fb.gpu_name if local_fb else ""),
        })

    async def api_connect(self, request: web.Request) -> web.Response:
        body = await request.json()
        url = str(body.get("url") or "").strip()
        password = str(body.get("password") or "").strip()
        label = str(body.get("source_label") or "手动连接").strip()
        if not url:
            return web.json_response({"ok": False, "error": "请输入有效的 ComfyUI 地址"}, status=400)
        loop = asyncio.get_running_loop()
        t = await loop.run_in_executor(None, lambda: self.discovery.set_manual_target(url, password, label))
        self.target = t
        self.swr_mem.clear()
        if t.online:
            _log(f"已手动切换到后端：{t.url} ({t.gpu_name or 'GPU'})")
            asyncio.create_task(self._prewarm_metadata())
        return web.json_response({"ok": t.online, "target": t.to_safe_dict()})

    async def api_clear_cache(self, _request: web.Request) -> web.Response:
        removed = 0
        for folder in (self.static_cache_dir, self.meta_cache_dir):
            for p in folder.glob("*"):
                if p.is_file():
                    try:
                        p.unlink()
                        removed += 1
                    except Exception:
                        pass
        self.swr_mem.clear()
        _log(f"已清理本地缓存文件：{removed} 个")
        return web.json_response({"ok": True, "removed": removed})

    async def api_recent_outputs(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "stats": self.organizer.get_stats(),
            "items": self.organizer.list_recent_outputs(limit=30),
        })

    async def api_open_outputs(self, _request: web.Request) -> web.Response:
        out_dir = str(self.organizer.output_root)
        try:
            if sys.platform.startswith("win"):
                os.startfile(out_dir)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", out_dir])
            return web.json_response({"ok": True, "path": out_dir})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def api_disconnect(self, _request: web.Request) -> web.Response:
        """断开当前后端并清除上次记录，专注等待 EasyColab 云端连接。"""
        self.discovery.clear_manual_target(clear_last_online=True)
        last_file = self.cache_root / "上次连接目标.json"
        if last_file.is_file():
            try:
                last_file.unlink()
            except Exception:
                pass
        self.target = None
        self.swr_mem.clear()
        _log("已断开当前算力后端并清除旧绑定。")
        return web.json_response({"ok": True})

    async def api_launch_easycolab(self, _request: web.Request) -> web.Response:
        """一键打开 EasyColab 桌面客户端（方便用户先唤醒云端显卡并开启 ComfyUI）。"""
        bat = BRIDGE_ROOT.parent / "start_easycolab.bat"
        if not bat.is_file():
            return web.json_response({"ok": False, "error": f"未找到 {bat}"}, status=404)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(bat))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["sh", str(bat)])
            return web.json_response({"ok": True, "path": str(bat)})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def handle_console_page(self, _request: web.Request) -> web.Response:
        html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>EasyColab 本地 ComfyUI 丝滑中转桥</title>
<style>
  :root {{
    --bg: #0b1020; --card: #131b2e; --border: #24324f;
    --text: #edf2ff; --muted: #93a4c7; --accent: #3b82f6;
    --ok: #22c55e; --warn: #f59e0b;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px;
    background: var(--bg); color: var(--text);
    font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif;
  }}
  .wrap {{ max-width: 960px; margin: 0 auto; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  .sub {{ color: var(--muted); margin-bottom: 20px; font-size: 14px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; margin-bottom: 16px; }}
  .card {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: 14px; padding: 18px;
  }}
  .card h2 {{ margin: 0 0 12px; font-size: 16px; }}
  .badge {{
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
  }}
  .badge.ok {{ background: rgba(34,197,94,0.16); color: #86efac; border: 1px solid rgba(34,197,94,0.35); }}
  .badge.warn {{ background: rgba(245,158,11,0.16); color: #fde68a; border: 1px solid rgba(245,158,11,0.35); }}
  .row {{ display: flex; gap: 10px; flex-wrap: wrap; margin-top: 12px; }}
  input {{
    flex: 1; min-width: 220px; padding: 10px 12px; border-radius: 8px;
    border: 1px solid var(--border); background: #0c1324; color: var(--text); font-size: 14px;
  }}
  button, a.btn {{
    display: inline-flex; align-items: center; justify-content: center;
    padding: 9px 15px; border-radius: 8px; border: 1px solid rgba(255,255,255,0.14);
    background: #1e293b; color: #fff; font-size: 13px; cursor: pointer; text-decoration: none;
  }}
  button.primary, a.btn.primary {{ background: var(--accent); border-color: var(--accent); font-weight: 600; }}
  button:hover, a.btn:hover {{ filter: brightness(1.12); }}
  .kv {{ font-size: 13px; color: var(--muted); line-height: 1.8; }}
  .kv b {{ color: var(--text); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
  th, td {{ text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 500; }}
  .msg {{ margin-top: 10px; font-size: 13px; color: #93c5fd; min-height: 18px; }}
  code {{ background: rgba(255,255,255,0.08); padding: 2px 6px; border-radius: 5px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>EasyColab 本地 ComfyUI 丝滑中转桥</h1>
  <div class="sub">界面永久缓存在本地硬盘秒开，算力与模型自动连接 EasyColab 云端，出片自动按中文分类归档到 D 盘。</div>

  <div class="grid">
    <div class="card">
      <h2>1. 当前算力连接状态</h2>
      <div id="statusBadge" class="badge warn">正在检查...</div>
      <div class="kv" id="targetInfo" style="margin-top:10px;">加载中...</div>
      <div class="row">
        <a class="btn primary" id="openCanvasBtn" href="/">进入丝滑 ComfyUI 画布</a>
        <button onclick="autoDiscover()">自动搜索 EasyColab 云端</button>
        <button onclick="launchEasyColab()">打开 EasyColab 开卡</button>
        <button id="disconnectBtn" style="display:none;" onclick="disconnectBackend()">断开当前后端</button>
        <button id="localTestBtn" style="display:none;" onclick="connectLocal8188()">连本机 8188 备用</button>
      </div>
      <div class="msg" id="actionMsg"></div>
    </div>

    <div class="card">
      <h2>2. 缓存加速与 D 盘归档统计</h2>
      <div class="kv" id="statsInfo">加载中...</div>
      <div class="row">
        <button class="primary" onclick="openOutputs()">打开 D 盘中文出片目录</button>
        <button onclick="clearCache()">刷新/清理前端缓存</button>
      </div>
    </div>
  </div>

  <div class="card" style="margin-bottom:16px;">
    <h2>3. 手动指定云端 ComfyUI 地址（随时切卡）</h2>
    <div class="kv">
      如果你在 EasyColab 里已经启动了 ComfyUI，可以直接点上方「自动搜索」；也可以把云端公网地址（如 <code>https://xxx.trycloudflare.com</code>）粘贴在下面一键接入（密码会自动匹配本机 EasyColab 记录，通常不用手填）。
    </div>
    <div class="row">
      <input id="manualUrl" placeholder="粘贴云端 ComfyUI 地址，例如 https://xxxx.trycloudflare.com" />
      <input id="manualPw" type="password" placeholder="管理密码（留空则自动匹配）" style="max-width:220px;" />
      <button class="primary" onclick="connectManual()">立即连接</button>
    </div>
  </div>

  <div class="card">
    <h2>4. 最近自动归档到 D 盘的成品（按中文分类）</h2>
    <div class="kv">归档根目录：<code>{self.organizer.output_root}</code>（自动分为 <code>01_图片</code> / <code>02_视频</code> / <code>03_音频</code> / <code>04_工作流备份</code>）</div>
    <table>
      <thead><tr><th>时间</th><th>分类</th><th>文件名</th><th>大小</th></tr></thead>
      <tbody id="recentBody"><tr><td colspan="4" style="color:var(--muted);">暂无归档记录，出片后将自动同步到这里。</td></tr></tbody>
    </table>
  </div>
</div>

<script>
async function loadState() {{
  const r = await fetch('/_bridge/api/health');
  const d = await r.json();
  const badge = document.getElementById('statusBadge');
  const info = document.getElementById('targetInfo');
  const t = d.target;
  if (t && t.online) {{
    badge.className = 'badge ok';
    badge.textContent = '已在线 · ' + (t.source_label || '云端算力');
    document.getElementById('disconnectBtn').style.display = 'inline-flex';
    info.innerHTML =
      '后端地址：<b>' + t.url + '</b><br>' +
      '算力显卡：<b>' + (t.gpu_name || '已连接') + '</b><br>' +
      '本地固定入口：<b>' + d.local_url + '</b>';
  }} else {{
    badge.className = 'badge warn';
    badge.textContent = '等待连接 EasyColab 云端 ComfyUI';
    document.getElementById('disconnectBtn').style.display = 'none';
    info.innerHTML =
      '当前未检测到在线的 EasyColab 云端 ComfyUI。<br>' +
      '<b>操作步骤：</b>① 点下方「打开 EasyColab 开卡」唤醒 A100/G4/L4 → ② 在 EasyColab 里点「启动 ComfyUI」→ ③ 回到这里会自动接通（或点「自动搜索」）。';
  }}
  const st = d.stats || {{}};
  const out = d.outputs || {{}};
  const bc = out.by_category || {{}};
  document.getElementById('statsInfo').innerHTML =
    (d.local_frontend_installed ? 'ComfyUI 画布已安装在本机' : '前端使用云端缓存在本机') + '<br>' +
    '前端硬盘秒开命中：<b>' + (st.static_disk_hits || 0) + '</b> 次（首次拉取 ' + (st.static_upstream_fetches || 0) + ' 次）<br>' +
    '节点列表秒开命中：<b>' + (st.swr_fast_hits || 0) + '</b> 次 · 本地视频秒播：<b>' + (st.local_media_hits || 0) + '</b> 次<br>' +
    'D 盘已归档：<b>' + (out.total_count || 0) + '</b> 个文件（图片 ' + (bc['01_图片']||0) + ' / 视频 ' + (bc['02_视频']||0) + ' / 音频 ' + (bc['03_音频']||0) + '）';
}}

async function loadRecent() {{
  const r = await fetch('/_bridge/api/recent_outputs');
  const d = await r.json();
  const tbody = document.getElementById('recentBody');
  const items = d.items || [];
  if (!items.length) return;
  tbody.innerHTML = items.slice(0, 15).map(it => {{
    const kb = ((it.size_bytes || 0) / 1024).toFixed(1) + ' KB';
    return '<tr><td>' + (it.saved_at || '') + '</td><td>' + (it.category || '') + '</td><td>' + (it.remote_filename || '') + '</td><td>' + kb + '</td></tr>';
  }}).join('');
}}

async function autoDiscover() {{
  const msg = document.getElementById('actionMsg');
  msg.textContent = '正在自动搜索 EasyColab 云端 ComfyUI 与在线 Colab 显卡...';
  const r = await fetch('/_bridge/api/discover', {{method: 'POST'}});
  const d = await r.json();
  if (d.local_fallback_available) {{
    document.getElementById('localTestBtn').style.display = 'inline-flex';
  }}
  if (d.ok) {{
    msg.textContent = '已成功连接！点击蓝色「进入丝滑 ComfyUI 画布」即可开始使用。';
  }} else {{
    const n = (d.live_colab_gpus || []).length;
    msg.textContent = '暂未找到正在运行的 EasyColab 云端 ComfyUI（当前在线 Colab 显卡数：' + n + '）。请先在 EasyColab 启动云端 ComfyUI 后再点一次。';
  }}
  await loadState();
}}

async function connectManual() {{
  const url = document.getElementById('manualUrl').value.trim();
  const pw = document.getElementById('manualPw').value.trim();
  const msg = document.getElementById('actionMsg');
  if (!url) {{ msg.textContent = '请先输入云端 ComfyUI 地址。'; return; }}
  msg.textContent = '正在测试连接...';
  const r = await fetch('/_bridge/api/connect', {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{url: url, password: pw, source_label: '手动连接'}})
  }});
  const d = await r.json();
  msg.textContent = d.ok ? '连接成功！现在可以点击「进入丝滑 ComfyUI 画布」。' : ('连接失败：' + ((d.target && d.target.detail) || d.error || '目标不可达'));
  await loadState();
}}

async function connectLocal8188() {{
  const msg = document.getElementById('actionMsg');
  msg.textContent = '正在连接本机 127.0.0.1:8188...';
  const r = await fetch('/_bridge/api/connect', {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{url: 'http://127.0.0.1:8188', source_label: '本机8188测试后端'}})
  }});
  const d = await r.json();
  msg.textContent = d.ok ? '已连上本机 8188 后端！可点击「进入丝滑 ComfyUI 画布」体验中转桥与自动归档。' : '本机 8188 未响应。';
  await loadState();
}}

async function openOutputs() {{
  await fetch('/_bridge/api/open_outputs', {{method: 'POST'}});
}}

async function launchEasyColab() {{
  const msg = document.getElementById('actionMsg');
  const r = await fetch('/_bridge/api/launch_easycolab', {{method: 'POST'}});
  const d = await r.json();
  msg.textContent = d.ok ? '正在打开 EasyColab 客户端！在里面启动云端 ComfyUI 后，这里会自动搜到并接通。' : ('打开失败：' + (d.error || ''));
}}

async function disconnectBackend() {{
  await fetch('/_bridge/api/disconnect', {{method: 'POST'}});
  document.getElementById('actionMsg').textContent = '已断开当前后端并移除本机绑定。请先在 EasyColab 开启云端 ComfyUI，再点「自动搜索」。';
  await loadState();
}}

async function clearCache() {{
  const r = await fetch('/_bridge/api/clear_cache', {{method: 'POST'}});
  const d = await r.json();
  document.getElementById('actionMsg').textContent = '已清理 ' + (d.removed || 0) + ' 个本地缓存文件，下次打开将自动拉取最新版。';
  await loadState();
}}

(async () => {{
  await loadState();
  loadRecent();
  const badge = document.getElementById('statusBadge');
  if (!badge || badge.className.includes('warn')) {{
    await autoDiscover();
  }}
}})();
// 若当前尚未连接，每 8 秒自动悄悄探测一次 EasyColab 云端是否已开机
setInterval(async () => {{
  const badge = document.getElementById('statusBadge');
  if (badge && badge.className.includes('warn')) {{
    await autoDiscover();
  }}
}}, 8000);
</script>
</body>
</html>"""
        return web.Response(text=html, content_type="text/html")

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=512 * 1024 * 1024)
        app.on_startup.append(self.startup)
        app.on_cleanup.append(self.cleanup)

        # 中转桥中文控制中心与管理 API
        app.router.add_get("/_bridge", self.handle_console_page)
        app.router.add_get("/_bridge/", self.handle_console_page)
        app.router.add_get("/_bridge/api/health", self.api_health)
        app.router.add_post("/_bridge/api/discover", self.api_discover)
        app.router.add_post("/_bridge/api/connect", self.api_connect)
        app.router.add_post("/_bridge/api/clear_cache", self.api_clear_cache)
        app.router.add_get("/_bridge/api/recent_outputs", self.api_recent_outputs)
        app.router.add_post("/_bridge/api/open_outputs", self.api_open_outputs)
        app.router.add_post("/_bridge/api/disconnect", self.api_disconnect)
        app.router.add_post("/_bridge/api/launch_easycolab", self.api_launch_easycolab)

        # 本地 ComfyUI MCP (comfy-pilot) 画布操控桥接路由（云端免装插件即可直控）
        self.mcp_bridge.register_routes(app)

        # ComfyUI WebSocket 与全路径代理
        app.router.add_get("/ws", self.handle_ws)
        app.router.add_route("*", "/{tail:.*}", self.handle_proxy)
        return app


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="EasyColab 本地 ComfyUI 中转桥")
    parser.add_argument("--port", type=int, default=None, help="自定义监听端口（如 8190 用于 2 号卡并行）")
    parser.add_argument("--cache-dir", type=str, default=None, help="独立缓存目录，避免多端口冲突")
    parser.add_argument("--output-dir", type=str, default=None, help="独立 D 盘出片目录，避免索引锁竞争")
    parser.add_argument("--no-auto-discover", action="store_true", help="启动时不自动探测 settings.json")
    args, _unknown = parser.parse_known_args()

    bridge = ComfyLocalBridge(
        port_override=args.port,
        cache_dir_override=Path(args.cache_dir) if args.cache_dir else None,
        output_dir_override=Path(args.output_dir) if args.output_dir else None,
        auto_discover_override=False if args.no_auto_discover else None,
    )
    app = bridge.build_app()
    web.run_app(app, host=bridge.host, port=bridge.port, print=None)


if __name__ == "__main__":
    main()
