import contextlib
import dataclasses
import fcntl
import json
import os
import queue
import re
import select
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from minecraft import INSTRUCTIONS, PanelError, TOOLS

TOOL_BY_NAME = {tool["name"]: tool for tool in TOOLS}
RPC_MAX = 2 * 1024 * 1024
SUBSCRIPTION_PROVIDERS = {"openai", "openai-codex"}
PROVIDERS = {
    "openai": "GPT · ChatGPT 订阅",
    "openai-codex": "GPT · Codex 订阅",
    "deepseek": "DeepSeek API",
    "anthropic": "Anthropic API",
    "google": "Gemini API",
    "mistral": "Mistral API",
    "xai": "xAI API",
    "groq": "Groq API",
    "moonshot-cn": "Kimi API",
    "zai": "智谱 API",
}


def json_text(value):
    return json.dumps(value, ensure_ascii=False)


def tool_result(mc, name, arguments, actor):
    try:
        schema = TOOL_BY_NAME[name]["inputSchema"]
        properties = schema["properties"]
        if (not isinstance(arguments, dict) or not set(schema["required"]).issubset(arguments)
                or not arguments.keys() <= properties.keys()):
            raise PanelError("工具参数不符合要求")
        for key, value in arguments.items():
            kind = {"string": str, "integer": int, "boolean": bool}[properties[key]["type"]]
            if type(value) is not kind:
                raise PanelError("工具参数类型错误")
        return mc.use_tool(name, arguments, actor)
    except (PanelError, FileNotFoundError, NotADirectoryError, IsADirectoryError) as exc:
        return {"error": str(exc) if isinstance(exc, PanelError) else "MC 路径不存在或类型不匹配"}
    except (KeyError, OSError, subprocess.SubprocessError):
        return {"error": "MC 工具执行失败"}


class ToolBridge(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, address, mc):
        self.mc = mc
        super().__init__(str(address), ToolRequest)
        address.chmod(0o600)


class ToolRequest(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(110)
        try:
            line = self.rfile.readline(RPC_MAX + 1)
            if len(line) > RPC_MAX:
                self.wfile.write((json_text({"error": "MCP 工具请求超过 2 MiB"}) + "\n").encode())
                return
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("name"), str):
                raise ValueError("invalid request")
            result = tool_result(self.server.mc, request["name"], request.get("arguments"), "Pi")
        except (ValueError, KeyError, TypeError, RecursionError, OSError):
            result = {"error": "无效的 MCP 工具调用"}
        self.wfile.write((json_text(result) + "\n").encode())


def mcp_stdio(address):
    for line in sys.stdin:
        try:
            rpc = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rpc, dict) or "id" not in rpc:
            continue
        method = rpc.get("method")
        params = rpc.get("params")
        if not isinstance(params, dict):
            params = {}
        response = {"jsonrpc": "2.0", "id": rpc["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "blockpilot-operations", "version": "1.0.0"},
                "instructions": INSTRUCTIONS,
            }
        elif method == "tools/list":
            response["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.settimeout(115)
                    connection.connect(address)
                    connection.sendall((json_text(params) + "\n").encode())
                    with connection.makefile() as reader:
                        result = json.loads(reader.readline(RPC_MAX))
            except (OSError, ValueError):
                result = {"error": "Minecraft 面板暂时无法连接"}
            response["result"] = {"content": [{"type": "text", "text": json_text(result)}],
                                  "isError": "error" in result}
        elif method == "ping":
            response["result"] = {}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
        print(json_text(response), flush=True)


class PiRPC:
    def __init__(self, process):
        self.process = process
        self.pending = queue.Queue(maxsize=256)
        self.number = 0
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            while True:
                line = self.process.stdout.readline(RPC_MAX + 1)
                if not line or len(line) > RPC_MAX:
                    break
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        self.pending.put_nowait(event)
                except ValueError:
                    continue
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            with contextlib.suppress(queue.Full):
                self.pending.put_nowait(None)

    def events(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                event = self.pending.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if event is None:
                raise PanelError("Pi RPC 已退出，请检查运行时与模型配置", 502)
            yield event
        raise PanelError("Pi 回合等待超时", 504)

    def call(self, command, timeout=15, **fields):
        self.number += 1
        request = {"id": str(self.number), "type": command, **fields}
        deadline = time.monotonic() + timeout
        data = memoryview((json_text(request) + "\n").encode())
        try:
            fd = self.process.stdin.fileno()
            os.set_blocking(fd, False)
            while data:
                _, writable, _ = select.select([], [fd], [], max(0, deadline - time.monotonic()))
                if not writable or time.monotonic() >= deadline:
                    raise PanelError("Pi RPC 写入超时", 504)
                try:
                    data = data[os.write(fd, data):]
                except BlockingIOError:
                    continue
        except OSError as exc:
            raise PanelError("Pi RPC 无法接收请求", 502) from exc
        for event in self.events(max(0, deadline - time.monotonic())):
            if event.get("id") != request["id"]:
                continue
            if not event.get("success"):
                raise PanelError("Pi 拒绝了请求，请检查模型设置", 502)
            return event.get("data") or {}


class Pi:
    def __init__(self, binary, state):
        self.binary = str(binary) if binary else None
        self.state = state
        self.home = state / "pi"
        self.worker = state / "mc-work"
        self.sessions = state / "sessions"
        self.lock = threading.Lock()
        self.active_processes = set()
        self.catalog = []
        self.catalog_time = 0
        self.auth_stamp = -1

    def configure(self, address):
        for directory in (self.home, self.worker, self.sessions):
            directory.mkdir(exist_ok=True, mode=0o700)
        (self.home / "mcp.json").write_text(json_text({"mcpServers": {
            "mc": {"command": sys.executable, "args": [str(Path(__file__).resolve()), "--mcp", str(address)],
                   "exposure": "direct", "description": "Minecraft 本机状态和运维工具"}
        }}))

    def env(self, interactive=False):
        allowed = ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG")
        if interactive:
            allowed += ("TERM", "COLORTERM", "LC_ALL", "LC_CTYPE")
        result = {key: os.environ[key] for key in allowed if key in os.environ}
        result.update(PI_CODING_AGENT_DIR=str(self.home), PI_TELEMETRY="0",
                      PATH="/usr/bin:/bin:/usr/sbin:/sbin")
        return result

    def flags(self):
        return [
            self.binary, "--offline", "--no-approve", "--no-context-files", "--no-skills",
            "--no-prompt-templates", "--no-themes", "--no-extensions", "-e", "builtin:mcp",
            "--tools", "mcp__mc__*", "--system-prompt", INSTRUCTIONS,
            "--session-dir", str(self.sessions),
        ]

    @contextlib.contextmanager
    def session_lock(self, chat_id):
        with (self.sessions / f"{chat_id}.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PanelError("该会话正在运行，请先结束网页回合或退出对应的 Pi TUI", 409) from exc
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    @contextlib.contextmanager
    def rpc(self, args, catalog=False):
        env = self.env()
        flags = [self.binary, "--offline", "--no-extensions", "--no-tools", "--no-approve"] if catalog else self.flags()
        if not self.binary:
            raise PanelError("Pi 运行时尚未配置", 503)
        with open(os.devnull, "wb") as error:
            try:
                process = subprocess.Popen(flags + ["--mode", "rpc"] + args, cwd=self.worker, env=env,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error)
            except OSError as exc:
                raise PanelError("Pi 运行时无法启动", 503) from exc
            with self.lock:
                self.active_processes.add(process)
            try:
                yield PiRPC(process)
            finally:
                with contextlib.suppress(OSError):
                    process.stdin.close()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                process.stdout.close()
                with self.lock:
                    self.active_processes.discard(process)

    def read_auth(self):
        try:
            return json.loads((self.home / "auth.json").read_text())
        except (OSError, ValueError):
            return {}

    def credentials(self):
        auth = self.read_auth()
        if not isinstance(auth, dict):
            return set()
        return {name for name in PROVIDERS if isinstance(auth.get(name), dict)
                and (name not in SUBSCRIPTION_PROVIDERS or auth[name].get("type") == "oauth")}

    def models(self):
        if not self.binary:
            return []
        try:
            stamp = (self.home / "auth.json").stat().st_mtime_ns
        except OSError:
            return []
        if stamp == self.auth_stamp and time.monotonic() - self.catalog_time < 45:
            return self.catalog
        providers = self.credentials()
        if not providers:
            return []
        with self.rpc(["--no-session"], catalog=True) as rpc:
            models = rpc.call("get_available_models").get("models", [])
        catalog = []
        for model in models:
            provider, name = model["provider"], model["id"]
            if provider not in providers:
                continue
            if not model.get("reasoning"):
                efforts = ["off"]
            elif provider == "deepseek":
                efforts = ["off", "low", "high", "max"]
            else:
                thinking = model.get("thinkingLevels")
                if isinstance(thinking, list) and thinking and all(isinstance(x, str) for x in thinking):
                    efforts = thinking
                else:
                    mapping = model.get("thinkingLevelMap") or model.get("reasoningEffortMap") or {}
                    efforts = [level for level in ("off", "low", "medium", "high", "xhigh", "max")
                               if mapping.get(level) or (level not in mapping
                                                        and level in ("off", "low", "medium", "high"))]
                    if not efforts:
                        efforts = ["high"]
            catalog.append({"id": name, "label": model.get("name") or name, "provider": provider,
                            "efforts": efforts, "defaultEffort": "medium" if "medium" in efforts else efforts[0]})
        self.catalog = catalog
        self.catalog_time = time.monotonic()
        self.auth_stamp = stamp
        return catalog

    def history(self, chat_id):
        files = list(self.sessions.glob(f"*_{chat_id}.jsonl"))
        if len(files) != 1:
            return []
        entries = {}
        leaf = None
        try:
            with files[0].open(encoding="utf-8") as file:
                for line in file:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry.get("type") != "session":
                        leaf = entry["id"]
                        entries[leaf] = entry
        except OSError:
            return []
        branch = []
        while isinstance(leaf, str) and leaf in entries:
            entry = entries.pop(leaf)
            leaf = entry.get("parentId")
            message = entry.get("message") if entry.get("type") == "message" else None
            if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = "\n".join(item["text"] for item in content
                                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str))
            if isinstance(content, str) and content:
                branch.append({"role": message["role"], "text": content})
        return list(reversed(branch))[-90:]

    def reply(self, chat, job):
        with self.session_lock(chat["id"]), self.rpc(["--session-id", chat["id"]]) as rpc:
            rpc.call("set_model", provider=chat["provider"], modelId=chat["model"])
            rpc.call("set_thinking_level", level=chat["effort"])
            rpc.call("set_auto_retry", enabled=False)
            message = job.message
            if message.startswith("/"):
                message = "用户提交了以下 Minecraft 控制台命令。请按 MC 运维权限处理。\n" + message
            result = rpc.call("prompt", message=message, timeout=30)
            if result.get("disposition") == "handled":
                raise PanelError("Pi 没有启动模型回合", 502)
            error = None
            for event in rpc.events(480):
                event_type = event.get("type")
                if event_type == "message_update":
                    delta = event.get("assistantMessageEvent") or {}
                    if delta.get("type") == "text_delta":
                        job.text += delta.get("delta", "")
                elif event_type == "message_end":
                    message = event.get("message") or {}
                    if message.get("role") == "assistant" and message.get("stopReason") == "error":
                        error = message.get("errorMessage") or "模型返回错误"
                elif event_type == "agent_settled":
                    if error:
                        raise PanelError("模型回合失败，请检查模型账号与连接", 502)
                    return

    def close(self):
        with self.lock:
            for process in self.active_processes:
                if process.poll() is None:
                    process.terminate()


@dataclasses.dataclass
class Job:
    chat: str
    message: str
    id: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    text: str = ""
    finished: bool = False
    error: str = ""
    touched: float = dataclasses.field(default_factory=time.monotonic)


class Chats:
    def __init__(self, mc, pi):
        self.mc = mc
        self.pi = pi
        self.lock = threading.Lock()
        self.jobs = {}

    def list(self):
        with self.mc.database() as db:
            rows = db.execute("SELECT id,provider,model,effort,title,updated FROM chats "
                              "ORDER BY updated DESC LIMIT 80")
            return [dict(row) for row in rows]

    def get(self, chat_id):
        with self.mc.database() as db:
            row = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if not row:
                raise PanelError("聊天不存在", 404)
            return dict(row)

    def models(self):
        models = self.pi.models()
        return {"models": models, "defaultSelection": None,
                "providers": [{"id": name, "label": label} for name, label in PROVIDERS.items()]}

    def history(self, chat_id):
        chat = self.get(chat_id)
        with self.lock:
            active = next((job for job in self.jobs.values() if job.chat == chat_id and not job.finished), None)
        messages = json.loads(chat["messages"])
        if not active:
            messages = self.pi.history(chat_id) or messages
        return {key: chat[key] for key in ("id", "provider", "model", "effort", "title")} | {
            "messages": messages, "job": active.id if active else None}

    def start(self, data):
        message = data.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 12000:
            raise PanelError("请输入 1 到 12,000 字符的消息")
        message = message.strip()
        provider, model, effort = (data.get(key) for key in ("provider", "model", "effort"))
        selected = next((item for item in self.pi.models()
                         if item["provider"] == provider and item["id"] == model), None)
        if not selected or effort not in selected["efforts"]:
            raise PanelError("请先登录模型后端，并选择支持的模型与思考强度")
        with self.lock:
            now = time.monotonic()
            self.jobs = {key: value for key, value in self.jobs.items()
                         if not value.finished or now - value.touched < 900}
            if any(not item.finished for item in self.jobs.values()):
                raise PanelError("另一个网页回合正在运行", 409)
            chat_id = data.get("chat")
            stamp = int(time.time())
            if chat_id is not None and chat_id != "":
                if not isinstance(chat_id, str) or not re.fullmatch(r"[a-f0-9]{32}", chat_id):
                    raise PanelError("会话编号无效")
                chat = self.get(chat_id)
                if chat["provider"] != provider:
                    raise PanelError("切换模型后端时，请新建聊天")
                with self.mc.database() as db:
                    db.execute("UPDATE chats SET model=?,effort=?,updated=? WHERE id=?",
                               (model, effort, stamp, chat_id))
                chat.update(model=model, effort=effort)
            else:
                chat_id = uuid.uuid4().hex
                title = message.splitlines()[0][:46]
                with self.mc.database() as db:
                    db.execute(
                        "INSERT INTO chats(id,provider,model,effort,title,created,updated) VALUES(?,?,?,?,?,?,?)",
                        (chat_id, provider, model, effort, title, stamp, stamp))
                chat = self.get(chat_id)
            job = Job(chat_id, message)
            self.jobs[job.id] = job
            threading.Thread(target=self.run, args=(chat, job), daemon=True).start()
            return {"id": job.id, "chat": chat_id}

    def poll(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                raise PanelError("该回合已退出", 404)
            return {"text": job.text, "message": job.message, "finished": job.finished,
                    "error": job.error, "chat": job.chat}

    def run(self, chat, job):
        messages = []
        try:
            messages = self.pi.history(chat["id"]) or json.loads(chat["messages"])
            messages.append({"role": "user", "text": job.message})
            self.pi.reply(chat, job)
        except PanelError as exc:
            job.error = str(exc)
        except Exception:
            job.error = "Pi 回合未能完成"
        finally:
            if job.text:
                messages.append({"role": "assistant", "text": job.text})
            try:
                with self.mc.database() as db:
                    db.execute("UPDATE chats SET messages=?,updated=? WHERE id=?",
                               (json_text(messages), int(time.time()), chat["id"]))
            except Exception:
                job.error = job.error or "无法保存 Pi 会话"
            finally:
                job.touched = time.monotonic()
                job.finished = True


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--mcp":
    mcp_stdio(sys.argv[2])
