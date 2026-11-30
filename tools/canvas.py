"""Set up and open the bundle's own Windows canvas bridge."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "client" / "\u672c\u5730\u4e2d\u8f6c\u6865"
CORE = BRIDGE / "\u6838\u5fc3\u7a0b\u5e8f"
CONFIG = BRIDGE / "\u914d\u7f6e\u6587\u4ef6.json"
DEFAULT_OUTPUT = ROOT / "data" / "outputs" / "ComfyUI"
PORT_FIELD = "\u672c\u5730\u7aef\u53e3"
OUTPUT_FIELD = "\u8f93\u51fa\u6839\u76ee\u5f55"


def configure(args):
    if not (CORE / "launcher.py").is_file():
        print("The package is incomplete. Restore the client folder before installing.", file=sys.stderr)
        return 1

    sys.path.insert(0, str(CORE))
    from output_organizer import DEFAULT_BRIDGE_CONFIG

    config = dict(DEFAULT_BRIDGE_CONFIG)
    config.update({PORT_FIELD: args.port, OUTPUT_FIELD: str(DEFAULT_OUTPUT)})
    if CONFIG.is_file():
        existing = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        config.update({key: value for key, value in existing.items() if key in config})
    if args.update_port:
        config[PORT_FIELD] = args.port
    if args.output_dir is not None:
        config[OUTPUT_FIELD] = str(args.output_dir.expanduser().resolve())
    Path(config[OUTPUT_FIELD]).mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(dir=BRIDGE, mode="w", encoding="utf-8", delete=False) as temp:
        json.dump(config, temp, ensure_ascii=False, indent=2)
        temp.write("\n")
    staged = Path(temp.name)
    try:
        staged.replace(CONFIG)
    finally:
        staged.unlink(missing_ok=True)

    print(f"Configured canvas at 127.0.0.1:{config[PORT_FIELD]}")
    return 0


def launch(args):
    if not CONFIG.is_file():
        print("Run 01-install.cmd to set up the local canvas first.", file=sys.stderr)
        return 1
    os.environ.setdefault("EASYCOLAB_GPU_STATE_DIR", str(ROOT / "data" / "gpu-state"))
    return subprocess.run([sys.executable, "-B", str(CORE / "launcher.py"), *args], cwd=BRIDGE).returncode


def main():
    if "--configure" not in sys.argv[1:]:
        return launch(sys.argv[1:])

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--update-port", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    return configure(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
