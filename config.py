"""Validated configuration shared by the HTTP service and the game launcher."""
import ipaddress
import json
import os
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parent
PATHS = {
    "state_dir", "server_root", "instances_dir", "default_instance_path", "runtimes_dir",
    "backups_dir", "frp_log_dir", "mihomo_socket", "pi_path", "tailscale_binary",
}
OPTIONAL_PATHS = {"frp_log_dir", "mihomo_socket", "pi_path", "tailscale_binary"}


def host_port(value):
    try:
        address = urlsplit("//" + value)
        host, port = address.hostname, address.port
        if (host and port and not (address.username or address.password or address.path
                                  or address.query or address.fragment)
                and re.fullmatch(r"[a-zA-Z0-9.:-]+", host)):
            return host, port
    except (TypeError, ValueError):
        pass
    raise ValueError("public_address 必须为主机名:端口，IPv6 地址需带方括号")


def load_config(path=None, overrides=None, environ=None):
    env = os.environ if environ is None else environ
    source = Path(path or env.get("BLOCKPILOT_CONFIG") or BASE / "blockpilot.json").expanduser().resolve()
    mac = sys.platform == "darwin"
    state = (Path.home() / "Library/Application Support/BlockPilot" if mac else
             Path(env.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "blockpilot")
    settings = {
        "panel_name": "BlockPilot", "listen_address": "127.0.0.1", "listen_port": 18080,
        "state_dir": str(state), "server_root": str(BASE / "data"), "default_instance_name": "默认服务器",
        "instances_dir": None, "default_instance_path": None, "runtimes_dir": None, "backups_dir": None,
        "service_manager": "launchd" if mac else "systemd" if sys.platform.startswith("linux") else "none",
        "service_name": None, "service_scope": "system" if mac else "user", "service_sudo": None,
        "game_port": 25565, "rcon_port": 25575, "public_address": None, "frp_log_dir": None,
        "mihomo_socket": None, "upload_max_bytes": 1024 ** 3, "disk_reserve_bytes": 256 * 1024 ** 2,
        "cloud_enabled": False, "cloud_port": 18081, "tailscale_enabled": False,
        "tailscale_binary": None, "tailscale_http_port": 18082, "tailscale_hostname": None,
        "tailscale_owner": None, "smtp_recipient": None, "smtp_host": None, "smtp_port": 465,
        "smtp_username": None, "smtp_sender": None,
        "pi_path": shutil.which("pi") or (str(BASE / ".runtime/pi/pi") if (BASE / ".runtime/pi/pi").is_file() else None),
    }
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path or env.get("BLOCKPILOT_CONFIG"):
            raise
        data = {}
    if not isinstance(data, dict) or data.keys() - settings.keys():
        raise ValueError("配置必须是 JSON 对象，且只能包含已知配置项")
    settings.update(data)
    for key in settings:
        variable = "BLOCKPILOT_" + key.upper()
        if variable in env:
            raw = env[variable]
            if key.endswith(("_port", "_bytes", "_enabled", "_sudo")):
                raw = json.loads(raw)
            settings[key] = raw if raw != "" else None
    settings.update(overrides or {})
    if settings["service_sudo"] is None:
        settings["service_sudo"] = (settings["service_manager"] == "launchd" and settings["service_scope"] == "system")
    for key, value in settings.items():
        if key.endswith(("_enabled", "_sudo")):
            valid = type(value) is bool
        elif key.endswith("_port"):
            valid = type(value) is int and 1 <= value <= 65535
        elif key.endswith("_bytes"):
            valid = type(value) is int and 0 <= value <= 20 * 1024 ** 3
        else:
            valid = value is None or (isinstance(value, str) and bool(value.strip())
                                      and not any(ord(char) < 32 or ord(char) == 127 for char in value))
        if not valid:
            raise ValueError(f"配置项 {key} 的值无效")
    for key in ("panel_name", "default_instance_name", "state_dir", "server_root", "listen_address"):
        if settings[key] is None:
            raise ValueError(f"配置项 {key} 不能为空")
    listener = ipaddress.ip_address(settings["listen_address"])
    if not listener.is_loopback or getattr(listener, "scope_id", None):
        raise ValueError("listen_address 必须是环回 IP")
    settings["listen_address"] = str(listener)
    if settings["game_port"] == settings["rcon_port"]:
        raise ValueError("game_port 和 rcon_port 必须不同")
    if settings["cloud_enabled"] and settings["cloud_port"] == settings["listen_port"]:
        raise ValueError("cloud_port 和 listen_port 必须不同")
    manager, scope = settings["service_manager"], settings["service_scope"]
    if manager not in ("launchd", "systemd", "none") or scope not in ("user", "system"):
        raise ValueError("服务管理方式或范围无效")
    if scope == "user" and settings["service_sudo"]:
        raise ValueError("用户服务不支持 service_sudo")
    name = settings["service_name"] or ("org.blockpilot.minecraft" if manager == "launchd" else "blockpilot-minecraft.service")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", name) or (
            manager == "systemd" and not name.endswith(".service")):
        raise ValueError("服务名称无效")
    settings["service_name"] = name
    if settings["public_address"]:
        host_port(settings["public_address"])
    if settings["tailscale_hostname"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", settings["tailscale_hostname"]):
        raise ValueError("Tailscale 主机名无效")
    smtp = ("smtp_recipient", "smtp_host", "smtp_username")
    if any(settings[key] for key in (*smtp, "smtp_sender")) and not all(settings[key] for key in smtp):
        raise ValueError("邮件通知需要填写收件地址、SMTP 主机和用户名")
    for key in ("state_dir", "server_root", *sorted(PATHS - {"state_dir", "server_root"})):
        value = settings[key]
        if value is None and key in OPTIONAL_PATHS:
            continue
        if value is None:
            value = settings["server_root"] / {
                "default_instance_path": "server", "instances_dir": "instances",
                "backups_dir": "backups", "runtimes_dir": "runtimes",
            }[key]
        settings[key] = (source.parent / Path(value).expanduser()).resolve()
    server = settings["default_instance_path"]
    private_dirs = [settings[key] for key in ("state_dir", "instances_dir", "backups_dir", "runtimes_dir")]
    dirs = [server, *private_dirs]
    for index, left in enumerate(dirs):
        for right in dirs[index + 1:]:
            if left == right or left in right.parents or right in left.parents:
                raise ValueError("默认实例、实例基目录、运行时、备份与面板状态目录必须互不重叠")
    return settings
