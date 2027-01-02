"""Lip sync, the devices around it: mpv asks for its delay, clips are cast to Jellyfin players, an HDFury is watched."""

from __future__ import annotations

import json
import shutil
import subprocess
import time

import httpx
import pytest
from app.lipsync import clips, hdfury, jellyfin, mpv, runner, store
from fastapi.testclient import TestClient

INFO = '{\n"portseltx0":"0", "portseltx1":"0", "RX0":" 4K%s 422 BT709 12b SDR 297MHz\n2.2", "RX1":"", "TX1":""}'  # a real Vertex2, its line break included
LLDV = '{"VSI":"81:01:18:b0:46:d0:00:03:00"}'


def result(sound, starts, *, own=True, rate="24", avr=0, player="PC with mpv", setup="x", **more):
    return store.Record(id=store.new_id(), at="2027-01-01 16:00", clip="c", player=player, own_delay=own, avr_ms=avr, rate=rate, sound=sound, setup=setup, starts=starts, **more)


@pytest.fixture
def box(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        app.state.lipsync_runner = None
        yield c
        app.state.lipsync_runner = None


# ------------------------------------------------------------------------------------------------- mpv


@pytest.mark.parametrize(("codec", "profile", "title", "bitstream", "sound"), [
    ("truehd", "Dolby TrueHD + Dolby Atmos", "", True, "TrueHD Atmos"), ("eac3", "", "English DD+ Atmos 5.1", True, "DD+ Atmos"), ("eac3", "", "Surround", True, "Dolby Digital Plus"),
    ("ac3", "", "", True, "Dolby Digital"), ("dts", "DTS-HD MA", "", True, "DTS-HD MA"), ("dca", "", "DTS-HD MA 5.1", True, "DTS-HD MA"), ("dts", "DTS-HD MA + DTS:X", "", True, "DTS:X"),
    ("truehd", "Dolby TrueHD + Dolby Atmos", "", False, "PCM"), ("aac", "LC", "", False, "PCM"), ("", "", "", True, "Unknown"),
])  # fmt: skip
def test_what_mpv_says_gets_the_names_of_the_clips(codec, profile, title, bitstream, sound):
    assert mpv.sound_of(codec, profile, title, bitstream) == sound


def test_frame_rates():
    assert [mpv.rate_of(f) for f in (23.976, 24.0, 29.97, 30.0, 59.94, 60.0, 25.0, 50.0, 0.0, None)] == ["24", "24", "30", "30", "60", "60", None, None, None, None]


def test_mpv_gets_the_measured_delay_and_0_for_everything_else(box, tmp_path):
    store.add(tmp_path, result("TrueHD Atmos", [-68, -46, -44, -40]))
    store.add(tmp_path, result("Dolby Digital", [59, 20], own=False, player="Roku"))  # the Roku's value is not mpv's
    store.add(tmp_path, result("DTS-HD MA", [60], setup="x"))

    def ask(**q):
        res = box.get("/api/lipsync/mpv", params={"fps": 23.976, "codec": "truehd", "profile": "Dolby TrueHD + Dolby Atmos", **q})
        assert res.status_code == 200
        return res.json()

    got = ask(name="Film.mkv")
    assert (got["found"], got["delay_ms"], got["delay"], got["reason"]) == (True, -54, -0.054, "ok")
    for q in ({"fps": 29.97}, {"fps": 25}, {"fps": 50}, {"codec": "ac3", "profile": ""}, {"codec": "eac3"}, {"bitstream": "no"}, {"codec": "x" * 60, "profile": ""}):
        got = ask(**q)
        assert (got["ok"], got["found"], got["delay"], got["delay_ms"], got["reason"]) == (True, False, 0, 0, "not measured"), q
    assert box.get("/api/lipsync/mpv").json()["delay"] == 0  # nothing said at all


def test_nothing_measured_yet_is_0(box):
    got = box.get("/api/lipsync/mpv?fps=23.976&codec=ac3").json()
    assert (got["ok"], got["delay"], got["reason"]) == (True, 0, "not measured")
    assert box.get("/api/lipsync/mpv/table").json()["delays"] == []


def test_test_clips_play_without_a_delay_until_it_is_checked(box, tmp_path):
    store.add(tmp_path, result("Dolby Digital", [50, 39, 26]))
    url = "/api/lipsync/mpv?fps=23.976&codec=ac3&name=hydra-lipsync-24-dolby-digital.mkv"
    assert (box.get(url).json()["delay_ms"], box.get(url).json()["reason"]) == (0, "test clip")
    assert box.put("/api/lipsync/devices", json={"mpv_check": True}).json()["mpv_check"] is True
    assert box.get(url).json()["delay_ms"] == 38
    run = runner.runner_for(box.app.state)
    assert run.mpv.last_for_clip("Dolby Digital", "24") == 38  # fills in the form
    assert [a["delay_ms"] for a in box.get("/api/lipsync/live").json()["asked"]] == [38, 0]  # not one line per question


def test_the_receivers_present_value_counts(box, tmp_path, monkeypatch):
    from app.audio import avr_reader

    store.add(tmp_path, result("Dolby Digital", [10, 20, 30], avr=40))  # 50 to 70 early without any delay
    cfg = box.app.state.config_store.get()
    cfg.avr.ip = "192.168.1.9"
    box.app.state.config_store.save(cfg)
    asked = []
    monkeypatch.setattr(avr_reader, "read_yamaha_lipsync", lambda ip, timeout: asked.append(ip) or {"lipsync_ms": 65})
    url = "/api/lipsync/mpv?fps=23.976&codec=ac3"
    got = box.get(url).json()
    assert (got["delay_ms"], got["avr_ms"], got["avr_from"]) == (-5, 65, "read")
    box.get(url)
    assert len(asked) == 1  # remembered for some seconds
    runner.runner_for(box.app.state).mpv._avr = None
    monkeypatch.setattr(avr_reader, "read_yamaha_lipsync", lambda ip, timeout: (_ for _ in ()).throw(RuntimeError("off")))
    got = box.get(url).json()
    assert (got["delay_ms"], got["avr_ms"], got["avr_from"]) == (20, 40, "last measurement")


def test_the_script_knows_this_box(box):
    res = box.get("/api/lipsync/mpv/hydra_lipsync.lua", headers={"host": "192.168.1.5:8000"})
    assert 'url = "http://192.168.1.5:8000"' in res.text
    assert "hydra_lipsync.lua" in res.headers["content-disposition"]
    odd = box.get("/api/lipsync/mpv/hydra_lipsync.lua", headers={"host": '192.168.1.5"; os.execute("x") --'})
    assert "os.execute" not in odd.text


@pytest.mark.skipif(not (shutil.which("mpv") and shutil.which("curl")) or clips.missing_tools(), reason="needs mpv, curl and ffmpeg")
def test_the_script_in_a_real_mpv(tmp_path):
    """Against a small web server of our own; the delay that mpv ends up with is read from mpv."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlsplit

    service, seen = mpv.Service(), []
    store.add(tmp_path, result("Dolby Digital", [50, 39, 26]))

    class Web(BaseHTTPRequestHandler):
        def do_GET(self):
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            seen.append(q)
            body = b"<html>oops" if "broken" in q["name"] else json.dumps(service.answer(
                tmp_path, ip="", check=False, fps=float(q["fps"]), codec=q["codec"], profile=q.get("profile", ""), title=q.get("title", ""), bitstream=q["bitstream"] == "yes", name=q["name"])).encode()  # fmt: skip
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    web = HTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        for name, fps in (("film & co.mkv", "24000/1001"), ("film25.mkv", "25"), ("broken.mkv", "24000/1001"), ("hydra-lipsync-24.mkv", "24000/1001")):
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=s=64x64:r={fps}:d=8", "-f", "lavfi", "-i", "anoisesrc=r=48000:d=8", "-c:v", "libx264", "-c:a", "ac3", str(tmp_path / name)], check=True)
        folder = tmp_path / "scripts"
        folder.mkdir()
        (folder / "hydra_lipsync.lua").write_text(mpv.script(f"http://127.0.0.1:{web.server_port}"))
        (folder / "look.lua").write_text('mp.register_event("file-loaded", function() mp.add_timeout(2, function() print("GOT", mp.get_property("filename"), mp.get_property("audio-delay")) mp.command("playlist-next force") end) end)')
        out = subprocess.run(
            ["mpv", "--no-config", "--vo=null", "--ao=null", "--audio-spdif=ac3", "--reset-on-next-file=audio-delay", f"--script={folder / 'hydra_lipsync.lua'}", f"--script={folder / 'look.lua'}",
             *(str(tmp_path / n) for n in ("film & co.mkv", "film25.mkv", "film & co.mkv", "broken.mkv", "hydra-lipsync-24.mkv"))], capture_output=True, text=True, timeout=90, check=False)  # fmt: skip
    finally:
        web.shutdown()
    got = [line.split("GOT", 1)[1].strip().rsplit(None, 1) for line in out.stdout.splitlines() if "GOT" in line]
    assert [(n, float(d)) for n, d in got] == [("film & co.mkv", 0.038), ("film25.mkv", 0.0), ("film & co.mkv", 0.038), ("broken.mkv", 0.0), ("hydra-lipsync-24.mkv", 0.0)], out.stdout
    assert seen[0]["name"] == "film & co.mkv"
    assert seen[0]["bitstream"] == "yes"


# ------------------------------------------------------------------------------------------------ HDFury


def test_what_the_hdfury_says():
    info = hdfury.parse(INFO % "23.975")
    assert hdfury.signal(info) == "4K23.975 422 BT709 12b SDR"
    assert hdfury.signal(info, {"VSI": "81:01:18:b0:46:d0:00:03"}) == "4K23.975 422 BT709 12b Dolby Vision (LLDV)"
    assert hdfury.signal({**info, "portseltx1": "1"}) == ""  # the other input is shown, and nothing is there
    assert [hdfury.fps_of(x) for x in ("4K23.975 422", "1080p59.940 RGB", "4K30 RGB", "")] == [23.975, 59.94, 30.0, None]
    for bad in ("<html>", "[1]", '{"a": 1}'):
        with pytest.raises(ValueError, match="HDFury"):
            hdfury.parse(bad)


def test_which_screen_rates_fit():
    assert [hdfury.fits(a, b) for a, b in ((23.975, 23.976), (29.969, 29.97), (30.0, 29.97), (59.94, 29.97), (119.88, 23.976), (29.969, 23.976), (59.94, 23.976), (25, 23.976))] == [True] * 5 + [False] * 3


def watch(*spans):
    w, t = hdfury.Watch(), 1000.0
    for text, seconds in spans:
        w.changes.append({"t": t, "at": "", "signal": text})
        t += seconds
    w.ended = t
    return w


def test_the_picture_during_the_clip_is_what_counts():
    good = watch(("4K29.969 SDR", 300), ("", 4), ("4K23.975 SDR", 40), ("", 3), ("4K29.969 SDR", 20), ("4K23.975 SDR", 40)).summary("24")
    assert (good["picture"], good["warnings"]) == ("4K23.975 SDR", [])  # the menu at 29.97 is no reason to worry
    assert "frame rate matching" in watch(("4K29.969 SDR", 100)).summary("24")["warnings"][0]
    assert "changed between starts" in watch(("4K23.975 SDR", 40), ("4K23.975 HDR", 40)).summary("24")["warnings"][0]
    assert "no picture" in watch(("", 10)).summary("24")["warnings"][0]
    assert hdfury.Watch().summary("24") is None


def test_watching_and_addresses(box, monkeypatch):
    picture = {"now": "29.969"}

    def answer(request):
        if "192.168.1.20" not in str(request.url):
            raise httpx.ConnectError("no")
        return httpx.Response(200, text=LLDV if "hdrpage" in request.url.path else INFO % picture["now"])

    monkeypatch.setattr(hdfury, "new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    monkeypatch.setattr(hdfury, "EVERY_S", 0.05)
    assert box.post("/api/lipsync/watch").status_code == 409
    for bad in ("http://192.168.1.20/x", "192.168.1.20/../", "a b", "x@y"):
        assert box.put("/api/lipsync/devices", json={"hdfury_ip": bad}).status_code == 422
    box.put("/api/lipsync/devices", json={"hdfury_ip": "192.168.1.21"})
    got = box.post("/api/lipsync/hdfury-test", json={"ip": "192.168.1.21"}).json()
    assert not got["ok"] and "Nothing answers at 192.168.1.21" in got["text"]
    box.put("/api/lipsync/devices", json={"hdfury_ip": " 192.168.1.20 "})
    got = box.post("/api/lipsync/hdfury-test", json={"ip": " 192.168.1.20 "}).json()
    assert got["ok"] and "It sees: 4K29.969 422 BT709 12b Dolby Vision (LLDV)." in got["text"]
    box.post("/api/lipsync/watch")
    time.sleep(0.4)
    picture["now"] = "23.975"
    time.sleep(0.4)
    box.post("/api/lipsync/watch/stop")
    seen = box.get("/api/lipsync/live").json()["watch"]
    assert seen["running"] is False
    assert [c["signal"][:8] for c in seen["changes"]] == ["4K29.969", "4K23.975"]
    run = runner.runner_for(box.app.state)
    assert run._screen("any", "24")["picture"].startswith("4K23.975")
    assert run._screen("any", "24") is None  # it belongs to one recording


def test_the_hdfury_can_be_tested_before_it_is_saved(box, monkeypatch):
    answer = {"do": lambda _r: httpx.Response(200, text='{"RX0":"", "RX1":""}')}
    monkeypatch.setattr(hdfury, "new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answer["do"](r))))

    def ask(ip="192.168.1.20"):
        return box.post("/api/lipsync/hdfury-test", json={"ip": ip}).json()

    assert ask() == {"ok": True, "text": "Connected to the HDFury at 192.168.1.20. It sees no picture now."}
    assert box.get("/api/lipsync").json()["hdfury_ip"] == ""  # nothing was saved
    assert not ask("")["ok"] and not ask("http://x/y")["ok"]

    def fails(exc):
        def do(_request):
            raise exc

        return do

    for do, text in (
        (fails(httpx.ConnectTimeout("")), "within 3 seconds"), (fails(httpx.ConnectError("[Errno -2] Name or service not known")), "not known on this network"),
        (lambda _r: httpx.Response(200, text="<html>a printer"), "not like an HDFury"), (lambda _r: httpx.Response(404), "not like an HDFury"),
    ):  # fmt: skip
        answer["do"] = do
        assert not ask()["ok"] and text in ask()["text"]


# ---------------------------------------------------------------------------------------------- Jellyfin


class Jellyfin:
    """A server with a Roku, an mpv, and a browser that cannot be controlled. Time runs 200 times faster."""

    def __init__(self, size):
        self.size, self.calls, self.playing, self.audio_direct, self.ignore, self.key = size, [], None, True, False, "abc123"

    def __call__(self, request):
        path = request.url.path
        assert request.headers["authorization"].startswith("MediaBrowser ")
        if f'Token="{self.key}"' not in request.headers["authorization"]:
            return httpx.Response(401)
        if path == "/Items":
            return httpx.Response(200, json={"Items": [{"Id": "other", "Path": "/m/Film.mkv", "MediaSources": [{"Size": 5}]}, {"Id": "aaaa-bbbb", "Path": "/m/renamed.mkv", "MediaSources": [{"Size": self.size}]}]})
        if path == "/Sessions":
            roku = {"Id": "s1", "Client": "JellyRock", "DeviceName": "Roku Ultra", "UserName": "d", "SupportsRemoteControl": True, "PlayableMediaTypes": ["Audio", "Video"]}
            if self.playing is not None:
                at = (time.monotonic() - self.playing) * 200
                if at < 41.9:
                    roku |= {"NowPlayingItem": {"Id": "aaaabbbb"}, "PlayState": {"PositionTicks": int(at * 1e7), "PlayMethod": "DirectStream" if self.audio_direct else "Transcode"}}
                    if not self.audio_direct:
                        roku["TranscodingInfo"] = {"IsAudioDirect": False, "AudioCodec": "ac3"}
            return httpx.Response(200, json=[
                roku, {"Id": "s2", "Client": "Jellyfin MPV Shim", "DeviceName": "HTPC", "SupportsMediaControl": True, "Capabilities": {"PlayableMediaTypes": ["Video"]}},
                {"Id": "s3", "Client": "Web", "DeviceName": "Chrome", "SupportsRemoteControl": False, "PlayableMediaTypes": ["Video"]},
            ])  # fmt: skip
        self.calls.append((path, dict(request.url.params)))
        if path.endswith("/Playing") and not self.ignore:
            self.playing = time.monotonic()
        if path.endswith("/Stop"):
            self.playing = None
        return httpx.Response(204)


@pytest.fixture
def cast(box, monkeypatch):
    folder = runner.runner_for(box.app.state).folder
    (folder / "24-dd-plus-atmos.mkv").write_bytes(b"x" * 77)
    (folder / "24-dd-plus-atmos.json").write_text('{"id": "24-dd-plus-atmos", "file": "hydra-lipsync-24-dd-plus-atmos.mkv", "rate": "24", "sound": "DD+ Atmos", "own": false, "made_at": "", "bytes": 77}')
    server = Jellyfin(77)
    real = jellyfin.new_client
    monkeypatch.setattr(jellyfin, "new_client", lambda url, key: httpx.AsyncClient(base_url=url, headers=dict(real(url, key).headers), transport=httpx.MockTransport(server)))
    for name, value in {"COUNTDOWN_S": 0, "POLL_S": 0.02, "PAUSE_S": 0.05, "BEGIN_S": 0.5}.items():
        monkeypatch.setattr(jellyfin, name, value)
    box.put("/api/lipsync/devices", json={"jellyfin_url": "192.168.1.10:8096/"})
    box.put("/api/lipsync/jellyfin-key", json={"key": "abc123"})
    return server


def ended(box):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        state = box.get("/api/lipsync/live").json()["cast"]
        if not state["running"]:
            return state
        time.sleep(0.03)
    raise AssertionError("still casting")


def test_players_and_clips_are_found_and_the_key_stays_here(box, cast, tmp_path):
    view = box.get("/api/lipsync").json()
    assert view["jellyfin"] == {"url": "http://192.168.1.10:8096", "key_set": True}
    assert "abc123" not in box.get("/api/lipsync").text
    assert "abc123" not in (tmp_path / "config.json").read_text()
    got = box.post("/api/lipsync/players").json()
    assert [(p["player"], p["own_delay"], p["device"]) for p in got["players"]] == [("PC with mpv", True, "HTPC"), ("Roku", False, "Roku Ultra")]
    assert got["clips"] == ["24-dd-plus-atmos"]  # by its size: the file was renamed
    cast.key = "another"
    assert "refused the API key" in box.post("/api/lipsync/players").json()["detail"]
    assert box.put("/api/lipsync/jellyfin-key", json={"key": 'a"b'}).status_code == 422
    box.put("/api/lipsync/jellyfin-key", json={"key": ""})
    assert box.post("/api/lipsync/players").status_code == 409


def test_the_connection_can_be_tested_before_it_is_saved(box, monkeypatch, tmp_path):
    asked, public = [], {"answer": lambda _r: httpx.Response(200, json={"ServerName": "media", "Version": "10.11.2"})}
    sessions = [{"Id": "s1", "DeviceName": "Roku", "SupportsRemoteControl": True, "PlayableMediaTypes": ["Video"]}]

    def server(request):
        asked.append((request.url.path, request.headers["authorization"]))
        if request.url.path.endswith("/System/Info/Public"):
            return public["answer"](request)
        return httpx.Response(200, json=sessions) if 'Token="abc123"' in request.headers["authorization"] else httpx.Response(401)

    real = jellyfin.new_client
    monkeypatch.setattr(jellyfin, "new_client", lambda url, key: httpx.AsyncClient(base_url=url, headers=dict(real(url, key).headers), transport=httpx.MockTransport(server)))

    def ask(url="192.168.1.10:8096", key="abc123"):
        res = box.post("/api/lipsync/jellyfin-test", json={"url": url, "key": key})
        assert res.status_code == 200 and "abc123" not in res.text
        return res.json()

    got = ask()
    assert got["ok"] and "Connected to media (Jellyfin 10.11.2)" in got["text"] and "1 player can be controlled" in got["text"]
    assert box.get("/api/lipsync").json()["jellyfin"] == {"url": "", "key_set": False}  # nothing was saved
    sessions.clear()
    assert ask()["ok"] and "No player can be controlled now" in ask()["text"]
    assert (ask(key="wrong")["what"], "refused the API key" in ask(key="wrong")["text"]) == ("key", True)
    assert (ask(key="")["what"], "API key is missing" in ask(key="")["text"]) == ("key", True)
    box.put("/api/lipsync/jellyfin-key", json={"key": "abc123"})
    assert ask(key="")["ok"]  # the saved one
    assert ask(key='a"b')["what"] == "key" and ask(url="")["what"] == ask(url="ftp://x")["what"] == "address"

    def fails(exc):
        def answer(_request):
            raise exc

        return answer

    for answer, text in (
        (fails(httpx.ConnectError("All connection attempts failed")), "Nothing answers"), (fails(httpx.ConnectTimeout("")), "within 8 seconds"),
        (fails(httpx.ConnectError("[Errno -2] Name or service not known")), "name in"), (fails(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")), "certificate"),
        (fails(httpx.RemoteProtocolError("x")), "like a web server"), (lambda _r: httpx.Response(200, text="<html>a printer"), "not a Jellyfin server"),
        (lambda _r: httpx.Response(200, json=["x"]), "not a Jellyfin server"), (lambda _r: httpx.Response(302, headers={"location": "https://media.lan/"}), "https://media.lan/"),
    ):  # fmt: skip
        public["answer"] = answer
        asked.clear()
        got = ask()
        assert (got["ok"], got["what"], text in got["text"]) == (False, "address", True), got
        assert not any("abc123" in head for _path, head in asked)  # the key goes to a Jellyfin server only


def test_a_clip_is_cast_three_times(box, cast, monkeypatch):
    monkeypatch.setattr(jellyfin, "clock", lambda: time.monotonic() * 200)  # the box's clock runs along
    monkeypatch.setattr(jellyfin, "BEGIN_S", 100)
    assert box.post("/api/lipsync/cast", json={"session": "s1", "clip": "24-dd-plus-atmos", "starts": 3}).status_code == 200
    assert box.post("/api/lipsync/cast", json={"session": "s1", "clip": "24-dd-plus-atmos"}).status_code == 409
    state = ended(box)
    assert (state["error"], state["step"], state["start"], state["player"], state["warnings"]) == ("", "done", 3, "Roku", [])
    plays = [q for path, q in cast.calls if path.endswith("/Playing")]
    assert plays == [{"playCommand": "PlayNow", "itemIds": "aaaa-bbbb", "startPositionTicks": "0"}] * 3


def test_converted_sound_is_noticed(box, cast, monkeypatch):
    monkeypatch.setattr(jellyfin, "clock", lambda: time.monotonic() * 200)
    monkeypatch.setattr(jellyfin, "BEGIN_S", 100)
    cast.audio_direct = False
    box.post("/api/lipsync/cast", json={"session": "s1", "clip": "24-dd-plus-atmos", "starts": 1})
    assert "converted the sound to AC3" in ended(box)["warnings"][0]


def test_casting_that_does_not_work_says_why(box, cast):
    cast.ignore = True
    box.post("/api/lipsync/cast", json={"session": "s1", "clip": "24-dd-plus-atmos", "starts": 1})
    assert "did not start the clip" in ended(box)["error"]
    assert cast.calls[-1][0].endswith("/Stop")
    box.post("/api/lipsync/cast", json={"session": "gone", "clip": "24-dd-plus-atmos", "starts": 1})
    assert "not there any more" in ended(box)["error"]
    cast.size = 5000
    box.post("/api/lipsync/cast", json={"session": "s1", "clip": "24-dd-plus-atmos", "starts": 1})
    assert "not in a Jellyfin library" in ended(box)["error"]
    assert box.post("/api/lipsync/cast", json={"session": "s1", "clip": "none"}).status_code == 409


def test_stop_ends_the_clip_on_the_player_too(box, cast):
    box.post("/api/lipsync/cast", json={"session": "s1", "clip": "24-dd-plus-atmos", "starts": 3})
    time.sleep(0.15)
    state = box.post("/api/lipsync/cast/stop").json()["cast"]
    assert (state["running"], state["step"]) == (False, "stopped")
    assert cast.calls[-1][0] == "/Sessions/s1/Playing/Stop"


@pytest.mark.parametrize("bad", ["ftp://x", "http://", "http://a b", "http://x/?q=1", "javascript:alert(1)"])
def test_addresses_are_checked(box, bad):
    assert box.put("/api/lipsync/devices", json={"jellyfin_url": bad}).status_code == 422


def test_settings_survive_and_an_old_result_file_loads(box, tmp_path):
    box.put("/api/lipsync/devices", json={"jellyfin_url": "https://media.lan/jellyfin", "hdfury_ip": "192.168.1.20"})
    from app.config import ConfigStore

    assert ConfigStore(tmp_path / "config.json").get().lipsync.jellyfin_url == "https://media.lan/jellyfin"
    old = result("Dolby Digital", [1]).model_dump()
    del old["picture"]  # v10.0.0
    (tmp_path / store.FILE).write_text(json.dumps({"version": 1, "results": [old]}))
    assert store.load(tmp_path).results[0].picture == ""
