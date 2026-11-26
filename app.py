import argparse
import contextlib
import fcntl
import html
import ipaddress
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from agents import Chats, Pi, PROVIDERS, SUBSCRIPTION_PROVIDERS, ToolBridge
from cloud_access import CloudAccess
from login_alerts import LoginAlerts
from config import BASE, load_config
from backups import Backups
from instances import Instances
from players import Players
from minecraft import Minecraft, PanelError, bounded_int
from monitor import Monitor

STATIC = {
    "/": ("index.html", "text/html"),
    "/panel.css": ("panel.css", "text/css"),
    "/panel.js": ("panel.js", "text/javascript"),
    "/monitor.js": ("monitor.js", "text/javascript"),
    "/servers.js": ("servers.js", "text/javascript"),
    "/manage.js": ("manage.js", "text/javascript"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/cloud-access.css": ("cloud-access.css", "text/css"),
    "/cloud-access.js": ("cloud-access.js", "text/javascript"),
}
ID = re.compile(r"^[0-9a-f]{32}$")


def tailnet_identity(binary):
    try:
        output = subprocess.check_output([str(binary), "status", "--json"], stderr=subprocess.DEVNULL, timeout=3)
        status = json.loads(output)
        node = status.get("Self") or {}
        login = status.get("User", {}).get(str(node.get("UserID")), {}).get("LoginName", "")
        return node.get("DNSName", "").rstrip(".").lower(), login
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return "", ""


class Panel(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, port, mc, chats, owner, hostname, cloud=None, gateway=False, alerts=None):
        self.mc = mc
        self.chats = chats
        self.owner = owner
        self.hostname = hostname
        self.cloud = cloud
        self.gateway = gateway
        self.alerts = alerts
        self.requests = threading.BoundedSemaphore(32)
        self.address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
        super().__init__((address, port), Handler)

    def process_request(self, request, client_address):
        if not self.requests.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.requests.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.requests.release()

    def session(self, request):
        host = request.single_header("Host").lower()
        port = self.server_port
        forwarded_host = request.single_header("X-Forwarded-Host").lower()
        proxy_headers = ("X-Forwarded-Host", "X-Forwarded-For", "X-Forwarded-Proto", "Tailscale-User-Login")
        https_hosts = (self.hostname, self.hostname + ":443")
        short_hostname = self.hostname.split(".", 1)[0]
        http_hosts = tuple(f"{name}:{self.mc.config['tailscale_http_port']}" for name in (self.hostname, short_hostname))
        is_proxy = bool(self.hostname and host in (*https_hosts, *http_hosts)) or any(
            key in request.headers for key in proxy_headers)
        if is_proxy:
            identity = request.single_header("Tailscale-User-Login")
            origin_host = forwarded_host or host
            if (not self.hostname or origin_host not in (*https_hosts, *http_hosts)
                    or not self.owner or self.owner != identity):
                raise PanelError("仅允许此设备的 Tailscale 管理账号访问", 403)
            if origin_host in http_hosts:
                return identity, "http://" + origin_host
            return identity, "https://" + origin_host.removesuffix(":443")
        address = self.server_address[0]
        if ":" in address:
            address = f"[{address}]"
        local_hosts = {f"{address}:{port}", f"localhost:{port}"}
        if port == 80:
            local_hosts.update((address, "localhost"))
        if host in local_hosts:
            return "本机管理员", "http://" + host
        raise PanelError("请使用面板的本机或 Tailscale 地址", 403)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def log_message(self, fmt, *args):
        if getattr(self, "command", None) == "POST" or (len(args) > 1 and str(args[1]).startswith("5")):
            self.log_error_status(args[1] if len(args) > 1 else "-")

    def log_error_status(self, status):
        if str(status).isdigit():
            sys.stderr.write(f"Panel HTTP {self.command} {status}\n")

    def single_header(self, name):
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise PanelError("请求头重复", 400)
        return values[0] if values else ""

    def content_length(self):
        value = self.single_header("Content-Length")
        if self.headers.get("Transfer-Encoding") is not None or not re.fullmatch(r"[0-9]{1,12}", value):
            raise PanelError("请求体长度无效", 411)
        return int(value)

    def send(self, value, status=200, mime="application/json", headers=()):
        if mime == "application/json":
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(value)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'self'")
        for name, header_value in headers:
            self.send_header(name, header_value)
        self.end_headers()
        self.wfile.write(value)

    def body(self):
        if self.headers.get_content_type() != "application/json":
            raise PanelError("请使用 JSON 请求", 415)
        try:
            size = self.content_length()
            if not 1 <= size <= 65536:
                raise PanelError("请求体大小无效", 413)
            payload = bytearray()
            deadline = time.monotonic() + 15
            while len(payload) < size:
                chunk = self.rfile.read1(size - len(payload))
                if not chunk or time.monotonic() > deadline:
                    raise PanelError("请求体中断或超时", 408)
                payload += chunk
            data = json.loads(payload.decode("utf-8"), parse_constant=reject_constant)
            # Reject unpaired surrogates before they reach SQLite or the filesystem.
            json.dumps(data, ensure_ascii=False).encode("utf-8")
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, RecursionError) as exc:
            raise PanelError("无效的 JSON 请求") from exc

    def handle_request(self):
        try:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                raise PanelError("仅允许来自本机的连接", 403)
            if not self.path.startswith("/") or self.path.startswith("//"):
                raise PanelError("请求路径无效")
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.fragment:
                raise PanelError("请求路径无效")
            self.single_header("Host")
            self.single_header("Cookie")
            source = None
            if self.server.gateway:
                for name in ("X-MC-Panel-Gateway", "X-MC-Panel-Client", "X-Forwarded-Proto"):
                    self.single_header(name)
                source = self.server.cloud.source(self.headers)
                actor, origin = "公网管理员", self.server.cloud.origin
            else:
                actor, origin = self.server.session(self)
            if self.command == "POST":
                if self.single_header("Origin") != origin:
                    raise PanelError("请求来源与面板地址不一致", 403)
            if source is not None and self.cloud_request(url.path, source):
                return
            if url.path in ("/cloud-mail", "/api/cloud-mail"):
                if actor != "本机管理员" or not self.server.alerts:
                    raise PanelError("登录通知只能在服务器主机设置", 403)
                if url.path == "/cloud-mail" and self.command == "GET":
                    self.access_page(mode="mail")
                    return
                if url.path == "/api/cloud-mail" and self.command == "POST":
                    self.server.alerts.configure(self.body().get("code"))
                    self.send({"saved": True})
                    return
                raise PanelError("请求方法不正确", 405)
            if url.path in ("/cloud-password", "/api/cloud-password"):
                if actor != "本机管理员" or not self.server.cloud:
                    raise PanelError("公网访问密码只能在服务器主机设置", 403)
                if url.path == "/cloud-password" and self.command == "GET":
                    self.access_page(mode="setup")
                    return
                if url.path == "/api/cloud-password" and self.command == "POST":
                    self.server.cloud.set_password(self.body().get("password"))
                    self.send({"saved": True})
                    return
                raise PanelError("请求方法不正确", 405)
            if self.command == "POST" and url.path == "/api/files/upload":
                query = parse_qs(url.query, max_num_fields=24)
                length = self.content_length()
                self.send(self.server.mc.upload(query.get("path", [""])[0], self.rfile, length,
                                                query.get("overwrite", [""])[0] == "1", actor))
                return
            if self.command == "POST":
                self.send(self.post(url.path, self.body(), actor))
                return
            if url.path == "/api/files/download":
                self.download(parse_qs(url.query, max_num_fields=24).get("path", [""])[0])
                return
            if url.path in STATIC:
                filename, mime = STATIC[url.path]
                content = (BASE / "static" / filename).read_bytes()
                if url.path == "/":
                    title = html.escape(self.server.mc.config["panel_name"]).encode("utf-8")
                    content = re.sub(br"<title>[^<]*</title>", lambda _: b"<title>" + title + b"</title>",
                                     content, count=1, flags=re.IGNORECASE)
                self.send(content, mime=mime)
                return
            self.send(self.get(url.path, parse_qs(url.query, max_num_fields=24)))
        except PanelError as exc:
            self.send({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            self.send({"error": "文件或目录不存在，或类型不匹配"}, 404)
        except (ValueError, UnicodeError):
            self.send({"error": "请求参数无效"}, 400)
        except Exception as exc:
            print(f"Panel request failed: {type(exc).__name__}", file=sys.stderr)
            self.send({"error": "本机面板暂时无法完成此请求"}, 500)

    def download(self, name):
        with self.server.mc.open_binary(name) as source:
            size = os.fstat(source.fileno()).st_size
            filename = quote(name.rsplit("/", 1)[-1])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{filename}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            deadline = time.monotonic() + 300
            while size and time.monotonic() < deadline:
                chunk = source.read(min(size, 1 << 20))
                if not chunk:
                    break
                self.wfile.write(chunk)
                size -= len(chunk)

    def access_page(self, mode="login", headers=()):
        template = (BASE / "static" / "cloud-access.html").read_text()
        if mode == "mail":
            title, field, action, endpoint = "设置登录邮件通知", "SMTP 密码或授权码", "验证并保存", "/api/cloud-mail"
            configured = self.server.alerts.path.is_file()
            status = "已配置，可在此更新。" if configured else "填写发件邮箱的 SMTP 授权码以启用发送。"
            instructions = f"收件邮箱为 {self.server.alerts.recipient}。{status}"
        elif mode == "setup":
            title, field, action, endpoint = "设置公网访问密码", "面板密码", "保存密码", "/api/cloud-password"
            instructions = "保存密码后，已有公网会话会退出。"
        else:
            title, field, action, endpoint = f"登录 {self.server.mc.config['panel_name']}", "面板密码", "登录", "/api/cloud-login"
            instructions = "输入在服务器主机设置的公网访问密码。"
        replacements = {
            "__MODE__": mode,
            "__TITLE__": title,
            "__INSTRUCTIONS__": instructions,
            "__LABEL__": field,
            "__AUTOCOMPLETE__": "current-password" if mode == "login" else "new-password",
            "__ACTION__": action,
            "__ENDPOINT__": endpoint,
            "__CONFIRM__": '<label for="confirmation">再次输入密码</label>'
            '<input id="confirmation" type="password" autocomplete="new-password" maxlength="256" required>'
            if mode == "setup" else "",
        }
        for key, text in replacements.items():
            template = template.replace(key, text if key == "__CONFIRM__" else html.escape(text))
        self.send(template.encode(), mime="text/html", headers=headers)

    def cloud_request(self, path, source):
        cloud = self.server.cloud
        alerts = self.server.alerts
        if self.command == "GET" and path in ("/cloud-access.css", "/cloud-access.js", "/favicon.svg"):
            return False
        if self.command == "GET" and path == "/login":
            headers = []
            if alerts and not alerts.device_token(self.headers):
                headers.append(("Set-Cookie", alerts.device_cookie()))
            self.access_page(headers=headers)
            return True
        if self.command == "POST" and path == "/api/cloud-login":
            cookie = cloud.login(source, self.body().get("password"))
            cookies = [("Set-Cookie", cookie)]
            if alerts:
                try:
                    cookies.append(("Set-Cookie", alerts.record_login(source, self.headers)))
                except Exception as exc:
                    print(f"Login alert recording failed: {type(exc).__name__}", file=sys.stderr)
            cloud.revoke(self.headers)
            self.send({"signedIn": True}, headers=cookies)
            return True
        if not cloud.signed_in(self.headers):
            if self.command == "GET" and path == "/":
                self.send(b"", status=303, mime="text/plain", headers=[("Location", "/login")])
                return True
            raise PanelError("请先登录面板", 401)
        if self.command == "POST" and path == "/api/cloud-logout":
            cloud.revoke(self.headers)
            self.send({"signedOut": True}, headers=[("Set-Cookie", cloud.cookie(max_age=0))])
            return True
        return False

    def get(self, path, query):
        mc, chats = self.server.mc, self.server.chats
        monitor = mc.monitor
        if path == "/api/status":
            return {"metrics": monitor.metrics_view(), "diagnosis": monitor.diagnosis}
        if path == "/api/live":
            return monitor.live()
        if path == "/api/history":
            return monitor.history(bounded_int(query.get("range", [""])[0], 600, 7 * 86400))
        if path == "/api/events":
            minutes = bounded_int(query.get("minutes", [""])[0], 1440, 43200)
            kind = query.get("kind", [""])[0] or None
            return {"events": monitor.query_events(time.time() - minutes * 60, kind=kind, limit=400)}
        if path == "/api/stacks":
            job = {key: value for key, value in monitor.stack_job.items() if key != "result"}
            return {"job": job, "result": monitor.stack_job.get("result"), "history": monitor.stack_history()}
        if path.startswith("/api/stacks/") and ID.fullmatch(path.rsplit("/", 1)[-1]):
            return monitor.stack_result(path.rsplit("/", 1)[-1])
        if path == "/api/players":
            return mc.players.view()
        if path == "/api/backups":
            return mc.snapshots.view(query.get("instance", [""])[0] or None)
        if path == "/api/files":
            return mc.list_dir(query.get("path", [""])[0])
        if path == "/api/files/read":
            offset = query.get("offset", ["0"])[0]
            return mc.read_file(query.get("path", [""])[0], int(offset) if re.fullmatch(r"[0-9]{1,12}", offset) else 0)
        instances = mc.instances
        if path == "/api/instances":
            return instances.view()
        if path == "/api/instances/catalog":
            return {"versions": instances.catalog(query.get("type", [""])[0])}
        if path == "/api/instances/requirements":
            return instances.requirements(query.get("version", [""])[0])
        if path == "/api/instances/importable":
            return {"folders": instances.importable(), "javas": sorted(instances.installed_javas())}
        if path == "/api/access":
            return {"cloud": self.server.gateway}
        if path == "/api/logs":
            lines = mc.read_logs(bounded_int(query.get("lines", [""])[0], 160, 600))
            return {"lines": lines, "monitor": monitor.flag_lines(lines)}
        if path == "/api/chats":
            return {"chats": chats.list()}
        if path == "/api/deletions":
            return {"deletions": mc.pending_deletions()}
        if path == "/api/models":
            return chats.models()
        if path.startswith("/api/chat/") and ID.fullmatch(path.rsplit("/", 1)[-1]):
            result = chats.history(path.rsplit("/", 1)[-1])
            result["tui"] = shlex.join(["mc-panel-pi", result["id"]])
            return result
        if path.startswith("/api/turn/") and ID.fullmatch(path.rsplit("/", 1)[-1]):
            return chats.poll(path.rsplit("/", 1)[-1])
        raise PanelError("页面不存在", 404)

    def post(self, path, data, actor):
        mc, chats = self.server.mc, self.server.chats
        if path == "/api/console":
            return mc.submit_console(data.get("command"), actor)
        if path == "/api/turn":
            return chats.start(data)
        if path == "/api/lifecycle":
            return mc.lifecycle(data.get("action"), actor)
        if path == "/api/players/action":
            return mc.players.action(data.get("action"), data.get("name"), data.get("reason"), actor)
        if path == "/api/backups/create":
            job, _ = mc.snapshots.create(data.get("instance"), data.get("note"), actor)
            return job
        if path == "/api/backups/restore":
            job, _ = mc.snapshots.restore(data.get("instance"), data.get("backup"), actor, bounded_int(data.get("notify"), 10, 60))
            return job
        if path == "/api/backups/delete":
            return mc.snapshots.delete(data.get("instance"), data.get("backup"), actor)
        if path == "/api/backups/schedule":
            return mc.snapshots.set_schedule(data.get("instance"), data.get("interval"), data.get("keep"), actor)
        if path == "/api/files/write":
            return mc.write_config(data.get("path"), data.get("text"), actor)
        if path == "/api/files/toggle":
            return mc.toggle_disabled(data.get("path"), actor)
        if path == "/api/files/delete":
            return mc.trash_path(data.get("path"), actor)
        if path == "/api/instances/install":
            return mc.instances.install(data, actor)
        if path == "/api/instances/import":
            return mc.instances.import_folder(data, actor)
        if path == "/api/instances/switch":
            return mc.instances.switch(data.get("id"), actor, data.get("notify", 10))
        if path == "/api/instances/update":
            return mc.instances.update(data, actor)
        if path == "/api/instances/delete":
            return mc.instances.delete(data, actor)
        if path == "/api/diagnose/stacks":
            job, _ = mc.monitor.start_stacks(bounded_int(data.get("seconds"), 10, 30), actor)
            return {key: value for key, value in job.items() if key != "result"}
        if path == "/api/diagnose/spark":
            if data.get("mode") not in ("normal", "spikes"):
                raise PanelError("Spark 分析模式无效")
            return mc.monitor.start_spark(data["mode"], actor)
        if path == "/api/entities":
            dimension, filter_ = data.get("dimension", ""), data.get("filter", "")
            if not isinstance(dimension, str) or not isinstance(filter_, str):
                raise PanelError("实体查询参数无效")
            return mc.monitor.entity_counts(dimension, filter_)
        if path == "/api/deletions/review":
            if not isinstance(data.get("id"), str) or not ID.fullmatch(data["id"]) or type(data.get("allow")) is not bool:
                raise PanelError("删除确认参数无效")
            return mc.review_deletion(data["id"], data["allow"], actor)
        raise PanelError("页面不存在", 404)


def reject_constant(_):
    raise ValueError("JSON 常量无效")


@contextlib.contextmanager
def state_lock(state):
    fd = os.open(state / "panel.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PanelError("此状态目录已有面板进程", 409) from exc
        yield


def serve(config, state, pi):
    with state_lock(state):
        serve_locked(config, state, pi)


def serve_locked(config, state, pi):
    mc = Minecraft(config["default_instance_path"], state, config)
    instances = Instances(mc, config["default_instance_path"])
    monitor = Monitor(mc, state)
    active = instances.active()
    monitor.instance = {key: active.get(key) for key in ("id", "name", "type", "mc")}
    monitor.caps = instances.capabilities(active)
    instances.monitor = monitor
    Backups(mc, instances)
    Players(mc)
    hostname, owner = "", ""
    if config["tailscale_enabled"]:
        binary = config["tailscale_binary"] or shutil.which("tailscale") or "/usr/local/bin/tailscale"
        if not config["tailscale_hostname"] or not config["tailscale_owner"]:
            hostname, owner = tailnet_identity(binary)
        hostname = (config["tailscale_hostname"] or hostname).lower()
        owner = config["tailscale_owner"] or owner
        if not hostname or not owner:
            raise PanelError("找不到 Tailscale 本机主机名或拥有者")
    chats = Chats(mc, pi)
    cloud = CloudAccess(state) if config["cloud_enabled"] else None
    alerts = (LoginAlerts(state, mc.database, cloud.origin, config)
              if cloud and config["smtp_recipient"] else None)
    with contextlib.ExitStack() as services:
        address = config["listen_address"]
        panel = services.enter_context(Panel(address, config["listen_port"], mc, chats, owner, hostname,
                                             cloud, alerts=alerts))
        gateway = services.enter_context(Panel("127.0.0.1", config["cloud_port"], mc, chats, "", "", cloud,
                                               gateway=True, alerts=alerts)) if cloud else None
        bridge = None
        if pi.binary:
            mcp_address = state / "tools.sock"
            if len(os.fsencode(mcp_address)) >= 100:
                raise PanelError("配置的状态目录太长，无法创建 Pi 本地套接字")
            try:
                if not stat.S_ISSOCK(mcp_address.lstat().st_mode):
                    raise PanelError("Pi 套接字路径已被非套接字文件占用")
                mcp_address.unlink()
            except FileNotFoundError:
                pass
            bridge = services.enter_context(ToolBridge(mcp_address, mc))
            services.callback(mcp_address.unlink, missing_ok=True)
            pi.configure(mcp_address)
            threading.Thread(target=bridge.serve_forever, daemon=True).start()
        monitor.start()
        if alerts:
            threading.Thread(target=alerts.run, daemon=True).start()
        if gateway:
            threading.Thread(target=gateway.serve_forever, daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=panel.shutdown, daemon=True).start())
        host = f"[{address}]" if ":" in address else address
        print(f"{config['panel_name']} ready on http://{host}:{config['listen_port']}", flush=True)
        try:
            panel.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            mc.shutdown.set()
            pi.close()
            if gateway:
                gateway.shutdown()
            if alerts:
                alerts.close()
            if bridge:
                bridge.shutdown()
            if mc.lifecycle_lock.acquire(timeout=30):
                mc.lifecycle_lock.release()


def install_service(args, state):
    if sys.platform != "darwin":
        raise PanelError("Linux 请使用 deploy/ 下的 systemd 模板")
    label = "org.blockpilot.panel"
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(exist_ok=True)
    path = agents / f"{label}.plist"
    domain = f"gui/{os.getuid()}"
    process = subprocess.run(["/bin/launchctl", "print", f"{domain}/{label}"],
                             capture_output=True, timeout=5)
    if process.returncode == 0:
        raise SystemExit("面板 LaunchAgent 已在运行。")
    arguments = []
    for option, value in (("--config", args.config or os.environ.get("BLOCKPILOT_CONFIG")),
                          ("--state", args.state), ("--root", args.root), ("--pi", args.pi)):
        if value is not None:
            arguments.extend((option, str(Path(value).resolve())))
    for option, value in (("--port", args.port), ("--listen", args.listen)):
        if value is not None:
            arguments.extend((option, str(value)))
    config = {
        "Label": label,
        "ProgramArguments": [sys.executable, str(BASE / "app.py"), "serve",
                             *arguments],
        "WorkingDirectory": str(BASE),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(state / "panel.log"),
        "StandardErrorPath": str(state / "panel.log"),
    }
    if path.exists():
        if plistlib.loads(path.read_bytes()) != config:
            raise SystemExit("发现内容不同的同名 LaunchAgent，保留原文件。")
    else:
        with path.open("xb") as file:
            plistlib.dump(config, file)
    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True, timeout=15)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("serve", "install", "login", "tui"), nargs="?", default="serve")
    parser.add_argument("target", nargs="?")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--root", type=Path, help="默认实例，未配置的实例目录使用其父目录")
    parser.add_argument("--port", type=int)
    parser.add_argument("--listen")
    parser.add_argument("--pi", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    overrides = {}
    for key, value in (("state_dir", args.state), ("listen_port", args.port),
                       ("listen_address", args.listen), ("pi_path", args.pi)):
        if value is not None:
            overrides[key] = str(value.resolve()) if isinstance(value, Path) else value
    if args.root is not None:
        overrides["default_instance_path"] = str(args.root.resolve())
        overrides["server_root"] = str(args.root.resolve().parent)
    config = load_config(args.config, overrides)
    state = config["state_dir"]
    state.mkdir(exist_ok=True, parents=True, mode=0o700)
    mode = state.stat()
    if mode.st_uid != os.geteuid() or stat.S_IMODE(mode.st_mode) != 0o700:
        raise PanelError("面板状态目录必须由面板账号持有，权限为 700")
    binary = config["pi_path"]
    if binary and (not binary.is_file() or not os.access(binary, os.X_OK)):
        raise PanelError("配置的 Pi 运行时不可执行")
    if not binary and args.action in ("login", "tui"):
        raise PanelError("请先配置 Pi 运行时")
    pi = Pi(binary, state)
    if args.action == "install":
        install_service(args, state)
    elif args.action == "login":
        if args.target not in PROVIDERS:
            raise SystemExit("未知的模型后端。")
        pi.home.mkdir(exist_ok=True, mode=0o700)
        flags = [] if args.target in SUBSCRIPTION_PROVIDERS else ["--api-key"]
        raise SystemExit(subprocess.call([pi.binary, "auth", "login", args.target, *flags],
                                         env=pi.env(interactive=True)))
    elif args.action == "tui":
        if not args.target or not ID.fullmatch(args.target):
            raise SystemExit("从网页选择一个会话，然后复制该会话的 Pi TUI 命令。")
        if not (state / "tools.sock").exists():
            raise SystemExit("请先启动 Minecraft 面板。")
        chat = Chats(Minecraft(config["default_instance_path"], state, config), pi).get(args.target)
        model = f"{chat['provider']}/{chat['model']}"
        if not any(item["provider"] == chat["provider"] and item["id"] == chat["model"]
                   for item in pi.models()):
            raise SystemExit("当前会话的模型账号需要重新登录。")
        with pi.session_lock(args.target):
            raise SystemExit(subprocess.call(pi.flags() + ["--session-id", args.target,
                "--model", model, "--models", model, "--thinking", chat["effort"]],
                cwd=pi.worker, env=pi.env(interactive=True)))
    else:
        serve(config, state, pi)


if __name__ == "__main__":
    try:
        main()
    except PanelError as exc:
        raise SystemExit(str(exc)) from exc
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"BlockPilot 初始化失败（{type(exc).__name__}）") from exc
