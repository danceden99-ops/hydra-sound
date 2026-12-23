"""Unit tests for multi-unit LAN Leader / Follower cluster logic."""

from __future__ import annotations

import time

from app.config import (
    ClusterConfig,
    ClusterFollowerRecord,
    ClusterProfileLink,
    HydraConfig,
)
from app.network.cluster import (
    ClusterManager,
    matching_profile_links,
    merge_follower_beacon,
)


def test_cluster_config_defaults() -> None:
    cfg = HydraConfig()
    assert cfg.cluster.role == "standalone"
    assert cfg.cluster.port == 8000
    assert cfg.cluster.profile_links == []
    assert cfg.cluster.known_followers == []


def test_merge_follower_beacon_discovers_updates_and_reappears() -> None:
    payload = {
        "uuid": "f-1",
        "name": "Rear DBA",
        "ip": "192.168.121.112",
        "port": 8000,
        "app_version": "6.7.0",
        "git_tag": "v6.7.0",
        "available_profiles": [{"id": "music", "name": "Music"}, {"id": "ht", "name": "Home Theater"}],
        "active_profile_id": "music",
    }
    known, changed = merge_follower_beacon([], payload, "192.168.121.112", now=100.0)
    assert changed is True
    assert len(known) == 1
    assert known[0].status == "online"

    # Re-beacon with no changes -> changed=False
    known, changed = merge_follower_beacon(known, payload, "192.168.121.112", now=105.0)
    assert changed is False

    # Simulate delete then rediscovery -> reappears automatically
    known_after_delete: list[ClusterFollowerRecord] = []
    known_reappeared, changed = merge_follower_beacon(
        known_after_delete, payload, "192.168.121.112", now=200.0
    )
    assert changed is True
    assert len(known_reappeared) == 1
    assert known_reappeared[0].uuid == "f-1"
    assert known_reappeared[0].status == "online"


def test_matching_profile_links_prefers_specific_over_wildcard() -> None:
    cfg = HydraConfig(
        cluster=ClusterConfig(
            role="leader",
            known_followers=[
                ClusterFollowerRecord(uuid="f-1", name="Front Subs", ip="10.0.0.2", status="online"),
                ClusterFollowerRecord(uuid="f-2", name="Rear DBA", ip="10.0.0.3", status="online"),
            ],
            profile_links=[
                ClusterProfileLink(leader_profile_id="music", follower_uuid="*", follower_profile_id="music"),
                ClusterProfileLink(leader_profile_id="music", follower_uuid="f-2", follower_profile_id="dba_music"),
            ],
        )
    )
    matches = {f.uuid: prof_id for f, prof_id in matching_profile_links(cfg, "music")}
    assert matches == {"f-1": "music", "f-2": "dba_music"}


def test_single_leader_conflict_detection() -> None:
    class _FakeStore:
        def __init__(self) -> None:
            self._cfg = HydraConfig(system={"node_uuid": "leader-a"})

        def get(self) -> HydraConfig:
            return self._cfg

        def save(self, c: HydraConfig) -> HydraConfig:
            self._cfg = c
            return c

    cm = ClusterManager(_FakeStore())
    cm._other_leaders["leader-b"] = {
        "uuid": "leader-b",
        "name": "Other Leader",
        "ip": "192.168.1.50",
        "last_seen": time.time(),
    }
    conflicts = cm.get_conflicting_leaders()
    assert len(conflicts) == 1
    assert conflicts[0]["uuid"] == "leader-b"
