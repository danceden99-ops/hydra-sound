"""Hydra's alsa_cdsp plugin (scripts/native/pcm_cdsp.c): no 10 seconds of silence at the end of a track, and every
sample of a track arrives behind CamillaDSP."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import measure_sim as sim
import numpy as np
import pytest
from app.audio import camilladsp as cdsp
from app.audio import native
from app.config import AudioOutputConfig, VolumeConfig
from app.output import engine

# The end of a track as pibuz does it (qbz-audio, alsa_direct.rs, drain): it only looks at the state
# and waits. It never asks for the position, which is the only thing that told ALSA about the end.
PLAYER = r"""
#include <alsa/asoundlib.h>
#include <time.h>
static double now(void){struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);return t.tv_sec+t.tv_nsec/1e9;}
int main(void){
  static int buf[2*1500]; snd_pcm_t *p; int errors=0;
  for (int rate=48000; rate<=96000; rate+=48000) {
    if (snd_pcm_open(&p,"t",SND_PCM_STREAM_PLAYBACK,0)<0) return 1;
    if (snd_pcm_set_params(p,SND_PCM_FORMAT_S32_LE,SND_PCM_ACCESS_RW_INTERLEAVED,2,rate,0,125000)<0) return 2;
    for (int track=0; track<2; track++) {
      for (int i=0;i<16;i++) { snd_pcm_sframes_t n=snd_pcm_writei(p,buf,1500); if (n!=1500) errors++; }
      double t0=now();
      while (snd_pcm_state(p)==SND_PCM_STATE_RUNNING && now()-t0<3) snd_pcm_wait(p,100);
      printf("%s %.2f\n",snd_pcm_state_name(snd_pcm_state(p)),now()-t0);
      if (snd_pcm_drop(p)<0 || snd_pcm_prepare(p)<0) return 3;
    }
    snd_pcm_close(p);
  }
  printf("errors %d\n",errors);
  // Late data in the middle of a track: it must go on afterwards.
  if (snd_pcm_open(&p,"t",SND_PCM_STREAM_PLAYBACK,0)<0) return 1;
  snd_pcm_set_params(p,SND_PCM_FORMAT_S32_LE,SND_PCM_ACCESS_RW_INTERLEAVED,2,48000,0,125000);
  int underruns=0;
  for (int i=0;i<32;i++) {
    if (i==16) { struct timespec t={0,600000000}; nanosleep(&t,NULL); }
    snd_pcm_sframes_t n=snd_pcm_writei(p,buf,1500);
    if (n==-EPIPE) { underruns++; snd_pcm_prepare(p); n=snd_pcm_writei(p,buf,1500); }
    if (n!=1500) return 4;
  }
  snd_pcm_drain(p); snd_pcm_close(p);
  printf("underruns %d\n",underruns);
  return 0;
}
"""


@pytest.mark.skipif(
    not (shutil.which("gcc") and Path("/usr/include/alsa/pcm_external.h").exists()),
    reason="needs gcc and the ALSA headers",
)
def test_a_track_ends_at_once_and_goes_on_after_an_underrun(tmp_path) -> None:
    plugin, why = native.build_cdsp_plugin(tmp_path / "native")
    assert plugin, why
    assert native.build_cdsp_plugin(tmp_path / "native") == (plugin, "")  # not built twice
    (tmp_path / "player.c").write_text(PLAYER)
    subprocess.run(["gcc", "-o", tmp_path / "player", tmp_path / "player.c", "-lasound"], check=True)
    dsp = tmp_path / "dsp.sh"
    dsp.write_text(f"#!/bin/sh\nexec cat >> {tmp_path}/heard\n")
    dsp.chmod(0o755)
    (tmp_path / ".asoundrc").write_text(
        f'pcm_type.cdsp {{ lib "{plugin}" }}\n'
        f'pcm.t {{ type cdsp cpath "{dsp}" config_out "{tmp_path}/c.yml" config_cmd "/bin/true" '
        "channels 2 rates = [ 48000 96000 ] }\n"
    )
    res = subprocess.run(  # noqa: PLW1510 - the return code is checked below
        [tmp_path / "player"], env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True, timeout=60
    )
    assert res.returncode == 0, res.stdout + res.stderr
    lines = [line.split() for line in res.stdout.splitlines()]
    assert lines.pop() == ["underruns", "1"]
    assert lines.pop() == ["errors", "0"]
    assert len(lines) == 4
    for state, seconds in lines:
        assert state == "XRUN"
        assert float(seconds) < 1.5
    assert (tmp_path / "heard").stat().st_size == (4 * 16 + 32) * 1500 * 8


def test_asound_conf_uses_the_own_plugin_only_when_it_is_there(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(cdsp, "has_alsa_cdsp", lambda: True)
    monkeypatch.setattr(engine, "build_cdsp_plugin", lambda _dir: (Path("/x/own.so"), ""))
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    conf = tmp_path / "asound.conf"
    mgr.configure_alsa_cdsp(AudioOutputConfig(device_id="hw:1,0"), VolumeConfig(), asound_conf_path=conf)
    assert conf.read_text().count('pcm_type.cdsp { lib "/x/own.so" }') == 1

    monkeypatch.setattr(engine, "build_cdsp_plugin", lambda _dir: (None, "no C compiler"))
    for _ in range(2):
        mgr.configure_alsa_cdsp(AudioOutputConfig(device_id="hw:1,0"), VolumeConfig(), asound_conf_path=conf)
    assert "pcm_type.cdsp" not in conf.read_text()
    assert "type cdsp" in conf.read_text()  # the installed one
    assert caplog.text.count("no C compiler") == 1


def test_a_plugin_that_does_not_load_is_not_used(tmp_path) -> None:
    src = tmp_path / "p.c"
    src.write_text("int unrelated;\n")
    (tmp_path / "strrep.h").write_text("")
    path, why = native.build_cdsp_plugin(tmp_path / "out", src)
    assert path is None
    assert why


# In place of /usr/local/bin/camilladsp: the real one, with a file as the sound card. Every start gets its own.
RECORDER = """#!{python}
import os, sys, yaml
args = sys.argv[1:]
conf = yaml.safe_load(open(next(a for a in args if a.endswith("camilladsp.yml"))))
n = len([f for f in os.listdir("{folder}") if f.startswith("heard")])
conf["devices"]["playback"].update(type="File", filename="{folder}/heard%d.raw" % n)
conf["devices"]["playback"].pop("device")
if {delay}:  # behind a delay, sound that CamillaDSP puts in or leaves out moves everything
    conf["filters"]["late"] = dict(type="Delay", parameters=dict(delay={delay}, unit="samples"))
    conf["pipeline"].append(dict(type="Filter", channels=[0, 1], names=["late"]))
yaml.safe_dump(conf, open("{folder}/play%d.yml" % n, "w"))
os.execv("{camilla}", ["camilladsp", "-s", args[args.index("-s") + 1], "{folder}/play%d.yml" % n])
"""


@pytest.mark.skipif(
    not (sim.CAMILLA and shutil.which("gcc") and shutil.which("aplay") and Path("/usr/include/alsa/pcm_external.h").exists()),
    reason="needs camilladsp, gcc, the ALSA headers and aplay",
)
@pytest.mark.parametrize(("latency", "delay"), [("standard", 0), ("standard", 1000), ("lowest", 1000)])
def test_every_sample_of_a_track_arrives(tmp_path, monkeypatch, latency, delay) -> None:
    """A player, ALSA, Hydra's plugin, the start script and CamillaDSP at full volume: nothing may change or be
    missing, also when the next track has another sample rate. With a delay, this also shows that the plugin never lets
    CamillaDSP wait: it would fill up its chunk with zeros and send them through its filters."""
    audio, volume = AudioOutputConfig(device_id="hw:1,0", dither_24bit_spdif=False, latency_mode=latency), VolumeConfig(mode="software", max_volume=100, current_volume=100)
    monkeypatch.setattr(cdsp, "has_alsa_cdsp", lambda: True)
    monkeypatch.setattr(cdsp, "_config_provider", None)
    box = tmp_path / "box"
    box.mkdir()
    conf = box / "asound.conf"
    engine.CamillaDSPManager(config_path=box / "camilladsp.yml").configure_alsa_cdsp(audio, volume, asound_conf_path=conf)
    recorder = tmp_path / "camilladsp"
    recorder.write_text(RECORDER.format(python=sys.executable, folder=tmp_path, camilla=sim.CAMILLA, delay=delay))
    recorder.chmod(0o755)
    text = conf.read_text()
    assert "pcm_type.cdsp" in text and "/usr/local/bin/camilladsp" in text
    conf.write_text("</usr/share/alsa/alsa.conf>\n" + text.replace("/usr/local/bin/camilladsp", str(recorder)))
    env = {**os.environ, "ALSA_CONFIG_PATH": str(conf), "HYDRA_CONFIG_PATH": str(box / "config.json")}
    rng = np.random.default_rng(4)
    for n, rate in enumerate((44100, 96000, 44100)):
        track = (rng.integers(-(2**23), 2**23, (rate // 2 + 321, 2)) << 8).astype("<i4")
        res = subprocess.run(["aplay", "-q", "-D", "camilladsp", "-t", "raw", "-f", "S32_LE", "-r", str(rate), "-c", "2"], input=track.tobytes(), env=env, capture_output=True, timeout=30, check=False)
        assert res.returncode == 0, res.stderr.decode()
        assert f"samplerate: {rate}" in (tmp_path / f"play{n}.yml").read_text()
        heard = np.fromfile(tmp_path / f"heard{n}.raw", "<i4").reshape(-1, 2)
        sent = np.concatenate([np.zeros((delay, 2), "<i4"), track])  # the delay may hold back the last samples
        assert len(heard) >= len(track), f"{len(track) - len(heard)} samples of the end are missing"
        both = min(len(heard), len(sent))
        assert (heard[:both] == sent[:both]).all() and not heard[both:].any()
