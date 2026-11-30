#!/usr/bin/env python3
"""EasyColab 本地 ComfyUI 丝滑中转桥启动与生命周期管理工具。

支持命令：
  --start      启动本地中转桥（默认动作），等待健康检查通过后打开独立应用窗口
  --stop       安全停止正在运行的本地中转桥并确认端口释放
  --status     以中文 JSON 输出中转桥当前运行状态与健康详情
  --no-window  仅在后台启动服务，不自动打开浏览器/应用窗口
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

CORE_DIR = Path(__file__).resolve().parent
BRIDGE_ROOT = CORE_DIR.parent
LOG_DIR = BRIDGE_ROOT / "运行日志"
PID_FILE = LOG_DIR / "bridge.pid"
CACHE_DIR = BRIDGE_ROOT / "缓存目录"
BROWSER_PROFILE_DIR = CACHE_DIR / "浏览器应用配置"
SERVER_SCRIPT = CORE_DIR / "bridge_server.py"
DEFAULT_CONFIG_PATH = BRIDGE_ROOT / "配置.json"

if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

try:
    from output_organizer import load_bridge_config as _external_load_bridge_config
except ImportError:
    _external_load_bridge_config = None


def _ensure_utf8_stdio() -> None:
    """确保 Windows 控制台管道始终以 UTF-8 输出中文，避免 GBK 编码报错。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _load_config() -> dict[str, Any]:
    """优先通过 `output_organizer.load_bridge_config()` 读取配置。"""
    if _external_load_bridge_config is not None:
        return dict(_external_load_bridge_config())

    defaults: dict[str, Any] = {
        "本地监听地址": "127.0.0.1",
        "本地端口": 8189,
        "启动后自动打开独立窗口": True,
    }
    if DEFAULT_CONFIG_PATH.is_file():
        try:
            user_cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                defaults.update(user_cfg)
        except Exception:
            pass
    return defaults


def _should_open_window(cfg: dict[str, Any], no_window_flag: bool) -> bool:
    """综合命令行参数与配置文件判断是否自动弹出独立应用窗口。"""
    if no_window_flag:
        return False
    for key in (
        "启动时弹出独立桌面窗口",
        "启动后自动打开独立应用窗口",
        "启动后自动打开独立窗口",
        "启动后自动打开窗口",
        "自动打开独立窗口",
        "自动打开窗口",
    ):
        if key in cfg:
            return bool(cfg[key])
    return True


def _today_log_file() -> Path:
    """返回当日中文运行日志路径。"""
    day = datetime.now().strftime("%Y-%m-%d")
    return LOG_DIR / f"中转桥_{day}.log"


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写入文本文件（UTF-8）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_pid() -> Optional[int]:
    """读取 PID 文件中的整数进程号。"""
    if not PID_FILE.is_file():
        return None
    try:
        raw = PID_FILE.read_text(encoding="utf-8").strip()
        pid = int(raw)
        return pid if pid > 0 else None
    except Exception:
        return None


def _remove_pid_file() -> None:
    try:
        if PID_FILE.exists():
            PID_FILE.unlink()
    except Exception:
        pass


def _is_pid_running(pid: Optional[int]) -> bool:
    """检查指定 PID 当前是否仍存活。"""
    if not pid or pid <= 0:
        return False
    if sys.platform.startswith("win"):
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="gbk",
                errors="replace",
                timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out = (proc.stdout or "").strip()
            return f'"{pid}"' in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _probe_health(host: str, port: int, timeout_s: float = 2.0) -> tuple[bool, Optional[dict[str, Any]]]:
    """绕过系统代理检测本机 `/_bridge/api/health` 是否返回 HTTP 200。"""
    url = f"http://{host}:{port}/_bridge/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout_s) as resp:
            if resp.status == 200:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
                return True, data if isinstance(data, dict) else {"ok": True}
    except Exception:
        pass
    return False, None


def _is_port_open(host: str, port: int, timeout_s: float = 0.5) -> bool:
    """检查本地 TCP 端口是否仍有监听进程。"""
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with socket.create_connection((check_host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _find_chromium_app_browser() -> Optional[tuple[str, str]]:
    """查找本机 Chrome 或 Edge 可执行文件，用于以独立无边框应用窗口模式打开画布。"""
    candidates: list[tuple[str, Path]] = []
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local_app = os.environ.get("LOCALAPPDATA", "")

    # 优先 Chrome，其次 Edge
    for base in (pf, pf86, local_app):
        if base:
            candidates.append(("Chrome", Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    chrome_path = shutil.which("chrome")
    if chrome_path:
        candidates.append(("Chrome", Path(chrome_path)))

    for base in (pf86, pf, local_app):
        if base:
            candidates.append(("Edge", Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    edge_path = shutil.which("msedge")
    if edge_path:
        candidates.append(("Edge", Path(edge_path)))

    for name, path in candidates:
        if path.is_file():
            return name, str(path)
    return None


def _open_standalone_window(url: str) -> None:
    """以 Chrome/Edge 独立应用窗口打开本地丝滑画布，找不到时回退默认浏览器。"""
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    browser = _find_chromium_app_browser()
    if browser is not None:
        browser_name, browser_exe = browser
        cmd = [
            browser_exe,
            f"--app={url}",
            f"--user-data-dir={BROWSER_PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if sys.platform.startswith("win"):
                kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                )
            subprocess.Popen(cmd, **kwargs)
            print(f"已通过 {browser_name} 独立应用窗口打开画布：{url}")
            return
        except Exception as exc:
            print(f"调用 {browser_name} 独立窗口失败（{exc}），改用系统默认浏览器打开...")

    webbrowser.open(url)
    print(f"已使用系统默认浏览器打开画布：{url}")


def _is_easycolab_running() -> bool:
    """检查 EasyColab 桌面客户端 (easycolab_win.py) 是否已在运行，避免重复多开。"""
    if not sys.platform.startswith("win"):
        return False
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*easycolab_win.py*' } | Select-Object -First 1 -ExpandProperty ProcessId",
            ],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return bool((proc.stdout or "").strip())
    except Exception:
        return False


def _ensure_easycolab_launched() -> None:
    """若 EasyColab 桌面客户端未运行，则无黑框自动拉起。"""
    if _is_easycolab_running():
        print("EasyColab 桌面客户端已在运行，无需重复打开。")
        return
    repo_root = BRIDGE_ROOT.parent
    win_entry = repo_root / "windows_app" / "easycolab_win.py"
    if not win_entry.is_file():
        return
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pyw) if pyw.is_file() else sys.executable
    try:
        kwargs: dict[str, Any] = {
            "cwd": str(repo_root),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform.startswith("win"):
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        subprocess.Popen([exe, str(win_entry)], **kwargs)
        print("已同步打开 EasyColab 桌面客户端。")
    except Exception as exc:
        print(f"自动打开 EasyColab 客户端失败（可手动双击 start_easycolab.bat）：{exc}")


def cmd_start(no_window: bool = False) -> int:
    """一键启动全部组件：EasyColab 客户端 + 本地丝滑中转桥后台 + 前端独立窗口。"""
    cfg = _load_config()
    host = str(cfg.get("本地监听地址") or "127.0.0.1")
    port = int(cfg.get("本地端口") or 8189)
    base_url = f"http://{host}:{port}"

    if not no_window and bool(cfg.get("一键启动时同时打开EasyColab", True)):
        _ensure_easycolab_launched()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = _today_log_file()

    alive, _health = _probe_health(host, port, timeout_s=1.5)
    if alive:
        pid = _read_pid()
        pid_hint = f"（PID: {pid}）" if pid else ""
        print(f"本地 ComfyUI 丝滑中转桥已在运行中{pid_hint}：{base_url}")
    else:
        if not SERVER_SCRIPT.is_file():
            print(f"启动失败：未找到核心服务脚本 {SERVER_SCRIPT}", file=sys.stderr)
            return 1

        old_pid = _read_pid()
        if old_pid and not _is_pid_running(old_pid):
            _remove_pid_file()

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        print(f"正在后台启动本地 ComfyUI 丝滑中转桥：{base_url} ...")
        with open(log_path, "a", encoding="utf-8") as log_fp:
            log_fp.write(
                f"\n===== 启动本地中转桥 ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) =====\n"
            )
            log_fp.flush()

            popen_kwargs: dict[str, Any] = {
                "cwd": str(BRIDGE_ROOT),
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": log_fp,
                "stderr": subprocess.STDOUT,
                "close_fds": True,
            }
            if sys.platform.startswith("win"):
                # 注意：Windows 上 CREATE_NO_WINDOW 与 DETACHED_PROCESS 不可同时使用
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                )

            proc = subprocess.Popen(
                [sys.executable, "-u", str(SERVER_SCRIPT)],
                **popen_kwargs,
            )

        _atomic_write_text(PID_FILE, str(proc.pid))

        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                print(
                    f"启动失败：中转桥进程意外退出（退出码 {proc.returncode}）。请查看日志：{log_path}",
                    file=sys.stderr,
                )
                _remove_pid_file()
                return 1
            ok, _ = _probe_health(host, port, timeout_s=1.0)
            if ok:
                ready = True
                break
            time.sleep(0.25)

        if not ready:
            print(
                f"启动超时：10 秒内未能通过健康检查（{base_url}/_bridge/api/health）。请查看日志：{log_path}",
                file=sys.stderr,
            )
            return 1

        print(f"本地 ComfyUI 丝滑中转桥启动成功！PID: {proc.pid}")
        print(f"固定访问地址：{base_url}（控制中心：{base_url}/_bridge/）")
        print(f"运行日志文件：{log_path}")

    if _should_open_window(cfg, no_window):
        _open_standalone_window(base_url)

    return 0


def _terminate_pid(pid: int) -> bool:
    """安全终止指定进程（先温和结束，超时再强制结束）。"""
    if sys.platform.startswith("win"):
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                capture_output=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass

        for _ in range(10):
            if not _is_pid_running(pid):
                return True
            time.sleep(0.2)

        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass

        for _ in range(15):
            if not _is_pid_running(pid):
                return True
            time.sleep(0.2)
        return not _is_pid_running(pid)

    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return True
    for _ in range(15):
        if not _is_pid_running(pid):
            return True
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return not _is_pid_running(pid)


def cmd_stop() -> int:
    """停止正在运行的本地中转桥并验证端口已释放。"""
    cfg = _load_config()
    host = str(cfg.get("本地监听地址") or "127.0.0.1")
    port = int(cfg.get("本地端口") or 8189)

    pid = _read_pid()
    alive_health, _ = _probe_health(host, port, timeout_s=1.0)

    if pid is None and not alive_health:
        print("本地 ComfyUI 丝滑中转桥当前未运行。")
        return 0

    if pid is not None:
        if _is_pid_running(pid):
            print(f"正在停止本地中转桥进程（PID: {pid}）...")
            stopped = _terminate_pid(pid)
            if not stopped:
                print(f"警告：未能结束进程 PID {pid}，请手动检查任务管理器。", file=sys.stderr)
                return 1
        _remove_pid_file()

    # 验证监听端口已完全释放
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _is_port_open(host, port, timeout_s=0.4):
            print(f"本地 ComfyUI 丝滑中转桥已安全停止，端口 {port} 已释放。")
            return 0
        time.sleep(0.25)

    still_bridge, _ = _probe_health(host, port, timeout_s=1.0)
    if still_bridge:
        print(
            f"停止未完成：端口 {port} 上仍有中转桥响应（PID 记录文件可能缺失或非本启动器创建）。",
            file=sys.stderr,
        )
        return 1

    print(f"中转桥进程已停止，但端口 {port} 目前被其他本机程序占用。", file=sys.stderr)
    return 1


def cmd_status() -> int:
    """以中文 JSON 格式输出本地中转桥的当前运行状态。"""
    cfg = _load_config()
    host = str(cfg.get("本地监听地址") or "127.0.0.1")
    port = int(cfg.get("本地端口") or 8189)
    base_url = f"http://{host}:{port}"

    pid = _read_pid()
    pid_alive = _is_pid_running(pid)
    health_ok, health_data = _probe_health(host, port, timeout_s=1.5)

    status_payload = {
        "运行中": bool(health_ok),
        "本地地址": base_url,
        "控制中心": f"{base_url}/_bridge/",
        "进程PID": pid,
        "PID存活": pid_alive,
        "今日日志": str(_today_log_file()),
        "健康详情": health_data,
    }
    print(json.dumps(status_payload, ensure_ascii=False, indent=2))
    return 0 if health_ok else 1


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="EasyColab 本地 ComfyUI 丝滑中转桥启动与管理工具",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--start", action="store_true", help="启动本地中转桥（默认）")
    action.add_argument("--stop", action="store_true", help="停止本地中转桥")
    action.add_argument("--status", action="store_true", help="查看中转桥健康状态 JSON")
    parser.add_argument(
        "--no-window",
        action="store_true",
        help="启动后不自动打开独立应用窗口",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.stop:
        return cmd_stop()
    if args.status:
        return cmd_status()
    return cmd_start(no_window=args.no_window)


if __name__ == "__main__":
    raise SystemExit(main())
