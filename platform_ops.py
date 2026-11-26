"""Operating-system adapters for service management, metrics, Java and copies."""
import contextlib
import ctypes
import errno
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path


class GameService:
    def __init__(self, config):
        self.manager = config["service_manager"]
        self.name = config["service_name"]
        self.scope = config["service_scope"]
        self.sudo = config["service_sudo"]
        self.supported = ((self.manager == "launchd" and sys.platform == "darwin") or
                          (self.manager == "systemd" and sys.platform.startswith("linux")))
        domain = "system" if self.scope == "system" else f"gui/{os.getuid()}"
        self.label = f"{domain}/{self.name}" if self.manager == "launchd" else self.name

    def command(self, action):
        if self.manager == "launchd":
            command = ["/bin/launchctl", "kickstart"]
            if action == "restart":
                command.append("-k")
            if action == "stop":
                command = ["/bin/launchctl", "kill", "SIGTERM"]
            return [*command, self.label]
        return [*self.systemctl(), action, self.name]

    def systemctl(self):
        exe = "/usr/bin/systemctl"
        return [exe, "--user"] if self.scope == "user" else [exe]

    def pid(self):
        if not self.supported:
            return None
        if self.manager == "launchd":
            args = ["/bin/launchctl", "print", self.label]
            pattern = r"^\s*pid = (\d+)\s*$"
        else:
            args = [*self.systemctl(), "show", "-p", "MainPID", "--", self.name]
            pattern = r"^MainPID=(\d+)$"
        result = subprocess.run(args, text=True, capture_output=True, timeout=3)
        match = re.search(pattern, result.stdout, re.M)
        return (int(match[1]) or None) if match and result.returncode == 0 else None

    def available(self, action="start"):
        if not self.supported:
            return False
        try:
            if self.sudo:
                args = ["/usr/bin/sudo", "-n", "-l", *self.command(action)]
            elif self.manager == "launchd":
                args = ["/bin/launchctl", "print", self.label]
            else:
                args = [*self.systemctl(), "show", "-p", "LoadState", "--", self.name]
            result = subprocess.run(args, capture_output=True, timeout=3)
            return result.returncode == 0 and (self.sudo or b"LoadState=not-found" not in result.stdout)
        except (OSError, subprocess.SubprocessError):
            return False

    def run(self, action):
        if not self.supported:
            return False
        args = self.command(action)
        if self.sudo:
            args = ["/usr/bin/sudo", "-n", *args]
        return subprocess.run(args, capture_output=True, timeout=35 if self.manager == "systemd" else 10).returncode == 0


class LinuxMetrics:
    def __init__(self, proc=Path("/proc")):
        self.proc = proc
        self.tick_ns = 1e9 / os.sysconf("SC_CLK_TCK")
        self.page_bytes = os.sysconf("SC_PAGE_SIZE")

    def stat(self, file):
        row = file.read_text(errors="replace")
        start, end = row.index("("), row.rindex(")")
        return row[start + 1:end], row[end + 1:].split()

    def task(self, pid):
        with contextlib.suppress(OSError, ValueError, IndexError):
            _, fields = self.stat(self.proc / str(pid) / "stat")
            return {"rss": int(fields[21]) * self.page_bytes,
                    "cpu": (int(fields[11]) + int(fields[12])) * self.tick_ns,
                    "threads": int(fields[17]), "pageins": int(fields[9])}
        return None

    def threads(self, pid):
        result = {}
        with contextlib.suppress(OSError):
            for task in (self.proc / str(pid) / "task").iterdir():
                with contextlib.suppress(OSError, ValueError, IndexError):
                    name, fields = self.stat(task / "stat")
                    result[int(task.name)] = (name, (int(fields[11]) + int(fields[12])) * self.tick_ns)
        return result

    def path(self, pid):
        with contextlib.suppress(OSError):
            return (self.proc / str(pid) / "exe").resolve(strict=True)
        return None

    def host_cpu(self):
        with contextlib.suppress(OSError, ValueError, IndexError):
            values = list(map(int, (self.proc / "stat").read_text().splitlines()[0].split()[1:9]))
            # Same index for idle as host_statistics on macOS.
            return values[0], values[2], values[3] + values[4], sum(values[1:2] + values[5:])
        return None

    def host_memory(self):
        mem = {}
        with contextlib.suppress(OSError):
            for row in (self.proc / "meminfo").read_text().splitlines():
                key, _, value = row.partition(":")
                with contextlib.suppress(ValueError, IndexError):
                    mem[key] = int(value.split()[0]) * 1024
        total, available = mem.get("MemTotal"), mem.get("MemAvailable", mem.get("MemFree"))
        free = round(100 * available / total) if total and available is not None else None
        used = mem["SwapTotal"] - mem["SwapFree"] if {"SwapTotal", "SwapFree"} <= mem.keys() else None
        pressure = None
        with contextlib.suppress(OSError, ValueError, IndexError):
            full = next((line for line in (self.proc / "pressure/memory").read_text().splitlines()
                         if line.startswith("full ")), "")
            avg = float(full.split()[1].partition("=")[2])
            pressure = 4 if avg >= 5 else 2 if avg >= 1 else 1
        return {"memory": total, "memFree": free, "pressure": pressure, "swapUsed": used,
                "swapTotal": mem.get("SwapTotal")}


def clone(source, target):
    if sys.platform == "darwin":
        system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        system.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        if system.clonefile(os.fsencode(source), os.fsencode(target), 0) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
            raise OSError(code, os.strerror(code), str(source))
    elif sys.platform.startswith("linux"):
        if target.exists() or target.is_symlink():
            raise FileExistsError(target)
        try:
            subprocess.run(["cp", "-a", "--reflink=auto", "--", str(source), str(target)],
                           capture_output=True, check=True, timeout=1800)
            return
        except (OSError, subprocess.SubprocessError):
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
    if source.is_dir():
        shutil.copytree(source, target, symlinks=True)
    else:
        shutil.copy2(source, target, follow_symlinks=False)


def java_candidates():
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            result = subprocess.run(["/usr/libexec/java_home", "-X"], capture_output=True, timeout=5, check=True)
            for item in plistlib.loads(result.stdout):
                yield Path(item["JVMHomePath"]) / "bin/java"
    if os.environ.get("JAVA_HOME"):
        yield Path(os.environ["JAVA_HOME"]) / "bin/java"
    if shutil.which("java"):
        yield Path(shutil.which("java"))
    if sys.platform.startswith("linux"):
        yield from Path("/usr/lib/jvm").glob("*/bin/java")


def java_major(java):
    try:
        home = java.resolve().parent.parent
        release = home / "release"
        if release.is_file():
            text = release.read_text()
            version = re.search(r'^JAVA_VERSION="([^"]+)"', text, re.M)
        else:
            result = subprocess.run([str(java), "-version"], capture_output=True, text=True, timeout=4)
            version = re.search(r'version "([^"]+)"', result.stderr)
        major = re.match(r"(?:1\.)?(\d+)", version[1]) if version else None
        return int(major[1]) if major else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
