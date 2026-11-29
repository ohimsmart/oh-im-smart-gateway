"""后台一键设定时区：只认 timedatectl 列表里的时区或有时区文件的旧名称，命令以参数列表传入，失败给出手动命令。"""
import subprocess
import threading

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
    zoneinfo = tmp_path / "zoneinfo"
    (zoneinfo / "Asia").mkdir(parents=True)
    (zoneinfo / "Asia" / "Calcutta").write_text("TZif")
    (tmp_path / "passwd").write_text("")
    monkeypatch.setattr(timezone, "DEVICE_UNIT", unit)
    monkeypatch.setattr(timezone, "ZONEINFO", zoneinfo)
    monkeypatch.setattr(timezone, "_client_version", lambda: state["client"])
    monkeypatch.setattr(timezone.shutil, "which", lambda name: "/usr/bin/" + name)
    calls, state = [], {"zone": "Etc/UTC", "set_rc": 0, "show_rc": 0, "client": "1.0.1"}
    monkeypatch.setattr(timezone.time, "tzset", lambda: calls.append(["tzset"]))

    def run(*args, timeout=15):
        args = list(args)
        calls.append(args)
        rc, out, err = 0, "", ""
        if args[:2] == ["timedatectl", "show"]:
            rc, out = state["show_rc"], "" if state["show_rc"] else state["zone"] + "\n"
        elif args[:2] == ["timedatectl", "list-timezones"]:
            out = ZONES
        elif args[:3] == ["timedatectl", "--no-ask-password", "set-timezone"]:
            rc, err = state["set_rc"], "Interactive authentication required." if state["set_rc"] else ""
            if not rc:
                state["zone"] = args[3]
        return subprocess.CompletedProcess(args, rc, out, err)

    monkeypatch.setattr(timezone, "_run", run)
    return calls, state


def test_not_a_device(monkeypatch, tmp_path):
    monkeypatch.setattr(timezone, "DEVICE_UNIT", tmp_path / "missing")
    assert timezone.describe() == {"available": False}
    with pytest.raises(UIError):
        timezone.apply("Asia/Tokyo")


def test_sets_zone_and_rereads_it(device):
    calls, state = device
    assert timezone.describe() == {"available": True, "timezone": "Etc/UTC"}
    assert timezone.apply("Asia/Tokyo") == {"timezone": "Asia/Tokyo"}
    assert ["timedatectl", "--no-ask-password", "set-timezone", "Asia/Tokyo"] in calls
    assert calls[-1] == ["tzset"]


def test_accepts_old_name_that_has_a_zone_file(device):
    assert timezone.apply("Asia/Calcutta") == {"timezone": "Asia/Calcutta"}


@pytest.mark.parametrize("zone", ["", None, 5, "Asia/Atlantis", "../passwd", "Asia/../../passwd", "Asia",
                                  "Asia/Tokyo; reboot", "-h", "A" * 256, "Asia/" + "x" * 300,
                                  "Asia/Calcutta\n", "Asia/Ca lcutta"])
def test_rejects_unknown_zone_without_setting(device, zone):
    calls, state = device
    with pytest.raises(UIError):
        timezone.apply(zone)
    assert not any("set-timezone" in c for c in calls)
    assert state["zone"] == "Etc/UTC"


@pytest.mark.parametrize("version", ["1.0.0", "0.9.9", "1.0", "?", ""])
def test_an_older_client_is_refused(device, version):
    calls, state = device
    state["client"] = version
    with pytest.raises(UIError) as e:
        timezone.apply("Asia/Tokyo")
    assert e.value.key.startswith("请先在设备屏幕上装好在线更新") and e.value.status == 409
    assert state["zone"] == "Etc/UTC"


def test_a_silent_client_is_not_called_old(device):
    calls, state = device
    state["client"] = None
    with pytest.raises(UIError) as e:
        timezone.apply("Asia/Tokyo")
    assert e.value.key == "语音客户端没有回应，等它运行起来再试" and e.value.status == 503


@pytest.mark.parametrize("version", ["1.0.1", "1.0.10", "1.1.0", "2.0.0", "1.10.0"])
def test_clients_that_follow_pass(device, version):
    calls, state = device
    state["client"] = version
    assert timezone.apply("Asia/Tokyo") == {"timezone": "Asia/Tokyo"}


def test_client_version_comes_from_its_health(monkeypatch):
    class Conn:
        body = b'{"version": "1.0.1", "mic": true}'
        status = 200

        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8090)

        def request(self, method, path):
            if Conn.body is None:
                raise ConnectionRefusedError
            assert (method, path) == ("GET", "/api/health")

        def getresponse(self):
            if Conn.body == b"cut":
                raise timezone.http.client.IncompleteRead(b"")
            return type("R", (), {"read": lambda s, n: Conn.body[:n], "status": Conn.status})()

        def close(self):
            pass
    monkeypatch.setattr(timezone.http.client, "HTTPConnection", Conn)
    assert timezone._client_version() == "1.0.1"
    Conn.status = 500
    assert timezone._client_version() is None           # an error page says nothing
    Conn.status = 200
    for body in (b"[1]", b"not json", b"cut", None, b'{"version": "1.0.1"' + b" " * 5000 + b"}",
                 b'{"version": "1.0.1"}' + b" " * 5000 + b"garbage"):   # (None: the connection is refused)
        Conn.body = body
        assert timezone._client_version() is None


def test_denied_names_the_manual_command(device):
    calls, state = device
    state["set_rc"] = 1
    with pytest.raises(UIError) as e:
        timezone.apply("Asia/Tokyo")
    assert "required。" in str(e.value) and "sudo timedatectl set-timezone Asia/Tokyo" in str(e.value)
    assert ["tzset"] not in calls


def test_unreadable_zone_is_an_error(device):
    calls, state = device
    state["show_rc"] = 1
    with pytest.raises(UIError) as e:
        timezone.describe()
    assert str(e.value).endswith("timedatectl exit 1, no zone")


def test_second_change_while_one_runs_is_refused(device):
    assert timezone._LOCK.acquire(blocking=False)
    errors = []

    def second():
        try:
            timezone.apply("Asia/Tokyo")
        except UIError as e:
            errors.append(e)
    t = threading.Thread(target=second, daemon=True)
    t.start()
    t.join(5)   # (a blocking acquire would hang here, not the whole suite)
    timezone._LOCK.release()
    assert not t.is_alive() and len(errors) == 1
    assert timezone.apply("Asia/Tokyo") == {"timezone": "Asia/Tokyo"}


def test_timeout_is_a_failure_not_a_crash(monkeypatch):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 15)
    monkeypatch.setattr(timezone.subprocess, "run", slow)
    r = timezone._run("timedatectl", "show")
    assert r.returncode == 124 and "timed out" in r.stderr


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
    calls, state = device
    assert (await client.get("/admin/api/timezone")).status == 401
    assert (await client.post("/admin/api/timezone", json={"timezone": "Asia/Tokyo"})).status == 401
    assert (await client.post("/admin/api/setup", json={"password": "pass-1234"})).status == 200
    assert await (await client.get("/admin/api/timezone")).json() == {"ok": True, "available": True, "timezone": "Etc/UTC"}
    r = await client.post("/admin/api/timezone", json={"timezone": "Asia/Atlantis"})
    assert r.status == 400 and (await r.json())["msg_key"] == "设备不认识这个时区：{zone}"
    r = await client.post("/admin/api/timezone", json={"timezone": "Asia/Tokyo"})
    assert (await r.json()) == {"ok": True, "timezone": "Asia/Tokyo"}
    state["set_rc"] = 1
    r = await client.post("/admin/api/timezone", json={"timezone": "Asia/Tokyo"})
    assert r.status == 500                              # the device refused: not the request's fault
    state["set_rc"] = 0
    state["show_rc"] = 1
    r = await client.get("/admin/api/timezone")
    assert r.status == 500 and (await r.json())["msg_key"] == "读取设备时区失败：{error}"
