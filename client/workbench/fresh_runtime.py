"""Provision only a VM positively identified as newly assigned by this workbench."""
from __future__ import annotations

import base64
import re
import secrets
import uuid
from pathlib import Path

import colab_bridge
from colab_cli.common import state
from colab_cli.contents import ContentsClient
from colab_cli.runtime import ColabRuntime
from runtime_bootstrap import BOOT_CODE

PROJECT = Path(__file__).resolve().parent.parent
SERVICE = re.compile(r"^EXTRA_WORKER_URL:(https://[a-z0-9-]+\.gradio\.live)\s*$", re.MULTILINE)
EXISTING = {
    "app.py", "runtime_auth.py", "ComfyUI", "easycolab_server.log",
    "easycolab_workbench_server.log", ".easycolab_rclone.conf",
}


def _stage(contents: ContentsClient, path: str, data: str) -> None:
    contents._request("PUT", path, json_data={
        "name": path.rsplit("/", 1)[-1], "path": path, "type": "file",
        "format": "base64", "content": base64.b64encode(data.encode("utf-8")).decode("ascii"), "chunk": 1,
    })


def provision(endpoint: str) -> tuple[str, str]:
    active = state.client.list_assignments()
    assignment = next((item for item in active if item.endpoint == endpoint), None)
    if assignment is None:
        raise RuntimeError("New cloud VM is no longer available")
    session = colab_bridge._session_from_listed_assignment(
        assignment, session_name="easycolab-workbench-" + uuid.uuid4().hex[:8],
    )
    if not colab_bridge._wait_for_runtime_ready(session, timeout_s=65):
        raise RuntimeError("New cloud VM is still starting")

    contents = ContentsClient(session)
    entries = contents._request("GET", "content", params={"content": "1"}).get("content")
    if not isinstance(entries, list) or any(entry.get("name") in EXISTING for entry in entries):
        raise RuntimeError("Cloud VM is not empty")

    for filename in ("app.py", "runtime_auth.py"):
        contents.upload(str(PROJECT / filename), "content/" + filename)

    drive = colab_bridge._build_rclone_drive_conf()
    if drive:
        _stage(contents, "content/.easycolab_rclone.conf", drive)
    password = secrets.token_urlsafe(24)
    stage = "content/.easycolab-workbench-" + uuid.uuid4().hex
    _stage(contents, stage, password)
    runtime = None
    try:
        runtime = ColabRuntime(session.url, session.token, session_name=session.name, history=state.history)
        payload = "EASYCOLAB_FRESH_ONLY = True\nADMIN_STAGE = " + repr("/" + stage) + "\n" + BOOT_CODE
        records = runtime.execute_code(payload, allow_stdin=False, timeout=600)
        for record in records:
            match = SERVICE.search(record.get("text") or "")
            if match:
                return match.group(1), password
        raise RuntimeError("New EasyColab service did not return an address")
    finally:
        if runtime:
            try:
                runtime.stop()
            except Exception:
                pass
        try:
            contents.rm(stage)
        except (OSError, ValueError):
            pass
