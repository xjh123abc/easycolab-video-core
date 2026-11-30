#!/usr/bin/env python3
"""Colab GPU Anti-Reclaim Keepalive Pulse (Zero-Disruption).

Runs a lightweight, real Jupyter kernel + mini GPU compute heartbeat on EVERY
currently active Colab GPU assignment so Colab's ~90-minute idle reclaim timer
is cleanly reset without ever disturbing running renders.

Safety guarantees:
- NEVER calls wake, stop_all, or unassign.
- NEVER touches EasyColab (:7860) processes or restarts ComfyUI (:18188).
- NEVER prints or logs any auth tokens, passwords, or secrets.
- Reuses a single dedicated lightweight Jupyter kernel per endpoint (saved in
  keepalive_state.json) so idle kernels never accumulate on the VM.
- Smart busy-guard: if a GPU is actively rendering (ComfyUI queue running OR
  GPU util >= 15% OR free VRAM < 1024 MiB), executes ONLY a tiny 0-VRAM kernel
  heartbeat + EasyColab /status?touch=1 ping so it NEVER causes OOM.
- If a GPU is idle, executes a tiny ~3s CUDA matrix-multiply mini-task (~60 MiB
  VRAM, freed immediately) so both Colab kernel & GPU activity monitors reset.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

os.environ.setdefault("COLAB_CLI_REQUEST_TIMEOUT", "60")
EASYCOLAB_DIR = Path(__file__).resolve().parents[1]
if str(EASYCOLAB_DIR) not in sys.path:
    sys.path.insert(0, str(EASYCOLAB_DIR))

import colab_bridge
from colab_cli.common import state
from colab_cli.runtime import ColabRuntime
from scripts.gpu_protection_paths import gpu_state_dir

OUT_DIR = gpu_state_dir()
STATE_FILE = OUT_DIR / "keepalive_state.json"
LOG_FILE = OUT_DIR / "colab_keepalive.log"

REMOTE_PULSE_CODE = r"""
import json, subprocess, time, urllib.request
from pathlib import Path

t0 = time.time()
res = {
    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    "gpu": "unknown",
    "util": -1,
    "vram_used_mb": -1,
    "vram_total_mb": -1,
    "vram_free_mb": -1,
    "comfy_running": -1,
    "comfy_pending": -1,
    "easycolab_touched": False,
    "mode": "unknown",
    "pulse_ms": 0,
}

# 1. Query nvidia-smi (zero VRAM)
try:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,memory.free",
         "--format=csv,noheader,nounits"],
        text=True, timeout=8,
    ).strip().splitlines()[0]
    parts = [p.strip() for p in out.split(",")]
    res["gpu"] = parts[0]
    res["util"] = int(float(parts[1]))
    res["vram_used_mb"] = int(float(parts[2]))
    res["vram_total_mb"] = int(float(parts[3]))
    res["vram_free_mb"] = int(float(parts[4]))
except Exception as e:
    res["nvidia_err"] = str(e)[:120]

# 2. Check ComfyUI :18188 queue (read-only)
try:
    with urllib.request.urlopen("http://127.0.0.1:18188/queue", timeout=3) as r:
        q = json.loads(r.read().decode("utf-8"))
        res["comfy_running"] = len(q.get("queue_running", []))
        res["comfy_pending"] = len(q.get("queue_pending", []))
except Exception:
    pass

# 3. Touch EasyColab :7860 idle timer if present (safe read-only status ping)
try:
    with urllib.request.urlopen("http://127.0.0.1:7860/minimax_api/status?touch=1", timeout=3) as r:
        if r.status == 200:
            res["easycolab_touched"] = True
except Exception:
    pass

# 4. Update local heartbeat marker file
try:
    Path("/tmp/ec_keepalive.txt").write_text(f"{time.time():.1f}\n", encoding="utf-8")
except Exception:
    pass

# 5. Smart GPU mini-task vs zero-VRAM heartbeat
busy = (res["comfy_running"] > 0) or (res["util"] >= 15) or (0 <= res["vram_free_mb"] < 1024)
if busy:
    # GPU is actively working; kernel execution itself resets Colab's idle clock cleanly.
    _s = sum(i * i for i in range(50000))
    res["mode"] = "busy_kernel_heartbeat"
else:
    # GPU is idle; run a tiny ~2.5s CUDA matmul (~60 MB VRAM) and immediately release it.
    try:
        import torch
        if torch.cuda.is_available():
            a = torch.randn((2048, 2048), device="cuda", dtype=torch.float16)
            b = torch.randn((2048, 2048), device="cuda", dtype=torch.float16)
            t_gpu = time.time()
            acc = 0.0
            iters = 0
            while time.time() - t_gpu < 2.2:
                c = a @ b
                acc += float(c[0, 0].item())
                iters += 1
                del c
            torch.cuda.synchronize()
            del a, b
            torch.cuda.empty_cache()
            res["mode"] = f"idle_gpu_minitask({iters}x_fp16)"
        else:
            res["mode"] = "idle_cpu_heartbeat"
    except Exception as e:
        res["mode"] = f"idle_cpu_fallback({str(e)[:60]})"

res["pulse_ms"] = int((time.time() - t0) * 1000)
print("KEEPALIVE_JSON:" + json.dumps(res, ensure_ascii=False))
"""


def load_state() -> Dict[str, Any]:
    if STATE_FILE.is_file():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"kernels": {}}


def save_state(data: Dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def pulse_one(assignment: Any, saved_kernel_id: str | None) -> Dict[str, Any]:
    ep = assignment.endpoint
    accel = getattr(assignment, "accelerator", "GPU")
    sess = colab_bridge._session_from_listed_assignment(
        assignment, session_name=f"ec-ka-{ep[-6:]}", existing=None
    )
    colab_bridge._wait_for_runtime_ready(sess, timeout_s=45)

    captured: Dict[str, Any] = {"endpoint": ep, "accelerator": accel, "kernel_id": saved_kernel_id}

    def on_kernel(kid: str) -> None:
        captured["kernel_id"] = kid

    def _run_with_kernel(kid: str | None) -> Dict[str, Any]:
        rt = ColabRuntime(
            sess.url,
            sess.token,
            session_name=sess.name,
            history=state.history,
            kernel_id=kid,
            on_kernel_started=on_kernel,
        )
        try:
            outs = rt.execute_code(REMOTE_PULSE_CODE, allow_stdin=False, timeout=45)
            parsed = None
            for o in outs:
                txt = o.get("text", "")
                for ln in txt.splitlines():
                    if ln.startswith("KEEPALIVE_JSON:"):
                        parsed = json.loads(ln[len("KEEPALIVE_JSON:"):])
            if not parsed:
                raise RuntimeError(f"No KEEPALIVE_JSON in output: {outs[:2]}")
            parsed["endpoint"] = ep
            parsed["accelerator"] = accel
            parsed["kernel_id"] = captured["kernel_id"] or getattr(rt, "kernel_id", None)
            parsed["ok"] = True
            return parsed
        finally:
            rt.stop(shutdown_kernel=False)

    try:
        return _run_with_kernel(saved_kernel_id)
    except Exception:
        # Retry once on transient websocket disconnect or expired kernel with a fresh keepalive kernel.
        time.sleep(2)
        captured["kernel_id"] = None
        return _run_with_kernel(None)


def main() -> int:
    ap = argparse.ArgumentParser(description="Keep all active Colab GPUs alive against ~90m idle reclaim.")
    ap.add_argument("--endpoint", default="", help="Optional single endpoint filter (default: all active GPUs).")
    args = ap.parse_args()

    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    assignments = list(state.client.list_assignments())
    if args.endpoint:
        assignments = [a for a in assignments if a.endpoint == args.endpoint]

    if not assignments:
        msg = f"[KEEPALIVE {ts}] No active Colab GPU assignments found."
        print(msg, flush=True)
        return 0

    st = load_state()
    kernels: Dict[str, str] = st.setdefault("kernels", {})

    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(assignments))) as pool:
        futs = {
            pool.submit(pulse_one, a, kernels.get(a.endpoint)): a
            for a in assignments
        }
        for fut in concurrent.futures.as_completed(futs):
            a = futs[fut]
            try:
                r = fut.result()
                if r.get("kernel_id"):
                    kernels[a.endpoint] = r["kernel_id"]
                results.append(r)
            except Exception as e:
                results.append({
                    "endpoint": a.endpoint,
                    "accelerator": getattr(a, "accelerator", "GPU"),
                    "ok": False,
                    "error": str(e)[:180],
                })

    # Clean stale endpoints from kernel cache
    live_eps = {a.endpoint for a in assignments}
    st["kernels"] = {k: v for k, v in kernels.items() if k in live_eps}
    st["last_pulse_at"] = ts
    save_state(st)

    lines = []
    ok_cnt = 0
    for r in sorted(results, key=lambda x: x["endpoint"]):
        if r.get("ok"):
            ok_cnt += 1
            line = (
                f"[KEEPALIVE {ts}] OK {r['accelerator']} ({r['endpoint']}) | "
                f"mode={r['mode']} | util={r['util']}% | "
                f"VRAM={r['vram_used_mb']}/{r['vram_total_mb']}MB | "
                f"comfy_q={r['comfy_running']}r/{r['comfy_pending']}p | "
                f"ec7860={r['easycolab_touched']} | {r['pulse_ms']}ms"
            )
        else:
            line = f"[KEEPALIVE {ts}] ERR {r['accelerator']} ({r['endpoint']}) | {r.get('error')}"
        print(line, flush=True)
        lines.append(line)

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")

    return 0 if ok_cnt == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
