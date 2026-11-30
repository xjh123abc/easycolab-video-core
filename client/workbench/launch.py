"""Open the workbench using the installed Windows package environment."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE.parent.parent
OUTPUTS = CORE / "data" / "outputs"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def workbench_id(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()[:12]


def healthy(url: str) -> bool:
    try:
        with LOOPBACK.open(url + "api/status", timeout=4) as response:
            state = json.load(response)
            return state.get("frontend") is True and state.get("workbenchId") == workbench_id(CORE)
    except (OSError, ValueError):
        return False


def open_window(url: str) -> None:
    browsers = [
        ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
        ("ProgramFiles", "Microsoft/Edge/Application/msedge.exe"),
    ]
    for environment, relative in browsers:
        root = os.environ.get(environment)
        if root and (browser := Path(root) / relative).is_file():
            subprocess.Popen([browser, "--app=" + url])
            return
    os.startfile(url)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8290)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("无效的工作台端口。")
    url = f"http://127.0.0.1:{args.port}/_studio/"
    if not healthy(url):
        cache = CORE / "data" / f"workbench-{args.port}"
        mcp = CORE / "mcp/mcp_server.py"
        process = subprocess.Popen(
            [sys.executable, "-B", HERE / "server.py", "--port", str(args.port),
             "--cache", cache, "--outputs", OUTPUTS / "Zhizhen", "--mcp", mcp],
            cwd=HERE.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            env={**os.environ, "EASYCOLAB_GPU_STATE_DIR": os.environ.get(
                "EASYCOLAB_GPU_STATE_DIR", str(CORE / "data" / "gpu-state")
            )},
            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
        for _ in range(12):
            time.sleep(.4)
            if healthy(url):
                break
            if process.poll() is not None:
                raise SystemExit("工作台没能启动，请检查端口或本机 EasyColab 环境。")
        else:
            raise SystemExit("工作台启动超时，请检查本机 EasyColab 环境。")
    if not args.no_browser:
        open_window(url)
    print(url)


if __name__ == "__main__":
    main()
