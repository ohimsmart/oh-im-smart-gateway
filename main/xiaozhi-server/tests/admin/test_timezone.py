"""后台一键设定时区：只认 timedatectl 列表里的时区，命令以参数列表传入，失败给出手动命令。"""
import subprocess

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from core.admin import timezone
from core.admin.admin_handler import AdminHandler
from core.admin.i18n_msg import UIError

ZONES = "Africa/Abidjan\nAsia/Hong_Kong\nAsia/Tokyo\nEtc/UTC\n"


@pytest.fixture
def device(monkeypatch, tmp_path):
    unit = tmp_path / "thinksmart-client.service"
    unit.write_text("")
    monkeypatch.setattr(timezone, "DEVICE_UNIT", unit)
    monkeypatch.setattr(timezone.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(timezone.time, "tzset", lambda: calls.append(["tzset"]))
    calls, state = [], {"zone": "Etc/UTC", "set_rc": 0, "restart_rc": 0}
    zoneinfo = tmp_path / "zoneinfo"
    (zoneinfo / "Asia").mkdir(parents=True)
    (zoneinfo / "Asia" / "Calcutta").write_text("TZif")
    (tmp_path / "passwd").write_text("")
    monkeypatch.setattr(timezone, "ZONEINFO", zoneinfo)

    def run(*args, timeout=15):
        args = list(args)
        calls.append(args)
        rc, out, err = 0, "", ""
        if args[:2] == ["timedatectl", "show"]:
            out = state["zone"] + "\n"
        elif args[:2] == ["timedatectl", "list-timezones"]:
            out = ZONES
        elif args[:3] == ["timedatectl", "--no-ask-password", "set-timezone"]:
            rc, err = state["set_rc"], "Access denied" if state["set_rc"] else ""
            if not rc:
                state["zone"] = args[3]
        elif args[0] == "systemctl":
            rc, err = state["restart_rc"], "Unit not found" if state["restart_rc"] else ""
        return subprocess.CompletedProcess(args, rc, out, err)

    monkeypatch.setattr(timezone, "_run", run)
    return calls, state


def test_not_a_device(monkeypatch, tmp_path):
    monkeypatch.setattr(timezone, "DEVICE_UNIT", tmp_path / "missing")
    assert timezone.describe() == {"available": False}
    with pytest.raises(UIError):
        timezone.apply("Asia/Tokyo")


def test_sets_zone_restarts_and_rereads(device):
    calls, state = device
    assert timezone.describe() == {"available": True, "timezone": "Etc/UTC"}
    assert timezone.apply("Asia/Tokyo") == {"timezone": "Asia/Tokyo", "restarted": True, "restart_error": ""}
    assert ["timedatectl", "--no-ask-password", "set-timezone", "Asia/Tokyo"] in calls
    assert ["tzset"] in calls
    assert ["systemctl", "--no-ask-password", "restart",
            "thinksmart-client.service", "thinksmart-kiosk.service"] in calls


@pytest.mark.parametrize("zone", ["", None, 5, "Asia/Atlantis", "../passwd", "Asia/../../passwd", "Asia", "Asia/Tokyo; reboot", "-h", "A" * 256, "Asia/" + "x" * 300, "Asia/Calcutta\n", "Asia/Ca lcutta"])
def test_rejects_unknown_zone_without_setting(device, zone):
    calls, state = device
    with pytest.raises(UIError):
        timezone.apply(zone)
    assert not any("set-timezone" in c for c in calls)
    assert state["zone"] == "Etc/UTC"


def test_accepts_old_name_that_has_a_zone_file(device):
    calls, state = device
    assert timezone.apply("Asia/Calcutta")["timezone"] == "Asia/Calcutta"


def test_timeout_is_a_failure_not_a_crash(monkeypatch):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 15)
    monkeypatch.setattr(timezone.subprocess, "run", slow)
    r = timezone._run("timedatectl", "show")
    assert r.returncode == 124 and "timed out" in r.stderr


def test_denied_names_the_manual_command(device):
    calls, state = device
    state["set_rc"] = 1
    with pytest.raises(UIError) as e:
        timezone.apply("Asia/Tokyo")
    assert "sudo timedatectl set-timezone Asia/Tokyo" in str(e.value)
    assert not any(c[0] == "systemctl" for c in calls)


def test_restart_failure_is_reported(device):
    calls, state = device
    state["restart_rc"] = 1
    r = timezone.apply("Asia/Hong_Kong")
    assert r["timezone"] == "Asia/Hong_Kong" and r["restarted"] is False and r["restart_error"] == "Unit not found"


@pytest.fixture
def cfg_path(tmp_path):
    p = tmp_path / ".config.yaml"
    p.write_text("server:\n  ip: 0.0.0.0\n", encoding="utf-8")
    return p


@pytest.fixture
async def client(cfg_path):
    app = web.Application()
    AdminHandler({"selected_module": {}, "LLM": {}}, ws_server=None, config_path=cfg_path).register(app)
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_api_requires_login_and_validates(client, device):
    assert (await client.get("/admin/api/timezone")).status == 401
    assert (await client.post("/admin/api/timezone", json={"timezone": "Asia/Tokyo"})).status == 401
    assert (await client.post("/admin/api/setup", json={"password": "pass-1234"})).status == 200
    assert await (await client.get("/admin/api/timezone")).json() == {"ok": True, "available": True, "timezone": "Etc/UTC"}
    r = await client.post("/admin/api/timezone", json={"timezone": "Asia/Atlantis"})
    assert r.status == 400 and (await r.json())["msg_key"] == "设备不认识这个时区：{zone}"
    r = await client.post("/admin/api/timezone", json={"timezone": "Asia/Tokyo"})
    assert (await r.json()) == {"ok": True, "timezone": "Asia/Tokyo", "restarted": True, "restart_error": ""}
