"""管理后台的「时区」：把网关所在设备（ThinkSmart View）的时区改成浏览器的时区。

改时区用 timedatectl（经 polkit，规则在系统层 /etc/polkit-1/rules.d/50-thinksmart-timezone.rules，
只放行 ubuntu 改时区、重启下面两个服务）。已经在跑的进程不会自己读新时区（Python 要 time.tzset()，
否则一直用启动时的），所以改完重启语音客户端（闹钟）和展示屏（时钟），网关自己调用 time.tzset()。
"""
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from core.admin.i18n_msg import UIError

# 只在设备上显示：网关跑在别的电脑上时改的会是那台电脑的时区
DEVICE_UNIT = Path("/etc/systemd/system/thinksmart-client.service")
RESTART_UNITS = ("thinksmart-client.service", "thinksmart-kiosk.service")
_NO_ASK = "--no-ask-password"
ZONEINFO = Path("/usr/share/zoneinfo")
# list-timezones leaves out the old names browsers still report (Asia/Calcutta); timedated takes any zone
# file, so those count too. No dots: a name can't climb out of ZONEINFO
_ZONE_NAME = re.compile(r"[A-Za-z0-9_+-]{1,64}(/[A-Za-z0-9_+-]{1,64}){0,3}")
_LOCK = threading.Lock()   # one change at a time: the result names the zone this request set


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


def current() -> str:
    r = _run("timedatectl", "show", "-p", "Timezone", "--value")
    return r.stdout.strip() if r.returncode == 0 else ""


def describe() -> dict:
    if not available():
        return {"available": False}
    return {"available": True, "timezone": current()}


def _known(zone: str, listed: str) -> bool:
    if zone in listed.split():
        return True
    try:
        return bool(_ZONE_NAME.fullmatch(zone)) and (ZONEINFO / zone).is_file()
    except OSError:
        return False


def apply(zone) -> dict:
    """设好时区、重启用到它的服务；时区不在 timedatectl 的列表里就不动。"""
    if not _LOCK.acquire(blocking=False):   # a second click while the services restart
        raise UIError("正在改时区，请稍等")
    try:
        return _apply(zone)
    finally:
        _LOCK.release()


def _apply(zone) -> dict:
    if not available():
        raise UIError("这台电脑不是 ThinkSmart View，不能在这里改时区")
    if not isinstance(zone, str) or not zone:
        raise UIError("请提供时区")
    zones = _run("timedatectl", "list-timezones")
    if zones.returncode != 0:
        raise UIError("读取时区列表失败：{error}", error=zones.stderr.strip())
    if not _known(zone, zones.stdout):
        raise UIError("设备不认识这个时区：{zone}", zone=zone)
    r = _run("timedatectl", _NO_ASK, "set-timezone", zone)
    if r.returncode != 0:
        raise UIError("改时区失败：{error}。也可以在设备上运行 sudo timedatectl set-timezone {zone}",
                      error=r.stderr.strip().rstrip("."), zone=zone)
    time.tzset()
    # waits for the units to come up: a unit that fails to start is reported, not a success
    running, error = _restart_running()
    return {"timezone": zone, "restarted": not error, "restarted_units": running, "restart_error": error}


def _restart_running():
    """Restart the units that run (one someone stopped stays stopped): (restarted, error text or "")."""
    running, errors = [], []
    for unit in RESTART_UNITS:
        rc = _run("systemctl", "is-active", "--quiet", unit).returncode
        if rc == 0:
            running.append(unit)
        elif rc not in (3, 4):   # 3 inactive, 4 no such unit; anything else: systemctl itself failed
            errors.append(f"systemctl is-active {unit}: exit {rc}")
    restarted = []
    for unit in running:   # one by one: each reports its own result. try-restart: one that stops meanwhile stays stopped
        r = _run("systemctl", _NO_ASK, "try-restart", unit, timeout=120)
        if r.returncode == 0:
            restarted.append(unit)
        else:
            errors.append(r.stderr.strip() or f"systemctl try-restart {unit}: exit {r.returncode}")
    return restarted, "; ".join(errors)
