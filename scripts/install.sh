#!/bin/sh
set -eu
umask 077
base=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python=${BLOCKPILOT_PYTHON:-python3}
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    printf '%s\n' 'BlockPilot 需要 Python 3.9 或更高版本。' >&2
    exit 1
fi
"$python" - "$base" "${1:-$base/blockpilot.json}" <<'PY'
import shlex
import shutil
import stat
import os
import sys
from pathlib import Path

base, selected = Path(sys.argv[1]), Path(sys.argv[2]).expanduser().absolute()
sys.path.insert(0, str(base))
from config import load_config

selected.parent.mkdir(parents=True, exist_ok=True)
try:
    with selected.open("xb") as output, (base / "blockpilot.example.json").open("rb") as template:
        shutil.copyfileobj(template, output)
except FileExistsError:
    pass
config = load_config(selected)
for key in ("state_dir", "default_instance_path", "instances_dir", "runtimes_dir", "backups_dir"):
    config[key].mkdir(mode=0o700, parents=True, exist_ok=True)
state = config["state_dir"].stat()
if state.st_uid != os.geteuid() or stat.S_IMODE(state.st_mode) != 0o700:
    raise SystemExit("请检查状态目录的所有者与 700 权限。")
print(f"配置文件 {selected}")
print("启动面板可运行 " + shlex.join([sys.executable, str(base / "app.py"), "serve", "--config", str(selected)]))
print(f"常驻部署及权限配置见 {base / 'docs/CONFIG.md'} 和 {base / 'deploy'}")
PY
