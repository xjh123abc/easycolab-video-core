#!/usr/bin/env python3
"""Persistent 20-minute Colab GPU Heartbeat Daemon (Manual Start / Manual Stop ONLY).

Guarantees:
- Pulses ALL currently active Colab GPU assignments every ~20 minutes (1200s) using
  `scripts/colab_gpu_keepalive.py` so Colab's ~90-minute idle reclaim timer NEVER triggers.
- Smart busy-guard inside `colab_gpu_keepalive.py`: zero-VRAM heartbeat if GPU is busy;
  tiny ~2.2s 60MB fp16 matmul if GPU is idle.
- NEVER stops on its own (even if 0 GPUs are currently active or a transient network
  error occurs). Only stops when the user manually closes it (via Desktop stop script).
- Single-instance PID lockfile prevents duplicate daemons.
- NEVER calls wake, stop_all, or unassign. NEVER prints tokens/passwords.
"""
from __future__ import annotations

import atexit
import os
import random
import subprocess
import sys
import time
from pathlib import Path

EASYCOLAB_DIR = Path(__file__).resolve().parents[1]
if str(EASYCOLAB_DIR) not in sys.path:
    sys.path.insert(0, str(EASYCOLAB_DIR))

from scripts.gpu_protection_paths import gpu_state_dir

KEEPALIVE_SCRIPT = EASYCOLAB_DIR / "scripts" / "colab_gpu_keepalive.py"
OUT_DIR = gpu_state_dir()
PID_FILE = OUT_DIR / "heartbeat_daemon.pid"
LOG_FILE = OUT_DIR / "heartbeat_daemon.log"

INTERVAL_SECONDS = 1080  # 18 minutes (safely under Colab's 20-minute idle threshold)


def log(msg: str) -> None:
    line = f"[HEARTBEAT {time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except Exception:
            pass
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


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
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return f'"{pid}"' in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock() -> bool:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if PID_FILE.is_file():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _is_pid_running(old_pid):
                log(f"心跳守护已在运行中 (PID={old_pid})，无需重复启动。")
                return False
        except Exception:
            pass
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    def _cleanup() -> None:
        try:
            if PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass

    atexit.register(_cleanup)
    return True


def run_once(pulse_no: int) -> None:
    # Always use python.exe (not pythonw.exe) for child subprocess so stdout is captured cleanly
    py_exe = Path(sys.executable)
    if py_exe.name.lower() == "pythonw.exe":
        cand = py_exe.with_name("python.exe")
        if cand.is_file():
            py_exe = cand

    log(f"第 #{pulse_no} 次心跳检测开始...")
    try:
        r = subprocess.run(
            [str(py_exe), "-u", str(KEEPALIVE_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=150,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (r.stdout or "").strip()
        err = (r.stderr or "").strip()
        if out:
            for ln in out.splitlines()[-6:]:
                log(f"  {ln}")
        if r.returncode != 0 and err:
            log(f"  [stderr] {err[-260:]}")
    except Exception as e:
        log(f"第 #{pulse_no} 次心跳异常（守护继续运行不退出）: {type(e).__name__}: {e}")


def main() -> int:
    if not acquire_lock():
        return 0

    log(f"=== 算力卡 20 分钟心跳保活守护已启动 (PID={os.getpid()}) ===")
    log("规则：每 20 分钟自动心跳保活所有在线 Colab GPU；永不自动关闭，仅由你手动关闭。")

    pulse_no = 0
    while True:
        pulse_no += 1
        run_once(pulse_no)
        # 20 minutes +/- tiny natural jitter (1185~1215s)
        sleep_s = INTERVAL_SECONDS + random.randint(-15, 15)
        log(f"下次心跳将在 {sleep_s // 60} 分 {sleep_s % 60} 秒后执行（守护持续在线中）...")
        time.sleep(sleep_s)


if __name__ == "__main__":
    raise SystemExit(main())
