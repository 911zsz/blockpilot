import contextlib
import hashlib
import re
import secrets
import smtplib
import sqlite3
import ssl
import sys
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from http.cookies import CookieError, SimpleCookie

from cloud_access import write_private_json
from minecraft import PanelError
from security import read_private_json

DEVICE_COOKIE = "__Host-mc_device"
DEVICE_AGE = 400 * 24 * 60 * 60


class LoginAlerts:
    def __init__(self, state, database, origin, config):
        self.path = state / "cloud-mail.json"
        self.database = database
        self.origin = origin
        self.panel_name = config["panel_name"]
        self.recipient = config["smtp_recipient"]
        self.username = config["smtp_username"]
        self.sender = config["smtp_sender"] or self.username
        self.host, self.port = config["smtp_host"], config["smtp_port"]
        self.wake = threading.Event()
        self.stopped = threading.Event()
        with self.database() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cloud_login_alerts (
                    device TEXT PRIMARY KEY, ip TEXT, logged_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS cloud_login_alerts_pending
                    ON cloud_login_alerts(logged_at) WHERE ip IS NOT NULL;
            """)

    def configure(self, code):
        if (not isinstance(code, str) or not 1 <= len(code) <= 512 or not code.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in code)):
            raise PanelError("请输入有效的 SMTP 密码或授权码")
        try:
            with self.smtp() as smtp:
                smtp.login(self.username, code)
        except smtplib.SMTPAuthenticationError as exc:
            raise PanelError("SMTP 服务器拒绝认证，请检查用户名和密码", 400) from exc
        except (OSError, UnicodeError) as exc:
            raise PanelError("暂时无法连接或认证 SMTP 服务器", 502) from exc
        write_private_json(self.path, {"code": code})
        self.wake.set()

    def device_token(self, headers):
        try:
            cookie = SimpleCookie(headers.get("Cookie", "")).get(DEVICE_COOKIE)
        except CookieError:
            return None
        if cookie and re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie.value):
            return cookie.value
        return None

    def device_cookie(self, token=None):
        token = token or secrets.token_urlsafe(32)
        return f"{DEVICE_COOKIE}={token}; Max-Age={DEVICE_AGE}; Path=/; Secure; HttpOnly; SameSite=Lax"

    def record_login(self, source, headers):
        token = self.device_token(headers) or secrets.token_urlsafe(32)
        device = hashlib.sha256(token.encode()).hexdigest()
        with self.database() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO cloud_login_alerts(device, ip, logged_at) VALUES (?, ?, ?)",
                (device, source, int(time.time())),
            ).rowcount
            if inserted:
                db.execute("DELETE FROM cloud_login_alerts WHERE logged_at < ?", (int(time.time()) - DEVICE_AGE,))
                db.execute("DELETE FROM cloud_login_alerts WHERE device IN "
                           "(SELECT device FROM cloud_login_alerts ORDER BY logged_at DESC LIMIT -1 OFFSET 4096)")
        if inserted:
            self.wake.set()
        return self.device_cookie(token)

    def smtp(self):
        return smtplib.SMTP_SSL(self.host, self.port, timeout=8, context=ssl.create_default_context())

    def message(self, alert):
        logged_at = datetime.fromtimestamp(alert["logged_at"]).astimezone().isoformat(timespec="seconds")
        message = EmailMessage()
        message["Subject"] = f"{self.panel_name} · 新设备首次登录"
        message["From"] = self.sender
        message["To"] = self.recipient
        message.set_content(
            f"{self.panel_name} 有一个新浏览器成功登录。\n\n"
            f"面板地址  {self.origin}\n"
            f"登录时间  {logged_at}\n"
            f"登录 IP  {alert['ip']}\n\n"
            "如果这次登录未经授权，请关闭公网入口并在服务器主机上更新面板密码。"
        )
        return message

    def deliver(self):
        try:
            code = read_private_json(self.path)["code"]
        except FileNotFoundError:
            return False
        with self.database() as db:
            alert = db.execute("""
                SELECT device, ip, logged_at FROM cloud_login_alerts
                WHERE ip IS NOT NULL ORDER BY logged_at LIMIT 1
            """).fetchone()
        if alert is None:
            return False
        message = self.message(alert)
        with contextlib.closing(self.smtp()) as smtp:
            smtp.login(self.username, code)
            smtp.send_message(message)
        with self.database() as db:
            db.execute("UPDATE cloud_login_alerts SET ip = NULL WHERE device = ?", (alert["device"],))
        return True

    def run(self):
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                if self.deliver():
                    continue
            except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
                print(f"Cloud login alert delivery will retry: {type(exc).__name__}", file=sys.stderr, flush=True)
                self.stopped.wait(60)
            else:
                self.wake.wait(60)

    def close(self):
        self.stopped.set()
        self.wake.set()
