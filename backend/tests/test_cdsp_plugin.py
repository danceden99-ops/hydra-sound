"""Hydra's alsa_cdsp plugin (scripts/native/pcm_cdsp.c): no 10 seconds of silence at the end of a track."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from app.audio import camilladsp as cdsp
from app.audio import native
from app.config import AudioOutputConfig, VolumeConfig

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
    monkeypatch.setattr(cdsp, "build_cdsp_plugin", lambda _dir: (Path("/x/own.so"), ""))
    mgr = cdsp.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    conf = tmp_path / "asound.conf"
    mgr.configure_alsa_cdsp(AudioOutputConfig(device_id="hw:1,0"), VolumeConfig(), asound_conf_path=conf)
    assert conf.read_text().count('pcm_type.cdsp { lib "/x/own.so" }') == 1

    monkeypatch.setattr(cdsp, "build_cdsp_plugin", lambda _dir: (None, "no C compiler"))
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
