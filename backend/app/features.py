"""Feature registry: the single place where install-profile and hardware rules live.

The registry answers "is this feature offered, and if not, why?" for the new UI
(`GET /api/ui/manifest`), the API route guards, and the config validator.
Adding or changing a profile rule means editing this file only (plus the
first-boot config seed in ``scripts/install.sh``, which is shell).

This module deliberately imports nothing from ``app.config`` at runtime, so
``config.py`` can import the profile names and rules from here without a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from app.config import HydraConfig

InstallProfile = Literal["full", "standard", "lite", "dba_slave", "aes67_bridge"]
UiPreference = Literal["new", "classic"]


# --------------------------------------------------------------------------- profiles


@dataclass(frozen=True)
class ProfileRule:
    """What an install profile forces, locks and hides."""

    label: str
    # Feature ids hidden from the new UI in this profile.
    hidden: frozenset[str] = frozenset()
    # node_role the profile pins (None = any role allowed).
    forced_node_role: str | None = None
    # Error text for a request that tries to leave the pinned node_role.
    node_role_locked_message: str = ""
    # Room EQ / FIR are switched off and PUT /api/eq is refused.
    disables_room_eq: bool = False
    # Renderer config sections forced to enabled=False by the config validator.
    disabled_renderers: tuple[str, ...] = ()
    # Multichannel routing is switched off and can not be turned on (mono and speaker EQ stay).
    disables_multichannel: bool = False


_STREAMING_RENDERERS = (
    "spotify",
    "qobuz",
    "airplay",
    "dlna",
    "slimproto",
    "googlecast",
    "bluetooth",
    "vban",
)

_CALIBRATE_GUIDED = ("calibration_plan", "dba_wizard", "sub_tuning", "room_eq_wizard", "latency_test", "rew_link", "lip_sync")

# A plain two-channel DAC or HDMI output: nothing for a multi-port interface.
_NO_INTERFACE = ("audio_setup", "focusrite", "multichannel", "latency_test", "sub_tuning")

# Left out of Lite (1 GB boards) to save memory or because they need other hardware.
_LITE_OFF_RENDERERS = ("slimproto", "googlecast", "vban", "usb_input")

PROFILE_RULES: dict[str, ProfileRule] = {
    "full": ProfileRule(label="Full"),
    "standard": ProfileRule(label="Standard", hidden=frozenset(_NO_INTERFACE), disables_multichannel=True),
    "lite": ProfileRule(
        label="Lite",
        hidden=frozenset(
            {*_NO_INTERFACE, *_LITE_OFF_RENDERERS, *_CALIBRATE_GUIDED, "dba", "cluster", "confidence", "reporting"}
        ),
        forced_node_role="standalone",
        node_role_locked_message="DBA Master and Slave modes are disabled in the lite profile.",
        disabled_renderers=_LITE_OFF_RENDERERS,
        disables_multichannel=True,
    ),
    "dba_slave": ProfileRule(
        label="DBA slave",
        # Sources, Room EQ, guided calibration (Test signals stays for level checks),
        # Remote & HA.  `volume` mirrors the classic UI, which locks the Volume tab:
        # the slave's rear level is trimmed from the master (`absorption_trim_db`, pushed
        # by POST /api/dba/nudge and DBA Apply); the slave still accepts the same
        # endpoint locally, so a slave-side trim control can be offered in the DBA/Network pages.
        hidden=frozenset(
            {
                "sources",
                *_STREAMING_RENDERERS,
                "aes67",
                "usb_input",
                "room_eq",
                "volume",
                "ir",
                "home_assistant",
                "audio_setup",
                "multichannel",
                "reporting",
                *_CALIBRATE_GUIDED,
            }
        ),
        forced_node_role="slave_dba",
        node_role_locked_message="Standalone and Master modes are disabled in the dba_slave profile.",
        disables_room_eq=True,
    ),
    "aes67_bridge": ProfileRule(
        label="AES67 bridge",
        hidden=frozenset({*_STREAMING_RENDERERS, "room_eq", "dba", "audio_setup", "multichannel", "reporting", *_CALIBRATE_GUIDED, "test_signals"}),
        forced_node_role="standalone",
        node_role_locked_message="DBA Master and Slave modes are disabled in the aes67_bridge profile.",
        disables_room_eq=True,
        disabled_renderers=_STREAMING_RENDERERS,
    ),
}


def profile_rule(profile: str) -> ProfileRule:
    return PROFILE_RULES.get(profile, PROFILE_RULES["full"])


def node_role_conflict(profile: str, node_role: str) -> str | None:
    """Return the error message if `profile` forbids `node_role`, else None."""
    rule = profile_rule(profile)
    if rule.forced_node_role and node_role != rule.forced_node_role:
        return rule.node_role_locked_message
    return None


def room_eq_conflict(profile: str) -> str | None:
    """Return the error message if `profile` refuses Room EQ / FIR changes, else None."""
    if profile_rule(profile).disables_room_eq:
        return f"Room EQ and FIR are disabled in the {profile} profile."
    return None


def multichannel_conflict(profile: str) -> str | None:
    """Return the error message if `profile` refuses multichannel routing, else None."""
    if profile_rule(profile).disables_multichannel:
        return f"Multichannel is not available in the {profile} profile."
    return None


def renderer_conflict(profile: str, renderer_id: str) -> str | None:
    """Return the error message if `profile` leaves this source out, else None."""
    if renderer_id in profile_rule(profile).disabled_renderers:
        return f"This source is not available in the {profile} profile."
    return None


def apply_profile_to_config(cfg: HydraConfig) -> None:
    """Config-validator hook: force the settings the install profile pins."""
    rule = profile_rule(cfg.system.install_profile)
    if rule.forced_node_role:
        cfg.system.node_role = rule.forced_node_role
    if rule.disables_room_eq:
        cfg.eq.enabled = False
        cfg.eq.active_preset_id = None
    if rule.disables_multichannel:
        cfg.multichannel.enabled = False
    for rid in rule.disabled_renderers:
        section = getattr(cfg.renderers, rid, None)
        if section is not None and hasattr(section, "enabled"):
            section.enabled = False


# --------------------------------------------------------------------------- features


@dataclass(frozen=True)
class Feature:
    id: str
    label: str
    nav: str  # "<mode>/<page>"
    requires: tuple[str, ...] = ()
    # Dotted path into HydraConfig for the on/off switch; None = always enabled.
    enabled_path: str | None = None


@dataclass(frozen=True)
class NavPage:
    id: str  # "<mode>/<page>"
    label: str


@dataclass(frozen=True)
class NavMode:
    id: str
    label: str
    pages: tuple[NavPage, ...]


NAVIGATION: tuple[NavMode, ...] = (
    NavMode(
        "listen",
        "Listen",
        (NavPage("listen/flow", "Signal Flow"), NavPage("listen/now-playing", "Now Playing")),
    ),
    NavMode(
        "configure",
        "Configure",
        (
            NavPage("configure/setup", "Audio Path"),
            NavPage("configure/sources", "Sources"),
            NavPage("configure/output", "Output & DSP"),
            NavPage("configure/network", "Network & DBA"),
            NavPage("configure/cluster", "Cluster Manager"),
            NavPage("configure/remote", "Remote & HA"),
        ),
    ),
    NavMode(
        "calibrate",
        "Calibrate",
        (
            NavPage("calibrate/plan", "Calibration Plan"),
            NavPage("calibrate/rew", "REW Sweeps"),
            NavPage("calibrate/dba", "DBA Wizard"),
            NavPage("calibrate/sub-tuning", "Subwoofer Tuning"),
            NavPage("calibrate/room-eq", "Room EQ Wizard"),
            NavPage("calibrate/test-signals", "Test Signals"),
            NavPage("calibrate/latency", "Latency Test"),
            NavPage("calibrate/lipsync", "Lip Sync (iPhone)"),
        ),
    ),
    NavMode(
        "maintain",
        "Maintain",
        (
            NavPage("maintain/updates", "Updates"),
            NavPage("maintain/backup", "Backup"),
            NavPage("maintain/logs", "Logs & Health"),
            NavPage("maintain/confidence", "Confidence Tests"),
            NavPage("maintain/reporting", "Reporting"),
            NavPage("maintain/system", "System"),
        ),
    ),
)

FEATURES: tuple[Feature, ...] = (
    Feature("signal_flow", "Signal Flow", "listen/flow"),
    Feature("now_playing", "Now Playing", "listen/now-playing"),
    Feature("audio_setup", "Audio Path", "configure/setup"),
    Feature("sources", "Sources", "configure/sources"),
    Feature("spotify", "Spotify Connect", "configure/sources", enabled_path="renderers.spotify.enabled"),
    Feature("qobuz", "Qobuz Connect", "configure/sources", enabled_path="renderers.qobuz.enabled"),
    Feature("airplay", "AirPlay", "configure/sources", enabled_path="renderers.airplay.enabled"),
    Feature("dlna", "DLNA / UPnP", "configure/sources", enabled_path="renderers.dlna.enabled"),
    Feature("slimproto", "Slimproto", "configure/sources", enabled_path="renderers.slimproto.enabled"),
    Feature("googlecast", "Google Cast", "configure/sources", enabled_path="renderers.googlecast.enabled"),
    Feature("bluetooth", "Bluetooth", "configure/sources", enabled_path="renderers.bluetooth.enabled"),
    Feature("vban", "VBAN", "configure/sources", enabled_path="renderers.vban.enabled"),
    Feature("aes67", "AES67 receiver", "configure/sources", enabled_path="renderers.aes67.enabled"),
    Feature("usb_input", "USB input", "configure/sources", enabled_path="renderers.usb_input.enabled"),
    Feature("output_dsp", "Output & DSP", "configure/output"),
    Feature("volume", "Volume", "configure/output"),
    Feature("multichannel", "Multichannel", "configure/output", enabled_path="multichannel.enabled"),
    Feature("focusrite", "Focusrite interface", "configure/output"),
    Feature("room_eq", "Room EQ / FIR", "configure/output", enabled_path="eq.enabled"),
    Feature("network_sync", "Network & DBA", "configure/network"),
    Feature("cluster", "Cluster Manager", "configure/cluster"),
    Feature("ir", "IR remote", "configure/remote"),
    Feature("home_assistant", "Home Assistant", "configure/remote"),
    Feature("calibration_plan", "Calibration Plan", "calibrate/plan"),
    Feature(
        "dba_wizard",
        "DBA Wizard",
        "calibrate/dba",
        requires=("ptp", "aes67_tx"),
    ),
    Feature("rew_link", "REW Sweeps", "calibrate/rew"),
    Feature("sub_tuning", "Subwoofer Tuning", "calibrate/sub-tuning"),
    Feature("room_eq_wizard", "Room EQ Wizard", "calibrate/room-eq"),
    Feature("test_signals", "Test Signals", "calibrate/test-signals"),
    Feature("latency_test", "Latency Test", "calibrate/latency"),
    Feature("lip_sync", "Lip Sync (iPhone)", "calibrate/lipsync"),
    Feature("updates", "Updates", "maintain/updates"),
    Feature("backup", "Backup", "maintain/backup"),
    Feature("logs", "Logs & Health", "maintain/logs"),
    Feature("confidence", "Confidence Tests", "maintain/confidence"),
    Feature("reporting", "Reporting", "maintain/reporting"),
    Feature("system", "System", "maintain/system"),
    # DBA roles, PTP and AES67 links live under Network & sync; the wizard above is its calibration UI.
    Feature("dba", "Dynamic bass array", "configure/network", enabled_path="dba.enabled"),
)

_FEATURE_IDS = {f.id for f in FEATURES}
_PAGE_IDS = {p.id for m in NAVIGATION for p in m.pages}
assert len(_FEATURE_IDS) == len(FEATURES), "duplicate feature id"
assert all(f.nav in _PAGE_IDS for f in FEATURES), "feature points at an unknown page"


# --------------------------------------------------------------------------- evaluation


def _resolve(cfg: HydraConfig, path: str) -> object:
    obj: object = cfg
    for part in path.split("."):
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def unavailable_reason(cfg: HydraConfig, feature: Feature) -> str | None:
    """Why `feature` cannot be offered on this box, or None if it can."""
    profile = cfg.system.install_profile
    if feature.id in profile_rule(profile).hidden:
        return f"Not available in the {profile} profile."
    if feature.id == "bluetooth" and cfg.system.disable_wifi_bt:
        return "No Bluetooth controller (disable_wifi_bt is on)."
    if feature.id == "sub_tuning" and cfg.system.node_role == "slave_dba":
        return "This box plays the rear sub. Tune from the box that plays the front subwoofers."
    return None


def feature_available(cfg: HydraConfig, feature_id: str) -> bool:
    feature = next(f for f in FEATURES if f.id == feature_id)
    return unavailable_reason(cfg, feature) is None


def build_manifest(cfg: HydraConfig, hidden: dict[str, str] | None = None) -> dict:
    """Assemble the payload for GET /api/ui/manifest.

    ``hidden``: features of this profile that are of no use on this box now (feature id -> why). They
    leave the menu; their API keeps working.
    """
    features: list[dict] = []
    available_by_page: dict[str, bool] = {}
    reason_by_page: dict[str, str] = {}
    for f in FEATURES:
        reason = unavailable_reason(cfg, f) or (hidden or {}).get(f.id)
        available = reason is None
        entry: dict = {
            "id": f.id,
            "label": f.label,
            "nav": f.nav,
            "available": available,
            "enabled": False,
        }
        if available:
            enabled = True if f.enabled_path is None else bool(_resolve(cfg, f.enabled_path))
            entry["enabled"] = enabled
        else:
            entry["reason"] = reason
            reason_by_page.setdefault(f.nav, reason or "")
        if f.requires:
            entry["requires"] = list(f.requires)
        features.append(entry)
        if available:
            available_by_page[f.nav] = True
    navigation = [
        {
            "id": mode.id,
            "label": mode.label,
            "pages": [
                {
                    "id": page.id,
                    "label": page.label,
                    "available": available_by_page.get(page.id, False),
                    **(
                        {"reason": reason_by_page[page.id]}
                        if not available_by_page.get(page.id, False) and page.id in reason_by_page
                        else {}
                    ),
                }
                for page in mode.pages
            ],
        }
        for mode in NAVIGATION
    ]
    return {
        "profile": cfg.system.install_profile,
        "profile_label": profile_rule(cfg.system.install_profile).label,
        "node_role": cfg.system.node_role,
        # The role this profile pins, if any, and why (UIs disable the role selector with it).
        "forced_node_role": profile_rule(cfg.system.install_profile).forced_node_role,
        "node_role_locked_message": profile_rule(cfg.system.install_profile).node_role_locked_message,
        "ui_preference": cfg.system.ui_preference,
        "features": features,
        "navigation": navigation,
    }
