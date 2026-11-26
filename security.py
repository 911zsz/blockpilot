"""Filesystem primitives shared by the panel and launcher."""
import contextlib
import json
import os
import re
import stat


@contextlib.contextmanager
def directory_fd(root, components=(), create=False):
    """Pin each component before opening the next, refusing symlinks."""
    options = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, options)
    try:
        for component in components:
            try:
                child = os.open(component, options, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(component, 0o700, dir_fd=fd)
                child = os.open(component, options, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def regular_file(name, mode="rb", *, directory=None, private=False, writable=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if writable:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("需要普通文件")
        if private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise PermissionError("凭据文件必须由面板用户持有且权限为 600")
        with os.fdopen(fd, mode, closefd=False, **({"encoding": "utf-8"} if "b" not in mode else {})) as file:
            yield file
    finally:
        os.close(fd)


def read_private_json(path):
    with regular_file(path, private=True) as file:
        payload = file.read(64 * 1024 + 1)
    if len(payload) > 64 * 1024:
        raise ValueError("凭据文件过大")
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError("凭据文件应为 JSON 对象")
    return data


def property_records(text):
    """Yield raw lines and decoded key/value pairs in Java properties syntax."""
    current = ""
    raw_lines = []
    for raw in re.split(r"\r\n?|\n", text):
        raw_lines.append(raw)
        line = raw.lstrip(" \t\f")
        if len(raw_lines) == 1 and (not line or line.startswith(("#", "!"))):
            yield raw_lines, None, None
            raw_lines = []
            continue
        current += line
        trailing = len(current) - len(current.rstrip("\\"))
        if trailing % 2:
            current = current[:-1]
            continue
        yield (raw_lines, *split_property(current))
        raw_lines = []
        current = ""
    if raw_lines:
        yield (raw_lines, *split_property(current))


def split_property(line):
    escaped = False
    end = len(line)
    for index, char in enumerate(line):
        if not escaped and char in "=: \t\f":
            end = index
            break
        escaped = not escaped if char == "\\" else False

    key = line[:end]
    remainder = line[end:].lstrip(" \t\f")
    if remainder.startswith(("=", ":")):
        remainder = remainder[1:].lstrip(" \t\f")
    return decode_property(key), decode_property(remainder)


def decode_property(value):
    def unescape(match):
        escaped = match[1]
        if len(escaped) == 5 and escaped.startswith("u"):
            return chr(int(escaped[1:], 16))
        return {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}.get(escaped, escaped)

    return re.sub(r"\\(u[0-9a-fA-F]{4}|[^\n])", unescape, value)


def replace_properties(text, values):
    lines = []
    for raw, key, _ in property_records(text.rstrip("\r\n")):
        if key not in values:
            lines.extend(raw)
    lines.extend(("", *(f"{key}={value}" for key, value in values.items())))
    return "\n".join(lines).lstrip("\n") + "\n"
