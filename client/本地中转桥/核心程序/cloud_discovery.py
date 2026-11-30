#!/usr/bin/env python3
"""EasyColab 云端 ComfyUI 自动发现与安全请求头构造模块。

职责：
1. 构造符合 EasyColab `runtime_auth.py` Nginx 规则的上游 HTTP / WebSocket 请求头
   （自动剥离跨站/逐跳头，强制注入同源 `Origin` 与 `Basic easycolab:<pw>` 鉴权）；
2. 仅在内存中读取 `%LOCALAPPDATA%\\EasyColab\\settings.json`，自动探测在线的
   EasyColab 云端 ComfyUI 地址，或匹配手动输入地址对应的管理密码；
3. 提供严格只读的 Colab 活跃 GPU 查询接口（绝不调用 wake / stop_all / unassign）。

安全红线：
- 严禁打印、记录日志或落盘任何密码、Token、`apiAccessKey`、`adminPasswordsByURL` 或 `Authorization` 头。
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

import requests

# 逐跳头与上游禁止透传的请求头（全小写）
_STRIPPED_HEADERS = frozenset({
    "host",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "sec-fetch-user",
    "origin",
    "referer",
    "authorization",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
})

# 回环地址集合（本机探测时跳过系统代理，避免被本地代理软件劫持）
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# EasyColab 常见云端隧道域名后缀
_CLOUD_TUNNEL_HINTS = ("trycloudflare.com", "gradio.live", "ngrok-free.app", "ngrok.io")


def _now_str() -> str:
    """返回本地可读时间戳。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize_url(url: str) -> str:
    """规范化目标 URL：补全协议头并去除末尾斜杠。"""
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    return cleaned.rstrip("/")


def _is_loopback_url(url: str) -> bool:
    """判断 URL 是否指向本机回环地址。"""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host in _LOOPBACK_HOSTS
    except Exception:
        return False


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """以 UTF-8 原子写入 JSON 文件，避免并发或异常退出造成半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


@dataclass
class CloudTarget:
    """已探测或手动指定的 ComfyUI 算力后端信息。"""

    url: str
    auth_header: str = field(default="", repr=False)
    source_label: str = ""
    gpu_name: str = ""
    online: bool = False
    checked_at: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        self.url = _normalize_url(self.url)

    def to_safe_dict(self) -> dict[str, Any]:
        """返回可安全对外输出与展示的字典（绝不包含 auth_header）。"""
        return {
            "url": self.url,
            "has_auth": bool(self.auth_header),
            "source_label": self.source_label,
            "gpu_name": self.gpu_name,
            "online": self.online,
            "checked_at": self.checked_at,
            "detail": self.detail,
        }


def build_upstream_headers(
    target_url: str,
    incoming_headers: Optional[Mapping[str, str]],
    auth_header: str = "",
    is_ws: bool = False,
) -> dict[str, str]:
    """构造转发给上游 ComfyUI / EasyColab 的安全请求头。

    关键兼容说明：
    EasyColab 的 `runtime_auth.py` Nginx 会严格校验：
      - `if ($http_sec_fetch_site = cross-site) { return 403; }`
      - `if ($http_origin = https://$http_host) { set $origin_check ""; }`
    因此本函数会剥离所有 `Sec-Fetch-*`、`Origin`、`Referer`、`Authorization` 与逐跳头，
    并强制注入与目标地址完全同源的 `Origin: {scheme}://{netloc}`。
    """
    parsed = urllib.parse.urlparse(_normalize_url(target_url))
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""

    incoming = incoming_headers or {}
    has_chunked_te = any(
        k.lower() == "transfer-encoding" and "chunked" in str(v).lower()
        for k, v in incoming.items()
    )
    strip_content_length = is_ws or has_chunked_te

    headers: dict[str, str] = {}
    for key, value in incoming.items():
        low = str(key).lower()
        if low in _STRIPPED_HEADERS:
            continue
        if low == "content-length" and strip_content_length:
            continue
        headers[str(key)] = str(value)

    if origin:
        headers["Origin"] = origin

    if auth_header:
        headers["Authorization"] = auth_header

    return headers


class CloudDiscovery:
    """EasyColab 云端 ComfyUI 自动发现与手动目标管理器。"""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.last_target_path = self.cache_dir / "上次连接目标.json"
        self._manual_target: Optional[CloudTarget] = None
        self._last_online_target: Optional[CloudTarget] = None

    @staticmethod
    def _easycolab_settings_path() -> Path:
        """定位 Windows 本机 EasyColab 客户端设置文件（仅内存只读）。"""
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "EasyColab" / "settings.json"
        return Path.home() / "AppData" / "Local" / "EasyColab" / "settings.json"

    def _load_easycolab_settings(self) -> tuple[str, dict[str, str]]:
        """仅在内存中读取 EasyColab 设置中的服务地址与密码映射，绝不打印或转存。"""
        settings_path = self._easycolab_settings_path()
        if not settings_path.is_file():
            return "", {}
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception:
            return "", {}
        if not isinstance(raw, dict):
            return "", {}

        server_url = _normalize_url(str(raw.get("colabServerURL") or ""))
        pw_raw = raw.get("adminPasswordsByURL")
        passwords_map: dict[str, str] = {}
        if isinstance(pw_raw, dict):
            for k, v in pw_raw.items():
                ks = str(k or "").strip()
                vs = str(v or "").strip()
                if ks and vs:
                    passwords_map[ks] = vs
        return server_url, passwords_map

    @staticmethod
    def _make_basic_auth(password: str) -> str:
        """生成 EasyColab 专用的 HTTP Basic 鉴权头（用户名固定为 easycolab）。"""
        pw = str(password or "").strip()
        if not pw:
            return ""
        token = base64.b64encode(f"easycolab:{pw}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def _match_password_for_url(
        self,
        url: str,
        passwords_map: Optional[dict[str, str]] = None,
    ) -> str:
        """在内存中按完整地址或主机名匹配管理密码。"""
        norm = _normalize_url(url)
        if not norm:
            return ""
        if passwords_map is None:
            _, passwords_map = self._load_easycolab_settings()
        if not passwords_map:
            return ""

        # 1. 精确匹配（原始值或规范化去尾斜杠值）
        if url in passwords_map:
            return passwords_map[url]
        if norm in passwords_map:
            return passwords_map[norm]

        norm_lower = norm.lower()
        for key, pw in passwords_map.items():
            if _normalize_url(key).lower() == norm_lower:
                return pw

        # 2. 按主机名（netloc）匹配
        target_netloc = urllib.parse.urlparse(norm).netloc.lower()
        if target_netloc:
            for key, pw in passwords_map.items():
                key_netloc = urllib.parse.urlparse(_normalize_url(key)).netloc.lower()
                if key_netloc and key_netloc == target_netloc:
                    return pw

        return ""

    def _save_last_target_non_secret(self, url: str, source_label: str) -> None:
        """仅将不含任何密钥的连接地址与来源标签写入缓存文件。"""
        norm = _normalize_url(url)
        if not norm:
            return
        payload = {
            "url": norm,
            "source_label": str(source_label or ""),
            "updated_at": _now_str(),
        }
        try:
            _atomic_write_json(self.last_target_path, payload)
        except Exception:
            pass

    def _load_last_target_non_secret(self) -> tuple[str, str]:
        """读取上次连接记录（仅地址与来源标签，不含任何密码）。"""
        if not self.last_target_path.is_file():
            return "", ""
        try:
            data = json.loads(self.last_target_path.read_text(encoding="utf-8"))
        except Exception:
            return "", ""
        if not isinstance(data, dict):
            return "", ""
        return _normalize_url(str(data.get("url") or "")), str(data.get("source_label") or "")

    @staticmethod
    def _http_get(
        url: str,
        headers: dict[str, str],
        timeout_s: float,
    ) -> requests.Response:
        """发起只读 GET 探测请求；对本机回环地址自动绕过系统代理。"""
        kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": timeout_s,
            "allow_redirects": False,
        }
        if _is_loopback_url(url):
            kwargs["proxies"] = {"http": None, "https": None}
        return requests.get(url, **kwargs)

    def probe_comfy_target(
        self,
        url: str,
        auth_header: str = "",
        source_label: str = "",
        gpu_name: str = "",
        timeout_s: float = 6.0,
    ) -> CloudTarget:
        """探测目标地址的 `/system_stats` 接口，验证 ComfyUI 是否在线并读取 GPU 型号。"""
        norm = _normalize_url(url)
        checked = _now_str()
        if not norm:
            return CloudTarget(
                url="",
                auth_header="",
                source_label=source_label,
                gpu_name=gpu_name,
                online=False,
                checked_at=checked,
                detail="目标地址为空",
            )

        stats_url = f"{norm}/system_stats"
        headers = build_upstream_headers(norm, {}, auth_header)
        detected_gpu = str(gpu_name or "").strip()

        try:
            resp = self._http_get(stats_url, headers=headers, timeout_s=timeout_s)
        except requests.exceptions.Timeout:
            return CloudTarget(
                url=norm,
                auth_header=auth_header,
                source_label=source_label,
                gpu_name=detected_gpu,
                online=False,
                checked_at=checked,
                detail=f"连接超时（超过 {timeout_s:.1f} 秒未响应）",
            )
        except requests.exceptions.RequestException as exc:
            return CloudTarget(
                url=norm,
                auth_header=auth_header,
                source_label=source_label,
                gpu_name=detected_gpu,
                online=False,
                checked_at=checked,
                detail=f"网络不可达：{type(exc).__name__}",
            )

        if resp.status_code == 200:
            try:
                payload = resp.json()
            except ValueError:
                return CloudTarget(
                    url=norm,
                    auth_header=auth_header,
                    source_label=source_label,
                    gpu_name=detected_gpu,
                    online=False,
                    checked_at=checked,
                    detail="目标返回了非 JSON 响应，可能不是 ComfyUI 服务",
                )

            if isinstance(payload, dict):
                devices = payload.get("devices")
                if isinstance(devices, list) and devices:
                    first = devices[0]
                    if isinstance(first, dict) and first.get("name"):
                        detected_gpu = str(first["name"]).strip()
                return CloudTarget(
                    url=norm,
                    auth_header=auth_header,
                    source_label=source_label,
                    gpu_name=detected_gpu,
                    online=True,
                    checked_at=checked,
                    detail="ComfyUI 响应正常",
                )

            return CloudTarget(
                url=norm,
                auth_header=auth_header,
                source_label=source_label,
                gpu_name=detected_gpu,
                online=False,
                checked_at=checked,
                detail="目标 /system_stats 响应格式异常",
            )

        if resp.status_code == 401:
            detail = "HTTP 401：管理密码未填写或不匹配"
        elif resp.status_code == 403:
            detail = "HTTP 403：云端鉴权或同源校验被拒绝"
        elif resp.status_code == 502 or resp.status_code == 503:
            detail = f"HTTP {resp.status_code}：云端隧道在线但 ComfyUI 尚未就绪"
        else:
            detail = f"HTTP {resp.status_code}：目标服务未返回正常状态"

        return CloudTarget(
            url=norm,
            auth_header=auth_header,
            source_label=source_label,
            gpu_name=detected_gpu,
            online=False,
            checked_at=checked,
            detail=detail,
        )

    def _collect_easycolab_server_candidates(
        self,
        primary_server_url: str,
        passwords_map: dict[str, str],
    ) -> list[str]:
        """整理待探测的 EasyColab 主服务地址列表（优先当前配置地址，其次近期隧道地址）。"""
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(raw_url: str) -> None:
            norm = _normalize_url(raw_url)
            if not norm:
                return
            key = norm.lower()
            if key in seen:
                return
            seen.add(key)
            candidates.append(norm)

        if primary_server_url:
            _add(primary_server_url)

        # 逆序遍历，优先探测最近写入的云端隧道地址
        for raw_url in reversed(list(passwords_map.keys())):
            norm = _normalize_url(raw_url)
            low = norm.lower()
            if low.startswith("https://") and any(h in low for h in _CLOUD_TUNNEL_HINTS):
                _add(norm)

        return candidates

    def _probe_easycolab_server_for_comfy(
        self,
        server_url: str,
        password: str,
        timeout_s: float,
    ) -> Optional[CloudTarget]:
        """通过 EasyColab 的 `/minimax_api/status?touch=0` 只读探测云端 ComfyUI 公网地址。"""
        auth_header = self._make_basic_auth(password)
        status_url = f"{server_url}/minimax_api/status?touch=0"
        headers = build_upstream_headers(server_url, {}, auth_header)

        try:
            resp = self._http_get(status_url, headers=headers, timeout_s=min(4.0, timeout_s))
        except requests.exceptions.RequestException:
            return None

        if resp.status_code != 200:
            return None

        try:
            data = resp.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None

        comfy_info = data.get("comfyui")
        if not isinstance(comfy_info, dict):
            return None

        is_running = bool(comfy_info.get("is_running"))
        public_url = _normalize_url(str(comfy_info.get("public_url") or ""))
        if not (is_running and public_url):
            return None

        hint_gpu = str(data.get("gpu_name") or data.get("gpu") or "").strip()
        target = self.probe_comfy_target(
            url=public_url,
            auth_header=auth_header,
            source_label="EasyColab 自动发现",
            gpu_name=hint_gpu,
            timeout_s=timeout_s,
        )
        if target.online:
            self._last_online_target = target
            self._save_last_target_non_secret(target.url, target.source_label)
            return target
        return None

    def discover(
        self,
        timeout_s: float = 6.0,
        active_target: Optional[CloudTarget] = None,
    ) -> Optional[CloudTarget]:
        """按优先级自动发现可用的 ComfyUI 算力后端：
        1. 若已有手动指定目标，优先复测其在线状态；
        2. 读取本机 EasyColab 设置（仅内存），探测 `/minimax_api/status?touch=0` 或直连隧道地址；
        3. 若 settings.json 被外部进程清空/覆盖，优先使用内存中已认证的活跃目标复测，防止掉线；
        4. 回退读取非敏感缓存 `上次连接目标.json`，在内存中匹配密码后复测。
        """
        # 步骤 1：优先复测当前手动连接目标
        if self._manual_target is not None:
            rechecked = self.probe_comfy_target(
                url=self._manual_target.url,
                auth_header=self._manual_target.auth_header,
                source_label=self._manual_target.source_label or "手动连接",
                gpu_name=self._manual_target.gpu_name,
                timeout_s=timeout_s,
            )
            self._manual_target = rechecked
            if rechecked.online:
                self._last_online_target = rechecked
                return rechecked

        # 步骤 2：自动扫描本机 EasyColab 已连接的云端服务
        primary_server, passwords_map = self._load_easycolab_settings()
        candidates = self._collect_easycolab_server_candidates(primary_server, passwords_map)
        for server_url in candidates:
            pw = self._match_password_for_url(server_url, passwords_map)
            found = self._probe_easycolab_server_for_comfy(
                server_url=server_url,
                password=pw,
                timeout_s=timeout_s,
            )
            if found and found.online:
                self._last_online_target = found
                return found
            # 若 settings.json 中直接登记了 ComfyUI 隧道地址（如 trycloudflare.com），支持直连探测
            if "trycloudflare.com" in server_url.lower() and pw:
                direct = self.probe_comfy_target(
                    url=server_url,
                    auth_header=self._make_basic_auth(pw),
                    source_label="EasyColab 自动发现",
                    timeout_s=timeout_s,
                )
                if direct.online:
                    self._last_online_target = direct
                    self._save_last_target_non_secret(direct.url, direct.source_label)
                    return direct

        # 步骤 3：保护已在线的内存活跃目标（免疫外部进程误覆盖 settings.json）
        seen_mem_urls: set[str] = set()
        for mem_target in (active_target, self._last_online_target):
            if mem_target is None or not mem_target.url:
                continue
            key = mem_target.url.lower()
            if key in seen_mem_urls:
                continue
            seen_mem_urls.add(key)
            mem_auth = mem_target.auth_header or self._make_basic_auth(
                self._match_password_for_url(mem_target.url, passwords_map)
            )
            rechecked = self.probe_comfy_target(
                url=mem_target.url,
                auth_header=mem_auth,
                source_label=mem_target.source_label or "EasyColab 自动发现",
                gpu_name=mem_target.gpu_name,
                timeout_s=max(timeout_s, 6.0),
            )
            if rechecked.online:
                self._last_online_target = rechecked
                self._save_last_target_non_secret(rechecked.url, rechecked.source_label)
                return rechecked

        # 步骤 4：尝试上次成功连接的非敏感记录
        last_url, last_label = self._load_last_target_non_secret()
        if last_url:
            pw = self._match_password_for_url(last_url, passwords_map)
            auth = self._make_basic_auth(pw)
            if (
                not auth
                and self._last_online_target is not None
                and self._last_online_target.url.lower() == last_url.lower()
                and self._last_online_target.auth_header
            ):
                auth = self._last_online_target.auth_header
            res = self.probe_comfy_target(
                url=last_url,
                auth_header=auth,
                source_label=last_label or "上次连接记录",
                timeout_s=timeout_s,
            )
            # 若目标为云端 HTTPS 隧道但未命中专属密码，尝试复用当前主服务或近期登记密码（仅内存）
            if not res.online and not auth and last_url.startswith("https://"):
                tried_pws: set[str] = set()
                fallback_pws: list[str] = []
                if primary_server:
                    p0 = self._match_password_for_url(primary_server, passwords_map)
                    if p0:
                        fallback_pws.append(p0)
                for p_val in reversed(list(passwords_map.values())):
                    if p_val and p_val not in fallback_pws:
                        fallback_pws.append(p_val)
                for cand_pw in fallback_pws[:5]:
                    if cand_pw in tried_pws:
                        continue
                    tried_pws.add(cand_pw)
                    cand_res = self.probe_comfy_target(
                        url=last_url,
                        auth_header=self._make_basic_auth(cand_pw),
                        source_label=last_label or "上次连接记录",
                        timeout_s=timeout_s,
                    )
                    if cand_res.online:
                        res = cand_res
                        break
            if res.online:
                self._last_online_target = res
                return res

        return None

    def set_manual_target(
        self,
        url: str,
        password: str = "",
        source_label: str = "手动连接",
    ) -> CloudTarget:
        """手动指定 ComfyUI 地址并立即探测；仅持久化非敏感地址信息。"""
        norm = _normalize_url(url)
        label = str(source_label or "手动连接").strip() or "手动连接"
        explicit_pw = str(password or "").strip()

        primary_server, passwords_map = self._load_easycolab_settings()
        if explicit_pw:
            auth_header = self._make_basic_auth(explicit_pw)
        else:
            matched_pw = self._match_password_for_url(norm, passwords_map)
            auth_header = self._make_basic_auth(matched_pw)

        target = self.probe_comfy_target(
            url=norm,
            auth_header=auth_header,
            source_label=label,
        )

        # 若用户粘贴的是云端 ComfyUI 隧道地址且留空密码，若直连报 401 则在内存中尝试复用主服务密码
        if (
            not target.online
            and not explicit_pw
            and not auth_header
            and norm.startswith("https://")
            and "401" in target.detail
            and primary_server
        ):
            fallback_pw = self._match_password_for_url(primary_server, passwords_map)
            if fallback_pw:
                target = self.probe_comfy_target(
                    url=norm,
                    auth_header=self._make_basic_auth(fallback_pw),
                    source_label=label,
                )

        self._manual_target = target
        if target.online:
            self._last_online_target = target
        if norm:
            self._save_last_target_non_secret(norm, label)
        return target

    def clear_manual_target(self, clear_last_online: bool = False) -> None:
        """清除手动锁定目标，恢复自动发现流程。"""
        self._manual_target = None
        if clear_last_online:
            self._last_online_target = None

    def probe_local_fallback(
        self,
        url: str = "http://127.0.0.1:8188",
        timeout_s: float = 2.0,
    ) -> Optional[CloudTarget]:
        """探测本机回退 ComfyUI 服务（默认 127.0.0.1:8188），不可达时返回 None。"""
        res = self.probe_comfy_target(
            url=url,
            auth_header="",
            source_label="本机回退后端",
            timeout_s=timeout_s,
        )
        return res if res.online else None

    def list_live_colab_gpus(self) -> list[dict[str, str]]:
        """严格只读查询当前账号在线的 Colab GPU 实例列表。

        安全保证：
        - 强制设置 `COLAB_CLI_ASSIGN_RETRIES=0`；
        - 仅调用 `state.client.list_assignments()`；
        - 绝不调用 `wake`、`stop_all` 或 `unassign`；
        - 仅返回脱敏后的显卡型号、类型与 endpoint 尾号。
        """
        os.environ["COLAB_CLI_ASSIGN_RETRIES"] = "0"
        repo_root = str(Path(__file__).resolve().parents[2])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)

        try:
            from colab_cli.auth import TOKEN_CONFIG_PATH
            from colab_cli.common import state

            if not os.path.exists(TOKEN_CONFIG_PATH):
                return []

            assignments = state.client.list_assignments() or []
            results: list[dict[str, str]] = []
            for item in assignments:
                accel_obj = getattr(item, "accelerator", "")
                accel = getattr(accel_obj, "value", None) or str(accel_obj or "")
                variant_obj = getattr(item, "variant", "")
                variant = getattr(variant_obj, "value", None) or str(variant_obj or "")
                ep = str(getattr(item, "endpoint", "") or "")
                results.append({
                    "accelerator": str(accel),
                    "variant": str(variant),
                    "endpoint_tail": ep[-10:] if ep else "",
                })
            return results
        except Exception:
            return []
