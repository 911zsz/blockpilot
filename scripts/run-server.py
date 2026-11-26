#!/usr/bin/env python3
"""Select a configured instance and replace the launcher process with its server."""
import argparse
import contextlib
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import load_config
from security import directory_fd, regular_file


def selected_instance(config, explicit=None):
    default = config["default_instance_path"]
    instances = config["instances_dir"]
    if explicit:
        root = explicit.absolute()
    else:
        try:
            with directory_fd(instances) as folder:
                with regular_file("active-path", "r", directory=folder) as file:
                    content = file.read(8193)
        except FileNotFoundError:
            return default
        lines = content.splitlines()
        if len(content) > 8192 or len(lines) != 1 or not lines[0]:
            raise ValueError("active-path 必须包含一个实例的绝对路径")
        root = Path(lines[0])
    if not root.is_absolute() or root.resolve(strict=True) != root or (root != default and root.parent != instances):
        raise ValueError("实例不在配置允许的目录中")
    return root


def launch(root):
    if os.geteuid() == 0:
        raise PermissionError("请为 Minecraft 启动器指定非 root 服务账号")
    with directory_fd(root) as instance:
        os.fchdir(instance)
        with regular_file("panel-start.sh", directory=instance) as script:
            info = os.fstat(script.fileno())
            if info.st_uid != os.geteuid() or not info.st_mode & stat.S_IXUSR or info.st_mode & 0o022:
                raise PermissionError("启动脚本需由服务账号持有、可执行，且仅所有者可写")
        with contextlib.suppress(FileExistsError):
            os.mkdir("local", 0o700, dir_fd=instance)
        with directory_fd(".", ("local",)) as local:
            name = "minecraft-console.fifo"
            with contextlib.suppress(FileExistsError):
                os.mkfifo(name, 0o600, dir_fd=local)
            fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=local)
            try:
                info = os.fstat(fd)
                if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.geteuid():
                    raise ValueError("控制台路径必须是服务账号持有的 FIFO")
                os.fchmod(fd, 0o600)
                os.set_blocking(fd, True)
                os.dup2(fd, 0)
            finally:
                os.close(fd)
    os.execv("./panel-start.sh", ["./panel-start.sh"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--instance", type=Path, help="启动一个允许范围内的指定实例")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        launch(selected_instance(load_config(args.config), args.instance))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"BlockPilot Minecraft 启动失败（{type(exc).__name__}）。检查活动实例、启动脚本及权限。") from exc


if __name__ == "__main__":
    main()
