"""Steps 2 and 4 of the output safety design: only app/output can change what the speakers get.

The code is read, not run. Outside ``backend/app/output`` nothing may send CamillaDSP a volume, mute or setup, write to a
sound card's mixer or a 16i16, or reach into the private parts of that package. There are no exceptions in Hydra Sound.

Starting a program that plays sound is a different matter: the players have to run somewhere. Those places are in
APPROVED, with how often each occurs. A new one fails here until it is added, where a reviewer can see it. One that is
gone must be taken off.

It reads names and text, so it catches ordinary new code, not code written to hide (for example a command name joined
together from pieces), and a program that is not in PLAYERS is not noticed.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# CamillaDSP websocket commands that change level, mute or the running setup.
DSP_COMMAND = re.compile(r"^(Set(Fader|Volume|Mute|Config|ExternalVolume)\w*|Adjust\w*(Volume|Fader)\w*|Toggle\w*Mute|PatchConfig\w*|Reload)$")
MIXER_WRITE = ("cset", "sset")
PACKAGE = "backend/app/output/"
NEVER = ("command", "mixer", "shell amixer", "private", "no reason", "library")  # outside the package
# These start the engine or write the ALSA output.
GUARDED = ("_launch_camilla_process", "_put_setup", "write_output_pcm_conf")
ENGINE = "CamillaDSPManager"  # guarded when called: only one place should make one
PLAYERS = ("aplay", "speaker-test", "camilladsp", "alsactl", "bluealsa-aplay", "librespot", "shairport-sync",
           "squeezelite", "gmediarender", "ffplay", "ffmpeg", "gst-launch-1.0", "sox")
SHELL_WRITE = re.compile(r"\b(amixer\b.*\b[cs]set|aplay\s+-|speaker-test\s+-|alsactl\s+(restore|init))")
TOOL = "scripts/adat_loopback_test.py"  # a test program that the user runs by hand, without Hydra Sound
AUDIO_LIBRARIES = ("alsaaudio", "sounddevice", "pyaudio", "soundcard")


class _Finder(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path, self.names, self.found = path, [], Counter()

    def _add(self, kind: str, what: str) -> None:
        self.found[f"{kind} {self.path}::{'.'.join(self.names) or '(module)'} {what}"] += 1

    def _scope(self, node) -> None:
        self.names.append(node.name)
        self.generic_visit(node)
        self.names.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def visit_Expr(self, node) -> None:
        if not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):  # not a docstring
            self.generic_visit(node)

    def visit_Constant(self, node) -> None:
        text = node.value
        if not isinstance(text, str):
            return
        if DSP_COMMAND.match(text):
            self._add("command", text)
        if text in MIXER_WRITE:
            self._add("mixer", text)
        if SHELL_WRITE.search(text):
            self._add("shell", SHELL_WRITE.search(text).group(1).split()[0])
        if text.startswith("/") and text.rsplit("/", 1)[-1] in PLAYERS:
            self._add("program", text.rsplit("/", 1)[-1])

    def _program(self, node) -> None:
        if isinstance(node, ast.Constant) and node.value in PLAYERS:
            self._add("program", node.value)

    def visit_List(self, node) -> None:  # ["aplay", ...]
        if node.elts:
            self._program(node.elts[0])
        self.generic_visit(node)

    visit_Tuple = visit_List

    def visit_Call(self, node) -> None:
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name == "which" and node.args:
            self._program(node.args[0])
        if name == ENGINE:
            self._add("engine", ENGINE)
        if name == "set_control" and not any(k.arg == "reason" for k in node.keywords):
            self._add("no reason", name)
        for keyword in node.keywords:
            if keyword.arg == "binary_name":
                self._program(keyword.value)
        self.generic_visit(node)

    def visit_Name(self, node) -> None:  # a call, or the function handed to something else
        if node.id in GUARDED:
            self._add("private", node.id)

    def visit_Attribute(self, node) -> None:
        if node.attr in GUARDED:
            self._add("private", node.attr)
        self.generic_visit(node)

    def visit_ImportFrom(self, node) -> None:
        for alias in node.names:
            if alias.asname and alias.name in (*GUARDED, ENGINE, "set_control"):  # a new name would hide it
                self._add("private", f"{alias.name} as {alias.asname}")
            if (node.module or "").startswith("app.output") and alias.name.startswith("_"):
                self._add("private", alias.name)
        if (node.module or "").split(".")[0] in AUDIO_LIBRARIES:
            self._add("library", node.module)

    def visit_Import(self, node) -> None:
        for alias in node.names:
            if alias.name.split(".")[0] in AUDIO_LIBRARIES:
                self._add("library", alias.name)


def find_in(source: str, path: str) -> Counter:
    finder = _Finder(path)
    finder.visit(ast.parse(source))
    return finder.found


def find_all() -> Counter:
    found: Counter = Counter()
    for folder in ("backend/app", "scripts"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            if not name.startswith(PACKAGE):
                found += find_in(path.read_text(encoding="utf-8"), name)
        for path in sorted((ROOT / folder).rglob("*.sh")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.lstrip().startswith(("#", "echo")) and SHELL_WRITE.search(line):
                    found[f"shell {path.relative_to(ROOT).as_posix()} {SHELL_WRITE.search(line).group(1).split()[0]}"] += 1
    return found


APPROVED: dict[str, int] = {
    # Making the one engine, and a second one for the loop test
    "engine backend/app/main.py::lifespan CamillaDSPManager": 1,
    "engine backend/app/system/loop_check.py::LivePath.__init__ CamillaDSPManager": 1,
    # A test program that the user runs by hand, without Hydra Sound
    "mixer scripts/adat_loopback_test.py::Settings.write cset": 1,
    # Music renderers (they play into the chain Hydra gives them)
    "program backend/app/renderers/aes67.py::AES67Renderer aplay": 1,
    "program backend/app/renderers/airplay.py::AirPlayRenderer shairport-sync": 1,
    "program backend/app/renderers/airplay.py::AirPlayRenderer.build_command shairport-sync": 1,
    "program backend/app/renderers/bluetooth.py::BluetoothRenderer bluealsa-aplay": 1,
    "program backend/app/renderers/bluetooth.py::BluetoothRenderer.build_command bluealsa-aplay": 1,
    "program backend/app/renderers/bluetooth.py::BluetoothRenderer.get_installed_version bluealsa-aplay": 1,
    "program backend/app/renderers/bluetooth.py::BluetoothRenderer.get_status bluealsa-aplay": 1,
    "program backend/app/renderers/dlna.py::DLNARenderer gmediarender": 1,
    "program backend/app/renderers/dlna.py::DLNARenderer.build_command gmediarender": 1,
    "program backend/app/renderers/netaudio.py::NetworkAudioRenderer.build_command aplay": 1,
    "program backend/app/renderers/rear_receiver.py::engine_available camilladsp": 1,
    "program backend/app/renderers/slimproto.py::SlimprotoRenderer squeezelite": 1,
    "program backend/app/renderers/slimproto.py::SlimprotoRenderer.build_command squeezelite": 1,
    "program backend/app/renderers/spotify.py::SpotifyRenderer.build_command librespot": 1,
    "program backend/app/renderers/usb_input.py::USBInputRenderer camilladsp": 1,
    "program backend/app/renderers/usb_input.py::_CaptureRelay.start aplay": 1,
    "program backend/app/renderers/vban.py::VBANRenderer aplay": 1,
    # Tests and measurements that play sound themselves, or silence to see if a device opens
    "program backend/app/audio/camilladsp.py::_probe_pcm aplay": 1,
    "program backend/app/measure/rig.py::launch_real aplay": 1,
    "program backend/app/measure/rig.py::launch_real camilladsp": 2,
    "program backend/app/system/dsp_job.py::job camilladsp": 2,
    "program backend/app/system/dsp_job.py::line_job camilladsp": 2,
    "program backend/app/system/loop_check.py::LivePath.__init__ camilladsp": 1,
    "program backend/app/system/loop_check.py::LivePath._player aplay": 1,
    # Runs only inside LoopRun: playback held, every output of the 16i16 off and read back, one socket on at a time
    "program backend/app/system/latency_steps.py::LatencyRun._measure camilladsp": 2,
    "program backend/app/system/loop_tests.py::LoopRun._job camilladsp": 2,
    "program scripts/mimo_speed_test.py::find camilladsp": 3,
    "shell backend/app/audio/camilladsp.py::_probe_pcm aplay": 2,
    # These only ask about the device or name the program
    "program backend/app/audio/alsa.py::get_device_capabilities aplay": 1,
    "program backend/app/audio/alsa.py::list_audio_devices aplay": 1,
    "program backend/app/system/dba_diag.py::collect_dba_diagnostics camilladsp": 1,
    "program backend/app/system/monitor.py::check_all_module_updates camilladsp": 1,
    "program backend/app/system/monitor.py::get_installed_module_versions camilladsp": 1,
    # Lip Sync makes and reads video files. The command refuses a sound device (tests/test_lipsync.py).
    "program backend/app/lipsync/tools.py::command ffmpeg": 1,
    "program backend/app/lipsync/tools.py::missing ffmpeg": 1,
}


def _explain(found: Counter) -> str:
    new = [f"  new: {key} (x{found[key] - APPROVED.get(key, 0)})" for key in sorted(found) if found[key] > APPROVED.get(key, 0)]
    gone = [f"  gone: {key} (list says {APPROVED[key]}, code has {found.get(key, 0)})" for key in sorted(APPROVED) if found.get(key, 0) < APPROVED[key]]
    text = []
    if new:
        text.append("New code can reach the speakers. Send it through an existing place; add it to APPROVED only after review:\n" + "\n".join(new))
    if gone:
        text.append("These are no longer in the code. Take them off APPROVED so they cannot come back unseen:\n" + "\n".join(gone))
    return "\n".join(text)


def test_only_the_package_sends_commands() -> None:
    """No exceptions, also not in APPROVED."""
    assert not [key for key in find_all() if key.startswith(NEVER) and not key.split(" ", 1)[1].startswith(TOOL)]
    assert not [key for key in APPROVED if key.startswith(NEVER) and not key.split(" ", 1)[1].startswith(TOOL)]


def test_players_start_only_where_that_is_approved() -> None:
    found = find_all()
    assert not _explain(found), _explain(found)


def test_the_package_is_where_the_commands_are() -> None:
    """Otherwise the two tests above would pass because they look in the wrong place."""
    seen = {f.split(" ")[0] for p in sorted((ROOT / PACKAGE).glob("*.py")) for f in find_in(p.read_text(encoding="utf-8"), p.name)}
    assert {"command", "mixer", "program", "private"} <= seen


@pytest.mark.parametrize("code", [
    'async def f(ws):\n    await ws.send(json.dumps({"SetFaderVolume": [1, 0.0]}))',
    'async def f(ws):\n    await call(ws, "Reload")',
    'def f():\n    subprocess.run(["amixer", "-c", "0", "sset", "Master", "100%"])',
    'def f():\n    os.system("amixer -c 0 sset Master 100%")',
    'def f():\n    subprocess.run(["aplay", "x.wav"])',
    'def f():\n    subprocess.Popen((shutil.which("speaker-test"), "-t", "sine"))',
    'def f():\n    subprocess.run(["/usr/local/bin/camilladsp", "c.yml"])',
    'def f():\n    return ["librespot", "--device", "hw:1,0"]',
    'def f(m):\n    m._launch_camilla_process({}, a, v, "x")',
    'def f(card):\n    scarlett.set_control(card, "Analogue 1 Playback Enum", "PCM 1")',
    'from app.output.scarlett import set_control as quietly',
    'from app.output.engine import _ws_call',
    'def f():\n    return CamillaDSPManager()',
    'import sounddevice',
])
def test_a_new_command_is_noticed(code: str) -> None:
    assert find_in(code, "backend/app/new.py")


def test_reading_the_mixer_and_docstrings_are_not_commands() -> None:
    code = 'def f():\n    """Uses aplay and SetConfigJson."""\n    subprocess.run(["amixer", "-c", "0", "contents"])\n    return {"engine": "camilladsp"}'
    assert not find_in(code, "backend/app/new.py")
