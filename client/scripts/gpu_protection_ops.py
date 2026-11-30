#!/usr/bin/env python3
"""Unified EasyColab GPU Protection Center backend & CLI.

Single source of truth shared by:
  1. Desktop GUI (`scripts/gpu_protection_center.py`)
  2. EasyColab Desktop Client (`windows_app/viewmodel_services.py` Release All Runtimes)
  3. Desktop batch scripts (`关闭算力卡心跳保活.bat`)

Safety guarantees:
- NEVER prints, returns, or logs tokens, passwords, apiAccessKey, or private URLs.
- `release_all_and_stop_protection` ALWAYS stops cyclic polling FIRST, then stops the
  20-minute heartbeat daemon, then calls `colab_bridge.py stop_all` to unassign ALL
  cloud Colab GPUs (including orphan/multi-card VMs), and finally re-queries Google's
  live assignment ledger & burn rate to verify 0 active GPUs and 0.00 CU/h.
- Supports `--dry-run` for non-destructive testing without touching active GPUs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

EASYCOLAB_DIR = Path(__file__).resolve().parents[1]
if str(EASYCOLAB_DIR) not in sys.path:
    sys.path.insert(0, str(EASYCOLAB_DIR))

from scripts.gpu_protection_paths import gpu_state_dir

OUT_DIR = gpu_state_dir()
HEARTBEAT_SCRIPT = EASYCOLAB_DIR / "scripts" / "colab_heartbeat_daemon.py"
POLL_SCRIPT = EASYCOLAB_DIR / "scripts" / "poll_acquire_4_gpus.py"
KEEPALIVE_SCRIPT = EASYCOLAB_DIR / "scripts" / "colab_gpu_keepalive.py"
BRIDGE_SCRIPT = EASYCOLAB_DIR / "colab_bridge.py"

HEARTBEAT_PID_FILE = OUT_DIR / "heartbeat_daemon.pid"
POLL_PID_FILE = OUT_DIR / "gpu_poll.pid"
POLL_STATUS_JSON = OUT_DIR / "gpu_pool_4cards.json"
KEEPALIVE_STATE_JSON = OUT_DIR / "keepalive_state.json"
PROTECTION_LOG_FILE = OUT_DIR / "protection_center.log"

WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
WIN_DETACHED = (
    (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | WIN_NO_WINDOW)
    if os.name == "nt"
    else 0
)


def _log(msg: str) -> None:
    line = f"[PROTECT {time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        with PROTECTION_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _resolve_venv_python(prefer_pythonw: bool = False) -> Path:
    cur = Path(sys.executable)
    if os.name == "nt":
        preferred = cur.with_name("pythonw.exe" if prefer_pythonw else "python.exe")
        if preferred.is_file():
            return preferred
    return cur


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=WIN_NO_WINDOW,
            )
            return f'"{pid}"' in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid_file(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        val = int(path.read_text(encoding="utf-8").strip())
        return val if val > 0 else None
    except Exception:
        return None


def find_script_pids(
    script_keyword: str, pid_file: Path | None = None, *, strict: bool = False
) -> List[int]:
    """Find all running process IDs whose command line contains `script_keyword`."""
    found: set[int] = set()
    my_pid = os.getpid()

    if pid_file is not None and os.name != "nt":
        pf_pid = _read_pid_file(pid_file)
        if pf_pid and pf_pid != my_pid and _is_pid_running(pf_pid):
            found.add(pf_pid)

    if os.name == "nt":
        # A Windows PID can be reused. Match the Python script argument rather
        # than trusting an old PID file or a shell command mentioning the name.
        script_arg = (r'(?:^|[\\/\s"])' + re.escape(script_keyword) + r'(?=$|[\s"])').replace("'", "''")
        ps_cmd = (
            "Get-CimInstance Win32_Process -ErrorAction Stop | "
            r"Where-Object { $_.Name -match '^pythonw?(?:[0-9.]+)?\.exe$' "
            f"-and $_.CommandLine -match '{script_arg}' }} | "
            f"Select-Object -ExpandProperty ProcessId"
        )
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=8,
                check=True,
                creationflags=WIN_NO_WINDOW,
            )
            for ln in (r.stdout or "").splitlines():
                s = ln.strip()
                if s.isdigit():
                    pid = int(s)
                    if pid != my_pid:
                        found.add(pid)
        except (OSError, subprocess.SubprocessError) as exc:
            if strict:
                raise RuntimeError("无法核对 Windows 后台进程。") from exc
    return sorted(found)


def _kill_pids(pids: List[int]) -> List[int]:
    stopped: List[int] = []
    my_pid = os.getpid()
    for pid in sorted(set(pids)):
        if pid <= 0 or pid == my_pid:
            continue
        if not _is_pid_running(pid):
            continue
        if os.name == "nt":
            try:
                result = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                    creationflags=WIN_NO_WINDOW,
                )
                if result.returncode == 0:
                    stopped.append(pid)
            except Exception:
                pass
        else:
            try:
                os.kill(pid, 15)
                stopped.append(pid)
            except Exception:
                pass
    return stopped


def _stop_local_worker(script: Path, pid_file: Path, label: str) -> Dict[str, Any]:
    stopped: List[int] = []
    try:
        pids = find_script_pids(script.name, pid_file, strict=True)
        stopped = _kill_pids(pids)
        remaining = find_script_pids(script.name, pid_file, strict=True)
    except RuntimeError:
        return {"ok": False, "stopped_pids": stopped, "error": f"无法确认{label}是否停止。"}
    if remaining:
        return {
            "ok": False,
            "stopped_pids": stopped,
            "remaining_pids": remaining,
            "error": f"{label}仍在运行（PID {', '.join(map(str, remaining))}）。",
        }
    try:
        pid_file.unlink(missing_ok=True)
    except OSError:
        pass
    if stopped:
        _log(f"{label}已停止: PID={stopped}")
    return {"ok": True, "stopped_pids": stopped, "message": f"{label}已停止。"}


def stop_poll_allocator() -> Dict[str, Any]:
    """Stop all running `poll_acquire_4_gpus.py` processes and clean PID lock."""
    result = _stop_local_worker(POLL_SCRIPT, POLL_PID_FILE, "循环申请")
    if not result["ok"]:
        return result
    # Reflect manual stop cleanly in status JSON if it still says running
    if POLL_STATUS_JSON.is_file():
        try:
            doc = json.loads(POLL_STATUS_JSON.read_text(encoding="utf-8"))
            if doc.get("status") == "running":
                doc["status"] = "stopped:manual_stop"
                doc["stop_reason"] = "manual_stop"
                doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                tmp = POLL_STATUS_JSON.with_suffix(".tmp")
                tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, POLL_STATUS_JSON)
        except Exception:
            pass
    return result


def stop_heartbeat_daemon() -> Dict[str, Any]:
    """Stop all running `colab_heartbeat_daemon.py` processes and remove PID file."""
    return _stop_local_worker(HEARTBEAT_SCRIPT, HEARTBEAT_PID_FILE, "心跳保活")


def stop_all_local_gpu_automation() -> Dict[str, Any]:
    """Stop cyclic GPU polling FIRST, then heartbeat daemon. Never touches cloud VMs."""
    poll_res = stop_poll_allocator()
    result = {"ok": False, "stopped_poll_pids": poll_res["stopped_pids"], "stopped_heartbeat_pids": []}
    if not poll_res["ok"]:
        return {**result, "error": poll_res["error"]}

    heartbeat_res = stop_heartbeat_daemon()
    result["stopped_heartbeat_pids"] = heartbeat_res["stopped_pids"]
    if not heartbeat_res["ok"]:
        return {**result, "error": heartbeat_res["error"]}
    return {**result, "ok": True, "message": "循环申请和心跳保活已停止。"}


def start_heartbeat_daemon() -> Dict[str, Any]:
    """Start `colab_heartbeat_daemon.py` cleanly detached (survives panel close)."""
    existing = find_script_pids("colab_heartbeat_daemon.py", HEARTBEAT_PID_FILE)
    if existing:
        return {"ok": True, "already_running": True, "pids": existing, "message": f"心跳保活已在运行中 (PID={existing[0]})"}
    if not HEARTBEAT_SCRIPT.is_file():
        return {"ok": False, "error": f"找不到脚本: {HEARTBEAT_SCRIPT}"}

    py_exe = _resolve_venv_python(prefer_pythonw=True)
    try:
        proc = subprocess.Popen(
            [str(py_exe), str(HEARTBEAT_SCRIPT)],
            cwd=str(EASYCOLAB_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=WIN_DETACHED,
            close_fds=True,
        )
        time.sleep(1.2)
        pids = find_script_pids("colab_heartbeat_daemon.py", HEARTBEAT_PID_FILE)
        _log(f"启动 20 分钟心跳保活守护: spawned={proc.pid}, active={pids}")
        return {
            "ok": True,
            "already_running": False,
            "pids": pids or [proc.pid],
            "message": f"已开启 20 分钟心跳保活守护 (PID={(pids or [proc.pid])[0]})",
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def start_poll_allocator(target: int = 4) -> Dict[str, Any]:
    """Start `poll_acquire_4_gpus.py` cleanly detached (survives panel close)."""
    existing = find_script_pids("poll_acquire_4_gpus.py", POLL_PID_FILE)
    if existing:
        return {"ok": True, "already_running": True, "pids": existing, "message": f"循环申请已在运行中 (PID={existing[0]})"}
    if not POLL_SCRIPT.is_file():
        return {"ok": False, "error": f"找不到脚本: {POLL_SCRIPT}"}

    py_exe = _resolve_venv_python(prefer_pythonw=False)
    cmd = [
        str(py_exe),
        "-u",
        str(POLL_SCRIPT),
        "--cycle",
        "G4",
        "H100",
        "A100",
        "L4",
        "--target",
        str(max(1, int(target))),
        "--min-cooldown",
        "40",
        "--max-cooldown",
        "55",
        "--round-min-cooldown",
        "90",
        "--round-max-cooldown",
        "120",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(EASYCOLAB_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=WIN_DETACHED,
            close_fds=True,
        )
        time.sleep(1.5)
        pids = find_script_pids("poll_acquire_4_gpus.py", POLL_PID_FILE)
        _log(f"启动循环申请 {target} 张算力卡: spawned={proc.pid}, active={pids}")
        return {
            "ok": True,
            "already_running": False,
            "pids": pids or [proc.pid],
            "message": f"已开启温和循环申请（目标 {target} 张，PID={(pids or [proc.pid])[0]}）",
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def run_keepalive_once() -> Dict[str, Any]:
    """Run a single immediate keepalive pulse across all active GPUs."""
    if not KEEPALIVE_SCRIPT.is_file():
        return {"ok": False, "error": f"找不到脚本: {KEEPALIVE_SCRIPT}"}
    py_exe = _resolve_venv_python(prefer_pythonw=False)
    try:
        r = subprocess.run(
            [str(py_exe), "-u", str(KEEPALIVE_SCRIPT)],
            cwd=str(EASYCOLAB_DIR),
            capture_output=True,
            text=True,
            timeout=150,
            check=False,
            creationflags=WIN_NO_WINDOW,
        )
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        tail = lines[-6:] if lines else []
        err = (r.stderr or "").strip()[-240:]
        return {
            "ok": r.returncode == 0,
            "returncode": r.returncode,
            "lines": tail,
            "error": "" if r.returncode == 0 else (err or f"exit={r.returncode}"),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _clear_easycolab_saved_server_url() -> None:
    """Clear stale `colabServerURL` in EasyColab settings without touching or printing secrets."""
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app:
        return
    settings_path = Path(local_app) / "EasyColab" / "settings.json"
    if not settings_path.is_file():
        return
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("colabServerURL"):
            data["colabServerURL"] = ""
            tmp = settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, settings_path)
    except Exception:
        pass


def _run_bridge_json(args: List[str], timeout: int = 75) -> Dict[str, Any]:
    py_exe = _resolve_venv_python(prefer_pythonw=False)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [str(py_exe), str(BRIDGE_SCRIPT), *args],
        cwd=str(EASYCOLAB_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
        creationflags=WIN_NO_WINDOW,
    )
    out_lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    for ln in reversed(out_lines):
        if ln.startswith("{") and ln.endswith("}"):
            try:
                return json.loads(ln)
            except Exception:
                pass
    err_txt = (r.stderr or r.stdout or "").strip()[-280:]
    return {"ok": False, "error": err_txt or f"colab_bridge exited with code {r.returncode}"}


def _mask_email(email: str) -> str:
    s = (email or "").strip()
    if "@" not in s:
        return s
    name, domain = s.split("@", 1)
    if len(name) <= 2:
        return f"{name[:1]}***@{domain}"
    return f"{name[:2]}***{name[-1:]}@{domain}"


def get_protection_status(include_cloud: bool = True) -> Dict[str, Any]:
    """Collect local daemon states + live Google Colab GPU/CU billing status."""
    hb_pids = find_script_pids("colab_heartbeat_daemon.py", HEARTBEAT_PID_FILE)
    poll_pids = find_script_pids("poll_acquire_4_gpus.py", POLL_PID_FILE)

    last_pulse_at = ""
    if KEEPALIVE_STATE_JSON.is_file():
        try:
            ks = json.loads(KEEPALIVE_STATE_JSON.read_text(encoding="utf-8"))
            last_pulse_at = str(ks.get("last_pulse_at") or "")
        except Exception:
            pass

    poll_meta: Dict[str, Any] = {}
    if POLL_STATUS_JSON.is_file():
        try:
            ps = json.loads(POLL_STATUS_JSON.read_text(encoding="utf-8"))
            poll_meta = {
                "status": str(ps.get("status") or ""),
                "round": int(ps.get("round") or 0),
                "target_total": int(ps.get("target_total") or 4),
                "updated_at": str(ps.get("updated_at") or ""),
                "stop_reason": str(ps.get("stop_reason") or ""),
                "recent_notes": list(ps.get("notes") or [])[-5:],
            }
        except Exception:
            pass

    result: Dict[str, Any] = {
        "ok": True,
        "queried_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "heartbeat_running": bool(hb_pids),
        "heartbeat_pids": hb_pids,
        "last_pulse_at": last_pulse_at,
        "poll_running": bool(poll_pids),
        "poll_pids": poll_pids,
        "poll_meta": poll_meta,
        "cloud_checked": False,
        "logged_in": False,
        "email_masked": "",
        "paid_balance": None,
        "burn_rate_hourly": 0.0,
        "active_assignments": 0,
        "gpus": [],
        "cloud_error": "",
    }

    if include_cloud:
        try:
            data = _run_bridge_json(["auth_status"], timeout=35)
            result["cloud_checked"] = True
            if data.get("ok"):
                result["logged_in"] = bool(data.get("logged_in"))
                result["email_masked"] = _mask_email(str(data.get("email") or ""))
                if result["logged_in"]:
                    result["paid_balance"] = data.get("paid_balance")
                    result["burn_rate_hourly"] = float(data.get("burn_rate_hourly") or 0.0)
                    sessions = list(data.get("sessions") or [])
                    result["gpus"] = [
                        {
                            "accelerator": str(s.get("accelerator") or "GPU"),
                            "endpoint": str(s.get("endpoint") or ""),
                            "shape": str(s.get("shape") or "STANDARD"),
                            "name": str(s.get("name") or "colab-vm"),
                        }
                        for s in sessions
                    ]
                    result["active_assignments"] = max(
                        int(data.get("active_assignments") or 0),
                        len(result["gpus"]),
                    )
            else:
                result["cloud_error"] = str(data.get("error") or "查询云端状态失败")
        except Exception as e:
            result["cloud_checked"] = True
            result["cloud_error"] = str(e)

    return result


def release_all_and_stop_protection(dry_run: bool = False) -> Dict[str, Any]:
    """Full 4-step power-off:
      1. Stop cyclic GPU allocator (`poll_acquire_4_gpus.py`)
      2. Stop 20-minute heartbeat daemon (`colab_heartbeat_daemon.py`)
      3. Execute `colab_bridge.py stop_all` (identical to EasyColab 'Release All Runtimes')
      4. Re-query cloud assignments & burn rate to verify 0 active GPUs and 0.00 CU/h
    """
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    if dry_run:
        st = get_protection_status(include_cloud=True)
        return {
            "ok": True,
            "dry_run": True,
            "timestamp": ts,
            "would_stop_poll_pids": st["poll_pids"],
            "would_stop_heartbeat_pids": st["heartbeat_pids"],
            "would_release_gpus": st["gpus"],
            "current_burn_rate_hourly": st["burn_rate_hourly"],
            "paid_balance": st["paid_balance"],
            "message": (
                f"[DRY-RUN 演练，未做任何真实销毁] 若正式执行，将："
                f"{'停止循环申请进程、' if st['poll_running'] else ''}"
                f"{'停止心跳保活进程、' if st['heartbeat_running'] else ''}"
                f"释放 {len(st['gpus'])} 张云端显卡（当前扣费 {st['burn_rate_hourly']:.2f} CU/小时）。"
            ),
        }

    _log("=== 开始执行一键全面停损：停抢卡 -> 停保活 -> 释放全部云端实例 ===")
    local_res = stop_all_local_gpu_automation()
    if not local_res["ok"]:
        message = f"云端释放未执行。{local_res['error']}"
        _log(message)
        return {**local_res, "dry_run": False, "timestamp": ts, "message": message}
    stop_res = _run_bridge_json(["stop_all"], timeout=90)

    # Clear EasyColab local saved URL so opening EasyColab won't reconnect to dead URL
    _clear_easycolab_saved_server_url()

    # Re-verify cloud state after stop_all
    verify = get_protection_status(include_cloud=True)
    remaining = int(verify.get("active_assignments") or 0)
    burn_rate = float(verify.get("burn_rate_hourly") or 0.0)
    cloud_verified = bool(
        verify.get("cloud_checked") and verify.get("logged_in") and not verify.get("cloud_error")
    )
    all_released = cloud_verified and remaining == 0 and burn_rate == 0.0
    paid_balance = verify.get("paid_balance")
    stopped_count = int(stop_res.get("stopped_count") or 0)

    if all_released and KEEPALIVE_STATE_JSON.is_file():
        try:
            ks = json.loads(KEEPALIVE_STATE_JSON.read_text(encoding="utf-8"))
            ks["kernels"] = {}
            tmp = KEEPALIVE_STATE_JSON.with_suffix(".tmp")
            tmp.write_text(json.dumps(ks, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, KEEPALIVE_STATE_JSON)
        except Exception:
            pass

    all_clean = bool(stop_res.get("ok")) and all_released
    if all_clean:
        msg = (
            f"已彻底停止保活与循环申请，并释放全部云端实例（共释放 {stopped_count} 台）！"
            f"核验结果：当前在线 0 张，扣费速率 {burn_rate:.2f} CU/小时。"
        )
    elif not stop_res.get("ok"):
        msg = f"已停止本地保活与循环申请，但云端释放返回异常：{stop_res.get('error', '未知错误')}（当前仍在线 {remaining} 张）"
    elif not cloud_verified:
        msg = "已提交云端释放，但还无法核验在线卡数和计费。请在保护中心刷新状态。"
    else:
        msg = (
            f"已停止本地保活与循环申请并提交释放（{stopped_count} 台），"
            f"但 Google 账本暂仍显示在线 {remaining} 张（扣费 {burn_rate:.2f} CU/小时），请等待 10 秒后点「刷新」复核。"
        )

    _log(
        f"释放完成 | ok={all_clean} | stopped_count={stopped_count} | "
        f"remaining={remaining} | burn_rate={burn_rate:.2f} | "
        f"stopped_poll={local_res['stopped_poll_pids']} | stopped_hb={local_res['stopped_heartbeat_pids']}"
    )

    return {
        "ok": all_clean,
        "dry_run": False,
        "timestamp": ts,
        "stopped_poll_pids": local_res["stopped_poll_pids"],
        "stopped_heartbeat_pids": local_res["stopped_heartbeat_pids"],
        "stopped_cloud_count": stopped_count,
        "remaining_assignments": remaining,
        "remaining_gpus": verify.get("gpus", []),
        "cloud_verified": cloud_verified,
        "burn_rate_hourly": burn_rate,
        "paid_balance": paid_balance,
        "bridge_ok": bool(stop_res.get("ok")),
        "bridge_error": "" if stop_res.get("ok") else str(stop_res.get("error") or ""),
        "message": msg,
    }


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="EasyColab GPU Protection Center CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show local daemon & live cloud GPU status as JSON")
    p_st.add_argument("--no-cloud", action="store_true", help="Skip cloud query (local status only)")

    sub.add_parser("stop-local", help="Stop local polling + heartbeat daemons without touching cloud VMs")
    sub.add_parser("stop-heartbeat", help="Stop 20-minute heartbeat daemon")
    sub.add_parser("start-heartbeat", help="Start 20-minute heartbeat daemon")
    sub.add_parser("stop-poll", help="Stop cyclic 4-GPU allocator")
    p_sp = sub.add_parser("start-poll", help="Start cyclic 4-GPU allocator")
    p_sp.add_argument("--target", type=int, default=4)
    sub.add_parser("pulse-once", help="Run a single immediate keepalive pulse")

    p_rel = sub.add_parser("release-all", help="Stop local automation + release ALL cloud Colab GPUs")
    p_rel.add_argument("--dry-run", action="store_true", help="Simulate without stopping or releasing anything")
    p_rel.add_argument("--human", action="store_true", help="Print readable summary message instead of JSON")

    args = ap.parse_args(argv)
    if args.cmd == "status":
        res = get_protection_status(include_cloud=not args.no_cloud)
    elif args.cmd == "stop-local":
        res = stop_all_local_gpu_automation()
    elif args.cmd == "stop-heartbeat":
        res = stop_heartbeat_daemon()
    elif args.cmd == "start-heartbeat":
        res = start_heartbeat_daemon()
    elif args.cmd == "stop-poll":
        res = stop_poll_allocator()
    elif args.cmd == "start-poll":
        res = start_poll_allocator(target=args.target)
    elif args.cmd == "pulse-once":
        res = run_keepalive_once()
    elif args.cmd == "release-all":
        res = release_all_and_stop_protection(dry_run=bool(args.dry_run))
    else:
        res = {"ok": False, "error": f"Unknown command: {args.cmd}"}

    if getattr(args, "human", False):
        print(res.get("message") or res.get("error") or json.dumps(res, ensure_ascii=False))
    else:
        print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
