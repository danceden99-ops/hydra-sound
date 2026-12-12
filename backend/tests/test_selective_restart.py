"""Saving one renderer's settings must not restart the other renderers."""

from __future__ import annotations

import pytest
from app.audio.camilladsp import CamillaDSPManager
from app.audio.pipeline import AudioPipelineManager
from app.config import HydraConfig
from app.orchestrator.manager import StreamOrchestrator


class FakeRenderer:
    def __init__(self, rid: str) -> None:
        self.rid = rid
        self.running = False
        self.starts = 0
        self.stops = 0
        self._last_cfg = None

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return bool(getattr(cfg.renderers, self.rid).enabled)

    def is_running(self) -> bool:
        return self.running

    def start(self, cfg, device) -> bool:
        self.starts += 1
        self.running = True
        self._last_cfg = cfg
        return True

    def stop(self) -> None:
        self.stops += 1
        self.running = False


@pytest.fixture
def orch(monkeypatch):
    o = StreamOrchestrator(AudioPipelineManager(CamillaDSPManager()))
    monkeypatch.setattr(o.pipeline, "apply", lambda *a, **k: "hw:0,0")
    o.renderers = {rid: FakeRenderer(rid) for rid in ("spotify", "vban", "aes67")}
    return o


def _cfg() -> HydraConfig:
    cfg = HydraConfig()
    cfg.renderers.spotify.enabled = True
    cfg.renderers.vban.enabled = True
    cfg.renderers.aes67.enabled = False
    return cfg


def test_full_start_restarts_everything(orch) -> None:
    cfg = _cfg()
    orch.start_enabled_renderers(cfg)
    orch.start_enabled_renderers(cfg)
    assert orch.renderers["spotify"].starts == 2
    assert orch.renderers["vban"].starts == 2


def test_only_changed_renderer_restarts(orch) -> None:
    cfg = _cfg()
    orch.start_enabled_renderers(cfg)
    before = cfg.renderers.model_copy(deep=True)
    cfg.renderers.vban.port = 6990
    orch.start_enabled_renderers(cfg, previous_renderers=before)
    assert orch.renderers["vban"].starts == 2
    assert orch.renderers["spotify"].starts == 1  # left playing
    assert orch.renderers["spotify"]._last_cfg is cfg


def test_enabling_a_renderer_starts_only_it(orch) -> None:
    cfg = _cfg()
    orch.start_enabled_renderers(cfg)
    before = cfg.renderers.model_copy(deep=True)
    cfg.renderers.aes67.enabled = True
    orch.start_enabled_renderers(cfg, previous_renderers=before)
    assert orch.renderers["aes67"].starts == 1
    assert orch.renderers["spotify"].starts == 1 and orch.renderers["vban"].starts == 1


def test_disabling_stops_only_that_renderer(orch) -> None:
    cfg = _cfg()
    orch.start_enabled_renderers(cfg)
    before = cfg.renderers.model_copy(deep=True)
    cfg.renderers.vban.enabled = False
    orch.start_enabled_renderers(cfg, previous_renderers=before)
    assert not orch.renderers["vban"].running
    assert orch.renderers["spotify"].running and orch.renderers["spotify"].starts == 1


def test_unchanged_but_not_running_renderer_is_started(orch) -> None:
    cfg = _cfg()
    orch.start_enabled_renderers(cfg)
    orch.renderers["spotify"].running = False  # crashed
    orch.start_enabled_renderers(cfg, previous_renderers=cfg.renderers.model_copy(deep=True))
    assert orch.renderers["spotify"].running and orch.renderers["spotify"].starts == 2


def test_output_device_change_restarts_all(orch, monkeypatch) -> None:
    cfg = _cfg()
    orch.start_enabled_renderers(cfg)
    before = cfg.renderers.model_copy(deep=True)
    monkeypatch.setattr(orch.pipeline, "apply", lambda *a, **k: "hw:2,0")
    orch.start_enabled_renderers(cfg, previous_renderers=before)
    assert orch.renderers["spotify"].starts == 2 and orch.renderers["vban"].starts == 2
