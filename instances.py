import contextlib
import hashlib
import json
import os
import platform
import re
import secrets
import selectors
import shlex
import signal
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from minecraft import PanelError, SECRET, REDACTED
from platform_ops import java_candidates, java_major
from security import property_records, regular_file, replace_properties

USER_AGENT = "BlockPilot/1.0 (self-hosted Minecraft panel)"
FILL = "https://fill.papermc.io/v3/projects/paper"
MOJANG = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
FABRIC = "https://meta.fabricmc.net/v2"
NEOFORGE = "https://maven.neoforged.net/releases/net/neoforged/neoforge"
AZUL = "https://api.azul.com/metadata/v1/zulu/packages/"
G1_FLAGS = ("-XX:+UseG1GC -XX:+ParallelRefProcEnabled -XX:MaxGCPauseMillis=200 -XX:+DisableExplicitGC "
            "-Djava.awt.headless=true -Djava.net.useSystemProxies=true")
TYPES = {
    "paper": {"label": "Paper", "summary": "插件服，适合小游戏、跑酷、起床战争等插件玩法", "memory": 4},
    "fabric": {"label": "Fabric", "summary": "轻量模组服，适合少量性能或玩法模组", "memory": 4},
    "vanilla": {"label": "原版", "summary": "Mojang 官方服务端，适合原版地图和数据包小游戏", "memory": 3},
    "neoforge": {"label": "NeoForge", "summary": "大型模组服，适合整合包", "memory": 8},
}
IMPORTED = {"forge": "Forge", "custom": "自定义"}
INSTANCE_ID = re.compile(r"[a-z0-9][a-z0-9.-]{1,60}")
VERSION = re.compile(r"[0-9A-Za-z.+_-]{1,40}")
FOLDER = re.compile(r"[^/\\\0\r\n]{1,80}")
JAR_HINTS = ("paper", "purpur", "folia", "leaf", "pufferfish", "spigot", "minecraft_server", "server")


def version_tuple(value):
    parts = re.findall(r"\d+", (value or "").split("-")[0])
    return tuple(int(part) for part in parts) if parts else ()


def neoforge_mc(loader):
    parts = loader.split("-")[0].split(".")
    if len(parts) >= 4:
        return ".".join(parts[:3]).removesuffix(".0")
    if len(parts) == 3:
        return f"1.{parts[0]}" + (f".{parts[1]}" if parts[1] != "0" else "")
    return None


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def require_https(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise PanelError("下载地址需要使用 HTTPS", 502)


def request(url, timeout):
    require_https(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.build_opener(HTTPSRedirect()).open(req, timeout=timeout)


def fetch(url, limit=16 * 1024 * 1024, timeout=25, sha1=None):
    with request(url, timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise PanelError("远程响应过大", 502)
    if sha1 and hashlib.sha1(data).hexdigest() != sha1.lower():
        raise PanelError("版本元数据校验失败", 502)
    return data


def fetch_version(entry):
    digest = entry["sha1"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", digest):
        raise PanelError("Mojang 版本校验值无效", 502)
    return json.loads(fetch(entry["url"], sha1=digest))


def fetch_json(url, timeout=25):
    return json.loads(fetch(url, timeout=timeout))


def write_text(path, text, mode=0o600):
    descriptor, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(staged, mode)
        os.replace(staged, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged)


def read_instance_text(path):
    with regular_file(path, "r") as file:
        contents = file.read((1 << 20) + 1)
    if len(contents) > 1 << 20:
        raise PanelError("实例配置文件过大")
    return contents


def update_properties(path, values):
    try:
        contents = read_instance_text(path)
    except FileNotFoundError:
        contents = ""
    write_text(path, replace_properties(contents, values))

def read_properties(path):
    with contextlib.suppress(OSError, UnicodeError, ValueError, PanelError):
        return {key: value for _, key, value in property_records(read_instance_text(path)) if key is not None}
    return {}


def archive_path(name, prefix=(), allow_parent=False):
    if not name or name.startswith("/") or "\\" in name or "\0" in name:
        raise PanelError("Java 压缩包包含越界路径", 502)
    parts = list(prefix)
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not allow_parent or len(parts) < 2:
                raise PanelError("Java 压缩包包含越界路径", 502)
            parts.pop()
        else:
            parts.append(part)
    if not parts or len(parts) > 64:
        raise PanelError("Java 压缩包路径无效", 502)
    return tuple(parts)


def safe_extract(archive, destination, reserve=0):
    root = destination.resolve(strict=True)
    if destination.is_symlink() or any(root.iterdir()):
        raise PanelError("Java 解压目录必须为空", 502)
    available = shutil.disk_usage(root).free - reserve
    with tarfile.open(archive, "r:gz") as bundle:
        members, expanded = {}, 0
        for member in bundle:
            parts = archive_path(member.name)
            expanded += member.size
            if expanded > 2 * 1024 ** 3 or len(members) >= 50000:
                raise PanelError("Java 压缩包解压大小超过上限", 502)
            if expanded > available:
                raise PanelError("解压 Java 的磁盘空间不足", 507)
            if parts in members or not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise PanelError("Java 压缩包包含重复路径或不支持的文件类型", 502)
            members[parts] = member
        for parts, member in members.items():
            for index in range(1, len(parts)):
                ancestor = members.get(parts[:index])
                if ancestor and not ancestor.isdir():
                    raise PanelError("Java 压缩包在链接或文件下写入数据", 502)
            if member.issym():
                link = archive_path(member.linkname, parts[:-1], allow_parent=True)
                if link not in members or link[0] != parts[0]:
                    raise PanelError("Java 压缩包包含越界链接", 502)
            if member.islnk():
                link = archive_path(member.linkname)
                if link not in members or not members[link].isfile():
                    raise PanelError("Java 压缩包含无效硬链接", 502)
        for parts, member in members.items():
            target = root.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as source, target.open("xb") as out:
                    shutil.copyfileobj(source, out, 1 << 20)
                target.chmod(0o700 if member.mode & 0o111 else 0o600)
        for parts, member in members.items():
            target = root.joinpath(*parts)
            if member.issym() or member.islnk():
                target.parent.mkdir(parents=True, exist_ok=True)
                if member.issym():
                    link = root.joinpath(*archive_path(member.linkname, parts[:-1], allow_parent=True))
                    target.symlink_to(os.path.relpath(link, target.parent))
                else:
                    os.link(root.joinpath(*archive_path(member.linkname)), target)
        for parts, member in members.items():
            if member.issym():
                try:
                    resolved = root.joinpath(*parts).resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise PanelError("Java 压缩包含无效符号链接", 502) from exc
                if root not in resolved.parents:
                    raise PanelError("Java 压缩包包含越界链接", 502)


class Instances:
    def __init__(self, mc, legacy_root):
        self.mc = mc
        self.monitor = None
        self.legacy = legacy_root.resolve()
        self.base = mc.config["server_root"]
        self.folder = mc.config["instances_dir"]
        self.registry_path = self.folder / "instances.json"
        self.active_path = self.folder / "active-path"
        self.runtimes = mc.config["runtimes_dir"]
        self.lock = threading.RLock()
        self.install_job = {}
        self.switch_job = {}
        self.sizes = {}
        self.cache = {}
        self.folder.mkdir(parents=True, exist_ok=True)
        self.legacy.mkdir(parents=True, exist_ok=True)
        self.registry = self.load()
        active = self.active()
        if active["path"] != str(self.mc.root):
            self.mc.set_root(Path(active["path"]))
        mc.instances = self
        threading.Thread(target=self.size_loop, daemon=True).start()

    def load(self):
        try:
            with regular_file(self.registry_path) as source:
                registry = json.load(source)
        except FileNotFoundError:
            registry = None
        if registry is not None:
            if not isinstance(registry, dict) or not isinstance(registry.get("instances"), list):
                raise PanelError("实例注册表格式无效")
            known = set()
            for entry in registry["instances"]:
                if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
                        or not INSTANCE_ID.fullmatch(entry["id"]) or entry["id"] in known
                        or not isinstance(entry.get("path"), str)):
                    raise PanelError("实例注册表包含无效条目")
                root = Path(entry["path"])
                if (not root.is_absolute() or root.resolve() != root
                        or (root != self.legacy and root.parent != self.folder)):
                    raise PanelError("实例路径超出配置范围")
                with contextlib.suppress(FileNotFoundError):
                    self.secure_properties(root)
                known.add(entry["id"])
                if entry.get("status") == "installing":
                    entry.update(status="failed", error="面板重启时安装被中断")
            if not isinstance(registry.get("active"), str) or registry["active"] not in known:
                raise PanelError("实例注册表的活动实例无效")
            self.save(registry)
            return registry
        detected = self.detect(self.legacy)
        javas = self.installed_javas() if detected.get("type") else {}
        version = version_tuple(detected.get("mc"))
        preferred = (21 if version >= (1, 20, 5) else 17 if version >= (1, 18)
                     else 16 if version >= (1, 17) else 8) if version else None
        major = preferred if preferred in javas else max(javas, default=None)
        entry = {"id": "default", "name": self.mc.config["default_instance_name"], **detected,
                 "path": str(self.legacy), "java": javas.get(major, ""), "javaMajor": major,
                 "memory": self.jvm_memory(self.legacy), "protected": True, "status": "ready",
                 "created": int(time.time()), "lastStarted": None}
        entry["type"] = entry.get("type") or "custom"
        registry = {"active": entry["id"], "instances": [entry]}
        with contextlib.suppress(FileNotFoundError):
            self.secure_properties(self.legacy)
        if major and (entry.get("jar") or entry.get("argsFile")) and not (self.legacy / "panel-start.sh").exists():
            self.write_start(entry)
        self.save(registry)
        return registry

    def save(self, registry=None):
        registry = registry or self.registry
        write_text(self.registry_path, json.dumps(registry, ensure_ascii=False, indent=2))
        active = next(item for item in registry["instances"] if item["id"] == registry["active"])
        write_text(self.active_path, active["path"] + "\n")

    def get(self, identifier):
        if not isinstance(identifier, str) or not INSTANCE_ID.fullmatch(identifier):
            raise PanelError("实例编号无效")
        entry = next((item for item in self.registry["instances"] if item["id"] == identifier), None)
        if not entry:
            raise PanelError("找不到这个服务器", 404)
        return entry

    def active(self):
        return self.get(self.registry["active"])

    def label(self, entry):
        kind = TYPES.get(entry["type"], {}).get("label") or IMPORTED.get(entry["type"], entry["type"])
        return " ".join(filter(None, (kind, entry.get("mc"))))

    @staticmethod
    def jvm_memory(root):
        with contextlib.suppress(OSError, ValueError, PanelError):
            for line in read_instance_text(root / "user_jvm_args.txt").splitlines():
                match = re.fullmatch(r"\s*-Xmx(\d+)([GgMm])\s*", line)
                if match:
                    return int(match[1]) if match[2] in "Gg" else max(1, int(match[1]) // 1024)
        return None

    def capabilities(self, entry):
        root = Path(entry["path"])
        version = version_tuple(entry.get("mc"))
        spark = any(root.glob("mods/spark*.jar")) or any(root.glob("plugins/spark*.jar")) or \
            (entry["type"] == "paper" and version >= (1, 21))
        return {"neoforge": entry["type"] == "neoforge" or (root / "libraries" / "net" / "neoforged").is_dir(),
                "tickQuery": not version or version >= (1, 20, 3), "spark": spark}

    def view(self):
        with self.lock:
            registry = json.loads(json.dumps(self.registry))
            install = dict(self.install_job)
            switch = dict(self.switch_job)
        running = bool(self.mc.metrics.get("running"))
        for entry in registry["instances"]:
            entry["label"] = self.label(entry)
            entry["active"] = entry["id"] == registry["active"]
            entry["running"] = entry["active"] and running
            entry["size"] = self.sizes.get(entry["id"], (None,))[0]
            entry.pop("java", None)
        return {"active": registry["active"], "instances": registry["instances"],
                "jobs": {"install": install, "switch": switch},
                "types": TYPES, "memory": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2 ** 30,
                "folder": str(self.folder)}

    def size_loop(self):
        while not self.mc.shutdown.is_set():
            for entry in list(self.registry["instances"]):
                cached = self.sizes.get(entry["id"])
                if cached and time.time() - cached[1] < 900:
                    continue
                with contextlib.suppress(OSError, ValueError, IndexError, subprocess.SubprocessError):
                    output = subprocess.run(["du", "-sk", entry["path"]], capture_output=True, text=True,
                                            timeout=120).stdout
                    self.sizes[entry["id"]] = (int(output.split()[0]) * 1024, time.time())
            self.mc.shutdown.wait(60)

    def installed_javas(self):
        found, seen = {}, set()
        for java in (*java_candidates(), *self.runtimes.glob("*/**/bin/java")):
            try:
                executable = java.resolve(strict=True)
            except OSError:
                continue
            if executable in seen or not executable.is_file() or not os.access(executable, os.X_OK):
                continue
            seen.add(executable)
            major = java_major(executable)
            if major:
                found.setdefault(major, str(executable))
        return found

    def find_java(self, major):
        return self.installed_javas().get(major)

    def required_java(self, mc_version):
        key = ("java", mc_version)
        if key in self.cache:
            return self.cache[key]
        manifest = self.cached(MOJANG, 3600)
        entry = next((item for item in manifest["versions"] if item["id"] == mc_version), None)
        if not entry:
            raise PanelError("Mojang 版本列表中没有这个版本", 404)
        major = (fetch_version(entry).get("javaVersion") or {}).get("majorVersion") or 8
        self.cache[key] = major
        return major

    def cached(self, url, seconds=1800):
        hit = self.cache.get(url)
        if hit and time.time() - hit[1] < seconds:
            return hit[0]
        value = fetch_json(url) if not url.endswith(".xml") else fetch(url).decode("utf-8", "replace")
        self.cache[url] = (value, time.time())
        return value

    def catalog(self, kind):
        if not isinstance(kind, str) or kind not in TYPES:
            raise PanelError("未知的服务端类型")
        try:
            return self.fetch_catalog(kind)
        except (OSError, ValueError, KeyError) as exc:
            raise PanelError("暂时无法获取版本列表，请检查网络后重试", 502) from exc

    def fetch_catalog(self, kind):
        if kind == "paper":
            data = self.cached(FILL)
            versions = [version for group in data["versions"].values() for version in group if "-" not in version]
            return [{"id": version} for version in versions]
        if kind == "vanilla":
            manifest = self.cached(MOJANG)
            return [{"id": item["id"]} for item in manifest["versions"] if item["type"] == "release"]
        if kind == "fabric":
            return [{"id": item["version"]} for item in self.cached(f"{FABRIC}/versions/game") if item["stable"]]
        if kind == "neoforge":
            text = self.cached(f"{NEOFORGE}/maven-metadata.xml")
            latest = {}
            for loader in re.findall(r"<version>([^<]+)</version>", text):
                if "beta" in loader or "alpha" in loader:
                    continue
                version = neoforge_mc(loader)
                if version:
                    latest[version] = loader
            ordered = sorted(latest.items(), key=lambda item: version_tuple(item[0]), reverse=True)
            return [{"id": version, "loader": loader} for version, loader in ordered]
        raise PanelError("未知的服务端类型")

    def requirements(self, version):
        if not VERSION.fullmatch(version or ""):
            raise PanelError("版本号无效")
        try:
            major = self.required_java(version)
        except (OSError, ValueError, KeyError) as exc:
            raise PanelError("暂时无法查询这个版本需要的 Java", 502) from exc
        return {"java": major, "installed": bool(self.find_java(major))}

    def importable(self):
        known = {Path(item["path"]).resolve() for item in self.registry["instances"]}
        result = []
        for folder in sorted(self.folder.iterdir()):
            if folder.is_dir() and not folder.is_symlink() and not folder.name.startswith(".") and folder.resolve() not in known:
                detected = self.detect(folder)
                result.append({"folder": folder.name, **{key: detected.get(key) for key in ("type", "mc", "loader", "jar")}})
        return result

    def detect(self, folder):
        neoforge = sorted((path for path in folder.glob("libraries/net/neoforged/neoforge/*/unix_args.txt")
                           if self.safe_entry(path)), key=lambda path: version_tuple(path.parent.name))
        if neoforge:
            loader = neoforge[-1].parent.name
            return {"type": "neoforge", "loader": loader, "mc": neoforge_mc(loader),
                    "argsFile": str(neoforge[-1].relative_to(folder))}
        forge = sorted(path for path in folder.glob("libraries/net/minecraftforge/forge/*/unix_args.txt") if self.safe_entry(path))
        if forge:
            loader = forge[-1].parent.name
            return {"type": "forge", "loader": loader, "mc": loader.split("-")[0],
                    "argsFile": str(forge[-1].relative_to(folder))}
        jars = [path for path in folder.glob("*.jar") if self.safe_entry(path)]
        fabric = [path for path in jars if path.name.startswith("fabric-server")]
        if fabric:
            return {"type": "fabric", "jar": fabric[0].name}
        if not jars:
            return {"type": None}
        jars.sort(key=lambda path: (next((index for index, hint in enumerate(JAR_HINTS) if hint in path.name.lower()),
                                         len(JAR_HINTS)), -path.stat().st_size))
        kind = "paper" if any(hint in jars[0].name.lower() for hint in JAR_HINTS[:6]) else "custom"
        return {"type": kind, "jar": jars[0].name}

    @staticmethod
    def safe_entry(path):
        return path.is_file() and path.resolve() == path

    def write_start(self, entry):
        root = Path(entry["path"])
        java = shlex.quote(entry["java"])
        if entry.get("argsFile"):
            arguments = f"-Djava.awt.headless=true @user_jvm_args.txt @{shlex.quote(entry['argsFile'])} nogui"
        else:
            memory = int(entry.get("memory") or 4)
            arguments = f"-Xms{min(memory, 2)}G -Xmx{memory}G {G1_FLAGS} -jar {shlex.quote(entry['jar'])} nogui"
        write_text(root / "panel-start.sh", f'#!/bin/sh\nset -eu\ncd "$(dirname "$0")"\nexec {java} {arguments}\n', 0o700)

    def set_jvm_memory(self, root, memory):
        path = root / "user_jvm_args.txt"
        lines = read_instance_text(path).splitlines() if path.exists() else []
        lines = [line for line in lines if not re.fullmatch(r"\s*-Xm[sx]\S+\s*", line)]
        write_text(path, "\n".join([f"-Xms{min(memory, 4)}G", f"-Xmx{memory}G", *lines]) + "\n", 0o644)

    @staticmethod
    def secure_properties(root):
        with regular_file(root / "server.properties") as file:
            info = os.fstat(file.fileno())
            if info.st_nlink != 1:
                raise PanelError("server.properties 必须为独立文件")
            if stat.S_IMODE(info.st_mode) != 0o600:
                os.fchmod(file.fileno(), 0o600)

    def base_properties(self, root, entry, online=None, motd=None):
        current = read_properties(root / "server.properties")
        values = {"server-ip": "127.0.0.1", "server-port": self.mc.config["game_port"],
                  "query.port": self.mc.config["game_port"],
                  "enable-rcon": "true", "rcon.port": self.mc.config["rcon_port"], "broadcast-rcon-to-ops": "false"}
        if not current.get("rcon.password"):
            values["rcon.password"] = secrets.token_urlsafe(24)
        if online is not None:
            values["online-mode"] = "true" if online else "false"
        if motd:
            text = motd.replace("\\", "").replace("\n", " ")[:59]
            values["motd"] = "".join(char if 32 <= ord(char) < 127 else f"\\u{ord(char):04x}" for char in text)
        update_properties(root / "server.properties", values)

    def copy_access(self, root, online):
        source = Path(self.active()["path"])
        if (read_properties(source / "server.properties").get("online-mode") == "true") != online:
            return False
        for name in ("whitelist.json", "ops.json", "banned-players.json", "banned-ips.json"):
            with contextlib.suppress(OSError):
                with regular_file(source / name) as origin, (root / name).open("xb") as target:
                    shutil.copyfileobj(origin, target, 1 << 20)
        whitelist = read_properties(source / "server.properties").get("white-list") == "true"
        update_properties(root / "server.properties", {"white-list": "true" if whitelist else "false",
                                                        "enforce-whitelist": "true" if whitelist else "false"})
        return True

    def new_id(self, kind, version):
        slug = re.sub(r"[^a-z0-9]+", "-", f"{kind}-{version}".lower()).strip("-")[:40]
        while True:
            identifier = f"{slug}-{secrets.token_hex(2)}"
            if not (self.folder / identifier).exists() and all(item["id"] != identifier for item in self.registry["instances"]):
                return identifier

    def validate_common(self, name, memory):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or any(ord(c) < 32 for c in name):
            raise PanelError("名称需要 1 到 40 个字符")
        if type(memory) is not int or not 1 <= memory <= 14:
            raise PanelError("内存需要在 1 到 14 GB 之间")
        return name.strip()

    def install(self, spec, actor):
        kind, version = spec.get("type"), spec.get("version")
        if not isinstance(kind, str) or kind not in TYPES:
            raise PanelError("请选择服务端类型")
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise PanelError("请选择 Minecraft 版本")
        name = self.validate_common(spec.get("name"), spec.get("memory"))
        if spec.get("eula") is not True:
            raise PanelError("需要同意 Minecraft EULA 才能安装")
        for key in ("online", "copyAccess", "activate"):
            if key in spec and type(spec[key]) is not bool:
                raise PanelError(f"{key} 必须为布尔值")
        loader = spec.get("loader")
        if loader is not None and (not isinstance(loader, str) or not VERSION.fullmatch(loader)
                                   or (kind == "neoforge" and neoforge_mc(loader) != version)):
            raise PanelError("加载器版本无效")
        with self.lock:
            if self.install_job.get("running"):
                raise PanelError("已有服务器正在安装", 409)
            identifier = self.new_id(kind, version)
            root = self.folder / identifier
            root.mkdir(mode=0o700)
            entry = {"id": identifier, "name": name, "type": kind, "mc": version, "loader": loader,
                     "path": str(root), "java": "", "javaMajor": None, "memory": spec["memory"],
                     "protected": False, "status": "installing", "created": int(time.time()), "lastStarted": None}
            self.registry["instances"].append(entry)
            self.save()
            job = {"id": uuid.uuid4().hex, "instance": identifier, "name": name, "running": True, "step": "准备安装",
                   "done": 0, "total": 0, "started": time.time(), "error": None, "log": []}
            self.install_job = job
        threading.Thread(target=self.run_install, args=(job, entry, spec, actor), daemon=True).start()
        return dict(job)

    def step(self, job, text):
        job.update(step=text, done=0, total=0)
        job["log"] = (job["log"] + [f"{time.strftime('%H:%M:%S')} {text}"])[-30:]

    def download(self, job, url, destination, digest=None, algorithm="sha256", limit=700 * 1024 * 1024):
        if digest is not None and (not isinstance(digest, str) or not re.fullmatch(
                r"[0-9a-fA-F]{%d}" % (hashlib.new(algorithm).digest_size * 2), digest)):
            raise PanelError("远程文件校验值无效", 502)
        checker = hashlib.new(algorithm) if digest else None
        available = shutil.disk_usage(destination.parent).free - self.mc.config["disk_reserve_bytes"]
        limit = min(limit, available)
        if limit <= 0:
            raise PanelError("磁盘剩余空间不足", 507)
        descriptor, staged = tempfile.mkstemp(dir=destination.parent, prefix=".download-")
        try:
            with os.fdopen(descriptor, "wb") as output, request(url, 40) as response:
                total = int(response.headers.get("Content-Length") or 0)
                if total < 0 or total > limit:
                    raise PanelError("下载文件过大或磁盘空间不足", 507)
                job.update(total=total, done=0)
                deadline = time.monotonic() + 600
                while True:
                    if time.monotonic() > deadline:
                        raise PanelError("下载超时", 504)
                    chunk = response.read1(1 << 17)
                    if not chunk:
                        break
                    job["done"] += len(chunk)
                    if job["done"] > limit:
                        raise PanelError("下载文件过大或磁盘空间不足", 507)
                    if checker:
                        checker.update(chunk)
                    output.write(chunk)
            if not job["done"] or (total and job["done"] != total):
                raise PanelError("下载中断", 502)
            if checker and checker.hexdigest() != digest.lower():
                raise PanelError("下载文件校验失败", 502)
            os.replace(staged, destination)
        finally:
            Path(staged).unlink(missing_ok=True)

    def ensure_java(self, job, major):
        existing = self.find_java(major)
        if existing:
            return existing
        arch = {"arm64": "aarch64", "aarch64": "aarch64", "x86_64": "x64", "amd64": "x64"}.get(platform.machine().lower())
        os_name = {"Darwin": "macos", "Linux": "linux"}.get(platform.system())
        if not arch or not os_name:
            raise PanelError("当前系统或架构不支持自动下载 Java", 502)
        self.step(job, f"下载 Java {major}（Azul Zulu JRE）")
        query = urllib.parse.urlencode({"java_version": major, "os": os_name, "arch": arch, "archive_type": "tar.gz",
                                        "java_package_type": "jre", "javafx_bundled": "false", "latest": "true",
                                        "release_status": "ga", "availability_types": "CA", "page_size": 1})
        packages = fetch_json(f"{AZUL}?{query}")
        if not packages:
            raise PanelError(f"Azul 没有提供 Java {major} 的 {os_name}/{arch} 版本", 502)
        detail = fetch_json(AZUL + packages[0]["package_uuid"])
        self.runtimes.mkdir(parents=True, exist_ok=True)
        archive = self.runtimes / f".zulu-{major}.tar.gz"
        self.download(job, packages[0]["download_url"], archive, detail["sha256_hash"])
        target = self.runtimes / f"zulu-{major}"
        staging = Path(tempfile.mkdtemp(dir=self.runtimes, prefix=f".zulu-{major}-"))
        try:
            self.step(job, f"解压 Java {major}")
            safe_extract(archive, staging, self.mc.config["disk_reserve_bytes"])
            if target.is_symlink():
                raise PanelError("Java 运行时目标不能是符号链接")
            if target.exists():
                shutil.rmtree(target)
            os.rename(staging, target)
        finally:
            archive.unlink(missing_ok=True)
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        java = self.find_java(major)
        if not java:
            raise PanelError(f"Java {major} 解压后没有找到可执行文件", 502)
        return java

    def run_java(self, job, java, arguments, cwd, timeout):
        command = [java, "-Djava.net.useSystemProxies=true", *arguments]
        deadline = time.monotonic() + timeout
        output = bytearray()
        total = 0
        with subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, start_new_session=True) as process:
            try:
                with selectors.DefaultSelector() as pipe:
                    pipe.register(process.stdout, selectors.EVENT_READ)
                    while pipe.select(timeout=max(0, deadline - time.monotonic())):
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > 64 * 1024 * 1024:
                            raise PanelError("安装程序的输出超过上限", 502)
                        output.extend(chunk)
                        del output[:-8192]
                        if time.monotonic() >= deadline:
                            raise PanelError("安装程序运行超时", 504)
                    else:
                        raise PanelError("安装程序运行超时", 504)
                result = process.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                raise
        tail = [SECRET.sub(r"\1" + REDACTED, line)[:400]
                for line in output.decode("utf-8", "replace").strip().splitlines()[-6:]]
        job["log"] = (job["log"] + tail)[-30:]
        if result:
            raise PanelError(f"安装程序运行失败（退出码 {result}）", 502)

    def run_install(self, job, entry, spec, actor):
        root = Path(entry["path"])
        try:
            kind, version = entry["type"], entry["mc"]
            self.step(job, "确认需要的 Java 版本")
            major = self.required_java(version)
            entry.update(javaMajor=major, java=self.ensure_java(job, major))
            if kind == "paper":
                self.step(job, f"下载 Paper {version}")
                builds = fetch_json(f"{FILL}/versions/{urllib.parse.quote(version)}/builds")
                build = next((item for item in builds if item.get("channel") == "STABLE"), None)
                if not build:
                    raise PanelError("这个版本还没有稳定版构建", 404)
                artifact = build["downloads"]["server:default"]
                self.download(job, artifact["url"], root / "server.jar", artifact["checksums"]["sha256"])
                entry.update(jar="server.jar", loader=str(build["id"]))
                self.step(job, "预处理 Paper（下载原版文件并打补丁）")
                self.run_java(job, entry["java"], ["-Dpaperclip.patchonly=true", "-jar", "server.jar"], root, 900)
            elif kind == "vanilla":
                self.step(job, f"下载原版服务端 {version}")
                manifest = self.cached(MOJANG, 3600)
                item = next((item for item in manifest["versions"] if item["id"] == version), None)
                if not item:
                    raise PanelError("Mojang 版本列表中没有这个版本", 404)
                server = (fetch_version(item).get("downloads") or {}).get("server")
                if not server:
                    raise PanelError("这个版本没有官方服务端", 404)
                self.download(job, server["url"], root / "server.jar", server["sha1"], "sha1")
                entry["jar"] = "server.jar"
            elif kind == "fabric":
                self.step(job, f"下载 Fabric {version}")
                loader = next(item["version"] for item in fetch_json(f"{FABRIC}/versions/loader") if item["stable"])
                installer = next(item["version"] for item in fetch_json(f"{FABRIC}/versions/installer") if item["stable"])
                url = f"{FABRIC}/versions/loader/{urllib.parse.quote(version)}/{loader}/{installer}/server/jar"
                self.download(job, url, root / "fabric-server-launch.jar")
                entry.update(jar="fabric-server-launch.jar", loader=loader)
            else:
                loader = entry.get("loader") or next((item["loader"] for item in self.fetch_catalog("neoforge")
                                                      if item["id"] == version), None)
                if not loader:
                    raise PanelError("这个 Minecraft 版本没有 NeoForge 正式版", 404)
                self.step(job, f"下载 NeoForge {loader} 安装器")
                url = f"{NEOFORGE}/{loader}/neoforge-{loader}-installer.jar"
                digest = fetch(url + ".sha256", 4096).decode().split()[0]
                self.download(job, url, root / "neoforge-installer.jar", digest)
                self.step(job, "运行 NeoForge 安装器（下载依赖库，约 1 到 3 分钟）")
                self.run_java(job, entry["java"], ["-jar", "neoforge-installer.jar", "--installServer", str(root)], root,
                              1200)
                for leftover in ("neoforge-installer.jar", "run.bat"):
                    (root / leftover).unlink(missing_ok=True)
                args = f"libraries/net/neoforged/neoforge/{loader}/unix_args.txt"
                if not self.safe_entry(root / args):
                    raise PanelError("NeoForge 安装器没有生成启动参数", 502)
                entry.update(loader=loader, argsFile=args)
                self.set_jvm_memory(root, entry["memory"])
            self.step(job, "写入 EULA、端口和白名单")
            write_text(root / "eula.txt", "eula=true\n", 0o644)
            online = spec.get("online", True)
            self.base_properties(root, entry, online=online, motd=entry["name"])
            if spec.get("copyAccess", True) and not self.copy_access(root, online):
                job["log"].append("正版验证设置与当前服务器不同，未复制白名单和管理员")
            (root / "local").mkdir(exist_ok=True)
            self.write_start(entry)
            with self.lock:
                entry.update(status="ready", error=None)
                self.save()
            self.mc.audit(actor, "install_instance", f"{entry['id']} {self.label(entry)}")
            if self.monitor:
                self.monitor.event("server", "info", f"已安装服务器「{entry['name']}」", self.label(entry))
            job.update(running=False, step="安装完成", finished=time.time())
            if spec.get("activate"):
                self.switch(entry["id"], actor, spec.get("notify", 10))
        except Exception as exc:
            message = str(exc) if isinstance(exc, PanelError) else f"安装失败：{type(exc).__name__}"
            with self.lock:
                entry.update(status="failed", error=message)
                self.save()
            job.update(running=False, error=message, finished=time.time())

    def import_folder(self, spec, actor):
        folder = spec.get("folder")
        if not isinstance(folder, str) or not FOLDER.fullmatch(folder) or folder.startswith("."):
            raise PanelError("请选择 instances 目录中的文件夹")
        root = self.folder / folder
        if root.resolve() != root or not root.is_dir():
            raise PanelError("文件夹不存在", 404)
        name = self.validate_common(spec.get("name"), spec.get("memory"))
        major = spec.get("java")
        if type(major) is not int or major not in (8, 11, 16, 17, 21, 25):
            raise PanelError("请选择 Java 版本")
        with self.lock:
            if any(Path(item["path"]).resolve() == root for item in self.registry["instances"]):
                raise PanelError("这个文件夹已经导入过", 409)
            for name in ("server.properties", "user_jvm_args.txt", "local", "eula.txt", "panel-start.sh"):
                if (root / name).is_symlink():
                    raise PanelError("导入的实例包含指向敏感路径的符号链接")
            detected = self.detect(root)
            if not detected.get("type"):
                raise PanelError("没有找到服务端 jar 或 Forge/NeoForge 启动参数", 404)
            java = self.find_java(major)
            if not java:
                raise PanelError(f"本机没有 Java {major}，请先通过“新建服务器”安装一次需要该版本的服务端，或手动安装后重试", 409)
            identifier = self.new_id(detected["type"], detected.get("mc") or folder)
            entry = {"id": identifier, "name": name, "type": detected["type"], "mc": detected.get("mc"),
                     "loader": detected.get("loader"), "path": str(root), "java": java, "javaMajor": major,
                     "memory": spec["memory"], "protected": False, "status": "ready", "created": int(time.time()),
                     "lastStarted": None}
            for key in ("jar", "argsFile"):
                if detected.get(key):
                    entry[key] = detected[key]
            if entry.get("argsFile"):
                self.set_jvm_memory(root, entry["memory"])
            if spec.get("eula") is True:
                write_text(root / "eula.txt", "eula=true\n", 0o644)
            self.base_properties(root, entry)
            (root / "local").mkdir(exist_ok=True)
            self.write_start(entry)
            self.registry["instances"].append(entry)
            self.save()
        self.mc.audit(actor, "import_instance", f"{identifier} {folder}")
        return {"id": identifier}

    def update(self, spec, actor):
        entry = self.get(spec.get("id"))
        if entry.get("status") != "ready":
            raise PanelError("安装完成后才能修改设置", 409)
        name = self.validate_common(spec.get("name", entry["name"]), spec.get("memory", entry.get("memory") or 4))
        if "online" in spec and type(spec["online"]) is not bool:
            raise PanelError("online 必须为布尔值")
        if not self.mc.lifecycle_lock.acquire(blocking=False):
            raise PanelError("服务器或备份任务进行中，请稍后更新", 409)
        try:
            return self.update_locked(entry, name, spec, actor)
        finally:
            self.mc.lifecycle_lock.release()

    def update_locked(self, entry, name, spec, actor):
        with self.lock:
            if self.get(entry["id"]) is not entry or Path(entry["path"]).resolve() != Path(entry["path"]):
                raise PanelError("实例路径无效，请刷新后重试")
            entry["name"] = name
            root = Path(entry["path"])
            if spec.get("memory") is not None:
                entry["memory"] = spec["memory"]
                if entry.get("argsFile"):
                    self.set_jvm_memory(root, entry["memory"])
                elif entry.get("jar") and entry.get("java"):
                    self.write_start(entry)
            if type(spec.get("online")) is bool:
                update_properties(root / "server.properties", {"online-mode": "true" if spec["online"] else "false"})
            self.save()
        self.mc.audit(actor, "update_instance", entry["id"])
        return {"id": entry["id"], "restartNeeded": entry["id"] == self.registry["active"]}

    def delete(self, spec, actor):
        if not self.mc.lifecycle_lock.acquire(blocking=False):
            raise PanelError("服务器或备份任务进行中，请稍后删除", 409)
        try:
            return self.delete_inactive(spec, actor)
        finally:
            self.mc.lifecycle_lock.release()

    def delete_inactive(self, spec, actor):
        entry = self.get(spec.get("id"))
        if entry.get("protected"):
            raise PanelError("这个服务器受保护，不能在面板中删除", 403)
        if entry["id"] == self.registry["active"]:
            raise PanelError("请先切换到其他服务器再删除", 409)
        if spec.get("confirm") != entry["name"]:
            raise PanelError("请输入服务器名称确认删除")
        with self.lock:
            if self.install_job.get("running") and self.install_job.get("instance") == entry["id"]:
                raise PanelError("安装进行中，请等待结束", 409)
            root = Path(entry["path"])
            trash = self.folder / ".trash"
            trash.mkdir(exist_ok=True)
            if trash.is_symlink():
                raise PanelError("实例回收目录不能是符号链接")
            destination = trash / f"{entry['id']}-{time.strftime('%Y%m%d-%H%M%S')}"
            if root.exists() or root.is_symlink():
                if root.resolve() != root or root.parent != self.folder:
                    raise PanelError("只能删除 instances 目录中的服务器", 403)
                os.rename(root, destination)
            self.registry["instances"].remove(entry)
            self.save()
        self.mc.audit(actor, "delete_instance", f"{entry['id']} -> {destination}")
        return {"deleted": entry["id"], "trash": str(destination)}

    def switch(self, identifier, actor, notify=10):
        if type(notify) is not int or notify not in (0, 10, 30, 60):
            notify = 10
        if not self.mc.lifecycle_lock.acquire(blocking=False):
            raise PanelError("已有切换、启停或备份操作在进行", 409)
        try:
            with self.lock:
                entry = self.get(identifier)
                if entry.get("status") != "ready":
                    raise PanelError("这个服务器还没有安装完成", 409)
                job = {"id": uuid.uuid4().hex, "running": True, "target": identifier, "name": entry["name"],
                       "from": self.registry["active"], "step": "准备切换", "started": time.time(), "error": None}
                self.switch_job = job
            threading.Thread(target=self.run_switch, args=(job, entry, actor, notify), daemon=True).start()
            return dict(job)
        except BaseException:
            self.mc.lifecycle_lock.release()
            raise

    def run_switch(self, job, entry, actor, notify):
        mc = self.mc
        try:
            current = self.active()
            pid = mc.job_pid()
            if not pid and mc.console_active():
                raise PanelError("控制台正在运行，但无法通过服务管理器确认实例，已取消切换", 409)
            target = Path(entry["path"])
            if target.resolve() != target or not self.safe_entry(target / "panel-start.sh"):
                raise PanelError("目标实例缺少可用启动脚本", 409)
            if current["id"] == entry["id"] and pid:
                job.update(running=False, step="已经在运行这个服务器")
                return
            if not mc.start_available():
                raise PanelError("面板缺少启动服务器的权限，没有关闭当前服务器", 503)
            if pid:
                players = mc.metrics.get("online") or 0
                if players and notify:
                    job["step"] = f"已通知 {players} 名玩家，{notify} 秒后关闭「{current['name']}」"
                    with contextlib.suppress(PanelError):
                        mc.send_console(f"say 服务器将在 {notify} 秒后切换到「{entry['name']}」，完成后用原地址重新进入", actor)
                    if mc.shutdown.wait(notify):
                        raise PanelError("面板正在关闭，已取消切换", 503)
                job["step"] = f"保存世界并关闭「{current['name']}」"
                if mc.stop_server(actor) == "forced":
                    job["step"] = f"「{current['name']}」没有响应 stop，已强制结束"
            job["step"] = f"启动「{entry['name']}」"
            changed = current["id"] != entry["id"]
            try:
                with self.lock:
                    self.registry["active"] = entry["id"]
                    self.save()
                mc.set_root(target)
                if self.monitor:
                    self.monitor.switch_instance(entry, self.capabilities(entry))
                mc.start_server()
                with self.lock:
                    entry["lastStarted"] = int(time.time())
                    self.save()
            except Exception:
                # Restore the active record only if the target never acquired the service.
                if changed and not mc.job_pid():
                    with self.lock:
                        self.registry["active"] = current["id"]
                        self.save()
                    mc.set_root(Path(current["path"]))
                    if self.monitor:
                        self.monitor.switch_instance(current, self.capabilities(current))
                    if pid and not mc.shutdown.is_set():
                        with contextlib.suppress(PanelError):
                            mc.start_server()
                raise
            kicked = time.time()
            mc.audit(actor, "switch_instance", f"{current['id']} -> {entry['id']}")
            job["step"] = f"「{entry['name']}」正在加载"
            until = time.monotonic() + 600
            while time.monotonic() < until and not mc.shutdown.is_set():
                if mc.metrics.get("ready") and mc.metrics.get("time", 0) > kicked + 1:
                    job.update(step=f"已切换到「{entry['name']}」，用时 {time.time() - job['started']:.0f} 秒")
                    break
                if time.time() - kicked > 15 and not mc.job_pid():
                    raise PanelError("服务器启动后很快退出了，请在实例控制台查看日志", 502)
                time.sleep(2)
            else:
                job["step"] = f"「{entry['name']}」已启动，仍在加载中"
        except Exception as exc:
            job["error"] = str(exc) if isinstance(exc, PanelError) else "切换失败"
        finally:
            job.update(running=False, finished=time.time())
            mc.lifecycle_lock.release()
