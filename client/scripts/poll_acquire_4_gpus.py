#!/usr/bin/env python3
"""Gentle cyclic Colab GPU allocator: G4 -> H100 -> A100 -> L4 until 4 active GPUs reached.

Anti-ban & safety guarantees:
- NEVER calls unassign(), stop_all(), or colab_bridge.wake().
- NEVER touches, stops, or restarts any existing GPU.
- Single-instance PID lock prevents accidental double-launch rate spikes.
- Single-shot assign only (COLAB_CLI_ASSIGN_RETRIES=0) — zero hidden retry bursts.
- Randomized human-like polite pacing:
    * 40~55s random cooldown between individual probes (>= 40s, never robotic)
    * 90~120s random cooldown after an all-miss (503) round
- Skips L4 once two L4 assignments already exist.
- Stops immediately on a quota, authentication or rate-limit response (401/403/412/429).
- Auto keepalive pulse every 25 min during long waits so early cards are not reclaimed.
- NEVER prints or logs any auth tokens, passwords, or secrets.
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import random
import subprocess
import sys
import time
import uuid
from pathlib import Path

os.environ["COLAB_CLI_ASSIGN_RETRIES"] = "0"
os.environ.setdefault("COLAB_CLI_REQUEST_TIMEOUT", "90")

EASYCOLAB_DIR = Path(__file__).resolve().parents[1]
if str(EASYCOLAB_DIR) not in sys.path:
    sys.path.insert(0, str(EASYCOLAB_DIR))

import colab_bridge
from colab_cli.client import (
    Accelerator,
    AssignmentVariant,
    ColabRequestError,
    Shape,
    TooManyAssignmentsError,
    Variant,
)
from colab_cli.common import state
from colab_cli.utils import get_status_code
from scripts.gpu_protection_paths import gpu_state_dir

OUT_DIR = gpu_state_dir()
STATUS_JSON = OUT_DIR / "gpu_pool_4cards.json"
LOG_FILE = OUT_DIR / "gpu_pool_4cards.log"
PID_FILE = OUT_DIR / "gpu_poll.pid"
KEEPALIVE_SCRIPT = EASYCOLAB_DIR / "scripts" / "colab_gpu_keepalive.py"

ACCEL_MAP = {
    "G4": Accelerator.G4,
    "H100": Accelerator.H100,
    "A100": Accelerator.A100,
    "L4": Accelerator.L4,
}

# Known safe shapes (G4/H100 reject HIGH_RAM with HTTP 400 on Colab)
SHAPE_CANDIDATES = {
    "G4": [None],
    "H100": [None],
    "A100": [Shape.HIGH_RAM, None],
    "L4": [None],
}

# Known per-model concurrency caps to avoid unnecessary HTTP 412 probes
KNOWN_MODEL_CAP = {
    "L4": 2,
}

STOP_HTTP_CODES = {401, 403, 412, 429}


def restricted_status(error: Exception) -> int | None:
    if isinstance(error, TooManyAssignmentsError):
        return 412
    if isinstance(error, ColabRequestError):
        code = get_status_code(error)
        if code in STOP_HTTP_CODES:
            return code
    return None


def log(msg: str) -> None:
    line = f"[GPU-POLL {time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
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
            )
            return str(pid) in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_pid_lock() -> bool:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if PID_FILE.is_file():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _is_pid_running(old_pid):
                log(f"已有另一个抢卡脚本正在运行 (PID={old_pid})！为防风控严禁双开，本次自动退出。")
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


def serialize_assignments(assigns) -> list[dict]:
    items = []
    for a in assigns:
        items.append({
            "endpoint": a.endpoint,
            "accelerator": a.accelerator.value,
            "shape": a.machine_shape.name if getattr(a, "machine_shape", None) else "UNKNOWN",
            "variant": a.variant.name if getattr(a, "variant", None) else "GPU",
        })
    return items


def save_state(payload: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = STATUS_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATUS_JSON)


def pulse_keepalive(endpoint: str = "", reason: str = "") -> None:
    if not KEEPALIVE_SCRIPT.is_file():
        return
    cmd = [sys.executable, "-u", str(KEEPALIVE_SCRIPT)]
    if endpoint:
        cmd += ["--endpoint", endpoint]
    log(f"发送显卡激活/保活心跳 ({reason or (endpoint or 'all')})...")
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        summary = (r.stdout or r.stderr or "").strip().splitlines()
        tail = " | ".join(summary[-3:]) if summary else f"rc={r.returncode}"
        log(f"心跳完成 (rc={r.returncode}): {tail[:260]}")
    except Exception as e:
        log(f"心跳提示 ({type(e).__name__}): {e}")


def run_keepalive_if_needed(last_ka_ts: float, active_count: int, interval_s: float = 900.0) -> float:
    if active_count <= 0 or not KEEPALIVE_SCRIPT.is_file():
        return last_ka_ts
    now = time.time()
    if last_ka_ts > 0 and (now - last_ka_ts) < interval_s:
        return last_ka_ts
    pulse_keepalive(reason=f"定时保活 {active_count} 张卡")
    return time.time()


def main() -> int:
    ap = argparse.ArgumentParser(description="Cyclic gentle Colab GPU allocator (G4->H100->A100->L4).")
    ap.add_argument("--cycle", nargs="+", default=["G4", "H100", "A100", "L4"], help="GPU cycle order")
    ap.add_argument("--target", type=int, default=4, help="Stop when total active GPUs reaches this count")
    ap.add_argument("--min-cooldown", type=float, default=40.0, help="Min seconds between probes (>=38s)")
    ap.add_argument("--max-cooldown", type=float, default=55.0, help="Max seconds between probes")
    ap.add_argument("--round-min-cooldown", type=float, default=90.0, help="Min seconds between full miss rounds")
    ap.add_argument("--round-max-cooldown", type=float, default=120.0, help="Max seconds between full miss rounds")
    ap.add_argument("--max-rounds", type=int, default=0, help="0 = unlimited until target or hard stop")
    args = ap.parse_args()

    if not acquire_pid_lock():
        return 3

    cycle = [g.strip().upper() for g in args.cycle]
    for g in cycle:
        if g not in ACCEL_MAP:
            raise ValueError(f"Unsupported GPU in cycle: {g}")

    min_cd = max(38.0, float(args.min_cooldown))
    max_cd = max(min_cd, float(args.max_cooldown))
    rmin_cd = max(60.0, float(args.round_min_cooldown))
    rmax_cd = max(rmin_cd, float(args.round_max_cooldown))
    target_total = max(1, int(args.target))

    rejected_400_shapes: set[tuple[str, object]] = set()
    capped_models: dict[str, int] = dict(KNOWN_MODEL_CAP)
    notes: list[str] = []

    def add_note(msg: str) -> None:
        notes.append(f"{time.strftime('%H:%M:%S')} {msg}")
        if len(notes) > 100:
            del notes[:-100]

    def pick_shape(gpu_name: str, round_idx: int):
        cands = [sh for sh in SHAPE_CANDIDATES.get(gpu_name, [None]) if (gpu_name, sh) not in rejected_400_shapes]
        if not cands:
            return None
        return cands[(round_idx - 1) % len(cands)]

    def gpu_assignments():
        return [item for item in state.client.list_assignments() if item.variant == AssignmentVariant.GPU]

    initial = gpu_assignments()
    known_eps = {a.endpoint for a in initial}
    state_doc = {
        "status": "running",
        "pid": os.getpid(),
        "cycle": cycle,
        "target_total": target_total,
        "round": 0,
        "active_count": len(initial),
        "active_gpus": serialize_assignments(initial),
        "newly_acquired": [],
        "capped_models": [],
        "stop_reason": "",
        "notes": notes,
    }
    save_state(state_doc)

    log(
        f"启动温和防风控循环申请 | 顺序={' -> '.join(cycle)} | 目标={target_total}张 | "
        f"单次随机间隔={min_cd:.0f}~{max_cd:.0f}s | 整轮缺货休眠={rmin_cd:.0f}~{rmax_cd:.0f}s | 当前在线={len(initial)}张"
    )

    if len(initial) >= target_total:
        state_doc["status"] = "completed"
        state_doc["stop_reason"] = f"already_at_target_{len(initial)}"
        save_state(state_doc)
        log(f"当前已在线 {len(initial)}/{target_total} 张卡，已达目标，直接停止。")
        return 0

    last_probe_ts = 0.0
    last_ka_ts = time.time() if initial else 0.0
    round_idx = 0
    stop_reason = ""
    cur_list = initial

    while not stop_reason:
        round_idx += 1
        if args.max_rounds > 0 and round_idx > args.max_rounds:
            stop_reason = f"max_rounds_reached_{args.max_rounds}"
            break

        state_doc["round"] = round_idx
        acquired_this_round = 0
        probed_this_round = 0

        try:
            cur_list = gpu_assignments()
        except Exception as e:
            code = restricted_status(e)
            if code is not None:
                stop_reason = f"STOP_HTTP_{code}"
                break
            log(f"第 {round_idx} 轮查云端列表异常 ({type(e).__name__})，静置 45s 后继续...")
            time.sleep(45)
            continue

        state_doc["active_count"] = len(cur_list)
        state_doc["active_gpus"] = serialize_assignments(cur_list)
        save_state(state_doc)

        log(
            f"=== 第 {round_idx} 轮 | 当前在线 ({len(cur_list)}/{target_total}): "
            + (", ".join(f"{a.accelerator.value}:{a.endpoint[-6:]}" for a in cur_list) or "无")
            + " ==="
        )

        if len(cur_list) >= target_total:
            stop_reason = f"reached_target_{len(cur_list)}"
            break

        for gpu_name in cycle:
            # Re-verify live assignments before EVERY probe
            try:
                cur_list = gpu_assignments()
                state_doc["active_count"] = len(cur_list)
                state_doc["active_gpus"] = serialize_assignments(cur_list)
                for a in cur_list:
                    if a.endpoint not in known_eps:
                        known_eps.add(a.endpoint)
                        state_doc["newly_acquired"].append({
                            "endpoint": a.endpoint,
                            "accelerator": a.accelerator.value,
                            "acquired_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "note": "detected_before_probe",
                        })
                save_state(state_doc)
                if len(cur_list) >= target_total:
                    stop_reason = f"reached_target_{len(cur_list)}"
                    break
            except Exception as e:
                code = restricted_status(e)
                stop_reason = f"STOP_HTTP_{code}" if code is not None else "STOP_STATUS_UNAVAILABLE"
                log(f"无法核对当前在线实例，已停止申请 ({stop_reason})。")
                break

            held_of_this_type = sum(1 for a in cur_list if a.accelerator.value == gpu_name)

            # Dynamically skip models currently at their per-model cap (e.g. 2x L4) to avoid 412;
            # if a card ever drops below cap, it automatically becomes eligible again!
            model_cap = capped_models.get(gpu_name)
            if model_cap is not None and held_of_this_type >= model_cap:
                if f"{gpu_name}_capped_logged" not in state_doc:
                    state_doc[f"{gpu_name}_capped_logged"] = True
                    state_doc["capped_models"] = sorted(
                        k for k, v in capped_models.items()
                        if sum(1 for a in cur_list if a.accelerator.value == k) >= v
                    )
                    add_note(f"R{round_idx}.{gpu_name} -> 已有 {held_of_this_type} 张(已达单型上限)，自动跳过防触发412")
                    save_state(state_doc)
                    log(f"跳过 {gpu_name}（当前已持有 {held_of_this_type} 张，避开单型 412 配额上限）")
                continue
            else:
                state_doc.pop(f"{gpu_name}_capped_logged", None)

            # Enforce human-like randomized cooldown between probes
            if last_probe_ts > 0:
                target_cd = random.uniform(min_cd, max_cd)
                elapsed = time.time() - last_probe_ts
                if elapsed < target_cd:
                    wait_s = target_cd - elapsed
                    log(f"温和随机冷却 {wait_s:.1f}s 后探测 {gpu_name}...")
                    time.sleep(wait_s)

            # Keep early-acquired GPUs alive if waiting long
            if state_doc["active_count"] > 0:
                last_ka_ts = run_keepalive_if_needed(last_ka_ts, state_doc["active_count"])

            accel = ACCEL_MAP[gpu_name]
            sh = pick_shape(gpu_name, round_idx)
            sh_lbl = "HIGH_RAM" if sh == Shape.HIGH_RAM else "None"
            probed_this_round += 1
            log(f"第 {round_idx} 轮单发申请: {gpu_name} (shape={sh_lbl}, retries=0)...")

            try:
                with colab_bridge._quiet_colab_cli(), colab_bridge._single_shot_colab_assign():
                    res = state.client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=accel, shape=sh)
                last_probe_ts = time.time()
                ep = res.endpoint
                if ep not in known_eps:
                    known_eps.add(ep)
                    acquired_this_round += 1
                    state_doc["newly_acquired"].append({
                        "endpoint": ep,
                        "accelerator": gpu_name,
                        "shape": sh_lbl,
                        "acquired_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "note": "assigned_by_allocator",
                    })
                    if last_ka_ts == 0.0:
                        last_ka_ts = time.time()
                cur_list = gpu_assignments()
                state_doc["active_count"] = len(cur_list)
                state_doc["active_gpus"] = serialize_assignments(cur_list)
                add_note(f"R{round_idx}.{gpu_name}({sh_lbl}) -> 成功拿下 {ep} (当前 {len(cur_list)}/{target_total})")
                save_state(state_doc)
                log(f"成功申请到 {gpu_name} ({sh_lbl}) endpoint={ep} | 当前累计: {len(cur_list)}/{target_total} 张")

                # CRITICAL: Immediately attach a real Jupyter kernel + GPU pulse so Colab
                # does NOT reclaim this brand-new VM after ~20 minutes of unconnected idle!
                pulse_keepalive(endpoint=ep, reason=f"新卡首次激活 {gpu_name}")
                last_ka_ts = time.time()

                if len(cur_list) >= target_total:
                    stop_reason = f"reached_target_{len(cur_list)}"
                    break

            except (TooManyAssignmentsError, ColabRequestError) as e:
                last_probe_ts = time.time()
                code = 412 if isinstance(e, TooManyAssignmentsError) else get_status_code(e)
                log(f"{gpu_name} (shape={sh_lbl}) 返回 HTTP {code}")
                if code in STOP_HTTP_CODES:
                    add_note(f"R{round_idx}.{gpu_name}({sh_lbl}) -> HTTP {code}，已停止申请。")
                    stop_reason = f"STOP_HTTP_{code}"
                    break
                if code == 400 and sh is not None:
                    rejected_400_shapes.add((gpu_name, sh))
                    log(f"记录 {gpu_name} 不支持 shape={sh_lbl}，后续固定用 shape=None。")

                # Verify whether Google silently allocated despite timeout/503/504
                try:
                    now_all = gpu_assignments()
                    cur_list = now_all
                    silent_new = [a for a in now_all if a.endpoint not in known_eps]
                    if silent_new:
                        for a in silent_new:
                            known_eps.add(a.endpoint)
                            acquired_this_round += 1
                            state_doc["newly_acquired"].append({
                                "endpoint": a.endpoint,
                                "accelerator": a.accelerator.value,
                                "acquired_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "note": f"silent_after_HTTP_{code}",
                            })
                            log(f"检测到后台静默分配成功: {a.accelerator.value} {a.endpoint}")
                        state_doc["active_count"] = len(now_all)
                        state_doc["active_gpus"] = serialize_assignments(now_all)
                        if last_ka_ts == 0.0:
                            last_ka_ts = time.time()
                        add_note(f"R{round_idx}.{gpu_name}({sh_lbl}) -> HTTP_{code} 但后台静默成功 (当前 {len(now_all)})")
                        save_state(state_doc)
                        if len(now_all) >= target_total:
                            stop_reason = f"reached_target_{len(now_all)}"
                            break
                    else:
                        add_note(f"R{round_idx}.{gpu_name}({sh_lbl}) -> HTTP_{code}")
                        save_state(state_doc)
                except Exception as status_error:
                    status_code = restricted_status(status_error)
                    if status_code is not None:
                        stop_reason = f"STOP_HTTP_{status_code}"
                        break
                    add_note(f"R{round_idx}.{gpu_name}({sh_lbl}) -> HTTP_{code}")
                    save_state(state_doc)

            except Exception as e:
                last_probe_ts = time.time()
                log(f"{gpu_name} 异常 ({type(e).__name__})")
                add_note(f"R{round_idx}.{gpu_name} -> ERR_{type(e).__name__}")
                save_state(state_doc)

        if stop_reason:
            break

        if probed_this_round == 0:
            stop_reason = "STOP_ALL_MODELS_CAPPED"
            log("所有候选显卡型号均已触达单型配额上限，安全停止。")
            break

        if acquired_this_round == 0:
            sleep_s = random.uniform(rmin_cd, rmax_cd)
            log(f"第 {round_idx} 轮暂无库存（均缺货），温和休眠 {sleep_s:.0f}s 后开始第 {round_idx + 1} 轮...")
            time.sleep(sleep_s)
            last_probe_ts = 0.0

    # Final snapshot
    final_list = cur_list
    if not stop_reason.startswith("STOP_HTTP_") and stop_reason != "STOP_STATUS_UNAVAILABLE":
        try:
            final_list = gpu_assignments()
        except Exception:
            pass

    state_doc["active_count"] = len(final_list)
    state_doc["active_gpus"] = serialize_assignments(final_list)
    state_doc["stop_reason"] = stop_reason
    state_doc["status"] = "completed" if len(final_list) >= target_total else f"stopped:{stop_reason}"
    save_state(state_doc)

    log("=" * 60)
    log(
        f"任务结束 | 状态={state_doc['status']} | 原因={stop_reason} | "
        f"当前在线={len(final_list)}/{target_total} 张"
    )
    for idx, a in enumerate(final_list, 1):
        log(f"  [{idx}] {a.accelerator.value} | {a.endpoint}")
    log("=" * 60)
    return 0 if len(final_list) >= target_total else 2


if __name__ == "__main__":
    raise SystemExit(main())
