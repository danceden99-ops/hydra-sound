"""Orphaned CamillaDSP detection: a leftover child must not keep the DAC busy."""

from __future__ import annotations

from unittest.mock import MagicMock

import psutil
from app.audio import camilladsp_process as camilladsp


def _proc(pid, name="camilladsp", cmdline=None, ppid=1):
    p = MagicMock()
    p.pid = pid
    p.info = {
        "name": name,
        "cmdline": cmdline if cmdline is not None else ["camilladsp", "/etc/hydrasound/camilladsp.yml", "-p", "1234"],
        "ppid": ppid,
    }
    p.create_time.return_value = 0.0
    return p


def _patch(monkeypatch, procs):
    monkeypatch.setattr(camilladsp.psutil, "process_iter", lambda attrs=None: iter(procs))


def test_only_parentless_hydra_camilladsp_is_orphan(monkeypatch):
    orphan = _proc(10)
    in_use = _proc(11, ppid=4242)  # still owned by a live program: leave it alone
    foreign = _proc(12, cmdline=["camilladsp", "/home/me/other.yml"])
    other = _proc(13, name="squeezelite")
    _patch(monkeypatch, [orphan, in_use, foreign, other])
    assert camilladsp.find_orphan_camilladsp() == [orphan]


def test_reap_terminates_and_kills_stragglers(monkeypatch):
    orphan = _proc(10)
    _patch(monkeypatch, [orphan])
    monkeypatch.setattr(camilladsp.psutil, "wait_procs", lambda procs, timeout: ([], list(procs)))
    assert camilladsp.reap_orphan_camilladsp() == [10]
    orphan.terminate.assert_called_once()
    orphan.kill.assert_called_once()


def test_reap_is_noop_without_orphans(monkeypatch):
    _patch(monkeypatch, [_proc(11, ppid=4242)])
    assert camilladsp.reap_orphan_camilladsp() == []


def test_vanished_process_is_ignored(monkeypatch):
    orphan = _proc(10)
    orphan.terminate.side_effect = psutil.NoSuchProcess(10)
    _patch(monkeypatch, [orphan])
    monkeypatch.setattr(camilladsp.psutil, "wait_procs", lambda procs, timeout: (list(procs), []))
    camilladsp.reap_orphan_camilladsp()
