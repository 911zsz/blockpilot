import contextlib
import json
import re

from minecraft import Minecraft, PanelError

NAME = re.compile(r"[A-Za-z0-9_]{1,16}")
EVENT = re.compile(r"^([A-Za-z0-9_]{1,16}) (加入|离开)游戏$")
ACTIONS = {
    "whitelist-add": "whitelist add {name}", "whitelist-remove": "whitelist remove {name}",
    "op": "op {name}", "deop": "deop {name}", "kick": "kick {name} {reason}", "ban": "ban {name} {reason}",
    "pardon": "pardon {name}",
}
GLOBAL_ACTIONS = {"whitelist-on": "whitelist on", "whitelist-off": "whitelist off", "whitelist-reload": "whitelist reload"}


class Players:
    def __init__(self, mc):
        self.mc = mc
        mc.players = self

    def read(self, name):
        with contextlib.suppress(OSError, ValueError, PanelError):
            with self.mc.open_binary(name) as source:
                data = json.loads(source.read(4 << 20))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict) and (
                    name == "banned-ips.json" or isinstance(item.get("name"), str) and NAME.fullmatch(item["name"]))]
        return []

    def last_seen(self):
        seen = {}
        with self.mc.database() as db:
            rows = db.execute("SELECT title, MAX(t) AS t FROM events WHERE kind='player' GROUP BY title").fetchall()
        for row in rows:
            match = EVENT.match(row["title"] or "")
            if match:
                key = match[1].lower()
                seen[key] = max(seen.get(key, 0), row["t"])
        return seen

    def view(self):
        whitelist = {item.get("name", "").lower(): item for item in self.read("whitelist.json")}
        ops = {item.get("name", "").lower(): item for item in self.read("ops.json")}
        bans = {item.get("name", "").lower(): item for item in self.read("banned-players.json")}
        cache = {item.get("name", "").lower(): item for item in self.read("usercache.json")}
        monitor = self.mc.monitor
        if monitor:
            with monitor.lock:
                online = {name.lower(): (name, dict(info)) for name, info in monitor.players.items()}
        else:
            online = {}
        seen = self.last_seen()
        names = {}
        for source in (cache, whitelist, ops, bans):
            for key, item in source.items():
                name = item.get("name") or ""
                if NAME.fullmatch(name) and not (source is cache and name.startswith("MHF_")):
                    names.setdefault(key, name)
        for key, (name, _) in online.items():
            names[key] = name
        rows = []
        for key, name in names.items():
            info = online.get(key, (None, {}))[1]
            rows.append({
                "name": name, "uuid": (cache.get(key) or whitelist.get(key) or ops.get(key) or {}).get("uuid"),
                "online": key in online, "since": info.get("since"), "ping": info.get("ping"),
                "whitelisted": key in whitelist, "op": (ops.get(key) or {}).get("level"),
                "banned": key in bans, "banReason": (bans.get(key) or {}).get("reason"),
                "lastSeen": seen.get(key),
            })
        rows.sort(key=lambda row: (not row["online"], -(row["lastSeen"] or 0), row["name"].lower()))
        properties = self.mc.properties()
        return {"players": rows, "whitelist": properties.get("white-list") == "true",
                "onlineMode": properties.get("online-mode") == "true", "maxPlayers": properties.get("max-players"),
                "running": bool(self.mc.metrics.get("ready")), "ipBans": self.read("banned-ips.json")}

    def action(self, action, name, reason, actor):
        if not self.mc.metrics.get("ready"):
            raise PanelError("服务器运行时才能修改玩家权限", 409)
        if not isinstance(action, str):
            raise PanelError("未知的玩家操作")
        if action in GLOBAL_ACTIONS:
            command = GLOBAL_ACTIONS[action]
        elif action in ACTIONS:
            if not isinstance(name, str) or not NAME.fullmatch(name):
                raise PanelError("玩家名只能包含字母、数字和下划线，最长 16 个字符")
            if reason is not None and not isinstance(reason, str):
                raise PanelError("玩家操作原因必须为文本")
            if reason and reason.strip():
                # Validate the original text without interpreting a leading slash in the reason.
                Minecraft.clean_command("reason " + reason)
            reason = reason.strip()[:100] if reason else ""
            command = ACTIONS[action].format(name=name, reason=reason or "由管理员操作").strip()
        else:
            raise PanelError("未知的玩家操作")
        result = self.mc.monitor.console(command, actor)
        return {"command": command, "output": result.get("output"), "via": result.get("via", "console")}
