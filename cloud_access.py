import hashlib
import hmac
import ipaddress
import json
import math
import os
import secrets
import tempfile
import threading
import time
import re
from collections import OrderedDict, deque
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from minecraft import PanelError
from security import read_private_json

COOKIE = "__Host-mc_panel"
SESSION_SECONDS = 12 * 60 * 60
LOGIN_FAILURE_LIMIT = 3
LOGIN_WINDOW_SECONDS = 5 * 60
SALT_BYTES = 16
PBKDF2_ITERATIONS = 600_000


def write_private_json(path, value):
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(value, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def password_record(data):
    try:
        salt = bytes.fromhex(data["salt"])
        verifier = bytes.fromhex(data["verifier"])
        if data.get("kdf") == "pbkdf2-sha256" and len(salt) == SALT_BYTES and len(verifier) == 32:
            return salt, verifier
    except (TypeError, ValueError, KeyError):
        pass
    raise ValueError("Invalid cloud panel password record.")


class CloudAccess:
    def __init__(self, state):
        settings = read_private_json(state / "cloud-gateway.json")
        origin = urlsplit(settings["origin"])
        proof = settings["proof"]
        if (origin.scheme != "https" or not origin.hostname or origin.netloc not in
                (origin.hostname, f"{origin.hostname}:443") or origin.path or origin.query or
                origin.fragment or not isinstance(proof, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", proof)):
            raise ValueError("Invalid cloud panel gateway configuration.")
        self.host = origin.hostname.lower()
        self.origin = f"https://{self.host}"
        self.proof = proof
        self.path = state / "cloud-password.json"
        try:
            self.password = password_record(read_private_json(self.path))
        except FileNotFoundError:
            self.password = None
        self.lock = threading.Lock()
        self.workers = threading.BoundedSemaphore(2)
        self.failures = OrderedDict()
        self.sessions = OrderedDict()

    def source(self, headers):
        proof = headers.get("X-MC-Panel-Gateway", "")
        host = headers.get("Host", "").lower()
        if (host not in (self.host, f"{self.host}:443") or
                headers.get("X-Forwarded-Proto") != "https" or
                not hmac.compare_digest(proof.encode(), self.proof.encode())):
            raise PanelError("此入口仅接受已配置的 HTTPS 网关的请求", 403)
        try:
            return ipaddress.ip_address(headers.get("X-MC-Panel-Client", "")).compressed
        except ValueError as exc:
            raise PanelError("无法确认公网请求来源", 403) from exc

    def hash_password(self, password, salt):
        return hashlib.pbkdf2_hmac("sha256", password, salt, PBKDF2_ITERATIONS)

    def set_password(self, value):
        if not isinstance(value, str) or not 12 <= len(value) <= 256 or not value.strip():
            raise PanelError("新密码需要 12 到 256 个字符")
        salt = secrets.token_bytes(SALT_BYTES)
        verifier = self.hash_password(value.encode(), salt)
        with self.lock:
            write_private_json(self.path, {"kdf": "pbkdf2-sha256", "salt": salt.hex(), "verifier": verifier.hex()})
            self.password = (salt, verifier)
            self.sessions.clear()
            self.failures.clear()

    def token_hash(self, headers):
        try:
            token = SimpleCookie(headers.get("Cookie", "")).get(COOKIE)
        except CookieError:
            return None
        if not token or not 32 <= len(token.value) <= 64:
            return None
        return hashlib.sha256(token.value.encode()).digest()

    def signed_in(self, headers):
        digest = self.token_hash(headers)
        if not digest:
            return False
        with self.lock:
            deadline = self.sessions.get(digest)
            if deadline and deadline > time.monotonic():
                return True
            self.sessions.pop(digest, None)
        return False

    def revoke(self, headers):
        with self.lock:
            self.sessions.pop(self.token_hash(headers), None)

    def cookie(self, token="", max_age=SESSION_SECONDS):
        return f"{COOKIE}={token}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Strict"

    def check_ip_lock(self, source, now):
        failures = self.failures.get(source, ())
        if len(failures) >= LOGIN_FAILURE_LIMIT:
            remaining = math.ceil(failures[-1] + LOGIN_WINDOW_SECONDS - now)
            if remaining > 0:
                raise PanelError(f"当前 IP 登录已锁定，请在 {remaining} 秒后重试", 429)

    def record_login_failure(self, source, now):
        cutoff = now - LOGIN_WINDOW_SECONDS
        while self.failures and next(iter(self.failures.values()))[-1] <= cutoff:
            self.failures.popitem(last=False)
        failures = self.failures.setdefault(source, deque())
        while failures and failures[0] <= cutoff:
            failures.popleft()
        failures.append(now)
        self.failures.move_to_end(source)
        if len(self.failures) > 4096:
            self.failures.popitem(last=False)
        self.check_ip_lock(source, now)

    def login(self, source, value):
        with self.lock:
            self.check_ip_lock(source, time.monotonic())
            password = self.password
        if not password:
            raise PanelError("请先在 服务器主机设置公网访问密码", 503)
        if not isinstance(value, str) or not 1 <= len(value) <= 256:
            raise PanelError("请输入有效密码")
        if not self.workers.acquire(blocking=False):
            raise PanelError("登录请求较多，请稍后再试", 429)
        try:
            correct = hmac.compare_digest(self.hash_password(value.encode(), password[0]), password[1])
            with self.lock:
                now = time.monotonic()
                self.check_ip_lock(source, now)
                if self.password is not password:
                    raise PanelError("密码已更改，请重新登录", 401)
                if not correct:
                    self.record_login_failure(source, now)
                    raise PanelError("密码错误", 401)
                self.failures.pop(source, None)
                while self.sessions and (next(iter(self.sessions.values())) <= now
                                         or len(self.sessions) >= 80):
                    self.sessions.popitem(last=False)
                token = secrets.token_urlsafe(32)
                self.sessions[hashlib.sha256(token.encode()).digest()] = now + SESSION_SECONDS
                return self.cookie(token)
        finally:
            self.workers.release()
