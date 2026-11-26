import contextlib
import ctypes
import json
import math
import os
import pwd
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import sys
import uuid
from collections import Counter, deque
from datetime import datetime, timedelta
from pathlib import Path

from config import host_port
from minecraft import Minecraft, PanelError, REDACTED, SECRET, read_varint, varint
from platform_ops import LinuxMetrics
from security import directory_fd, regular_file

SAMPLE_SECONDS = 2
RING_POINTS = 1800
SPARK_POINTS = 150
HISTORY_SECONDS = 14 * 86400
EVENT_SECONDS = 30 * 86400
LOG_SCAN_BYTES = 16 * 1024 * 1024
NUMERIC = ("tps", "mspt", "p50", "p95", "p99", "main", "cpu", "sys", "memFree", "swap", "load", "rss",
           "heap", "heapC", "old", "gc", "sp", "ping", "pingMax", "probe", "players", "pageins", "warn", "error")
PEAK_KEYS = {"gc", "sp", "pingMax", "p99", "pageins", "warn", "error"}
DIP_KEYS = {"tps", "memFree"}
SPARK_KEYS = ("mspt", "p95", "tps", "main", "cpu", "ping", "probe", "heap", "gc", "sys", "players")
LEVELS = {"ok": 0, "info": 1, "unknown": 1, "warn": 2, "bad": 3}
SCHEMA = """
    CREATE TABLE IF NOT EXISTS metric_minutes (t INTEGER PRIMARY KEY, data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY, t REAL, kind TEXT, level TEXT, title TEXT, detail TEXT,
        UNIQUE(t, kind, title)
    );
    CREATE INDEX IF NOT EXISTS events_time ON events(t);
    CREATE TABLE IF NOT EXISTS stack_samples (id TEXT PRIMARY KEY, created INTEGER, data TEXT NOT NULL);
"""

RECORD = re.compile(r"^\[(\d{2})(\d{1,2}月|[A-Za-z]{3,9}\.?)(\d{4}) (\d{2}):(\d{2}):(\d{2})\.(\d{3})\] "
                    r"\[(.+?)/([A-Z]+)\] \[([^\]]*)\]: ?(.*)$")
SHORT_RECORD = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\] "
                          r"\[(?:(.+?)/)?([A-Z]+)\]: ?(.*)$")
MONTHS = {name: index for index, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
PLAYER = re.compile(r"[A-Za-z0-9_]{1,16}")
MOD_ID = re.compile(r"[a-z][a-z0-9_]{1,63}")
MIXIN_ID = re.compile(r"[a-z]{3}\d{3}")
DIMENSION_ID = re.compile(r"[a-z0-9_.-]+:[a-z0-9_./-]+")
ENTITY_FILTER = re.compile(r"[a-z0-9_.:/*-]{1,80}")
JOINED = re.compile(r"^([A-Za-z0-9_]{1,16}) joined the game$")
LEFT = re.compile(r"^([A-Za-z0-9_]{1,16}) left the game$")
LOST = re.compile(r"^([A-Za-z0-9_]{1,16}) lost connection: (.+)$")
CANT_KEEP_UP = re.compile(r"Can't keep up! Is the server overloaded\? Running (\d+)ms or (\d+) ticks behind")
STARTED = re.compile(r"^Done \(([\d.]+)s\)! For help")
TICK_AVERAGE = re.compile(r"Average time per tick: ([\d.]+) ?ms")
TICK_PERCENTILES = re.compile(r"P50: ([\d.]+) ?ms P95: ([\d.]+) ?ms P99: ([\d.]+) ?ms, sample: (\d+)")
TICK_STATE = re.compile(r"The game is (running normally|frozen|sprinting|stepping)")
DIMENSION_LINE = re.compile(r"([^()\n]+?): (\d+(?:\.\d+)?) TPS \((\d+(?:\.\d+)?) ms/tick\)")
ENTITY_TOTAL = re.compile(r"(?:Entity: (\S+) )?Total: (\d+)")
ENTITY_TYPE = re.compile(r"(\d+): ([a-z0-9_.-]+:[a-z0-9_./-]+)")
ENTITY_CHUNK = re.compile(r"(\d+): (-?\d+), (-?\d+)")
PLAYER_LIST = re.compile(r"There are (\d+) of a max of (\d+) players online: ?(.*)")
PLAYER_PING = re.compile(r"Player (\S+) has (\d+) ms ping")
PING_GROUPS = re.compile(r"(\d+)/(\d+)/(\d+)/(\d+)")
SPARK_URL = re.compile(r"https://spark\.lucko\.me/[A-Za-z0-9]+")
FRP_SERVICE_RECORD = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (\w+) (\S+) (.*)$")
WRAPPED_FRPC_RECORD = re.compile(r"^frpc\[([^|\]]+)\|(\w+)\] (?:(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) \[([IWED])\] "
                         r"(?:\[[^\]]*\] )?)?(.*)$")
FRPC_RECORD = re.compile(r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})(?:\.\d+)? \[([IWED])\] (.*)$")
FRP_ADDRESS = re.compile(r">>([A-Za-z0-9.-]+:\d+)<<")
MONITOR_PATTERNS = {
    "tick": re.compile(r"The game is (running|frozen|sprinting|stepping)|^Target tick rate:|"
                       r"^Average time per tick:|^Percentiles: P50:"),
    "dims": re.compile(r"TPS \([\d.]+ ms/tick\)$"),
    "entities": re.compile(r"^(Entity: \S+ )?Total: \d+$|^\s+\d+: \S+"),
    "ping": re.compile(r"\[⚡\] (Average Pings|Player \S+ has \d+ ms ping|\s*\d+/\d+/\d+/\d+)"),
    "list": re.compile(r"^There are \d+ of a max of \d+ players online"),
    "spark": re.compile(r"\[⚡\] (TPS from last|Tick durations|CPU usage from last|\s*\*?[\d.]+, |\s*[\d.]+/[\d.]+/|\s*\d+%, |$)"),
}
THREAD_GROUPS = (
    ("主线程", re.compile(r"^Server thread$")),
    ("网络 IO", re.compile(r"Netty|Server IO|Epoll|KQueue", re.I)),
    ("世界生成", re.compile(r"^(Worker-Main|C2ME|Chunk|Noisium)", re.I)),
    ("区块读写", re.compile(r"^IO-Worker|Storage|RegionFile", re.I)),
    ("GC", re.compile(r"^(GC Thread|G1 |VM Thread|ConcGC)")),
    ("JIT 编译", re.compile(r"CompilerThread")),
    ("Spark", re.compile(r"^spark", re.I)),
)
STACK_CATEGORIES = (
    ("等待区块加载", ("ServerChunkCache.getChunk", "ServerChunkCache.getChunkFuture", "managedBlock")),
    ("生物寻路", (".pathfinder.", "PathNavigation.")),
    ("生物 AI", (".entity.ai.", "GoalSelector.", "Brain.tick", "Sensor.tick")),
    ("自然刷怪", ("NaturalSpawner.",)),
    ("方块实体", ("tickBlockEntities", "BlockEntityTicker", "TickingBlockEntity")),
    ("计划刻与红石", ("LevelTicks.", "ServerLevel.tickBlock", "ServerLevel.tickFluid", "RedStoneWireBlock",
                  "neighborChanged", "updateNeighborsAt")),
    ("区块随机刻", ("ServerLevel.tickChunk", "randomTick")),
    ("实体", ("ServerLevel.tickNonPassenger", "ServerLevel.tickPassenger", "EntityTickList.",
            "LivingEntity.tick", "LivingEntity.aiStep", "Entity.tick", "Mob.tick")),
    ("区块管理与保存", ("ChunkMap.", "ChunkHolder.", "DistanceManager.", "saveAllChunks", "IOWorker.",
                   "RegionFile", "ChunkSerializer.")),
    ("玩家与网络包", ("ServerGamePacketListenerImpl.", "ServerConnectionListener.", "Connection.tick",
                  "PlayerList.", "ServerPlayer.", "PacketUtils.")),
    ("命令与函数", ("Commands.performCommand", "ServerFunctionManager.", "CommandFunction")),
    ("模组事件与调度", ("SubscribeEventListener.invoke", "EventBus.post", "TickHandler.", "ServerTickEvent",
                   "LevelTickEvent")),
)
LIBRARY_PREFIXES = ("java.", "jdk.", "sun.", "it.unimi.", "com.google.", "com.mojang.datafixers")


def level_of(*levels):
    return max(levels, key=lambda value: LEVELS.get(value, 0)) if levels else "ok"


def log_time(match):
    try:
        month = match[2]
        month = int(month[:-1]) if month.endswith("月") else MONTHS[month[:3].lower()]
        return datetime(int(match[3]), month, int(match[1]), int(match[4]), int(match[5]), int(match[6]),
                        int(match[7]) * 1000).timestamp()
    except (KeyError, ValueError):
        return time.time()


def match_log_line(text, now=None):
    match = RECORD.match(text)
    if match:
        return log_time(match), match[8], match[9], match[10], match[11]
    match = SHORT_RECORD.match(text)
    if not match:
        return None
    current = datetime.fromtimestamp(time.time() if now is None else now)
    try:
        moment = current.replace(hour=int(match[1]), minute=int(match[2]), second=int(match[3]), microsecond=0)
        timestamp = moment.timestamp()
        if timestamp - current.timestamp() > 300:
            timestamp = (moment - timedelta(days=1)).timestamp()
    except ValueError:
        timestamp = current.timestamp()
    return timestamp, match[4] or "", match[5], "", match[6]


def numbers(text):
    return [float(value) for value in re.findall(r"\d+(?:\.\d+)?", text)]


def status_probe(host, port, timeout=6):
    started = time.monotonic()
    name = host.encode()
    handshake = b"\0" + varint(767) + varint(len(name)) + name + struct.pack(">H", port) + b"\1"
    with socket.create_connection((host, port), timeout=timeout) as connection:
        connection.settimeout(timeout)
        connection.sendall(varint(len(handshake)) + handshake + b"\x01\x00")
        with connection.makefile("rb") as stream:
            if not 0 < read_varint(stream) <= 262144 or read_varint(stream) != 0:
                raise ValueError("invalid status packet")
            size = read_varint(stream)
            data = stream.read(size) if 0 < size <= 262144 else b""
            if len(data) != size:
                raise EOFError()
            result = json.loads(data)
    players = result.get("players") if isinstance(result, dict) else None
    online = players.get("online") if isinstance(players, dict) else None
    return round((time.monotonic() - started) * 1000), online if type(online) is int else None


def thread_group(name):
    for label, pattern in THREAD_GROUPS:
        if pattern.search(name):
            return label
    return "其他"


def downsample(points, limit):
    if len(points) <= limit:
        return points
    size = math.ceil(len(points) / limit)
    result = []
    for start in range(0, len(points), size):
        bucket = points[start:start + size]
        merged = {"t": round(sum(point["t"] for point in bucket) / len(bucket), 1)}
        for key in NUMERIC:
            values = [point[key] for point in bucket if point.get(key) is not None]
            if not values:
                continue
            if key in PEAK_KEYS:
                merged[key] = max(values)
            elif key in DIP_KEYS:
                merged[key] = min(values)
            else:
                merged[key] = round(sum(values) / len(values), 2)
        result.append(merged)
    return result


class TaskInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "virtual", "resident", "user", "system", "threads_user", "threads_system")] + [
        (name, ctypes.c_int32) for name in (
            "policy", "faults", "pageins", "cow_faults", "messages_sent", "messages_received",
            "syscalls_mach", "syscalls_unix", "switches", "threads", "running", "priority")]


class ThreadInfo(ctypes.Structure):
    _fields_ = [("user", ctypes.c_uint64), ("system", ctypes.c_uint64)] + [
        (name, ctypes.c_int32) for name in (
            "cpu", "policy", "state", "flags", "sleep", "current_priority", "priority", "max_priority")] + [
        ("name", ctypes.c_char * 64)]


class SwapUsage(ctypes.Structure):
    _fields_ = [("total", ctypes.c_uint64), ("available", ctypes.c_uint64), ("used", ctypes.c_uint64),
                ("page_size", ctypes.c_uint32), ("encrypted", ctypes.c_int32)]


class Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


class Native:
    def __init__(self):
        self.libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        self.libproc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p,
                                              ctypes.c_int]
        self.libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        self.system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.system.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                             ctypes.c_void_p, ctypes.c_size_t]
        self.system.mach_host_self.restype = ctypes.c_uint32
        self.system.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_uint32)]
        timebase = Timebase()
        self.system.mach_timebase_info(ctypes.byref(timebase))
        self.tick_ns = timebase.numer / timebase.denom
        self.host = self.system.mach_host_self()
        self.handles = (ctypes.c_uint64 * 4096)()
        memory = self.sysctl("hw.memsize", ctypes.c_uint64)
        self.memory = memory.value if memory else None

    def host_memory(self):
        free = self.sysctl("kern.memorystatus_level", ctypes.c_int)
        pressure = self.sysctl("kern.memorystatus_vm_pressure_level", ctypes.c_int)
        swap = self.sysctl("vm.swapusage", SwapUsage)
        return {"memory": self.memory, "memFree": free.value if free else None,
                "pressure": pressure.value if pressure else None,
                "swapUsed": swap.used if swap else None, "swapTotal": swap.total if swap else None}

    def task(self, pid):
        info = TaskInfo()
        if self.libproc.proc_pidinfo(pid, 4, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info):
            return None
        return {"rss": info.resident, "cpu": (info.user + info.system) * self.tick_ns,
                "threads": info.threads, "pageins": info.pageins}

    def threads(self, pid):
        size = self.libproc.proc_pidinfo(pid, 6, 0, self.handles, ctypes.sizeof(self.handles))
        result = {}
        info = ThreadInfo()
        for handle in self.handles[:max(0, size // 8)]:
            if self.libproc.proc_pidinfo(pid, 5, handle, ctypes.byref(info), ctypes.sizeof(info)) > 0:
                name = info.name.decode("utf-8", "replace").removeprefix("Java: ")
                result[handle] = (name, info.user + info.system)
        return result

    def path(self, pid):
        buffer = ctypes.create_string_buffer(4096)
        if self.libproc.proc_pidpath(pid, buffer, 4096) <= 0:
            return None
        return Path(buffer.value.decode())

    def sysctl(self, name, kind):
        value = kind()
        size = ctypes.c_size_t(ctypes.sizeof(value))
        if self.system.sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
            return None
        return value

    def host_cpu(self):
        ticks = (ctypes.c_uint32 * 4)()
        count = ctypes.c_uint32(4)
        if self.system.host_statistics(self.host, 3, ticks, ctypes.byref(count)) != 0:
            return None
        return tuple(ticks)


class PerfData:
    WANTED = {
        "sun.os.hrt.frequency", "sun.rt.safepoints", "sun.rt.safepointTime", "sun.gc.lastCause",
        "java.threads.live", "sun.gc.metaspace.used", "sun.rt.createVmBeginTime", "sun.gc.policy.name",
        "sun.gc.generation.1.maxCapacity", "sun.gc.generation.1.space.0.used",
        "sun.gc.generation.1.space.0.capacity",
    } | {f"sun.gc.generation.0.space.{index}.{field}" for index in range(3) for field in ("used", "capacity")}

    def __init__(self):
        self.pid = None
        self.path = None
        self.entries = None
        self.count = None

    @staticmethod
    def locate(pid):
        uid = os.getuid()
        roots = [tempfile.gettempdir(), os.environ.get("TMPDIR", "")]
        if sys.platform.startswith("linux"):
            with contextlib.suppress(OSError):
                uid = (Path("/proc") / str(pid)).stat().st_uid
            roots = ["/tmp", f"/proc/{pid}/root/tmp"]
        elif sys.platform == "darwin":
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                roots.append(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True,
                                                     timeout=2).strip())
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            return None
        for root in roots + ["/tmp"]:
            path = Path(root) / f"hsperfdata_{user}" / str(pid) if root else None
            if path and path.is_file():
                return path
        return None

    def parse(self, data, order):
        offset, count = struct.unpack_from(order + "ii", data, 24)
        entries = {}
        for _ in range(count):
            if offset + 20 > len(data):
                break
            length, name_offset, vector, kind, _, _, _, data_offset = struct.unpack_from(order + "iiicBBBi", data,
                                                                                       offset)
            end = data.find(b"\0", offset + name_offset)
            name = data[offset + name_offset:end].decode("ascii", "replace")
            if name in self.WANTED or name.startswith("sun.gc.collector."):
                entries[name] = (offset + data_offset, kind, vector)
            if length <= 0:
                break
            offset += length
        self.entries, self.count = entries, count

    def read(self, pid):
        if pid != self.pid:
            self.pid, self.path, self.entries = pid, self.locate(pid), None
        if not self.path:
            return None
        try:
            data = self.path.read_bytes()
        except OSError:
            self.pid = None
            return None
        if len(data) < 32 or data[:4] != b"\xca\xfe\xc0\xc0":
            return None
        order = "<" if data[4] == 1 else ">"
        if self.entries is None or struct.unpack_from(order + "i", data, 28)[0] != self.count:
            self.parse(data, order)
        values = {}
        for name, (offset, kind, vector) in self.entries.items():
            if kind == b"J" and vector == 0:
                values[name] = struct.unpack_from(order + "q", data, offset)[0]
            elif kind == b"B":
                values[name] = data[offset:offset + vector].split(b"\0", 1)[0].decode("utf-8", "replace")
        frequency = values.get("sun.os.hrt.frequency") or 1e9
        collectors = []
        for index in range(4):
            name = values.get(f"sun.gc.collector.{index}.name")
            if name is None:
                break
            collectors.append({"name": name, "count": values.get(f"sun.gc.collector.{index}.invocations", 0),
                               "ms": values.get(f"sun.gc.collector.{index}.time", 0) / frequency * 1000})
        young_used = sum(values.get(f"sun.gc.generation.0.space.{index}.used", 0) for index in range(3))
        young_capacity = sum(values.get(f"sun.gc.generation.0.space.{index}.capacity", 0) for index in range(3))
        old_used = values.get("sun.gc.generation.1.space.0.used", 0)
        full = [item for item in collectors if "full" in item["name"].lower() or "old" in item["name"].lower()
                or "marksweep" in item["name"].lower()]
        started = values.get("sun.rt.createVmBeginTime")
        return {
            "heapUsed": young_used + old_used,
            "heapCommitted": young_capacity + values.get("sun.gc.generation.1.space.0.capacity", 0),
            "heapMax": values.get("sun.gc.generation.1.maxCapacity"),
            "oldUsed": old_used,
            "metaspace": values.get("sun.gc.metaspace.used"),
            "threads": values.get("java.threads.live"),
            "safepoints": values.get("sun.rt.safepoints", 0),
            "safepointMs": values.get("sun.rt.safepointTime", 0) / frequency * 1000,
            "gcMs": sum(item["ms"] for item in collectors),
            "gcCount": sum(item["count"] for item in collectors),
            "fullCount": sum(item["count"] for item in full),
            "collectors": collectors,
            "lastCause": values.get("sun.gc.lastCause"),
            "policy": values.get("sun.gc.policy.name"),
            "started": started / 1000 if started else None,
        }


class Rcon:
    def __init__(self, port, password):
        self.address = ("127.0.0.1", port)
        self.password = password
        self.socket = None
        self.number = 0
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
            if self.socket:
                with contextlib.suppress(OSError):
                    self.socket.close()
            self.socket = None

    def send(self, kind, body):
        self.number += 1
        payload = struct.pack("<ii", self.number, kind) + body.encode("utf-8") + b"\0\0"
        self.socket.sendall(struct.pack("<i", len(payload)) + payload)
        return self.number

    def exact(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RCON 请求超时")
            self.socket.settimeout(remaining)
            part = self.socket.recv(size - len(data))
            if not part:
                raise ConnectionError("RCON 连接已关闭")
            data += part
        return bytes(data)

    def receive(self, timeout):
        deadline = time.monotonic() + timeout
        size = struct.unpack("<i", self.exact(4, deadline))[0]
        if not 10 <= size <= 1 << 20:
            raise ConnectionError("RCON 数据包无效")
        data = self.exact(size, deadline)
        if data[-2:] != b"\0\0":
            raise ConnectionError("RCON 数据包终止符无效")
        number, kind = struct.unpack_from("<ii", data)
        return number, kind, data[8:-2]

    def connect(self):
        self.close()
        self.socket = socket.create_connection(self.address, timeout=3)
        request = self.send(3, self.password)
        for _ in range(4):
            number, kind, _ = self.receive(3)
            if kind == 2:
                if number == -1:
                    self.close()
                    raise PermissionError("RCON 密码不正确")
                if number == request:
                    return
        self.close()
        raise ConnectionError("RCON 未完成验证")

    def command(self, text):
        text = Minecraft.clean_command(text)
        if len(text.encode()) > 1400:
            raise PanelError("RCON 命令过长")
        with self.lock:
            try:
                if self.socket is None:
                    self.connect()
                request = self.send(2, text)
                parts = []
                deadline = time.monotonic() + 10
                for _ in range(16):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("RCON 等待超时")
                    try:
                        number, _, payload = self.receive(0.4 if parts else 5)
                    except socket.timeout:
                        if not parts:
                            raise
                        self.close()
                        break
                    if number != request:
                        continue
                    parts.append(payload)
                    if len(payload.decode("utf-8", "replace")) < 4096:
                        break
                if not parts:
                    raise ConnectionError("RCON 返回编号无效")
                return b"".join(parts).decode("utf-8", "replace")
            except (OSError, struct.error):
                self.close()
                raise


class LogWatcher:
    def __init__(self, monitor, path):
        self.monitor = monitor
        self.path = path

        # The instance can switch while a read is in progress.
        self.root = path.parent.parent
        self.inode = None
        self.offset = 0
        self.remainder = b""
        self.record = None
        self.updated = 0

    def replay(self):
        try:
            with self.open() as log:
                info = os.fstat(log.fileno())
        except (OSError, ValueError):
            return
        self.inode = info.st_ino
        self.offset = max(0, info.st_size - LOG_SCAN_BYTES)
        self.read(replay=True, skip_partial=self.offset > 0)
        self.finish(replay=True)

    def poll(self):
        try:
            with self.open() as log:
                info = os.fstat(log.fileno())
        except (OSError, ValueError):
            return
        if info.st_ino != self.inode or info.st_size < self.offset:
            self.finish()
            self.inode, self.offset, self.remainder = info.st_ino, 0, b""
        if info.st_size > self.offset:
            self.read()
        elif self.record and time.monotonic() - self.updated > 1:
            self.finish()

    @contextlib.contextmanager
    def open(self):
        with directory_fd(self.root, ("logs",)) as parent:
            with regular_file(self.path.name, directory=parent) as log:
                yield log

    def read(self, replay=False, skip_partial=False):
        with self.open() as log:
            log.seek(self.offset)
            for _ in range(16):
                data = log.read(1 << 20)
                if not data:
                    break
                self.offset += len(data)
                lines = (self.remainder + data).split(b"\n")
                self.remainder = lines.pop()[-65536:]
                if skip_partial and lines:
                    lines, skip_partial = lines[1:], False
                for raw in lines:
                    self.line(raw.decode("utf-8", "replace").rstrip("\r"), replay)
        self.updated = time.monotonic()

    def line(self, text, replay):
        text = SECRET.sub(r"\1" + REDACTED, text[:16384])
        match = match_log_line(text)
        if match:
            self.finish(replay)
            moment, thread, level, logger, message = match
            self.record = {"t": moment, "thread": thread, "level": level, "logger": logger, "lines": [message]}
        elif self.record is not None and len(self.record["lines"]) < 400:
            self.record["lines"].append(text)

    def finish(self, replay=False):
        record, self.record = self.record, None
        if record and self.monitor.logs is self:
            record["text"] = "\n".join(record["lines"])
            self.monitor.on_record(record, replay)


class Monitor:
    def __init__(self, mc, state):
        self.mc = mc
        self.state = state
        self.lock = threading.RLock()
        self.native = Native() if sys.platform == "darwin" else LinuxMetrics()
        self.perf = PerfData()
        self.ring = deque(maxlen=RING_POINTS)
        self.events = deque(maxlen=400)
        self.pending_events = []
        self.known_events = set()
        self.event_keys = {}
        self.counts = Counter()
        self.tick = {}
        self.spark = {}
        self.spark_state = None
        self.dimensions = {}
        self.dimension_ids = {}
        self.pending_dimensions = None
        self.entities = {}
        self.pending_entities = None
        self.entity_waiters = []
        self.players = {}
        self.ping = {}
        self.threads = {}
        self.jvm = {}
        self.system = {}
        self.network = {"address": None, "frpc": None, "probes": deque(maxlen=60), "route": None,
                        "log": deque(maxlen=80), "logReadable": None, "logFile": None, "logOffset": 0}
        self.issued = {kind: deque(maxlen=80) for kind in MONITOR_PATTERNS}
        self.issued_entities = deque(maxlen=20)
        self.started = time.time()
        self.due_times = {}
        self.rcon = None
        self.rcon_status = {"state": "disabled", "detail": "server.properties 未启用 RCON"}
        self.rcon_checked = float("-inf")
        self.instance = {}
        self.caps = {"neoforge": True, "tickQuery": True, "spark": True}
        self.stack_job = {}
        self.spark_job = {}
        self.diagnosis = {"t": 0, "level": "unknown", "headline": "正在收集数据", "findings": [], "lanes": {}}
        self.previous = {}
        self.minute = None
        self.pruned = 0
        self.config_path = state / "network.json"
        self.logs = LogWatcher(self, mc.log)
        with mc.database() as db:
            db.executescript(SCHEMA)
            rows = db.execute("SELECT t,kind,level,title,detail FROM events ORDER BY t DESC LIMIT 400").fetchall()
            latest = db.execute("SELECT data FROM stack_samples ORDER BY created DESC LIMIT 1").fetchone()
        for row in reversed(rows):
            item = dict(row)
            self.events.append(item)
            self.known_events.add((item["t"], item["kind"], item["title"]))
        if latest:
            self.stack_job = {"running": False, "result": json.loads(latest["data"])}
        self.network["address"] = mc.config["public_address"]
        if not self.network["address"] and mc.config["frp_log_dir"]:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                cached = json.loads(self.config_path.read_text()).get("address")
                host_port(cached)
                self.network["address"] = cached
        mc.monitor = self

    def start(self):
        for target in (self.sample_loop, self.probe_loop, self.log_loop, self.network_loop):
            threading.Thread(target=self.guard, args=(target,), daemon=True).start()

    def guard(self, target):
        while not self.mc.shutdown.is_set():
            try:
                target()
            except Exception as exc:
                print(f"Monitor {target.__name__}: {type(exc).__name__}", file=sys.stderr)
                self.mc.shutdown.wait(10)

    def due(self, key, interval):
        now = time.monotonic()
        if now - self.due_times.get(key, float("-inf")) >= interval:
            self.due_times[key] = now
            return True
        return False

    def event(self, kind, level, title, detail="", t=None, key=None, every=0):
        title, detail = (SECRET.sub(r"\1" + REDACTED, value) for value in (title, detail))
        moment = t or time.time()
        if key:
            if moment - self.event_keys.get(key, float("-inf")) < every:
                return
            self.event_keys[key] = moment
        item = {"t": round(moment, 3), "kind": kind, "level": level, "title": title[:160],
                "detail": str(detail)[:500]}
        identity = (item["t"], kind, item["title"])
        with self.lock:
            if identity in self.known_events:
                return
            self.known_events.add(identity)
            self.events.append(item)
            self.pending_events.append(item)

    def flush_events(self):
        with self.lock:
            items, self.pending_events = self.pending_events, []
        if items:
            with self.mc.database() as db:
                db.executemany("INSERT OR IGNORE INTO events(t,kind,level,title,detail) VALUES(?,?,?,?,?)",
                               [(item["t"], item["kind"], item["level"], item["title"], item["detail"])
                                for item in items])

    def query_events(self, start, end=None, kind=None, limit=300):
        self.flush_events()
        sql = "SELECT t,kind,level,title,detail FROM events WHERE t>=? AND t<=?"
        args = [start, end or time.time() + 60]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        with self.mc.database() as db:
            rows = db.execute(sql + " ORDER BY t DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def sample_loop(self):
        next_status = 0
        while not self.mc.shutdown.is_set():
            started = time.monotonic()
            if started >= next_status:
                next_status = started + 5
                try:
                    self.mc.sample()
                except (OSError, ValueError, subprocess.SubprocessError):
                    self.mc.metrics = {**self.mc.metrics, "stale": True}
            self.sample()
            self.diagnose()
            self.flush_events()
            self.mc.shutdown.wait(max(0.2, SAMPLE_SECONDS - (time.monotonic() - started)))

    def sample(self):
        now = time.time()
        metrics = self.mc.metrics
        pid = metrics.get("pid") if metrics.get("running") else None
        previous = self.previous if self.previous.get("pid") == pid else {"t": self.previous.get("t"),
                                                                         "host": self.previous.get("host")}
        elapsed = now - previous["t"] if previous.get("t") else None
        current = {"t": now, "pid": pid}
        point = {"t": round(now, 1)}
        host = self.native.host_cpu()
        if host:
            current["host"] = host
            if previous.get("host"):
                delta = [(after - before) % 2 ** 32 for after, before in zip(host, previous["host"])]
                if sum(delta):
                    point["sys"] = round(100 * (sum(delta) - delta[2]) / sum(delta), 1)
        memory = self.native.host_memory()
        load = os.getloadavg()
        point["load"] = round(load[0], 2)
        if memory["memFree"] is not None:
            point["memFree"] = memory["memFree"]
        if memory["swapUsed"] is not None:
            point["swap"] = memory["swapUsed"]
        system = {**memory, "load": [round(value, 2) for value in load], "cores": os.cpu_count(),
                  "diskFree": metrics.get("diskFree"), "diskTotal": metrics.get("diskTotal")}
        threads_view, jvm = {}, {}
        if pid:
            task = self.native.task(pid)
            if task:
                current["task"] = task
                point["rss"] = task["rss"]
                if previous.get("task") and elapsed:
                    point["cpu"] = round(max(0, task["cpu"] - previous["task"]["cpu"]) / 1e9 / elapsed * 100, 1)
                    point["pageins"] = round(max(0, task["pageins"] - previous["task"]["pageins"]) / elapsed, 1)
            threads = self.native.threads(pid)
            current["threads"] = threads
            if previous.get("threads") and elapsed:
                groups, busiest = Counter(), []
                for handle, (name, used) in threads.items():
                    before = previous["threads"].get(handle)
                    if before:
                        share = max(0.0, (used - before[1]) / 1e9 / elapsed * 100)
                        groups[thread_group(name)] += share
                        busiest.append((share, name))
                busiest.sort(reverse=True)
                point["main"] = round(groups.get("主线程", 0.0), 1)
                threads_view = {"count": len(threads),
                                "groups": [{"name": name, "cpu": round(value, 1)}
                                           for name, value in groups.most_common()],
                                "top": [{"name": name, "cpu": round(value, 1)} for value, name in busiest[:10]]}
            perf = self.perf.read(pid)
            if perf:
                current["perf"] = perf
                point.update(heap=perf["heapUsed"], heapC=perf["heapCommitted"], old=perf["oldUsed"])
                old = previous.get("perf")
                if old and elapsed:
                    pause, count = perf["gcMs"] - old["gcMs"], perf["gcCount"] - old["gcCount"]
                    point["gc"] = round(max(0.0, pause), 1)
                    point["sp"] = round(max(0.0, perf["safepointMs"] - old["safepointMs"]), 1)
                    if count > 0 and pause / count >= 250:
                        self.event("gc", "warn", f"GC 停顿约 {pause / count:.0f} ms",
                                   f"{count} 次回收，原因：{perf['lastCause']}", key="gc-pause", every=60)
                    if perf["fullCount"] > old["fullCount"]:
                        self.event("gc", "bad", "发生 Full GC，服务器会整体停顿",
                                   f"累计停顿 {pause:.0f} ms，原因：{perf['lastCause']}")
                jvm = {key: perf[key] for key in ("heapUsed", "heapCommitted", "heapMax", "oldUsed", "metaspace",
                                                  "threads", "lastCause", "policy", "started")}
                jvm["collectors"] = [{"name": item["name"], "count": item["count"], "ms": round(item["ms"])}
                                     for item in perf["collectors"]]
        with self.lock:
            tick = self.tick
            if tick and now - tick.get("t", 0) < 25:
                point.update({key: tick[key] for key in ("mspt", "p50", "p95", "p99") if key in tick})
            elif self.spark.get("mspt10s") and now - self.spark.get("msptAt", 0) < 40:
                point.update(mspt=self.spark["mspt10s"][1], p95=self.spark["mspt10s"][2])
            tps = self.current_tps(now)
            if tps is not None:
                point["tps"] = tps
            if self.ping.get("now") and now - self.ping["t"] < 90:
                point["ping"], point["pingMax"] = self.ping["now"][1], self.ping["now"][3]
            probes = self.network["probes"]
            if probes and probes[-1]["ok"] and now - probes[-1]["t"] < 90:
                point["probe"] = probes[-1]["ms"]
            if metrics.get("ready"):
                point["players"] = metrics.get("online")
            point["warn"], point["error"] = self.counts["WARN"], self.counts["ERROR"]
            self.counts = Counter()
            if self.previous.get("pid") and not pid and metrics.get("time"):
                self.mc.crashed("进程意外退出")
            self.previous = current
            self.ring.append(point)
            self.system = system
            if pid:
                self.threads, self.jvm = threads_view or self.threads, jvm or self.jvm
            else:
                self.threads, self.jvm = {}, {}
        self.aggregate(point)

    def current_tps(self, now):
        overall = (self.dimensions.get("overall") or {}) if now - self.dimensions.get("t", 0) < 30 else {}
        if overall.get("tps") is not None:
            return overall["tps"]
        if self.tick.get("mspt") and now - self.tick.get("t", 0) < 25:
            return round(min(20.0, 1000 / self.tick["mspt"]), 2) if self.tick["mspt"] > 0 else 20.0
        if self.spark.get("tps") and now - self.spark.get("tpsAt", 0) < 90:
            return self.spark["tps"][0]
        return None

    def aggregate(self, point):
        minute = int(point["t"] // 60)
        if self.minute is None:
            self.minute = minute
        if minute == self.minute:
            return
        start = self.minute * 60
        self.minute = minute
        with self.lock:
            rows = [item for item in self.ring if start <= item["t"] < start + 60]
        data = {}
        for key in NUMERIC:
            values = [item[key] for item in rows if item.get(key) is not None]
            if values:
                data[key] = round(sum(values) / len(values), 2)
                data[key + "_max"] = max(values)
                data[key + "_min"] = min(values)
                data[key + "_sum"] = round(sum(values), 2)
        if not data:
            return
        with self.mc.database() as db:
            db.execute("INSERT OR REPLACE INTO metric_minutes VALUES(?,?)",
                       (start, json.dumps(data, separators=(",", ":"))))
            if time.time() - self.pruned > 3600:
                self.pruned = time.time()
                db.execute("DELETE FROM metric_minutes WHERE t<?", (int(time.time() - HISTORY_SECONDS),))
                db.execute("DELETE FROM events WHERE t<?", (time.time() - EVENT_SECONDS,))
                db.execute("DELETE FROM stack_samples WHERE id NOT IN "
                           "(SELECT id FROM stack_samples ORDER BY created DESC LIMIT 30)")

    def minute_rows(self, start, end):
        with self.mc.database() as db:
            rows = db.execute("SELECT t,data FROM metric_minutes WHERE t>=? AND t<=? ORDER BY t",
                              (int(start), int(end))).fetchall()
        return [(row["t"], json.loads(row["data"])) for row in rows]

    def history(self, seconds):
        seconds = max(60, min(7 * 86400, int(seconds)))
        now = time.time()
        start = now - seconds
        if seconds <= 3600:
            with self.lock:
                points = [dict(point) for point in self.ring if point["t"] >= start]
            step = SAMPLE_SECONDS
        else:
            points = []
            for moment, data in self.minute_rows(start, now):
                point = {"t": moment + 30}
                for key in NUMERIC:
                    if key in data:
                        suffix = "_max" if key in PEAK_KEYS else "_min" if key in DIP_KEYS else ""
                        point[key] = data.get(key + suffix, data[key])
                points.append(point)
            step = 60
        points = downsample(points, 720)
        if len(points) > 1:
            step = max(step, round((points[-1]["t"] - points[0]["t"]) / max(1, len(points) - 1)))
        return {"range": seconds, "step": step, "points": points, "events": self.query_events(start, now)}

    def history_table(self, minutes, end=None):
        minutes = max(1, min(10080, int(minutes)))
        end = end or time.time()
        start = end - minutes * 60
        rows = self.minute_rows(start, end)
        size = max(1, math.ceil(len(rows) / 180))
        table = []
        for index in range(0, len(rows), size):
            bucket = rows[index:index + size]

            def pick(key, mode="avg", digits=1):
                values = [data.get(key + {"avg": "", "max": "_max", "min": "_min", "sum": "_sum"}[mode])
                          for _, data in bucket]
                values = [value for value in values if value is not None]
                if not values:
                    return None
                value = (max(values) if mode == "max" else min(values) if mode == "min"
                         else sum(values) if mode == "sum" else sum(values) / len(values))
                return round(value, digits)

            heap = pick("heap", "max", 0)
            table.append({
                "time": datetime.fromtimestamp(bucket[0][0]).strftime("%m-%d %H:%M"),
                "minutes": len(bucket), "tps_min": pick("tps", "min", 2), "mspt": pick("mspt"),
                "mspt_max": pick("mspt", "max"), "p99_max": pick("p99", "max"), "main_cpu": pick("main"),
                "gc_ms": pick("gc", "sum", 0), "gc_max": pick("gc", "max", 0),
                "heap_gib": round(heap / 2 ** 30, 2) if heap else None, "ping": pick("ping", digits=0),
                "ping_max": pick("pingMax", "max", 0), "probe_ms": pick("probe", digits=0),
                "players_max": pick("players", "max", 0), "system_cpu": pick("sys"),
                "mem_free_min": pick("memFree", "min", 0), "warn": pick("warn", "sum", 0),
                "error": pick("error", "sum", 0)})
        events = self.query_events(start, end, limit=120)
        return {"from": datetime.fromtimestamp(start).isoformat(timespec="minutes"),
                "to": datetime.fromtimestamp(end).isoformat(timespec="minutes"),
                "rows": table, "events": [self.event_view(item) for item in events],
                "note": "每行是该时间段的汇总；没有数据的时间段表示面板当时未采集。"}

    @staticmethod
    def event_view(item):
        return {"time": datetime.fromtimestamp(item["t"]).strftime("%m-%d %H:%M:%S"), "kind": item["kind"],
                "level": item["level"], "title": item["title"], "detail": item["detail"]}

    def log_loop(self):
        if self.logs.inode is None:
            self.logs.replay()
            self.flush_events()
        while not self.mc.shutdown.is_set():
            self.logs.poll()
            now = time.time()
            with self.lock:
                if self.pending_entities and now - self.pending_entities["t"] > 2:
                    self.finish_entities()
                if self.pending_dimensions and now - self.pending_dimensions["t"] > 3:
                    self.publish_dimensions(self.pending_dimensions["rows"], self.pending_dimensions["t"])
                    self.pending_dimensions = None
                job = self.spark_job
                if job.get("running") and now > job["started"] + job["seconds"] + 120:
                    job.update(running=False, error="没有在日志中看到 Spark 结果链接")
            self.mc.shutdown.wait(1)

    def on_record(self, record, replay=False):
        text, moment, level = record["text"], record["t"], record["level"]
        first = record["lines"][0]
        with self.lock:
            if not replay and level in ("WARN", "ERROR"):
                self.counts[level] += 1
            if self.pending_entities and record["thread"] == "Server thread" and \
                    not ENTITY_TYPE.fullmatch(first.strip()) and not ENTITY_CHUNK.fullmatch(first.strip()):
                self.finish_entities()
            if "[⚡]" in text or record["thread"].startswith("spark-"):
                self.parse_spark(text, moment, replay)
                return
            match = CANT_KEEP_UP.search(first)
            if match:
                behind = int(match[1])
                self.event("lag", "bad" if behind >= 5000 else "warn",
                           f"服务器跟不上：落后 {behind} ms（{match[2]} tick）", "Minecraft 报告 Can't keep up",
                           t=moment)
                return
            if level == "ERROR":
                signature = record["logger"] + ":" + re.sub(r"\d+", "#", first)[:90]
                self.event("error", "warn", f"错误日志 · {record['logger'].rsplit('.', 1)[-1].rstrip('/')}",
                           first[:400], t=moment, key=signature, every=600)
            for pattern, handler in ((JOINED, self.on_join), (LEFT, self.on_leave), (LOST, self.on_lost)):
                match = pattern.match(first)
                if match:
                    handler(match, moment)
                    return
            match = STARTED.match(first)
            if match:
                self.players.clear()
                self.event("server", "info", f"服务器启动完成，用时 {float(match[1]):.0f} 秒", t=moment)
                return
            if first.startswith("This crash report has been saved to:"):
                path = first.partition(":")[2].strip()
                detail = crash_summary(path)
                self.event("server", "bad", "服务器崩溃", detail or path, t=moment)
                if not replay:
                    self.mc.crashed(Path(path).name)
                return
            if first == "Stopping the server" and not replay:
                self.mc.intentional_until = time.monotonic() + 300
            if first == "Stopping server":
                self.players.clear()
                self.tick, self.dimensions = {}, {}
                self.event("server", "info", "服务器正在关闭", t=moment)
                return
            if "A single server tick took" in first:
                self.event("lag", "bad", "看门狗：单个 tick 卡死", first[:400], t=moment)
                return
            if TICK_AVERAGE.search(text) or TICK_PERCENTILES.search(text) or TICK_STATE.search(first):
                self.parse_tick(text, moment)
                return
            match = DIMENSION_LINE.fullmatch(first.strip())
            if match:
                if not self.pending_dimensions or moment - self.pending_dimensions["t"] > 2:
                    self.pending_dimensions = {"t": moment, "rows": []}
                self.pending_dimensions["rows"].append(self.dimension_row(match))
                if match[1].strip() == "Overall":
                    self.publish_dimensions(self.pending_dimensions["rows"], moment)
                    self.pending_dimensions = None
                return
            match = ENTITY_TOTAL.fullmatch(first.strip())
            if match:
                self.pending_entities = {"t": moment, "filter": match[1], "total": int(match[2]), "rows": []}
                return
            if self.pending_entities and record["thread"] == "Server thread":
                self.entity_row(first.strip(), self.pending_entities)
                return
            match = PLAYER_LIST.search(first)
            if match:
                self.parse_list(first)

    def on_join(self, match, moment):
        self.players[match[1]] = {"since": moment}
        self.event("player", "info", f"{match[1]} 加入游戏", t=moment)

    def on_leave(self, match, moment):
        self.players.pop(match[1], None)
        self.event("player", "info", f"{match[1]} 离开游戏", t=moment)

    def on_lost(self, match, moment):
        reason = match[2].strip()
        if reason == "Disconnected":
            return
        label = "连接超时" if reason == "Timed out" else reason[:120]
        self.event("network", "warn", f"{match[1]} 掉线：{label}", reason, t=moment)

    def parse_spark(self, text, moment, replay):
        for raw in text.split("\n"):
            line = raw.replace("[⚡]", "").strip().lstrip(">").strip()
            if not line:
                continue
            url = SPARK_URL.search(line)
            if url:
                job = self.spark_job
                if job.get("running") and moment >= job["started"] - 5:
                    job.update(running=False, url=url[0], finished=moment)
                self.event("profiler", "info", "Spark 性能报告已生成", url[0], t=moment)
                continue
            if "already running" in line.lower() or "written to" in line.lower():
                if self.spark_job.get("running"):
                    self.spark_job.update(running=False, error=line[:200])
                continue
            header = ("tps" if line.startswith("TPS from last") else "mspt" if line.startswith("Tick durations")
                      else "cpu" if line.startswith("CPU usage from last") else "ping"
                      if line.startswith("Average Pings") else "skip" if line.endswith(":") else None)
            if header:
                self.spark_state = header if header != "skip" else None
                continue
            match = PLAYER_PING.search(line)
            if match:
                if match[1] in self.players:
                    self.players[match[1]].update(ping=int(match[2]), pingAt=moment)
                continue
            state = self.spark_state
            if state == "tps":
                values = numbers(line)
                if len(values) >= 5:
                    self.spark.update(tps=values[:5], tpsAt=moment)
                self.spark_state = None
            elif state == "mspt":
                groups = [[float(value) for value in group] for group in
                          re.findall(r"([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)", line)]
                if groups:
                    self.spark.update(mspt10s=groups[0], mspt1m=groups[-1], msptAt=moment)
                self.spark_state = None
            elif state == "cpu":
                values = numbers(line)
                if line.endswith("(system)"):
                    self.spark["cpuSystem"] = values[:3]
                elif line.endswith("(process)"):
                    self.spark["cpuProcess"] = values[:3]
                    self.spark_state = None
            elif state == "ping":
                groups = [[int(value) for value in group] for group in PING_GROUPS.findall(line)]
                if groups:
                    self.ping = {"now": groups[0], "recent": groups[-1], "t": moment}
                    if not replay and groups[0][3] >= 1000:
                        self.event("network", "warn", f"玩家延迟尖峰：最高 {groups[0][3]} ms",
                                   f"中位数 {groups[0][1]} ms", key="ping-spike", every=300)
                self.spark_state = None

    def parse_tick(self, text, moment):
        average = TICK_AVERAGE.search(text)
        percentiles = TICK_PERCENTILES.search(text)
        state = TICK_STATE.search(text)
        tick = self.tick if moment - self.tick.get("t", 0) < 3 else {}
        if average:
            tick["mspt"] = float(average[1])
        if percentiles:
            tick.update(p50=float(percentiles[1]), p95=float(percentiles[2]), p99=float(percentiles[3]),
                        samples=int(percentiles[4]))
        if state:
            tick["state"] = state[1]
        tick["t"] = moment
        self.tick = tick
        if not percentiles:
            return
        if tick.get("p99", 0) >= 150 or tick.get("mspt", 0) >= 50:
            self.event("lag", "bad" if tick.get("mspt", 0) >= 50 else "warn",
                       f"tick 耗时超标：平均 {tick.get('mspt', 0):.1f} ms，P99 {tick['p99']:.0f} ms",
                       "最近 100 个 tick 的统计", t=moment, key="tick-slow", every=120)

    def dimension_row(self, match):
        name = match[1].strip()
        return {"name": name, "id": self.dimension_ids.get(name), "tps": float(match[2]), "ms": float(match[3])}

    def publish_dimensions(self, rows, moment):
        overall = next((row for row in rows if row["name"] == "Overall"), None)
        rows = sorted((row for row in rows if row["name"] != "Overall"), key=lambda row: -row["ms"])
        self.dimensions = {"t": moment, "overall": overall, "rows": rows}

    def entity_row(self, text, block):
        match = ENTITY_TYPE.fullmatch(text)
        if match:
            block["rows"].append({"type": match[2], "count": int(match[1])})
            return
        match = ENTITY_CHUNK.fullmatch(text)
        if match:
            x, z = int(match[2]), int(match[3])
            block["rows"].append({"chunk": [x, z], "block": [x * 16 + 8, z * 16 + 8], "count": int(match[1])})

    def expected_dimension(self, moment):
        for issued, dimension in reversed(self.issued_entities):
            if 0 <= moment - issued < 5:
                return dimension
        return None

    def finish_entities(self):
        block, self.pending_entities = self.pending_entities, None
        if not block:
            return
        dimension = block.get("dimension") or self.expected_dimension(block["t"])
        result = {"t": block["t"], "dimension": dimension or "unknown", "filter": block["filter"] or "*",
                  "total": block["total"], "rows": block["rows"][:60]}
        if not block["filter"] and dimension:
            self.entities[dimension] = result
        for waiter in list(self.entity_waiters):
            if block["t"] >= waiter["after"] - 1:
                waiter["result"] = result
                waiter["event"].set()
                self.entity_waiters.remove(waiter)

    def parse_entities(self, text, dimension, filter_=None):
        total = ENTITY_TOTAL.search(text)
        block = {"t": time.time(), "dimension": dimension, "filter": filter_ if filter_ not in (None, "*") else None,
                 "total": int(total[2]) if total else 0, "rows": []}
        if block["filter"] is None:
            block["rows"] = [{"type": kind, "count": int(count)} for count, kind in ENTITY_TYPE.findall(text)]
        else:
            for count, x, z in ENTITY_CHUNK.findall(text):
                block["rows"].append({"chunk": [int(x), int(z)], "block": [int(x) * 16 + 8, int(z) * 16 + 8],
                                      "count": int(count)})
        result = {"t": block["t"], "dimension": dimension, "filter": filter_ or "*", "total": block["total"],
                  "rows": block["rows"][:60]}
        if "No entities found" in text or "Invalid" in text or "Unknown" in text:
            result["message"] = text[:300]
        if block["filter"] is None and total:
            with self.lock:
                self.entities[dimension] = result
        return result

    def parse_list(self, text):
        match = PLAYER_LIST.search(text)
        if not match:
            return
        names = [name.strip() for name in match[3].split(",") if PLAYER.fullmatch(name.strip())]
        for name in names:
            self.players.setdefault(name, {"since": None})
        for name in list(self.players):
            if name not in names:
                self.players.pop(name)

    def flag_lines(self, lines):
        flags = []
        current = False
        for line in lines:
            match = RECORD.match(line)
            if match:
                moment = log_time(match)
                message = match[11]
                current = any(pattern.search(line if kind == "ping" else message)
                              and (moment < self.started or
                                   any(0 <= moment - issued < 6 for issued in self.issued[kind]))
                              for kind, pattern in MONITOR_PATTERNS.items())
            flags.append(current)
        return flags

    def issue(self, kind, command):
        self.mc.send_console(command, "monitor")
        moment = time.time()
        self.issued[kind].append(moment)
        return moment

    def refresh_rcon(self):
        if self.rcon is not None or time.monotonic() - self.rcon_checked < 30:
            return
        self.rcon_checked = time.monotonic()
        root = self.mc.root
        client = None
        properties = self.mc.properties()
        password = properties.get("rcon.password")
        if properties.get("enable-rcon") != "true" or not password:
            self.rcon_status = {"state": "disabled", "detail": "server.properties 未启用 RCON，使用控制台采样"}
            return
        if not self.mc.metrics.get("ready"):
            self.rcon_status = {"state": "waiting", "detail": "等待服务器启动"}
            self.rcon_checked = time.monotonic() - 25
            return
        try:
            port = int(properties.get("rcon.port") or self.mc.config["rcon_port"])
            if not 1 <= port <= 65535:
                raise ValueError("RCON port")
            if any(ord(char) < 32 for char in password) or len(password.encode()) > 1024:
                raise ValueError("RCON password")
            client = Rcon(port, password)
            client.connect()
        except PermissionError as exc:
            if client:
                client.close()
            self.rcon_status = {"state": "error", "detail": str(exc)}
            return
        except (OSError, ValueError, struct.error):
            if client:
                client.close()
            self.rcon_status = {"state": "pending", "detail": "已在配置中启用，服务器重启后生效；当前使用控制台采样"}
            return
        with self.lock:
            if root != self.mc.root:
                client.close()
                return
            self.rcon = client
        self.rcon_status = {"state": "connected", "detail": f"通过本机 RCON 127.0.0.1:{port} 采样，不写入日志"}

    def rcon_command(self, command, strict=False):
        client = self.rcon
        if client is None:
            return None
        try:
            return client.command(command)
        except (OSError, struct.error) as exc:
            client.close()
            with self.lock:
                if self.rcon is client:
                    self.rcon = None
                    self.rcon_checked = float("-inf")
                    self.rcon_status = {"state": "error", "detail": "RCON 连接中断，正在重连"}
            if strict:
                raise PanelError("RCON 响应中断，命令可能已经执行，请核对后再试", 503) from exc
            return None

    def probe_loop(self):
        while not self.mc.shutdown.is_set():
            self.refresh_rcon()
            if self.mc.metrics.get("ready"):
                with contextlib.suppress(PanelError):
                    self.run_probes()
            self.mc.shutdown.wait(1)

    def switch_instance(self, entry, caps):
        with self.lock:
            if self.rcon:
                self.rcon.close()
            self.rcon = None
            self.rcon_checked = float("-inf")
            self.rcon_status = {"state": "waiting", "detail": "等待服务器启动"}
            self.instance, self.caps = {key: entry.get(key) for key in ("id", "name", "type", "mc")}, caps
            self.tick, self.spark, self.spark_state, self.ping = {}, {}, None, {}
            self.dimensions, self.dimension_ids, self.entities, self.players = {}, {}, {}, {}
            self.pending_dimensions = self.pending_entities = None
            self.previous, self.threads, self.jvm = {}, {}, {}
            for issued in self.issued.values():
                issued.clear()
            self.issued_entities.clear()
            self.due_times = {key: value for key, value in self.due_times.items()
                              if key in ("public-probe", "route", "tunnel-log")}
            self.started = time.time()
            self.logs = LogWatcher(self, self.mc.log)
            with contextlib.suppress(OSError, ValueError):
                with self.logs.open() as log:
                    info = os.fstat(log.fileno())
                    self.logs.inode, self.logs.offset = info.st_ino, info.st_size
        self.event("server", "info", f"切换到「{entry.get('name')}」", entry.get("mc") or "")

    def run_probes(self):
        active = bool(self.mc.metrics.get("online"))
        caps = self.caps
        if self.rcon is not None:
            if caps["tickQuery"] and self.due("tick", 5):
                text = self.rcon_command("tick query")
                if text:
                    with self.lock:
                        self.parse_tick(text, time.time())
            if caps["neoforge"] and self.due("dims", 10):
                text = self.rcon_command("neoforge tps")
                if text:
                    rows = [self.dimension_row(match) for match in DIMENSION_LINE.finditer(text)]
                    with self.lock:
                        self.publish_dimensions(rows, time.time())
            if self.due("list", 10):
                text = self.rcon_command("list")
                if text:
                    with self.lock:
                        self.parse_list(text)
            if caps["neoforge"] and self.due("ids", 900):
                self.map_dimensions()
            if caps["neoforge"] and self.due("entities", 60 if active else 300):
                for dimension in self.entity_targets():
                    text = self.rcon_command(f'neoforge entity list "*" {dimension}')
                    if text:
                        self.parse_entities(text, dimension)
        else:
            if caps["tickQuery"] and self.due("tick", 15 if active else 60):
                self.issue("tick", "tick query")
            if caps["neoforge"] and self.due("dims", 120 if active else 600):
                self.issue("dims", "neoforge tps")
            if active and self.due("list", 60):
                self.issue("list", "list")
            if caps["neoforge"] and self.due("entities", 300 if active else 1800):
                self.issued_entities.append((self.issue("entities", "neoforge entity list"), "minecraft:overworld"))
        if not caps["tickQuery"] and caps["spark"] and self.due("spark-tps", 15 if active else 60):
            self.issue("spark", "spark tps")
        if not caps["spark"]:
            return
        if active and self.due("ping", 30):
            self.issue("ping", "spark ping")
        if active and self.due("player-ping", 60):
            with self.lock:
                names = [name for name in self.players if PLAYER.fullmatch(name)][:20]
            for name in names:
                self.issue("ping", f"spark ping --player {name}")

    def dimension_folders(self):
        found = {"minecraft:overworld", "minecraft:the_nether", "minecraft:the_end"}
        base = self.mc.root / "world" / "dimensions"
        with contextlib.suppress(OSError):
            for namespace in base.iterdir():
                if not namespace.is_dir():
                    continue
                for folder in namespace.iterdir():
                    if folder.is_dir():
                        found.add(f"{namespace.name}:{folder.name}")
                for folder in namespace.rglob("*"):
                    if folder.is_dir() and folder.name in ("region", "entities", "poi"):
                        path = folder.parent.relative_to(namespace).as_posix()
                        found.add(f"{namespace.name}:{path}")
        return sorted(item for item in found if DIMENSION_ID.fullmatch(item))

    def map_dimensions(self):
        mapping = {}
        for dimension in self.dimension_folders()[:80]:
            text = self.rcon_command(f"neoforge tps {dimension}")
            match = DIMENSION_LINE.search(text or "")
            if match:
                mapping[match[1].strip()] = dimension
        if mapping:
            with self.lock:
                self.dimension_ids = mapping
                for row in self.dimensions.get("rows", []):
                    row["id"] = mapping.get(row["name"])

    def entity_targets(self):
        with self.lock:
            rows = self.dimensions.get("rows", [])
            targets = ["minecraft:overworld"] + [row["id"] for row in rows[:4] if row.get("id")]
        return list(dict.fromkeys(targets))

    def network_loop(self):
        while not self.mc.shutdown.is_set():
            if self.mc.config["frp_log_dir"]:
                self.check_frpc()
                if self.network["logReadable"] is not False or self.due("tunnel-log", 600):
                    self.read_tunnel_log()
            if self.due("public-probe", 30):
                self.public_probe()
            if self.mc.config["mihomo_socket"] and self.due("route", 60):
                self.check_route()
            self.mc.shutdown.wait(10)

    def check_frpc(self):
        try:
            running = subprocess.run(["pgrep", "-x", "frpc"], capture_output=True,
                                     timeout=3).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return
        before = self.network["frpc"]
        self.network["frpc"] = running
        if before is not None and before != running:
            self.event("tunnel", "info" if running else "bad",
                       "frpc 已恢复运行" if running else "frpc 进程已退出，外网无法连接")

    def read_tunnel_log(self):
        try:
            files = sorted(path for path in self.mc.config["frp_log_dir"].iterdir() if
                           path.suffix == ".log" and path.is_file() and not path.is_symlink())
        except FileNotFoundError:
            files = []
        except OSError:
            self.network["logReadable"] = False
            self.due_times["tunnel-log"] = time.monotonic()
            return
        if not files:
            self.network["logReadable"] = None
            return
        path = files[-1]
        network = self.network
        if network["logFile"] != str(path):
            network["logFile"], network["logOffset"] = str(path), 0
        try:
            with regular_file(path) as handle:
                if network["logOffset"] > os.fstat(handle.fileno()).st_size:
                    network["logOffset"] = 0
                handle.seek(network["logOffset"])
                data = handle.read(1 << 20)
        except (OSError, ValueError):
            network["logReadable"] = False
            return
        network["logReadable"] = True
        end = data.rfind(b"\n") + 1
        network["logOffset"] += end
        initial = network["logOffset"] == end and not network["log"]
        moment = time.time()
        for raw in data[:end].decode("utf-8", "replace").splitlines():
            service = FRP_SERVICE_RECORD.match(raw)
            frpc = WRAPPED_FRPC_RECORD.match(raw)
            direct = FRPC_RECORD.match(raw)
            levels = {"W": "warn", "E": "error", "D": "debug"}
            if direct:
                with contextlib.suppress(ValueError):
                    moment = datetime.strptime(direct[1], "%Y/%m/%d %H:%M:%S").timestamp()
                level, source, message = levels.get(direct[2], "info"), "frpc", direct[3]
            elif service:
                with contextlib.suppress(ValueError):
                    moment = datetime.strptime(service[1], "%Y-%m-%d %H:%M:%S").timestamp()
                level, source, message = service[2].lower(), service[3], service[4]
            elif frpc:
                if frpc[3]:
                    with contextlib.suppress(ValueError):
                        moment = datetime.strptime(frpc[3], "%Y/%m/%d %H:%M:%S").timestamp()
                code = frpc[4] or frpc[2][:1].upper()
                level = levels.get(code, "info")
                source, message = f"frpc/{frpc[1]}", frpc[5]
            else:
                continue
            if level == "debug":
                continue
            address = FRP_ADDRESS.search(message)
            if address and not self.mc.config["public_address"] and address[1] != network["address"]:
                network["address"] = address[1]
                with contextlib.suppress(OSError):
                    self.config_path.write_text(json.dumps({"address": address[1]}))
            message = SECRET.sub(r"\1" + REDACTED, message)
            serious = level in ("warn", "warning", "error") or re.search(r"失败|断开|重连|超时|错误|error|closed", message,
                                                                         re.I)
            entry = {"t": moment, "level": "warn" if serious else "info", "source": source, "text": message[:300]}
            network["log"].append(entry)
            if "隧道启动成功" in message and source.startswith("frpc"):
                self.event("tunnel", "info", "公网隧道已连接", network["address"] or "", t=moment)
            elif serious:
                self.event("tunnel", "warn", "公网隧道告警", message[:300], t=moment,
                           key="tunnel-" + message[:40], every=0 if initial else 60)

    def public_probe(self):
        address = self.network.get("address")
        if not address or ":" not in address:
            return
        result = {"t": time.time(), "address": address}
        try:
            host, port = host_port(address)
            result["ms"], result["online"] = status_probe(host, port)
            result["ok"] = True
        except (OSError, ValueError, EOFError) as exc:
            result.update(ok=False, error=type(exc).__name__)
        probes = self.network["probes"]
        previous = list(probes)[-2:]
        probes.append(result)
        if not result["ok"] and previous and previous[-1]["ok"] is False and \
                (len(previous) < 2 or previous[-2]["ok"]):
            self.event("network", "bad", "公网入口连续探测失败", f"{address}：{result['error']}")
        elif result["ok"] and len(previous) == 2 and not previous[-1]["ok"] and not previous[-2]["ok"]:
            self.event("network", "info", "公网入口已恢复", f"{address}，耗时 {result['ms']} ms")

    def check_route(self):
        routes = {}
        address = (self.network.get("address") or "").rpartition(":")[0].lower()
        domain = ".".join(address.split(".")[-2:]) if address.count(".") >= 1 else ""
        for path in (self.mc.config["mihomo_socket"],):
            try:
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.settimeout(3)
                    connection.connect(str(path))
                    connection.sendall(b"GET /connections HTTP/1.0\r\nHost: localhost\r\n\r\n")
                    data = bytearray()
                    while len(data) < 16 * 1024 * 1024:
                        part = connection.recv(65536)
                        if not part:
                            break
                        data += part
                body = json.loads(bytes(data).split(b"\r\n\r\n", 1)[1])
            except (OSError, ValueError, IndexError):
                continue
            for item in body.get("connections") or []:
                meta = item.get("metadata") or {}
                host = (meta.get("host") or "").lower()
                if meta.get("process") == "frpc" or (domain and (host == domain or host.endswith("." + domain))):
                    chains = item.get("chains") or ["?"]
                    rule = " ".join(filter(None, (item.get("rule"), item.get("rulePayload"))))
                    routes[chains[0]] = {"outbound": chains[0], "group": chains[-1], "rule": rule,
                                         "host": meta.get("host") or meta.get("destinationIP")}
            break
        self.network["route"] = next((item for item in routes.values() if item["outbound"] != "DIRECT"),
                                     next(iter(routes.values()), None))

    def start_stacks(self, seconds=10, actor="管理员"):
        seconds = max(3, min(30, int(seconds)))
        pid = self.mc.metrics.get("pid") if self.mc.metrics.get("running") else None
        if not pid:
            raise PanelError("服务器未运行，无法采样", 409)
        java = self.native.path(pid)
        jcmd = java.parent / "jcmd" if java else None
        if not jcmd or not jcmd.is_file():
            raise PanelError("找不到与服务器同版本的 jcmd", 503)
        with self.lock:
            if self.stack_job.get("running"):
                raise PanelError("卡顿快照正在采样，请稍候", 409)
            job = {"id": uuid.uuid4().hex, "running": True, "started": time.time(), "seconds": seconds,
                   "samples": 0, "result": self.stack_job.get("result")}
            self.stack_job = job
        thread = threading.Thread(target=self.run_stacks, args=(job, pid, jcmd, actor), daemon=True)
        thread.start()
        return job, thread

    def run_stacks(self, job, pid, jcmd, actor):
        samples = []
        until = time.monotonic() + job["seconds"]
        try:
            while time.monotonic() < until and not self.mc.shutdown.is_set():
                started = time.monotonic()
                output = subprocess.run([str(jcmd), str(pid), "Thread.print"], capture_output=True, text=True,
                                        timeout=10).stdout
                frames = server_frames(output)
                if frames is not None:
                    samples.append(frames)
                    job["samples"] = len(samples)
                self.mc.shutdown.wait(max(0.0, 0.25 - (time.monotonic() - started)))
            if not samples:
                raise PanelError("没有采到 Server thread 的调用栈")
            result = analyze_stacks(samples)
            with self.lock:
                window = [point for point in self.ring if point["t"] >= job["started"]]
            for key in ("mspt", "main", "gc"):
                values = [point[key] for point in window if point.get(key) is not None]
                if values:
                    result[key] = round(sum(values) / len(values) if key != "gc" else sum(values), 1)
            result.update(id=job["id"], created=job["started"], seconds=job["seconds"])
            with self.mc.database() as db:
                db.execute("INSERT INTO stack_samples VALUES(?,?,?)",
                           (job["id"], int(job["started"]), json.dumps(result, ensure_ascii=False)))
            top = result["categories"][0]["name"] if result["categories"] else "空闲"
            self.event("diagnosis", "info", f"卡顿快照：主线程忙碌 {result['busyPct']:.0f}%，主要在「{top}」",
                       "、".join(item["mod"] for item in result["mods"][:3]))
            job.update(running=False, result=result)
            self.mc.audit(actor, "stack_sample", f"{job['seconds']}s")
        except (OSError, subprocess.SubprocessError, PanelError) as exc:
            job.update(running=False, error=str(exc) if isinstance(exc, PanelError) else "调用栈采样失败")

    def stack_history(self):
        with self.mc.database() as db:
            rows = db.execute("SELECT data FROM stack_samples ORDER BY created DESC LIMIT 12").fetchall()
        result = []
        for row in rows:
            data = json.loads(row["data"])
            result.append({key: data.get(key) for key in ("id", "created", "seconds", "samples", "busyPct", "mspt")}
                          | {"top": data["categories"][0]["name"] if data.get("categories") else "空闲"})
        return result

    def stack_result(self, identifier):
        with self.mc.database() as db:
            row = db.execute("SELECT data FROM stack_samples WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise PanelError("找不到这次卡顿快照", 404)
        return json.loads(row["data"])

    def start_spark(self, mode, actor):
        if not self.mc.metrics.get("ready"):
            raise PanelError("服务器尚未就绪", 409)
        with self.lock:
            if self.spark_job.get("running"):
                raise PanelError("Spark 分析正在进行", 409)
            seconds = 60 if mode == "spikes" else 30
            command = f"spark profiler start --timeout {seconds}"
            if mode == "spikes":
                command += " --only-ticks-over 100"
            self.mc.send_console(command, actor)
            self.spark_job = {"running": True, "mode": mode, "started": time.time(), "seconds": seconds,
                              "url": None, "error": None}
            return dict(self.spark_job)

    def entity_counts(self, dimension="", filter_=""):
        if not self.caps["neoforge"]:
            raise PanelError("当前服务端不是 NeoForge，没有 neoforge entity list 命令", 409)
        dimension, filter_ = (dimension or "").strip(), (filter_ or "").strip()
        if dimension and not DIMENSION_ID.fullmatch(dimension):
            raise PanelError("维度 ID 格式应类似 minecraft:overworld")
        if filter_ and not ENTITY_FILTER.fullmatch(filter_):
            raise PanelError("实体过滤格式应类似 minecraft:item 或 *")
        if dimension:
            command = f'neoforge entity list "{filter_ or "*"}" {dimension}'
        elif filter_ and filter_ != "*":
            command = f'neoforge entity list "{filter_}"'
        else:
            command = "neoforge entity list"
        target = dimension or "minecraft:overworld"
        text = self.rcon_command(command)
        if text is not None:
            return self.parse_entities(text, target, filter_ or None)
        waiter = {"after": time.time(), "event": threading.Event(), "result": None}
        with self.lock:
            self.entity_waiters.append(waiter)
        self.issued_entities.append((self.issue("entities", command), target))
        if not waiter["event"].wait(5):
            with self.lock:
                with contextlib.suppress(ValueError):
                    self.entity_waiters.remove(waiter)
            return {"dimension": target, "filter": filter_ or "*", "rows": [],
                    "message": "没有在日志中读到结果，可能该维度没有此类实体或命令有误，可用 logs 核对"}
        return waiter["result"]

    def console(self, command, actor):
        with self.mc.console_operation():
            return self.send_admin_command(command, actor)

    def send_admin_command(self, command, actor):
        command = self.mc.clean_command(command)
        name = command.split()[0].lower()
        if self.rcon is not None and name not in ("spark", "stop", "minecraft:stop"):
            text = self.rcon_command(command, strict=True)
            if text is not None:
                detail = name if re.fullmatch(r"[a-z0-9_:.+-]{1,80}", name) else "[命令]"
                self.mc.audit(actor, "console", detail)
                return {"sent": True, "command": command, "output": text[:20000], "via": "rcon"}
        result = self.mc.send_console(command, actor)
        result["note"] = "命令已写入控制台，结果需用 logs 读取"
        return result

    def label(self, dimension):
        return next((name for name, value in self.dimension_ids.items() if value == dimension), dimension)

    def diagnose(self):
        now = time.time()
        metrics = self.mc.metrics
        with self.lock:
            minute = [point for point in self.ring if point["t"] >= now - 60]
            dims = dict(self.dimensions)
            entities = {key: dict(value) for key, value in self.entities.items()}
            ping = dict(self.ping)
            events = [item for item in self.events if item["t"] >= now - 900]
            stack = (self.stack_job or {}).get("result")
            jvm, system = dict(self.jvm), dict(self.system)
            probes = list(self.network["probes"])[-3:]
            route, frpc = self.network["route"], self.network["frpc"]
        findings = []

        def add(area, level, title, detail=""):
            findings.append({"area": area, "level": level, "title": title, "detail": detail})

        def values(key):
            return [point[key] for point in minute if point.get(key) is not None]

        def average(key):
            found = values(key)
            return sum(found) / len(found) if found else None

        def peak(key):
            found = values(key)
            return max(found) if found else None

        lanes = {"server": "ok", "network": "ok", "system": "ok"}
        tps_values = values("tps")
        tps = min(tps_values) if tps_values else None
        mspt, p95, p99, main = average("mspt"), peak("p95"), peak("p99"), average("main")
        if not metrics.get("running"):
            lanes["server"] = "bad"
            add("server", "bad", "Minecraft 服务器未运行", "可在实例控制台启动。")
        elif not metrics.get("ready"):
            lanes["server"] = "warn"
            add("server", "warn", "服务器正在启动", "状态查询尚未响应，启动完成后才开始 tick 采样。")
        else:
            lag = [item for item in events if item["kind"] == "lag" and item["t"] >= now - 300]
            if mspt is None and tps is None:
                lanes["server"] = "unknown"
                add("server", "info", "等待 tick 采样", "首次采样需要十几秒。")
            elif (tps is not None and tps < 18) or (mspt is not None and mspt > 50):
                lanes["server"] = "bad"
                add("server", "bad", f"服务端 tick 超时：TPS {tps if tps is not None else '—'}，"
                                     f"平均 MSPT {mspt or 0:.1f} ms",
                    "每个 tick 的预算是 50 ms，超过后整个世界会变慢，玩家会感到方块、生物和机器反应迟钝。")
            elif (p99 or 0) >= 150 or (p95 or 0) > 50 or (mspt or 0) > 40 or lag:
                lanes["server"] = "warn"
                add("server", "warn", f"服务端偶发卡顿：P95 {p95 or 0:.0f} ms，P99 {p99 or 0:.0f} ms",
                    "平均值还在预算内，但有 tick 超过 50 ms，玩家会感到间歇性顿挫。"
                    + (f" 最近 5 分钟有 {len(lag)} 次卡顿记录。" if lag else ""))
            if lanes["server"] in ("warn", "bad") or (mspt or 0) > 30:
                overall = dims.get("overall")
                rows = dims.get("rows") or []
                if rows and overall and overall.get("ms") and now - dims.get("t", 0) < 300:
                    top = rows[0]
                    share = top["ms"] / overall["ms"]
                    if share >= 0.4:
                        add("server", "warn" if lanes["server"] != "ok" else "info",
                            f"主要负载在「{top['name']}」：{top['ms']:.1f} ms/tick，占 {share:.0%}",
                            "查看下方该维度的实体统计，或运行卡顿快照定位具体模组。")
                if main is not None and main >= 85:
                    add("server", "warn", f"主线程 CPU 接近满载：{main:.0f}%",
                        "tick 本身计算量过大，常见原因是实体、方块实体、机器或红石过多。")
                elif main is not None and mspt and mspt > 50 and main < 60:
                    add("server", "warn", f"tick 超时但主线程 CPU 只有 {main:.0f}%",
                        "主线程大部分时间在等待，常见于区块加载或生成、磁盘读写和 GC 停顿。")
            for dimension, info in entities.items():
                if now - info.get("t", 0) > 900:
                    continue
                counts = {row.get("type"): row["count"] for row in info.get("rows", []) if row.get("type")}
                items, orbs = counts.get("minecraft:item", 0), counts.get("minecraft:experience_orb", 0)
                name = self.label(dimension)
                if info.get("total", 0) >= 3000:
                    add("server", "warn", f"「{name}」实体过多：{info['total']} 个", "实体越多，每个 tick 越重。")
                if items >= 400 or orbs >= 400:
                    add("server", "warn", f"「{name}」掉落物或经验球堆积：掉落物 {items}，经验球 {orbs}",
                        "可用 entity_counts 按区块定位后再清理。")
            gc_values = values("gc")
            gc_total, gc_peak = sum(gc_values), max(gc_values) if gc_values else 0
            if gc_peak >= 200 or gc_total >= 2000:
                add("server", "warn", f"GC 停顿偏长：1 分钟内累计 {gc_total:.0f} ms，单个采样区间最高 {gc_peak:.0f} ms",
                    "GC 停顿时整个服务器暂停，玩家会感到瞬间卡住。")
            if jvm.get("heapMax") and jvm.get("oldUsed") and jvm["oldUsed"] / jvm["heapMax"] >= 0.85:
                add("server", "warn", f"Java 老年代占用 {jvm['oldUsed'] / jvm['heapMax']:.0%}",
                    "内存接近 -Xmx 上限，GC 会越来越频繁，严重时触发 Full GC。")
            crashes = [item for item in self.events if item["title"] == "服务器崩溃" and item["t"] >= now - 1800]
            if crashes:
                add("server", "bad", f"30 分钟内崩溃过 {len(crashes)} 次", crashes[-1]["detail"][:300])
            if any(item["kind"] == "gc" and item["level"] == "bad" for item in events):
                add("server", "bad", "15 分钟内发生过 Full GC", "Full GC 会让服务器整体停顿数百毫秒到数秒。")
            if stack and now - stack.get("created", 0) < 900 and stack.get("categories"):
                category = stack["categories"][0]
                mods = "、".join(item["mod"] for item in stack.get("mods", [])[:3]) or "原版逻辑"
                add("server", "info", f"最近的卡顿快照：主线程忙碌 {stack['busyPct']:.0f}%，"
                                      f"其中「{category['name']}」占 {category['pct']:.0f}%",
                    f"调用栈里最常出现的模组：{mods}。")
        if frpc is False:
            lanes["network"] = "bad"
            add("network", "bad", "frpc 未运行，外网玩家无法连接", "请检查 FRP 客户端与隧道配置。")
        if probes:
            last = probes[-1]
            if len(probes) >= 2 and not probes[-1]["ok"] and not probes[-2]["ok"]:
                lanes["network"] = "bad"
                add("network", "bad", "公网入口探测连续失败", f"{last['address']} 无法完成游戏状态握手。")
            elif last["ok"] and last["ms"] > 300:
                lanes["network"] = level_of(lanes["network"], "warn")
                add("network", "warn", f"公网入口响应慢：{last['ms']} ms", "面板到公网入口的握手耗时偏高。")
        if ping.get("now") and now - ping.get("t", 0) < 120:
            _, median, _, highest = ping["now"]
            if highest >= 1000:
                lanes["network"] = "bad"
                add("network", "bad", f"玩家延迟过高：最高 {highest} ms，中位数 {median} ms",
                    "服务端正常时，这通常来自玩家网络、隧道节点或服务器上行。" if lanes["server"] == "ok" else "")
            elif highest >= 300 or median >= 150:
                lanes["network"] = level_of(lanes["network"], "warn")
                add("network", "warn", f"玩家延迟偏高：最高 {highest} ms，中位数 {median} ms")
            recent = ping.get("recent") or []
            if len(recent) == 4 and recent[3] >= 3000 and highest < 1000:
                lanes["network"] = level_of(lanes["network"], "warn")
                add("network", "warn", f"过去 15 分钟出现过 {recent[3]} ms 的延迟尖峰", "当前已回落，可在事件时间线查看时间点。")
        drops = [item for item in events if item["kind"] == "network" and "掉线" in item["title"]]
        if drops:
            lanes["network"] = level_of(lanes["network"], "warn")
            add("network", "warn", f"15 分钟内有 {len(drops)} 次异常掉线", "；".join(item["title"] for item in drops[-3:]))
        tunnel = [item for item in events if item["kind"] == "tunnel" and item["level"] in ("warn", "bad")]
        if tunnel:
            lanes["network"] = level_of(lanes["network"], "warn")
            add("network", "warn", f"公网隧道 15 分钟内有 {len(tunnel)} 条告警", tunnel[-1]["detail"][:200])
        if route and route["outbound"] != "DIRECT":
            lanes["network"] = level_of(lanes["network"], "warn")
            add("network", "warn", f"frpc 流量经过代理「{route['outbound']}」",
                "FRP 经代理转发可能增加延迟，请检查路由策略。")
        pressure = system.get("pressure")
        if pressure == 4:
            lanes["system"] = "bad"
            add("system", "bad", "macOS 内存压力严重", "系统正在大量压缩或交换内存，Java 会明显变慢。")
        elif pressure == 2:
            lanes["system"] = "warn"
            add("system", "warn", "macOS 内存压力偏高", "关闭其他占内存的程序，或降低 -Xmx。")
        if (system.get("swapUsed") or 0) > 2 ** 30:
            lanes["system"] = level_of(lanes["system"], "warn")
            add("system", "warn", f"已使用交换空间 {system['swapUsed'] / 2 ** 30:.1f} GiB")
        sys_cpu = average("sys")
        if sys_cpu is not None and sys_cpu >= 85:
            lanes["system"] = level_of(lanes["system"], "warn")
            add("system", "warn", f"整机 CPU 繁忙：{sys_cpu:.0f}%", "其他程序可能在和服务器争抢 CPU。")
        pageins = average("pageins")
        if pageins is not None and pageins >= 200:
            lanes["system"] = level_of(lanes["system"], "warn")
            add("system", "warn", f"Java 进程频繁换页：每秒 {pageins:.0f} 页", "内存不足时会导致 tick 偶发卡顿。")
        if system.get("diskTotal") and system.get("diskFree") is not None and \
                system["diskFree"] / system["diskTotal"] < 0.05:
            lanes["system"] = level_of(lanes["system"], "warn")
            add("system", "warn", f"磁盘剩余不足 5%：{system['diskFree'] / 2 ** 30:.0f} GiB")
        order = {"bad": 0, "warn": 1, "info": 2}
        findings.sort(key=lambda item: (order.get(item["level"], 3), ("server", "network", "system").index(item["area"])))
        level = level_of(*lanes.values())
        serious = [item for item in findings if item["level"] in ("bad", "warn")]
        if serious:
            headline = serious[0]["title"]
        elif lanes["server"] == "unknown" or not metrics.get("ready"):
            headline = findings[0]["title"] if findings else "正在收集数据"
        else:
            parts = [f"TPS {tps:.1f}" if tps is not None else None,
                     f"MSPT {mspt:.1f} ms" if mspt is not None else None,
                     f"玩家延迟 {ping['now'][1]} ms" if ping.get("now") and now - ping["t"] < 120 else None]
            headline = "运行正常 · " + " · ".join(filter(None, parts))
        hint = ""
        if level == "ok" and metrics.get("online"):
            hint = "服务端和网络都正常。玩家仍觉得卡时，多半是客户端帧率、渲染距离或客户端模组导致。"
        elif lanes["server"] == "ok" and lanes["network"] in ("warn", "bad"):
            hint = "服务端 tick 正常，卡顿来自网络链路。"
        elif lanes["server"] in ("warn", "bad") and lanes["network"] == "ok":
            hint = "网络正常，卡顿来自服务端计算。运行卡顿快照可以定位到模组和方法。"
        with self.lock:
            self.diagnosis = {"t": now, "level": level if level != "info" else "ok", "headline": headline,
                              "lanes": lanes, "findings": findings, "hint": hint}

    def metrics_view(self):
        view = dict(self.mc.metrics)
        with self.lock:
            point = self.ring[-1] if self.ring else {}
            started = self.jvm.get("started")
        view.update({key: point.get(key) for key in ("tps", "mspt", "p95", "p99", "cpu", "rss", "main")})
        view["mspt95"] = point.get("p95")
        view["instance"] = dict(self.instance)
        if started and view.get("running"):
            view["uptimeSeconds"] = int(time.time() - started)
        return view

    def live(self):
        now = time.time()
        with self.lock:
            recent = [point for point in self.ring if point["t"] >= now - SPARK_POINTS * SAMPLE_SECONDS]
            players = [{"name": name, "since": info.get("since"), "ping": info.get("ping"),
                        "pingAt": info.get("pingAt")} for name, info in sorted(self.players.items())]
            network = {key: self.network[key] for key in ("address", "frpc", "route", "logReadable")}
            network["probes"] = list(self.network["probes"])[-20:]
            network["log"] = list(self.network["log"])[-12:]
            result = {
                "metrics": self.metrics_view(), "point": self.ring[-1] if self.ring else {},
                "spark": {key: [point.get(key) for point in recent] for key in SPARK_KEYS},
                "times": [point["t"] for point in recent],
                "tick": dict(self.tick), "sparkStats": dict(self.spark), "dimensions": dict(self.dimensions),
                "entities": list(self.entities.values()), "threads": dict(self.threads), "jvm": dict(self.jvm),
                "system": dict(self.system), "players": players, "ping": dict(self.ping), "network": network,
                "diagnosis": dict(self.diagnosis), "events": sorted(self.events, key=lambda item: item["t"])[-60:],
                "rcon": dict(self.rcon_status),
                "jobs": {"stacks": {key: value for key, value in self.stack_job.items() if key != "result"},
                         "spark": dict(self.spark_job)},
            }
            if self.stack_job.get("result"):
                result["jobs"]["stacks"]["resultId"] = self.stack_job["result"].get("id")
        return result

    def summary(self):
        live = self.live()
        point = live["point"]
        dims = live["dimensions"].get("rows", [])[:6]
        return {
            "server": {key: live["metrics"].get(key) for key in
                       ("running", "ready", "version", "online", "max", "pid", "uptimeSeconds", "stale")},
            "tick": {"tps": point.get("tps"), "mspt_avg": point.get("mspt"), "p50": point.get("p50"),
                     "p95": point.get("p95"), "p99": point.get("p99"), "main_thread_cpu": point.get("main"),
                     "state": live["tick"].get("state")},
            "dimensions_ms_per_tick": [{"name": row["name"], "id": row.get("id"), "ms": row["ms"]} for row in dims],
            "jvm": {"heap_used_gib": round((point.get("heap") or 0) / 2 ** 30, 2),
                    "heap_max_gib": round((live["jvm"].get("heapMax") or 0) / 2 ** 30, 2),
                    "gc_ms_last_interval": point.get("gc"), "last_gc_cause": live["jvm"].get("lastCause")},
            "process": {"cpu_percent_of_one_core": point.get("cpu"), "rss_gib": round((point.get("rss") or 0) / 2 ** 30, 2)},
            "players": live["players"], "ping": live["ping"],
            "network": {"public_address": live["network"]["address"], "frpc_running": live["network"]["frpc"],
                        "last_probe": live["network"]["probes"][-1] if live["network"]["probes"] else None},
            "diagnosis": {key: live["diagnosis"].get(key) for key in ("level", "headline", "lanes", "hint")},
            "sampling": live["rcon"],
        }

    def performance(self):
        live = self.live()
        for key in ("spark", "times", "events"):
            live.pop(key)
        live["metrics"].pop("canStart", None)
        live["network"]["probes"] = live["network"]["probes"][-5:]
        live["recent_events"] = [self.event_view(item) for item in sorted(self.events, key=lambda x: x["t"])[-25:]]
        return live


def crash_summary(path):
    with contextlib.suppress(OSError):
        with open(path, encoding="utf-8", errors="replace") as report:
            lines = [next(report, "") for _ in range(30)]
        description = next((line.partition(":")[2].strip() for line in lines if line.startswith("Description:")), "")
        index = next((number for number, line in enumerate(lines) if line.startswith("Description:")), None)
        cause = next((line.strip() for line in lines[index + 1:] if line.strip()), "") if index is not None else ""
        return f"{description}：{cause}"[:480] if description else ""
    return ""


def server_frames(dump):
    start = dump.find('\n"Server thread"')
    if start < 0:
        return None
    block = dump[start + 1:].split("\n\n", 1)[0]
    frames = []
    for line in block.splitlines()[1:]:
        line = line.strip()
        if line.startswith("at "):
            method, _, location = line[3:].partition("(")
            location = location.rstrip(")")
            module = location.split("@", 1)[0] if "@" in location.split("/", 1)[0] else ""
            frames.append((method, module))
    return frames


def frame_mod(method, module):
    name = method.rsplit(".", 1)[-1]
    parts = name.split("$")
    if len(parts) >= 4 and MIXIN_ID.fullmatch(parts[1]) and MOD_ID.fullmatch(parts[2]):
        return parts[2]
    if MOD_ID.fullmatch(module or "") and module not in ("minecraft", "neoforge"):
        return module
    return None


def short_frame(method):
    pieces = method.split(".")
    return ".".join(pieces[-2:]) if len(pieces) > 2 else method


def analyze_stacks(samples):
    states = Counter()
    categories, mods, owners, methods, stacks = Counter(), Counter(), Counter(), Counter(), Counter()
    for frames in samples:
        joined = "\n".join(method for method, _ in frames)
        if "MinecraftServer.tickServer" in joined or "MinecraftServer.tickChildren" in joined:
            state = "tick"
        elif "doRunTask" in joined:
            state = "task"
        else:
            states["idle"] += 1
            continue
        states[state] += 1
        category = "主线程任务" if state == "task" else "其他 tick 逻辑"
        for method, _ in frames:
            found = next((label for label, keys in STACK_CATEGORIES if any(key in method for key in keys)), None)
            if found:
                category = found
                break
        categories[category] += 1
        seen = set()
        owner = None
        for method, module in frames:
            mod = frame_mod(method, module)
            if mod:
                seen.add(mod)
                owner = owner or mod
        mods.update(seen)
        if owner:
            owners[owner] += 1
        hot = next((method for method, module in frames
                    if not method.startswith(LIBRARY_PREFIXES) and not module.startswith(("java.", "jdk.", "it.unimi"))),
                   frames[0][0] if frames else "?")
        hot_mod = next((frame_mod(method, module) or module for method, module in frames if method == hot), "")
        methods[(short_frame(hot), hot_mod)] += 1
        path = tuple(short_frame(method) for method, module in frames
                     if not method.startswith(LIBRARY_PREFIXES))[:14]
        stacks[path] += 1
    total = len(samples)
    busy = states["tick"] + states["task"]

    def share(count, base):
        return round(100 * count / base, 1) if base else 0.0

    return {
        "samples": total, "tickSamples": states["tick"], "taskSamples": states["task"], "idleSamples": states["idle"],
        "busyPct": share(busy, total),
        "categories": [{"name": name, "pct": share(count, busy), "count": count}
                       for name, count in categories.most_common(10)],
        "mods": sorted(({"mod": mod, "pct": share(count, busy), "selfPct": share(owners.get(mod, 0), busy)}
                        for mod, count in mods.most_common(16)),
                       key=lambda item: (-item["selfPct"], -item["pct"]))[:12],
        "methods": [{"frame": frame, "mod": mod, "pct": share(count, busy)}
                    for (frame, mod), count in methods.most_common(12)],
        "stacks": [{"pct": share(count, busy), "frames": list(path)} for path, count in stacks.most_common(5)],
    }
