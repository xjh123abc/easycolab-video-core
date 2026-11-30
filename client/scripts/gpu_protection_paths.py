import os
from pathlib import Path


def gpu_state_dir() -> Path:
    """Use the existing Windows state when available, or per-user state on a new install."""
    configured = os.environ.get("EASYCOLAB_GPU_STATE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()

    legacy_dir = Path(r"D:\EasyColab_Outputs\99_算力调度与日志")
    if os.name == "nt" and legacy_dir.is_dir():
        return legacy_dir

    local_data = os.environ.get("LOCALAPPDATA", "").strip()
    user_data = Path(local_data) if local_data else Path.home() / ".local" / "state"
    return user_data / "EasyColab" / "gpu-state"
