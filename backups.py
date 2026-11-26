import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from minecraft import PanelError
from instances import INSTANCE_ID, read_properties, write_text
from monitor import match_log_line
from platform_ops import clone
from security import regular_file

BACKUP_ID = re.compile(r"[0-9]{8}-[0-9]{6}(?:-[0-9a-f]{4})?")
INTERVALS = (0, 1, 3, 6, 12, 24)
EXTRA_FILES = ("server.properties", "whitelist.json", "ops.json", "banned-players.json", "banned-ips.json")
DEFAULT_SCHEDULE = {"interval": 6, "keep": 8}
class RestoreRollbackError(PanelError):
    pass


def valid_backup_id(value):
    return isinstance(value, str) and BACKUP_ID.fullmatch(value) is not None


def valid_world_name(name):
    return (isinstance(name, str) and 1 <= len(name) <= 120 and not name.startswith(".")
            and not any(c in "/\\:" or ord(c) < 32 for c in name))


def ensure_world_tree(root):
    if root.is_symlink() or not root.is_dir():
        raise PanelError("世界存档必须位于普通目录")

    def fail(error):
        raise error

    for current, dirs, files in os.walk(root, onerror=fail):
        for name in dirs + files:
            mode = (Path(current) / name).lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise PanelError("世界存档包含链接或不支持的文件类型")


class Backups:
    def __init__(self, mc, instances):
        self.mc = mc
        self.instances = instances
        self.root = mc.config["backups_dir"]
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "schedule.json"
        try:
            with regular_file(self.config_path) as handle:
                config = json.load(handle)
            self.config = config if isinstance(config, dict) else {}
        except (OSError, ValueError):
            self.config = {}
        self.lock = threading.Lock()
        self.job = {}
        self.sizes = {}
        self.activity = {}
        mc.snapshots = self
        threading.Thread(target=self.scheduler, daemon=True).start()

    @property
    def monitor(self):
        return self.mc.monitor

    def schedule(self, identifier):
        candidate = self.config.get(identifier)
        if isinstance(candidate, dict):
            interval, keep = candidate.get("interval"), candidate.get("keep")
            if type(interval) is int and interval in INTERVALS and type(keep) is int and 1 <= keep <= 50:
                return {"interval": interval, "keep": keep}
        return dict(DEFAULT_SCHEDULE)

    def set_schedule(self, identifier, interval, keep, actor):
        self.instances.get(identifier)
        if type(interval) is not int or interval not in INTERVALS or type(keep) is not int or not 1 <= keep <= 50:
            raise PanelError("备份间隔或保留份数无效")
        with self.lock:
            updated = {**self.config, identifier: {"interval": interval, "keep": keep}}
            write_text(self.config_path, json.dumps(updated, indent=2))
            self.config = updated
        self.mc.audit(actor, "backup_schedule", f"{identifier}: {interval}h keep {keep}")
        return self.schedule(identifier)

    @staticmethod
    def worlds(root):
        level = read_properties(root / "server.properties").get("level-name") or "world"
        if not valid_world_name(level):
            raise PanelError("server.properties 的 level-name 无效")
        names = [level, f"{level}_nether", f"{level}_the_end"]
        present = []
        for name in names:
            path = root / name
            if path.is_symlink():
                raise PanelError("世界目录不能是符号链接")
            if path.is_dir():
                present.append(name)
        return present

    def folder(self, identifier):
        if not isinstance(identifier, str) or not INSTANCE_ID.fullmatch(identifier):
            raise PanelError("实例编号无效")
        path = self.root / identifier
        if self.root.is_symlink() or path.is_symlink():
            raise PanelError("备份目录不能是符号链接")
        return path

    def metadata(self, path, identifier):
        with regular_file(path / "meta.json") as handle:
            meta = json.loads(handle.read(16385))
        if (not isinstance(meta, dict) or meta.get("id") != path.name or meta.get("instance") != identifier
                or type(meta.get("created")) not in (int, float) or not 0 < meta["created"] < 2 ** 40
                or not isinstance(meta.get("worlds"), list) or not 1 <= len(meta["worlds"]) <= 3
                or not all(valid_world_name(name) for name in meta["worlds"])
                or len(set(meta["worlds"])) != len(meta["worlds"])):
            raise PanelError("备份元数据无效")
        level = read_properties(path / "server.properties").get("level-name") or "world"
        if not set(meta["worlds"]) <= {level, f"{level}_nether", f"{level}_the_end"}:
            raise PanelError("备份中的目录与世界名称不一致")
        return meta

    def entries(self, identifier):
        result = []
        with contextlib.suppress(FileNotFoundError):
            for path in self.folder(identifier).iterdir():
                if not path.is_symlink() and path.is_dir() and valid_backup_id(path.name):
                    with contextlib.suppress(OSError, ValueError, PanelError):
                        meta = self.metadata(path, identifier)
                        meta["size"] = self.sizes.get(str(path))
                        result.append(meta)
        result.sort(key=lambda item: item["created"], reverse=True)
        return result

    def view(self, identifier=None):
        identifier = identifier or self.instances.registry["active"]
        entry = self.instances.get(identifier)
        backups = self.entries(identifier)
        for item in backups:
            if item["size"] is None:
                with self.lock:
                    path = self.folder(identifier) / item["id"]
                    if str(path) not in self.sizes and sum(value is None for value in self.sizes.values()) < 2:
                        self.sizes[str(path)] = None
                        threading.Thread(target=self.measure, args=(path,), daemon=True).start()
        free = shutil.disk_usage(self.root).free
        return {"instance": identifier, "name": entry["name"], "backups": backups, "schedule": self.schedule(identifier),
                "intervals": INTERVALS, "job": dict(self.job), "diskFree": free, "folder": str(self.folder(identifier)),
                "instances": [{"id": item["id"], "name": item["name"]} for item in self.instances.registry["instances"]]}

    def measure(self, path):
        key = str(path)
        size = 0
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError, IndexError):
            output = subprocess.run(["du", "-sk", key], capture_output=True, text=True, timeout=300).stdout
            size = int(output.split()[0]) * 1024
        with self.lock:
            if key in self.sizes:
                self.sizes[key] = size

    def wait_for_log(self, cursor, needle, timeout):
        until = time.monotonic() + timeout
        while time.monotonic() < until and not self.mc.shutdown.is_set():
            with contextlib.suppress(OSError, PanelError):
                with self.mc.open_log("latest.log") as log:
                    info = os.fstat(log.fileno())
                    identity = (info.st_dev, info.st_ino)
                    offset = cursor[2] if identity == cursor[:2] and cursor[2] <= info.st_size else 0
                    log.seek(offset)
                    started = True
                    while offset < info.st_size and time.monotonic() < until:
                        line = log.readline(1 << 16)
                        if len(line) < (1 << 16) and not line.endswith(b"\n"):
                            break
                        offset += len(line)
                        if started and line.rstrip(b"\r\n").endswith(needle):
                            record = match_log_line(line.decode("utf-8", "replace").rstrip("\r\n"))
                            if record and record[-1].encode() == needle:
                                return True
                        started = line.endswith(b"\n")
                    cursor = (*identity, offset)
            self.mc.shutdown.wait(0.5)
        return False

    def log_offset(self):
        try:
            with self.mc.open_log("latest.log") as log:
                info = os.fstat(log.fileno())
                return info.st_dev, info.st_ino, info.st_size
        except (OSError, PanelError):
            return None, None, 0

    def snapshot(self, entry, reason, note, job):
        root = Path(entry["path"])
        if root.resolve() != root:
            raise PanelError("实例目录不能是符号链接")
        worlds = self.worlds(root)
        if not worlds:
            raise PanelError("没有找到世界存档目录", 404)
        if shutil.disk_usage(self.root).free < 3 * 2 ** 30:
            raise PanelError("磁盘剩余空间不足 3 GB，已跳过备份", 507)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        folder = self.folder(entry["id"])
        folder.mkdir(exist_ok=True)
        if (folder / stamp).exists():
            stamp = f"{stamp}-{uuid.uuid4().hex[:4]}"
        staging = folder / f".partial-{stamp}"
        active = entry["id"] == self.instances.registry["active"]
        hot = active and bool(self.mc.job_pid() or self.mc.console_active())
        if hot and not self.mc.metrics.get("ready"):
            raise PanelError("服务器尚未就绪，无法安全制作热备份", 409)
        for name in worlds:
            ensure_world_tree(root / name)
        staging.mkdir()
        try:
            saves_disabled = False
            try:
                if hot:
                    job["step"] = "暂停自动保存并写入所有区块"
                    self.mc.send_console("save-off", "monitor")
                    saves_disabled = True
                    offset = self.log_offset()
                    self.mc.send_console("save-all flush", "monitor")
                    if not self.wait_for_log(offset, b"Saved the game", 180):
                        raise PanelError("服务器未完成保存，已取消备份", 503)
                job["step"] = "复制世界存档"
                for name in worlds:
                    clone(root / name, staging / name)
                for name in EXTRA_FILES:
                    try:
                        with regular_file(root / name) as source, (staging / name).open("xb") as target:
                            shutil.copyfileobj(source, target, 1 << 20)
                    except FileNotFoundError:
                        continue
            finally:
                if saves_disabled:
                    self.resume_saves()
            meta = {"id": stamp, "instance": entry["id"], "name": entry["name"], "created": time.time(),
                    "reason": reason, "note": note[:120], "worlds": worlds, "mc": entry.get("mc"), "hot": hot,
                    "players": self.mc.metrics.get("online") if hot else None}
            (staging / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
            os.rename(staging, folder / stamp)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        self.prune(entry["id"])

        if self.monitor:
            self.monitor.event("server", "info", f"已备份「{entry['name']}」（{reason}）", note or "、".join(worlds))
        return meta

    def resume_saves(self):
        for attempt in range(3):
            try:
                self.mc.send_console("save-on", "monitor")
                return
            except PanelError:
                if attempt < 2:
                    time.sleep(0.5)
        if self.mc.job_pid():
            raise PanelError("无法恢复自动保存，请立即检查服务器控制台", 503)

    def prune(self, identifier):
        keep = self.schedule(identifier)["keep"]
        scheduled = [item for item in self.entries(identifier) if item.get("reason") == "定时备份"]
        for item in scheduled[keep:]:
            path = self.folder(identifier) / item["id"]
            shutil.rmtree(path, ignore_errors=True)
            self.sizes.pop(str(path), None)

    def start(self, kind, target, **arguments):
        if not self.mc.lifecycle_lock.acquire(blocking=False):
            raise PanelError("已有服务器或备份任务进行中", 409)
        try:
            with self.lock:
                if self.job.get("running"):
                    raise PanelError("已有备份任务在进行", 409)
                entry = self.instances.get(arguments["instance"])
                if entry.get("status") != "ready":
                    raise PanelError("这个服务器还没有安装完成", 409)
                job = {"id": uuid.uuid4().hex, "kind": kind, "running": True, "step": "准备",
                       "started": time.time(), "error": None, **arguments}
                self.job = job
            thread = threading.Thread(target=self.run, args=(job, target), daemon=True)
            thread.start()
            return job, thread
        except BaseException:
            self.mc.lifecycle_lock.release()
            raise

    def run(self, job, target):
        try:
            target(job)
            job["step"] = "完成"
        except Exception as exc:
            job["error"] = str(exc) if isinstance(exc, PanelError) else f"操作失败：{type(exc).__name__}"
        finally:
            job.update(running=False, finished=time.time())
            self.mc.lifecycle_lock.release()

    def create(self, identifier, note, actor, reason="手动备份"):
        entry = self.instances.get(self.instances.registry["active"] if identifier is None else identifier)
        if entry.get("status") != "ready":
            raise PanelError("这个服务器还没有安装完成", 409)
        note = note if isinstance(note, str) else ""

        def work(job):
            job["backup"] = self.snapshot(entry, reason, note.strip(), job)["id"]
            self.mc.audit(actor, "world_backup", f"{entry['id']}/{job['backup']}")

        return self.start("backup", work, instance=entry["id"], name=entry["name"])

    def backup_path(self, identifier, backup):
        self.instances.get(identifier)
        if not valid_backup_id(backup):
            raise PanelError("备份编号无效")
        path = self.folder(identifier) / backup
        if path.is_symlink() or (path / "meta.json").is_symlink() or not (path / "meta.json").is_file():
            raise PanelError("找不到这份备份", 404)
        return path

    def delete(self, identifier, backup, actor):
        if not self.mc.lifecycle_lock.acquire(blocking=False):
            raise PanelError("备份或服务器任务进行中，请稍后再删除", 409)
        try:
            path = self.backup_path(identifier, backup)
            shutil.rmtree(path)
            self.sizes.pop(str(path), None)
            self.mc.audit(actor, "delete_world_backup", f"{identifier}/{backup}")
            return {"deleted": backup}
        finally:
            self.mc.lifecycle_lock.release()

    def restore_worlds(self, path, root, worlds, job):
        if root.resolve() != root:
            raise PanelError("实例目录不能是符号链接")
        staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=root))
        completed = []
        safe_cleanup = True
        try:
            fresh, old = staging / "new", staging / "previous"
            fresh.mkdir()
            old.mkdir()
            job["step"] = "准备回档存档"
            for name in worlds:
                current = root / name
                if current.is_symlink() or (current.exists() and not current.is_dir()):
                    raise PanelError("回档目标不是普通世界目录")
                ensure_world_tree(path / name)
                clone(path / name, fresh / name)
            job["step"] = "替换世界存档"
            for name in worlds:
                current = root / name
                if current.exists():
                    current.rename(old / name)
                completed.append(name)
                (fresh / name).rename(current)
        except Exception:
            try:
                for name in reversed(completed):
                    current = root / name
                    if current.exists():
                        current.rename(fresh / name)
                    if (old / name).exists():
                        (old / name).rename(current)
            except OSError as exc:
                safe_cleanup = False
                raise RestoreRollbackError(f"回档中断且自动恢复失败，请检查 {staging.name}", 503) from exc
            raise
        finally:
            if safe_cleanup:
                shutil.rmtree(staging, ignore_errors=True)

    def restore(self, identifier, backup, actor, notify=10):
        entry = self.instances.get(identifier)
        self.backup_path(identifier, backup)

        def work(job):
            mc = self.mc
            path = self.backup_path(identifier, backup)
            meta = self.metadata(path, identifier)
            active = entry["id"] == self.instances.registry["active"]
            pid = mc.job_pid() if active else None
            if active and not pid and mc.console_active():
                raise PanelError("控制台处于运行状态，但无法通过服务管理器确认实例，已取消回档", 409)
            running = bool(pid)
            if running:
                if not mc.start_available():
                    raise PanelError("面板缺少启动服务器的权限，没有执行回档", 503)
                if mc.metrics.get("online") and notify:
                    job["step"] = f"已通知玩家，{notify} 秒后关闭服务器"
                    with contextlib.suppress(PanelError):
                        mc.send_console(f"say 服务器将在 {notify} 秒后回档", actor)
                    if mc.shutdown.wait(notify):
                        raise PanelError("面板正在关闭，已取消回档", 503)
                job["step"] = "保存并关闭服务器"
                mc.stop_server(actor)
            try:
                job["step"] = "回档前自动备份当前存档"
                job["safety"] = self.snapshot(entry, "回档前自动备份", f"回档到 {backup} 之前的存档", job)["id"]
                self.restore_worlds(path, Path(entry["path"]), meta["worlds"], job)
            except Exception as exc:
                if running and not isinstance(exc, RestoreRollbackError):
                    with contextlib.suppress(PanelError):
                        mc.start_server()
                raise
            if running:
                job["step"] = "重新启动服务器"
                mc.start_server()
            mc.audit(actor, "restore_world_backup", f"{entry['id']}/{backup}")
            if self.monitor:
                self.monitor.event("server", "warn", f"「{entry['name']}」已回档到 {backup}",
                                   f"回档前的存档保存在 {job['safety']}")

        return self.start("restore", work, instance=entry["id"], name=entry["name"], backup=backup)

    def scheduler(self):
        while not self.mc.shutdown.wait(60):
            with contextlib.suppress(Exception):
                active = self.instances.registry["active"]
                if self.mc.metrics.get("online"):
                    self.activity[active] = time.time()
                interval = self.schedule(active)["interval"]
                if not interval or not self.mc.metrics.get("ready") or self.job.get("running"):
                    continue
                latest = next((item["created"] for item in self.entries(active)), 0)
                if time.time() - latest >= interval * 3600 and self.activity.get(active, 0) > latest:
                    self.create(active, "", "定时任务", reason="定时备份")
