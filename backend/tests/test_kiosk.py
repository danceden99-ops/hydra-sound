"""The status screen on HDMI: what it says, which box it asks, when the screen saver starts, and the drawing."""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import io
import json
import re
import shutil
import subprocess
import sys
from itertools import pairwise
from types import SimpleNamespace

import httpx
import measure_sim as sim
import pytest
from app.config import ClusterFollowerRecord, EQBand, EQPreset
from app.kiosk import display as display_mod
from app.kiosk import draw, drm, source, status, supervisor
from app.main import app
from app.orchestrator.manager import StreamInfo
from fastapi.testclient import TestClient
from PIL import Image


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# ------------------------------------------------------------------ the screen saver


def test_the_screen_saver_waits_ten_quiet_minutes() -> None:
    clock = Clock()
    idle = status.Idle(clock)
    controls = (30, False, "software", "music")

    def after(seconds: float, active: bool = False, now=controls) -> bool:
        clock.t += seconds
        idle.tick(active, now)
        return idle.saver

    assert not after(1) and not after(590) and after(10)
    assert not after(5, active=True)  # music starts: awake at once
    assert not after(3600, active=True)  # and stays awake while it plays
    assert not after(599) and after(2)
    idle.touch()  # somebody uses the web page
    assert not idle.saver and after(601)
    assert not after(1, now=(35, False, "software", "music"))  # the remote's volume key
    assert after(601, now=(35, False, "software", "music"))


@pytest.mark.parametrize(
    ("stream", "peak", "active"),
    [
        ({"active_source": "qobuz", "state": "playing"}, None, True),
        ({"active_source": "qobuz", "state": "paused"}, None, True),
        ({"active_source": None, "state": "idle"}, None, False),
        ({"active_source": "usb_input", "state": "playing"}, -30.0, True),
        ({"active_source": "usb_input", "state": "playing"}, -96.0, False),  # switched on, but the receiver is off
        ({"active_source": "usb_input", "state": "playing"}, None, True),  # cannot be read: better awake
    ],
)
def test_what_counts_as_a_session(monkeypatch, stream, peak, active) -> None:
    async def level():
        return peak

    monkeypatch.setattr(status, "line_peak_db", level)
    state = SimpleNamespace(orchestrator=SimpleNamespace(stream=StreamInfo(**stream), locked_by=""))
    assert asyncio.run(status.is_active(state)) is active


# ------------------------------------------------------------------ what it says


def _fir(name: str, pid: str) -> EQPreset:
    return EQPreset(id=pid, name=name, left_impulse_path="/x/l.wav", right_impulse_path="/x/r.wav")


def _state(cfg=None, online=True, **stream):
    cfg = cfg or sim.settings()
    cfg.system.node_role = "master"
    return SimpleNamespace(
        config_store=SimpleNamespace(get=lambda: cfg),
        orchestrator=SimpleNamespace(stream=StreamInfo(**stream), refresh_outgoing_format=lambda _c: None, get_renderers_status=lambda _c: {}, locked_by=""),
        pipeline=SimpleNamespace(requires_dsp=lambda *_a: True),
        slave_health=SimpleNamespace(get_status=lambda: {"online": online}),
        volume_controller=SimpleNamespace(hardware_error=None),
        kiosk_idle=status.Idle(),
    )


QOBUZ = {"active_source": "qobuz", "state": "playing", "title": "Track", "artist": "Artist", "album": "Album", "artwork_url": "https://img.example/x.jpg", "incoming_format": "FLAC", "incoming_rate": 96000, "incoming_bit_depth": 24, "outgoing_rate": 44100}


def test_the_name_of_the_active_fir_is_shown() -> None:
    cfg = sim.settings()
    cfg.eq_presets = [_fir("DecayCore Gentle", "a"), EQPreset(id="b", name="Movies", bands=[EQBand(freq=40, gain=-3)]), _fir("Tweeter FIR", "c")]
    for bus in (cfg.outputs[0], cfg.outputs[2]):
        bus.eq_enabled, bus.eq_preset_id = True, "a"

    def box() -> tuple:
        n = status.build(_state(cfg, **QOBUZ), {})["nodes"][1]
        return n["title"], n["line"], n["detail"]

    assert box() == ("FIR filter", "DecayCore Gentle", "Room EQ on, 2 of 4 outputs")
    cfg.outputs[2].eq_preset_id = "c"
    assert box()[:2] == ("FIR filters", "DecayCore Gentle, Tweeter FIR")
    cfg.outputs[0].muted = cfg.outputs[2].muted = True  # a filter on a silent output is not active
    assert box() == ("Room EQ", "Off", "No FIR")
    cfg.outputs[1].eq_enabled, cfg.outputs[1].eq_preset_id = True, "b"
    assert box() == ("Room EQ", "Movies", "On, no FIR")
    cfg.outputs[0].muted, cfg.outputs[0].eq_enabled = False, False  # Room EQ switched off
    assert "DecayCore" not in str(box())


def test_music_with_the_rear_sub_and_without() -> None:
    s = status.build(_state(**QOBUZ), {"overall": {"issues": []}})
    assert (s["heading"], s["title"], s["artist"], s["album"]) == ("Qobuz Connect, playing", "Track", "Artist", "Album")
    assert s["nodes"][0]["detail"] == "FLAC, 96 kHz, 24-bit" and s["nodes"][3]["detail"] == "44.1 kHz"
    assert s["nodes"][3]["line"] == "4 outputs and rear sub" and s["notice"]["text"] == "No audio problems" and len(s["art"]) == 16
    s = status.build(_state(online=False, **QOBUZ), {})
    assert s["nodes"][3] | {"detail": ""} == {"title": "Outputs", "line": "4 outputs, no rear sub", "detail": "", "tone": "bad"}
    assert s["notice"] == {"text": "The rear sub is silent", "level": "bad"} and s["boxes"][1]["text"] == "offline"


def test_movies_and_nothing_at_all() -> None:
    cfg = sim.settings()
    cfg.profiles.enabled, cfg.profiles.active_id = True, "home_theater"
    s = status.build(_state(cfg, active_source="usb_input", state="playing"), {})
    assert (s["heading"], s["title"], s["profile"], s["art"]) == ("Line input, playing", "Home Theater", "Home Theater", "")
    s = status.build(_state(), {})
    assert (s["heading"], s["title"], s["state"]) == ("Ready", "Nothing playing", "idle")


def test_every_follower_is_listed_once_and_trouble_comes_first() -> None:
    cfg = sim.settings()
    cfg.cluster.role = "leader"
    cfg.cluster.known_followers = [ClusterFollowerRecord(uuid=str(i), name=f"box{i}", ip=f"10.0.0.{9 + i}", port=8000, status="offline" if i == 6 else "online") for i in range(7)]
    names = [(b["name"], b["ok"]) for b in status.build(_state(cfg, **QOBUZ), {})["boxes"]]
    assert len(names) == status.MAX_BOXES and names[1] == ("box6", False)  # box0 is the rear box itself
    assert "box0" not in dict(names)


def test_problems_are_short_and_do_not_count_seconds() -> None:
    from app.system import health

    names = set(re.findall(r'_issue\(\s*"([a-z_]+)"', inspect.getsource(health.evaluate_health)))
    assert len(names) >= 9 and names - {"hw_volume"} <= {k for k in status.PROBLEMS if isinstance(k, str)}

    def notice(*issues) -> dict:
        return status.build(_state(**QOBUZ), {"overall": {"issues": [{"key": k, "level": lv, "message": "x 7s ago"} for k, lv in issues]}})["notice"]

    assert notice(("cpu", "yellow"), ("xrun", "red")) == {"text": "Audio dropout just now", "level": "bad"}
    assert notice(("renderer:spotify", "yellow")) == {"text": "Spotify has a problem", "level": "warn"}
    p = draw.Picture()
    assert all(p.length(t, 31, draw.MEDIUM) < 680 for t in status.PROBLEMS.values())


@pytest.mark.parametrize("url", ["", "file:///etc/passwd", "http://localhost/x", "http://127.0.0.1:8000/api/config", "http://169.254.169.254/x", "http://[::1]/x", "ftp://a/b"])
def test_no_cover_from_this_box_itself(url) -> None:
    assert status.art_id(url) == ""


# ------------------------------------------------------------------ which box is asked


def _net(monkeypatch, answer) -> list:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return answer(request)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return asked


def test_every_box_asks_the_main_one(monkeypatch) -> None:
    asked = _net(monkeypatch, lambda _r: httpx.Response(200, json={"mode": "status", "name": "main"}))
    cfg = sim.settings()
    state = SimpleNamespace(cluster_manager=SimpleNamespace(current_leader=lambda: {"name": "hydrasound", "ip": "10.0.0.5", "port": 8000}))
    main = source.MainBox()
    cfg.system.node_role = "master"
    assert asyncio.run(main.screen(state, cfg)) is None and asked == []  # the main box answers itself
    cfg.system.node_role, cfg.dba.paired_master_ip = "slave_dba", "10.0.0.2"
    assert asyncio.run(main.screen(state, cfg))["name"] == "main" and asked[-1] == "http://10.0.0.2:8000/api/kiosk/screen?hops=1"
    cfg.system.node_role, cfg.cluster.role = "standalone", "follower"
    assert asyncio.run(main.screen(state, cfg))["name"] == "main" and asked[-1].startswith("http://10.0.0.5:8000/")
    assert asyncio.run(main.screen(state, cfg, hops=2)) is None  # two boxes that point at each other


def test_a_main_box_that_is_gone_or_too_old(monkeypatch) -> None:
    clock, now = Clock(), {"answer": httpx.Response(200, json={"mode": "status", "name": "main"})}

    def answer(_r):
        if isinstance(now["answer"], Exception):
            raise now["answer"]
        return now["answer"]

    _net(monkeypatch, answer)
    cfg = sim.settings()
    cfg.system.node_role, cfg.dba.paired_master_ip = "slave_dba", "10.0.0.2"
    main = source.MainBox(clock)

    def ask(after: float = 0) -> dict:
        clock.t += after
        return asyncio.run(main.screen(None, cfg))

    assert ask()["mode"] == "status"
    now["answer"] = httpx.ConnectError("gone")
    assert ask(5)["mode"] == "status"  # one lost answer changes nothing
    lost = ask(10)
    assert lost["mode"] == "message" and lost["title"] == "The master does not answer" and not lost["saver"]
    assert ask(601)["saver"]
    now["answer"] = httpx.Response(404)
    assert "newer Hydra Sound version" in ask()["title"]
    cfg.dba.paired_master_ip = ""
    assert ask()["mode"] == "message"


def test_a_rear_box_with_an_old_saved_address_asks_the_leader(monkeypatch) -> None:
    def answer(r):
        if r.url.host == "10.0.0.2":
            raise httpx.ConnectError("moved")
        return httpx.Response(200, json={"mode": "status", "name": "main"})

    asked = _net(monkeypatch, answer)
    cfg = sim.settings()
    cfg.system.node_role, cfg.cluster.role, cfg.dba.paired_master_ip = "slave_dba", "follower", "10.0.0.2"
    state = SimpleNamespace(cluster_manager=SimpleNamespace(current_leader=lambda: {"name": "hydrasound", "ip": "10.0.0.5", "port": 8000}))
    main = source.MainBox()
    assert asyncio.run(main.screen(state, cfg))["name"] == "main" and asked[-1].startswith("http://10.0.0.5:8000/")
    cfg.dba.paired_master_ip = ""  # never saved
    assert asyncio.run(source.MainBox().screen(state, cfg))["name"] == "main"
    cfg.cluster.role, cfg.dba.paired_master_ip = "off", "10.0.0.2"
    lost = asyncio.run(source.MainBox().screen(state, cfg))
    assert lost["title"] == "The master does not answer" and "Asked at 10.0.0.2:8000." in lost["detail"]


# ------------------------------------------------------------------ the app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(drm, "connectors", lambda *_a: [])
    with TestClient(app) as c:
        yield c


def test_the_app_answers_and_draws_a_preview(client) -> None:
    s = client.get("/api/kiosk/screen").json()
    assert s["mode"] == "status" and s["title"] == "Nothing playing" and s["saver"] is False
    app.state.kiosk_idle._since -= 700
    assert app.state.kiosk_idle.saver and client.post("/api/kiosk/activity").json() == {"ok": True} and not app.state.kiosk_idle.saver
    assert client.get("/api/kiosk/art/0123456789abcdef").status_code == 404 and client.get("/api/kiosk/art/..%2Fx").status_code == 404
    res = client.get("/api/kiosk/preview.png")
    assert res.status_code == 200 and Image.open(io.BytesIO(res.content)).size == (1920, 1080)
    assert client.get("/api/kiosk/display").json() == {"enabled": True, "supported": False, "connected": False, "showing": "", "error": "", "shows": "", "found": True}


def test_the_display_program_runs_only_while_a_display_is_there(monkeypatch) -> None:
    from app.config import HydraConfig

    cfg, sockets, started = HydraConfig(), [], []
    monkeypatch.setattr(drm, "connectors", lambda *_a: list(sockets))
    monkeypatch.setattr(supervisor.sys, "executable", sys.executable)
    real = asyncio.create_subprocess_exec
    script = {"text": "import time;print('showing 1920x1080',flush=True);time.sleep(60)"}

    async def fake(*args, **kw):
        started.append(args[-1])
        return await real(sys.executable, "-c", script["text"], **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    state = SimpleNamespace(config_store=SimpleNamespace(get=lambda: cfg), orchestrator=SimpleNamespace(stream=StreamInfo()))

    async def go() -> None:
        sup = supervisor.DisplaySupervisor()
        await sup.look(state)
        assert started == [] and not sup.running
        one, two = ({"card": "card1", "name": f"HDMI-A-{i}", "connected": True} for i in (1, 2))
        sockets.append(one)
        await sup.look(state)
        await sup.look(state)
        assert started == ["HDMI-A-1"] and sup.view(state)["showing"] == "HDMI-A-1"
        sockets[:] = [one | {"connected": False}, two]  # moved to the other socket
        await sup.look(state)
        assert started == ["HDMI-A-1", "HDMI-A-2"]
        cfg.system.status_display = False
        await sup.look(state)
        assert not sup.running
        cfg.system.status_display = True
        cfg.audio.device_name, state.orchestrator.stream.state = "vc4-hdmi-0", "playing"
        await sup.look(state)
        assert not sup.running  # the sound goes over HDMI: wait for a pause
        state.orchestrator.stream.state = "idle"
        script["text"] = "print('error: Another program uses the display (a desktop?).');raise SystemExit(4)"
        await sup.look(state)
        await sup._reader
        assert "Another program" in sup.view(state)["error"]
        n = len(started)
        await sup.look(state)
        assert len(started) == n  # not again and again
        await sup.stop()

    asyncio.run(go())


def test_the_log_says_whether_it_runs_and_what_it_takes(monkeypatch, caplog) -> None:
    from app.config import HydraConfig

    cfg, sockets, used = HydraConfig(), [{"card": "card1", "name": "HDMI-A-1", "connected": False}], [470]
    monkeypatch.setattr(drm, "connectors", lambda *_a: list(sockets))
    monkeypatch.setattr(supervisor, "used_memory", lambda: (used[0], 8062))
    monkeypatch.setattr(supervisor, "program_memory", lambda _pid: 51)
    monkeypatch.setattr(supervisor, "MEASURE_ON_S", 0.0)
    monkeypatch.setattr(supervisor, "MEASURE_OFF_S", 0.0)
    real = asyncio.create_subprocess_exec
    script = {"end": "time.sleep(60)"}
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *_a, **kw: real(sys.executable, "-c", "import time;print('showing 1920x1080',flush=True);" + script["end"], **kw))
    state = SimpleNamespace(config_store=SimpleNamespace(get=lambda: cfg), orchestrator=SimpleNamespace(stream=StreamInfo()))

    def lines() -> list[str]:
        found = [r.getMessage().removeprefix("[display] HDMI status screen: ") for r in caplog.records if "HDMI status screen" in r.getMessage()]
        caplog.clear()
        return found

    async def go() -> None:
        sup = supervisor.DisplaySupervisor()
        for _ in range(3):
            await sup.look(state)
        assert lines() == ["not active (no display plugged in). Memory: 470 of 8062 MB used."]  # once, at the start
        assert sup.summary(cfg) == "not active (no display plugged in)"
        sockets[0] = sockets[0] | {"connected": True}
        used[0] = 530
        await sup.look(state)
        for _ in range(100):
            if sup._picture:
                break
            await asyncio.sleep(0.05)
        await sup.look(state)
        await sup.look(state)
        assert lines() == ["active on HDMI-A-1 (1920x1080). Memory: 530 of 8062 MB used with it on, about 471 MB without it (it uses 59 MB)."]
        assert sup.summary(cfg) == "active on HDMI-A-1 (1920x1080), uses 59 MB"
        cfg.system.status_display, used[0] = False, 472
        for _ in range(3):
            await sup.look(state)
        assert lines() == ["not active (switched off in the settings). Memory: 472 of 8062 MB used, 530 MB while it was on."]
        # The program sees the unplugging first and ends by itself: still one line in the log.
        cfg.system.status_display, script["end"] = True, "raise SystemExit(3)"
        await sup.look(state)
        await sup._reader
        assert not sup.running
        sockets[0] = sockets[0] | {"connected": False}
        for _ in range(4):
            await sup.look(state)
        assert lines() == ["not active (no display plugged in). Memory: 472 of 8062 MB used."]
        await sup.stop()

    with caplog.at_level("INFO", logger=supervisor.logger.name):
        asyncio.run(go())


# ------------------------------------------------------------------ drawing


def _screen(**over) -> dict:
    nodes = [{"title": t, "line": a, "detail": b, "tone": "on"} for t, a, b in (("Source", "Qobuz", "FLAC"), ("FIR filter", "DecayCore Gentle", "Room EQ on"), ("Volume", "34%", "Software"), ("Outputs", "4 outputs", "96 kHz"))]
    return {
        "v": 1, "mode": "status", "profile": "Music", "state": "playing", "heading": "Qobuz Connect, playing", "title": "Track", "artist": "Artist", "album": "Album", "art": "",
        "volume": {"percent": 34, "muted": False, "label": "Volume"}, "nodes": nodes, "boxes": [{"name": "hydrasound", "ok": True, "text": "ready"}], "notice": {"text": "No audio problems", "level": ""},
        "saver": False, "saver_text": status.SAVER_TEXT, **over,
    }  # fmt: skip


def _ink(image, box) -> bool:
    return len(image.crop(box).getcolors(100000) or [1, 1]) > 1


@pytest.mark.parametrize("size", [(1920, 1080), (1280, 800), (800, 480), (1024, 1280)])
def test_nothing_runs_off_the_screen(size) -> None:
    long = "Wagner: Götterdämmerung, WWV 86D / Act 3 " * 4
    boxes = [{"name": "a-box-with-a-long-name", "ok": i != 2, "text": "ready" if i != 2 else "output not connected"} for i in range(5)]
    screen = _screen(title=long, artist=long, album=long, profile=long, boxes=boxes, notice={"text": long, "level": "bad"}, art="a" * 16)
    for n in screen["nodes"]:
        n.update(line=long, detail=long)
    image = draw.status_picture(screen, b"not a picture", *size)
    k = min(size[0] / 1920, size[1] / 1080)
    left, right = (size[0] - 1920 * k) / 2 + 60 * k, (size[0] + 1920 * k) / 2 - 60 * k
    assert image.size == size and not _ink(image, (0, 0, int(left), size[1])) and not _ink(image, (int(right) + 1, 0, *size))


def test_the_screen_only_draws_what_is_new() -> None:
    class Fake:
        width, height = 1920, 1080

        def __init__(self) -> None:
            self.drawn: list[tuple] = []

        def draw(self, pixels, x, y, w, h) -> None:
            assert len(pixels) == w * h * 4
            self.drawn.append((x, y, w, h))

        def changed(self) -> None:
            pass

    fake, clock, now = Fake(), Clock(), {"screen": _screen()}

    def fetch(url: str) -> bytes:
        if isinstance(now["screen"], Exception):
            raise now["screen"]
        return json.dumps(now["screen"]).encode()

    s = display_mod.Screen(fake, "http://x", fetch, clock)

    def turn(seconds: float = 1.0) -> int:
        clock.t += seconds
        fake.drawn.clear()
        s.ask()
        s.paint()
        s.move(0.05)
        return len(fake.drawn)

    clock.t = 0.0
    assert turn() == 1 and turn() == 0
    now["screen"] = _screen(title="Next track")
    assert turn() == 1
    assert turn(display_mod.SHIFT_S) == 1  # a few pixels further, against burn-in
    now["screen"] = _screen(saver=True)
    assert turn() == 2 and turn() == 1  # black, then only the sentence moves
    seen = set()
    for _ in range(4000):
        s.move(0.2)
        x, y, w, h = fake.drawn[-1]
        assert 0 <= x <= 1920 - w and 0 <= y <= 1080 - h
        seen.add((x // 200, y // 200))
    assert len(seen) > 12  # all over the screen
    now["screen"] = OSError("Hydra restarts")
    assert turn(5) == 1 and s.saver  # keeps what it had
    turn(20)
    assert s.data["title"] == "Hydra Sound is starting"
    now["screen"] = _screen()
    assert turn() == 1 and s.saver is None


# ------------------------------------------------------------------ the display driver


def _mode(w: int, h: int, hz: int = 60, best: bool = False, interlaced: bool = False) -> drm.ModeInfo:
    return drm.ModeInfo(hdisplay=w, vdisplay=h, vrefresh=hz, type=8 if best else 0, flags=0x10 if interlaced else 0)


def test_the_picture_size_that_is_chosen() -> None:
    def pick(*modes) -> tuple:
        m = drm.choose_mode(list(modes))
        return m.hdisplay, m.vdisplay, m.vrefresh

    assert pick(_mode(3840, 2160, best=True), _mode(1920, 1080, 60, interlaced=True), _mode(1920, 1080, 24), _mode(1920, 1080, 60), _mode(1280, 720)) == (1920, 1080, 60)
    assert pick(_mode(1280, 800, best=True), _mode(1024, 768)) == (1280, 800, 60)
    assert pick(_mode(3840, 2160, best=True), _mode(2560, 1440)) == (2560, 1440, 60)
    with pytest.raises(drm.DisplayError):
        drm.choose_mode([])


def test_sockets_are_read_from_the_system(tmp_path) -> None:
    for name, text in (("card1-HDMI-A-1", "connected"), ("card1-HDMI-A-2", "disconnected"), ("card1-Writeback-1", "unknown"), ("card0", None)):
        (tmp_path / name).mkdir()
        if text:
            (tmp_path / name / "status").write_text(text + "\n")
    assert drm.connectors(tmp_path) == [{"card": "card1", "name": "HDMI-A-1", "connected": True}, {"card": "card1", "name": "HDMI-A-2", "connected": False}]
    assert drm.connectors(tmp_path / "none") == []


@pytest.mark.skipif(shutil.which("gcc") is None, reason="no C compiler")
def test_the_driver_calls_match_the_kernels_own_header(tmp_path) -> None:
    pairs = {
        "drm_mode_modeinfo": drm.ModeInfo, "drm_mode_card_res": drm.CardRes, "drm_mode_get_connector": drm.GetConnector, "drm_mode_get_encoder": drm.GetEncoder, "drm_mode_crtc": drm.Crtc,
        "drm_mode_create_dumb": drm.CreateDumb, "drm_mode_map_dumb": drm.MapDumb, "drm_mode_fb_cmd": drm.FbCmd, "drm_mode_fb_dirty_cmd": drm.DirtyFb,
    }  # fmt: skip
    calls = {
        "SET_MASTER": drm.SET_MASTER, "MODE_GETRESOURCES": drm.GET_RESOURCES, "MODE_SETCRTC": drm.SET_CRTC, "MODE_GETENCODER": drm.GET_ENCODER, "MODE_GETCONNECTOR": drm.GET_CONNECTOR,
        "MODE_ADDFB": drm.ADD_FB, "MODE_DIRTYFB": drm.DIRTY_FB, "MODE_CREATE_DUMB": drm.CREATE_DUMB, "MODE_MAP_DUMB": drm.MAP_DUMB,
    }  # fmt: skip
    lines, want = [], []
    for name, kind in pairs.items():
        for field, _t in kind._fields_:
            lines.append(f'printf("%zu\\n", offsetof(struct {name}, {field}));')
            want.append(getattr(kind, field).offset)
        lines.append(f'printf("%zu\\n", sizeof(struct {name}));')
        want.append(ctypes.sizeof(kind))
    for name, number in calls.items():
        lines.append(f'printf("%lu\\n", (unsigned long)DRM_IOCTL_{name});')
        want.append(number)
    src = tmp_path / "x.c"
    src.write_text("#include <stdio.h>\n#include <stddef.h>\n#include <drm/drm.h>\nint main(void){" + "".join(lines) + "return 0;}")
    built = subprocess.run(["gcc", str(src), "-o", str(tmp_path / "x")], capture_output=True, text=True, check=False)
    if built.returncode:
        pytest.skip("the kernel's headers are not installed")
    got = subprocess.run([str(tmp_path / "x")], capture_output=True, text=True, check=True).stdout.split()
    assert [int(x) for x in got] == want


# ------------------------------------------------------------------ the volume, read from across the room


def test_the_volume_number_flashes_while_it_changes() -> None:
    import numpy as np

    class Fake:
        width, height = 1920, 1080

        def __init__(self) -> None:
            self.picture, self.sizes = np.zeros((1080, 1920, 4), np.uint8), []

        def draw(self, pixels, x, y, w, h) -> None:
            self.picture[y : y + h, x : x + w] = np.frombuffer(pixels, np.uint8).reshape(h, w, 4)
            self.sizes.append((w, h))

        def changed(self) -> None:
            pass

    fake, clock, now = Fake(), Clock(), {"percent": 34, "muted": False, "asked": []}

    def fetch(url: str, _timeout: float = 6.0) -> bytes:
        now["asked"].append(url)
        if url.endswith("/volume"):
            if now.get("old"):
                raise OSError("404")
            if url.startswith("http://x/") and now.get("ask"):
                return json.dumps({"ask": now["ask"]}).encode()
            return json.dumps({k: now[k] for k in ("percent", "muted")}).encode()
        return json.dumps(_screen(art="a" * 16, volume={"percent": 34 if not now.get("old") else now["percent"], "muted": False, "label": "Volume"})).encode()

    s = display_mod.Screen(fake, "http://x", fetch, clock)
    clock.t = 0.0
    s.ask()
    s.paint()

    def turn(seconds: float = 0.05) -> bool:
        """Is the number bright now?"""
        clock.t += seconds
        s.ask_volume()
        s.paint_volume()
        number = fake.picture[620:800, 1400:1848, :3]
        return bool((number.min(axis=2) > 200).any())

    fake.sizes.clear()
    assert all(turn() for _ in range(40)) and fake.sizes == []  # nothing new, nothing drawn
    seen = []
    for i in range(40):  # the button is held for 2 seconds
        now["percent"] = 35 + i // 5
        seen.append(turn())
    assert {True, False} == set(seen) and sum(a != b for a, b in pairwise(seen)) in (6, 7, 8)
    assert max(w * h for w, h in fake.sizes) < 0.2 * 1920 * 1080  # the rest of the picture is left alone
    after = [turn() for _ in range(40)]
    assert all(after[22:]) and s.volume["percent"] == 42
    # exactly the picture that is drawn in one go
    whole = np.frombuffer(draw.pixels(draw.status_picture(s._with_volume(), b"", shift=display_mod.SHIFTS[0])), np.uint8).reshape(1080, 1920, 4)
    assert np.array_equal(whole[:, :, :3], fake.picture[:, :, :3])
    # the picture of the whole box may be a moment older: it does not turn the number back
    s.ask()
    s.paint()
    assert s.volume["percent"] == 42 and not s.flashing

    # a follower shows the main box's volume, and asks it there
    # muted: MUTE in red, flashing once a second until the sound is back
    def red() -> bool:
        part = fake.picture[620:800, 1400:1848, :3].astype(int)
        return bool(((part[:, :, 2] > 200) & (part[:, :, 1] < 120)).any())

    s.volume_at = -1e9
    now["muted"] = True
    turn(1)
    assert red() and not turn(0)  # at once, and no white number any more
    flashes = [(turn(), red())[1] for _ in range(400)]  # 20 seconds
    assert sum(a != b for a, b in pairwise(flashes)) in (39, 40, 41)
    now["muted"] = False
    turn(1)
    assert turn(1) and all(turn() for _ in range(20)) and not red()

    now.update(ask="http://main:8000", percent=43)
    turn(1)
    turn(1)
    assert now["asked"][-1] == "http://main:8000/api/kiosk/volume"
    # an older main box: once a second, with the rest
    now.update(old=True, percent=50)
    for _ in range(6):
        turn(1)
    n = len(now["asked"])
    turn(1)
    assert len(now["asked"]) == n
    s.ask()
    assert s.volume["percent"] == 50 and s.flashing


def test_the_volume_alone_is_asked_for(client) -> None:
    assert client.get("/api/kiosk/volume").json() == {"percent": app.state.config_store.get().volume.current_volume, "muted": False}


def test_cover_and_volume_can_be_read_across_the_room() -> None:
    """12 ft away from a 24 inch monitor (0.277 mm a pixel): the number's figures are over 4 cm high."""
    p = draw.Picture()
    _left, top, _right, bottom = p.font(draw.NUMBER, draw.BOLD).getbbox("34%", anchor="ls")
    assert (bottom - top) * 0.277 > 40 and draw.COVER * 0.277 > 190
    for shown in (100, 7):
        strip, x, y = draw.volume_strip(_screen(art="a" * 16, volume={"percent": shown, "muted": False, "label": "Volume"}), True)
        assert x > draw.X0 + draw.COVER and y + strip.height <= 830
