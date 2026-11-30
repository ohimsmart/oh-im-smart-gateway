"""管理后台的「时区」：把网关所在设备（ThinkSmart View）的时区改成浏览器的时区。

改时区用 timedatectl，经 polkit：系统层 1.1.0 的 /etc/polkit-1/rules.d/50-thinksmart-timezone.rules
只放行 ubuntu 改时区；没有这条规则时改不了，页面列出手动命令。已经在跑的 Python 进程要 time.tzset()
才读到新时区：网关在这里调用，语音客户端 1.0.1 起自己调用（更旧的客户端不让改）；展示屏的时钟（WebKit）
自己会跟着变。
"""
import json
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from core.admin.i18n_msg import UIError

# 只在设备上显示：网关跑在别的电脑上时改的会是那台电脑的时区
DEVICE_UNIT = Path("/etc/systemd/system/thinksmart-client.service")
ZONEINFO = Path("/usr/share/zoneinfo")
CLIENT_HEALTH = ("127.0.0.1", 8090, "/api/health")   # the running voice client says its version
HEALTH_SECONDS = 3   # all of it: a client that answers slowly is no answer
CLIENT_FOLLOWS = (1, 0, 1)   # the voice client that re-reads the zone (alarms) by itself
# list-timezones leaves out the old names browsers still report (Asia/Calcutta); timedated takes any zone
# file, so those count too. No dots: a name can't climb out of ZONEINFO
_ZONE_NAME = re.compile(r"[A-Za-z0-9_+-]{1,64}(/[A-Za-z0-9_+-]{1,64}){0,3}")
_LOCK = threading.Lock()   # one change at a time: the reply names the zone this request set


class TimezoneError(UIError):
    """Not the request's fault (the device refused, a command failed): HTTP status `status`."""

    def __init__(self, key, status=500, **params):
        super().__init__(key, **params)
        self.status = status


def _run(*args, timeout=15) -> subprocess.CompletedProcess:
    """失败（含超时、命令不存在）都以非零返回码表示，调用方照常按返回码处理。"""
    try:
        return subprocess.run(list(args), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(list(args), 124, "", f"timed out after {timeout}s")
    except OSError as e:
        return subprocess.CompletedProcess(list(args), 127, "", str(e))


def available() -> bool:
    return DEVICE_UNIT.exists() and bool(shutil.which("timedatectl"))


def describe() -> dict:
    if not available():
        return {"available": False}
    r = _run("timedatectl", "show", "-p", "Timezone", "--value")
    if r.returncode != 0 or not r.stdout.strip():
        raise TimezoneError("读取设备时区失败：{error}", error=r.stderr.strip() or f"timedatectl exit {r.returncode}, no zone")
    return {"available": True, "timezone": r.stdout.strip()}


def _known(zone: str, listed: str) -> bool:
    if zone in listed.split():
        return True
    try:
        if not _ZONE_NAME.fullmatch(zone) or zone in ("localtime", "posixrules"):
            return False   # (those two are the setting itself, or follow it)
        path = (ZONEINFO / zone).resolve()
        if not path.is_relative_to(ZONEINFO.resolve()):
            return False
        with open(path, "rb") as f:   # a zone file, not leapseconds or tzdata.zi beside them
            return f.read(4) == b"TZif"
    except (OSError, RuntimeError):   # (RuntimeError: a symlink loop, before Python 3.13)
        return False


def _client_version() -> str | None:
    """The running client's version (x.y.z); None when it doesn't say one (then nothing says it follows).
    A plain HTTP/1.0 GET, so the whole exchange has one deadline and a size limit."""
    host, port, path = CLIENT_HEALTH
    deadline, data = time.monotonic() + HEALTH_SECONDS, b""
    try:
        with socket.create_connection((host, port), timeout=HEALTH_SECONDS) as s:
            s.sendall(f"GET {path} HTTP/1.0\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            while True:
                left = deadline - time.monotonic()
                if len(data) > 8192 or left <= 0:
                    return None   # too long, or too slow
                if _whole(data):
                    break
                s.settimeout(left)
                chunk = s.recv(8193 - len(data))
                if not chunk:
                    return None   # closed before the body it announced
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        if lines[0].split(b" ")[1:2] != [b"200"]:
            return None
        version = json.loads(body[:_length(lines)]).get("version")
    except (OSError, ValueError, AttributeError, RecursionError):   # (json nested too deep)
        return None
    return version if isinstance(version, str) and re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", version) else None


def _length(header_lines):
    """The Content-Length the answer gives (the client's always does, once); ValueError without one."""
    found = {value.strip() for name, _, value in (line.partition(b":") for line in header_lines[1:])
             if name.strip().lower() == b"content-length"}
    if len(found) != 1 or not next(iter(found)).isdigit():
        raise ValueError("no Content-Length, or more than one")
    return int(found.pop())


def _whole(data):
    """Whether `data` holds the headers and the whole body they announce."""
    head, sep, body = data.partition(b"\r\n\r\n")
    try:
        return bool(sep) and len(body) >= _length(head.split(b"\r\n"))
    except ValueError:
        return False   # (no length yet: wait; never one: the deadline)


def apply(zone) -> dict:
    """设好时区；时区不在 timedatectl 的列表里、也没有对应的时区文件就不动。"""
    if not available():
        raise TimezoneError("这台电脑不是 ThinkSmart View，不能在这里改时区", status=409)
    if not isinstance(zone, str) or not zone:
        raise UIError("请提供时区")
    if not _LOCK.acquire(blocking=False):
        raise TimezoneError("正在改时区，请稍等", status=409)
    try:
        return _apply(zone)
    finally:
        _LOCK.release()


def _apply(zone) -> dict:
    version = _client_version()   # (at most HEALTH_SECONDS under the lock)
    if version is None:
        raise TimezoneError("语音客户端没有正常回应，等它运行起来再试", status=503)
    if tuple(map(int, version.split("."))) < CLIENT_FOLLOWS:
        raise TimezoneError("请先在设备屏幕上装好在线更新：语音客户端 {version} 改了时区后闹钟还用旧时区",
                            status=409, version=version)
    zones = _run("timedatectl", "list-timezones")
    if zones.returncode != 0:
        raise TimezoneError("读取时区列表失败：{error}", error=zones.stderr.strip())
    if not _known(zone, zones.stdout):
        raise UIError("设备不认识这个时区：{zone}", zone=zone)
    r = _run("timedatectl", "--no-ask-password", "set-timezone", zone)
    if r.returncode != 0:
        raise TimezoneError("改时区失败：{error}。也可以在设备上运行 sudo timedatectl set-timezone {zone}",
                            error=r.stderr.strip().rstrip("."), zone=zone)
    time.tzset()
    return {"timezone": zone}
