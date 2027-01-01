"""System telemetry (CPU load, Pi temperature) and upstream module update checker."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import subprocess
import threading
from pathlib import Path

import httpx
import psutil
from app.features import feature_available, renderer_conflict
from app.renderers.base import RendererAdapter

logger = logging.getLogger(__name__)

THERMAL_ZONE_PATH = Path("/sys/class/thermal/thermal_zone0/temp")


def get_cpu_temperature_c() -> float | None:
    """Read Raspberry Pi SoC temperature in Celsius."""
    if THERMAL_ZONE_PATH.exists():
        try:
            milli = int(THERMAL_ZONE_PATH.read_text(encoding="utf-8").strip())
            return round(milli / 1000.0, 1)
        except Exception:
            pass
    try:
        temps = psutil.sensors_temperatures()
        for entries in temps.values():
            if entries:
                return round(entries[0].current, 1)
    except Exception:
        pass
    return None


def get_system_metrics() -> dict[str, object]:
    cpu_percent = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory()
    return {
        "cpu_percent": round(cpu_percent, 1),
        "memory_percent": round(mem.percent, 1),
        "temperature_c": get_cpu_temperature_c(),
    }


async def check_github_latest_release(repo: str) -> str | None:
    """Fetch latest release tag from GitHub API."""
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                url,
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                return resp.json().get("tag_name")
    except Exception as exc:
        logger.debug("GitHub release check failed for %s: %s", repo, exc)
    return None


_VERSION_TAG_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")


def version_tuple(tag: str | None) -> tuple[int, ...] | None:
    """'v2.10.1' -> (2, 10, 1); None for anything that is not a plain numeric version."""
    match = _VERSION_TAG_RE.match((tag or "").strip())
    return tuple(int(x) for x in match.group(1).split(".")) if match else None


def is_newer_version(latest: str | None, reviewed: str | None) -> bool:
    new, old = version_tuple(latest), version_tuple(reviewed)
    return bool(new and old and new > old)


async def check_github_latest_tag(repo: str) -> str | None:
    """Newest numeric version for a repo: latest GitHub release, else the highest tag.

    Some projects (e.g. quiniouben/vban) publish tags without GitHub Releases, in which
    case /releases/latest is a 404.
    """
    release = await check_github_latest_release(repo)
    if release:
        return release
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/tags",
                params={"per_page": 50},
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                tags = [t.get("name") for t in resp.json() if version_tuple(t.get("name"))]
                return max(tags, key=version_tuple) if tags else None
    except Exception as exc:
        logger.debug("GitHub tag check failed for %s: %s", repo, exc)
    return None


_UPSTREAM_TTL_OK_S = 6 * 3600
_UPSTREAM_TTL_FAIL_S = 600
_upstream_cache: dict[str, tuple[float, dict]] = {}
_upstream_warned: set[str] = set()


async def get_upstream_review_status(
    repo: str, reviewed: str, force: bool = False
) -> dict[str, object]:
    """Compare the upstream release Hydra's built-in implementation was reviewed against.

    Cached (6 h; 10 min after a failed lookup) so the UI can poll it cheaply. Logs one
    warning per newly seen upstream version.
    """
    import time

    now = time.monotonic()
    cached = _upstream_cache.get(repo)
    if cached and not force and now < cached[0]:
        return cached[1]
    latest = await check_github_latest_tag(repo)
    newer = is_newer_version(latest, reviewed)
    status = {
        "repo": repo,
        "reviewed_version": reviewed,
        "latest_version": latest,
        "checked": latest is not None,
        "newer_available": newer,
    }
    if newer and latest not in _upstream_warned:
        _upstream_warned.add(str(latest))
        logger.warning(
            "Upstream %s has a newer release (%s) than the one Hydra's built-in "
            "implementation was reviewed against (%s). Review the changes for protocol updates.",
            repo,
            latest,
            reviewed,
        )
    ttl = _UPSTREAM_TTL_OK_S if latest else _UPSTREAM_TTL_FAIL_S
    _upstream_cache[repo] = (now + ttl, status)
    return status


def _check_apt_package_versions(pkg: str) -> tuple[str | None, str | None]:
    """Return (installed, candidate) versions from `apt-cache policy <pkg>`."""
    try:
        res = subprocess.run(
            ["apt-cache", "policy", pkg],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return None, None
        installed: str | None = None
        candidate: str | None = None
        for line in res.stdout.splitlines():
            s = line.strip()
            if s.startswith("Installed:"):
                val = s.split(":", 1)[1].strip()
                installed = None if val == "(none)" else val
            elif s.startswith("Candidate:"):
                val = s.split(":", 1)[1].strip()
                candidate = None if val == "(none)" else val
        return installed, candidate
    except Exception:
        return None, None


_APT_MANAGED_PACKAGES = {
    "airplay": "shairport-sync",
    "dlna": "gmediarender",
}


def _get_binary_version(cmd: list[str]) -> str | None:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=False)
        out = (res.stdout or res.stderr).strip()
        return out.splitlines()[0] if out else None
    except Exception:
        return None


def get_installed_module_versions(
    renderers: dict[str, RendererAdapter],
) -> dict[str, str]:
    """Return local installed versions for all modular renderers + CamillaDSP (offline)."""
    versions: dict[str, str] = {}
    for rid, adapter in renderers.items():
        if adapter.meta.builtin:
            continue  # implemented inside Hydra; versioned with the app itself
        ver = adapter.get_installed_version()
        if not ver and rid in _APT_MANAGED_PACKAGES:
            ver, _ = _check_apt_package_versions(_APT_MANAGED_PACKAGES[rid])
        versions[rid] = ver or "not installed"
    versions["camilladsp"] = _get_binary_version(["camilladsp", "--version"]) or "not installed"
    return versions


_INTERFACE_MODULES = ("scarlett2", "fcp")


def module_offered(cfg, module_id: str) -> bool:
    """False for a module the install profile leaves out (its source or Focusrite tool)."""
    if module_id in _INTERFACE_MODULES:
        return feature_available(cfg, "focusrite")
    if module_id == "ffmpeg":
        return feature_available(cfg, "lip_sync")
    return renderer_conflict(cfg.system.install_profile, module_id) is None


async def check_all_module_updates(
    renderers: dict[str, RendererAdapter],
    cfg=None,
) -> list[dict[str, object]]:
    """Return installed vs latest upstream versions for all modular renderers + CamillaDSP."""
    results: list[dict[str, object]] = []
    for rid, adapter in renderers.items():
        if adapter.meta.builtin and not adapter.meta.github_repo:
            continue  # built in with no upstream project to track (e.g. AES67)
        if adapter.meta.builtin:
            # Nothing to install: report whether upstream moved past what was reviewed.
            reviewed = getattr(adapter, "reviewed_upstream", "")
            status = await get_upstream_review_status(adapter.meta.github_repo, reviewed)
            results.append(
                {
                    "id": rid,
                    "display_name": f"{adapter.meta.display_name} (built in)",
                    "github_repo": adapter.meta.github_repo,
                    "installed_version": adapter.get_installed_version(),
                    "latest_version": status["latest_version"] or "Unknown",
                    "update_available": bool(status["newer_available"]),
                    "update_script": "",
                    "info_only": True,
                    "quality_note": adapter.meta.quality_note,
                }
            )
            continue
        installed = adapter.get_installed_version()
        apt_pkg = _APT_MANAGED_PACKAGES.get(rid)
        if apt_pkg:
            apt_inst, apt_cand = _check_apt_package_versions(apt_pkg)
            if apt_inst and not installed:
                installed = apt_inst
            latest = f"APT {apt_cand}" if apt_cand else "APT latest"
            update_available = bool(apt_cand and (not apt_inst or apt_cand != apt_inst))
        else:
            custom = await adapter.check_upstream(installed)
            if custom is not None:
                latest, update_available = custom
            else:
                latest = await check_github_latest_tag(adapter.meta.github_repo) or "Unknown"
                update_available = bool(
                    latest != "Unknown"
                    and (not installed or latest.lstrip("v") not in installed)
                )
        results.append(
            {
                "id": rid,
                "display_name": adapter.meta.display_name,
                "github_repo": adapter.meta.github_repo,
                "installed_version": installed or "Not installed",
                "latest_version": latest,
                "update_available": update_available,
                "update_script": adapter.meta.update_script,
                "quality_note": adapter.meta.quality_note,
            }
        )

    camilla_installed = _get_binary_version(["camilladsp", "--version"])
    camilla_latest = await check_github_latest_release("HEnquist/camilladsp") or "Unknown"
    camilla_update = bool(
        camilla_latest != "Unknown"
        and (not camilla_installed or camilla_latest.lstrip("v") not in camilla_installed)
    )
    results.append(
        {
            "id": "camilladsp",
            "display_name": "CamillaDSP (64-bit DSP Engine)",
            "github_repo": "HEnquist/camilladsp",
            "installed_version": camilla_installed or "Not installed",
            "latest_version": camilla_latest,
            "update_available": camilla_update,
            "update_script": "scripts/modules/update_camilladsp.sh",
            "quality_note": "64-bit floating-point resampling & software volume engine.",
        }
    )

    from app.audio.focusrite import (
        detect_focusrite_devices,
        get_fcp_version,
        get_scarlett2_version,
        is_fcp_service_installed,
    )

    try:
        focusrite_devs = detect_focusrite_devices()
    except Exception:
        focusrite_devs = []
    scarlett_names = [str(d.get("name") or "Focusrite Scarlett").strip() for d in focusrite_devs if isinstance(d, dict)]
    scarlett_label = ", ".join(dict.fromkeys(scarlett_names))

    s2_installed = get_scarlett2_version()
    s2_latest = await check_github_latest_release("geoffreybennett/scarlett2") or "Unknown"
    if s2_latest == "Unknown":
        s2_update = False
        if s2_installed:
            s2_latest_display = (
                f"{scarlett_label} recognized · latest source installed"
                if scarlett_label
                else "Latest source installed (built from source)"
            )
        else:
            s2_latest_display = (
                f"{scarlett_label} recognized · builds from source"
                if scarlett_label
                else "Builds from source (no GitHub release yet)"
            )
    elif not s2_installed:
        s2_latest_display = s2_latest
        s2_update = True
    elif version_tuple(s2_latest) and version_tuple(s2_installed):
        s2_latest_display = s2_latest
        s2_update = is_newer_version(s2_latest, s2_installed)
    else:
        s2_latest_display = s2_latest
        s2_update = s2_latest.lstrip("v").strip() not in s2_installed.strip()
    results.append(
        {
            "id": "scarlett2",
            "display_name": "Focusrite Scarlett2 CLI (Optional)",
            "github_repo": "geoffreybennett/scarlett2",
            "installed_version": s2_installed or "Not installed",
            "latest_version": s2_latest_display,
            "update_available": s2_update,
            "update_script": "scripts/modules/update_scarlett2.sh",
            "quality_note": "Optional CLI for Focusrite Scarlett MSD exit & firmware updates (kernel driver is built into Pi OS).",
        }
    )

    fcp_installed = get_fcp_version()
    fcp_service_ok = is_fcp_service_installed() if fcp_installed else False
    fcp_latest = await check_github_latest_release("geoffreybennett/fcp-support") or "Unknown"
    has_fcp_hw = any(isinstance(d, dict) and d.get("needs_fcp") for d in focusrite_devs)
    fcp_names = [
        str(d.get("name") or "Focusrite Scarlett").strip()
        for d in focusrite_devs
        if isinstance(d, dict) and d.get("needs_fcp")
    ]
    fcp_label = ", ".join(dict.fromkeys(fcp_names)) or scarlett_label
    if not fcp_installed and not has_fcp_hw:
        fcp_latest_display = "Focusrite hardware requiring FCP not recognized."
        fcp_update = False
    elif fcp_installed and has_fcp_hw and not fcp_service_ok:
        fcp_latest_display = f"{fcp_label} recognized · service missing (reinstall to enable)"
        fcp_update = True
    elif fcp_latest == "Unknown":
        if fcp_installed:
            fcp_latest_display = (
                f"{fcp_label} recognized · latest source installed"
                if has_fcp_hw and fcp_label
                else "Latest source installed (built from source)"
            )
            fcp_update = False
        else:
            fcp_latest_display = (
                f"{fcp_label} recognized · builds from source"
                if fcp_label
                else "Builds from source (no GitHub release yet)"
            )
            fcp_update = True
    elif not fcp_installed:
        fcp_latest_display = fcp_latest
        fcp_update = True
    elif version_tuple(fcp_latest) and version_tuple(fcp_installed):
        fcp_latest_display = fcp_latest
        fcp_update = is_newer_version(fcp_latest, fcp_installed)
    else:
        fcp_latest_display = fcp_latest
        fcp_update = fcp_latest.lstrip("v").strip() not in fcp_installed.strip()
    results.append(
        {
            "id": "fcp",
            "display_name": "Focusrite 4th Gen FCP (16i16 / 18i16 / 18i20)",
            "github_repo": "geoffreybennett/fcp-support",
            "installed_version": fcp_installed or "Not installed",
            "latest_version": fcp_latest_display,
            "update_available": fcp_update,
            "update_script": "scripts/modules/update_fcp.sh",
            "quality_note": "Optional FCP server for mixer/routing control on large 4th Gen Scarlett interfaces.",
        }
    )
    if cfg is not None:
        results = [m for m in results if module_offered(cfg, str(m["id"]))]
    return results


def run_script_update(script_rel_path: str) -> dict[str, object]:
    """Execute a module update script relative to repository root."""
    script_path = Path(__file__).resolve().parents[3] / script_rel_path
    if not script_path.exists():
        logger.error("Module update script not found: %s", script_path)
        return {"ok": False, "error": f"Update script not found: {script_path}"}
    logger.info("Running module update script: %s", script_rel_path)
    try:
        res = subprocess.run(
            ["bash", str(script_path)],
            capture_output=True,
            text=True,
            timeout=1200,
            check=False,
        )
        if res.returncode != 0:
            logger.error(
                "Module update %s failed (exit=%s): %s",
                script_rel_path,
                res.returncode,
                (res.stderr or res.stdout)[-500:],
            )
        else:
            last_line = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "ok"
            logger.info("Module update %s succeeded: %s", script_rel_path, last_line)
        return {
            "ok": res.returncode == 0,
            "stdout": res.stdout[-2000:],
            "stderr": res.stderr[-2000:],
        }
    except Exception as exc:
        logger.exception("Module update %s raised exception", script_rel_path)
        return {"ok": False, "error": str(exc)}


def run_module_update(adapter: RendererAdapter) -> dict[str, object]:
    """Execute the module's isolated update script."""
    return run_script_update(adapter.meta.update_script)


_module_update_lock = threading.Lock()
_module_update_state: dict[str, object] = {
    "running": False,
    "module_id": "",
    "display_name": "",
    "ok": None,
    "lines": [],
    "error": "",
}


def get_module_update_status() -> dict[str, object]:
    """Return live status and buffered console output for module updates."""
    with _module_update_lock:
        lines = list(_module_update_state["lines"])  # type: ignore[arg-type]
        return {
            "running": bool(_module_update_state["running"]),
            "module_id": str(_module_update_state["module_id"] or ""),
            "display_name": str(_module_update_state["display_name"] or ""),
            "ok": _module_update_state["ok"],
            "output": "\n".join(lines),
            "line_count": len(lines),
            "error": str(_module_update_state["error"] or ""),
        }


def start_module_update(
    module_id: str,
    script_rel_path: str,
    display_name: str = "",
    on_complete=None,
) -> dict[str, object]:
    """Run a module update script in the background and stream its output."""
    script_path = Path(__file__).resolve().parents[3] / script_rel_path
    if not script_path.exists():
        return {"ok": False, "error": f"Update script not found: {script_path}"}

    with _module_update_lock:
        if _module_update_state["running"]:
            return {
                "ok": False,
                "already_running": True,
                "error": f"Update already running for {_module_update_state['display_name'] or _module_update_state['module_id']}.",
            }
        _module_update_state["running"] = True
        _module_update_state["module_id"] = module_id
        _module_update_state["display_name"] = display_name or module_id
        _module_update_state["ok"] = None
        _module_update_state["lines"] = [f"$ bash {script_rel_path}"]
        _module_update_state["error"] = ""

    def _worker() -> None:
        logger.info("Running module update script (streamed): %s", script_rel_path)
        ok = False
        err = ""
        try:
            proc = subprocess.Popen(
                ["bash", str(script_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            if proc.stdout:
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    with _module_update_lock:
                        buf: list[str] = _module_update_state["lines"]  # type: ignore[assignment]
                        buf.append(line)
                        if len(buf) > 500:
                            del buf[:-500]
            rc = proc.wait(timeout=1200)
            ok = rc == 0
            if not ok:
                err = f"Update script exited with code {rc}"
                logger.error("Module update %s failed (exit=%s)", script_rel_path, rc)
            else:
                logger.info("Module update %s succeeded.", script_rel_path)
        except Exception as exc:
            err = str(exc)
            logger.exception("Module update %s raised exception", script_rel_path)
        finally:
            with _module_update_lock:
                _module_update_state["running"] = False
                _module_update_state["ok"] = ok
                _module_update_state["error"] = err
            if on_complete is not None:
                try:
                    on_complete(ok)
                except Exception:
                    logger.debug("Module update on_complete callback failed", exc_info=True)

    threading.Thread(target=_worker, daemon=True, name=f"mod-update-{module_id}").start()
    return {"ok": True, "started": True, "module_id": module_id}


async def get_app_version_info(
    app_version: str = "1.0.0",
    configured_repo: str = "",
) -> dict[str, object]:
    """Return local app version, git tag/commit, and latest GitHub Release tag."""
    repo_root = Path(__file__).resolve().parents[3]
    git_tag: str | None = None
    git_commit: str | None = None
    try:
        tag_res = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(repo_root), "describe", "--tags", "--always"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if tag_res.returncode == 0:
            git_tag = tag_res.stdout.strip()
        rev_res = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if rev_res.returncode == 0:
            git_commit = rev_res.stdout.strip()
    except Exception:
        pass

    github_repo = configured_repo.strip() or os.environ.get("HYDRA_GITHUB_REPO", "")
    latest_github_tag = (
        await check_github_latest_release(github_repo) if github_repo else None
    )
    resolved_version = app_version
    if git_tag and git_tag.startswith("v") and "." in git_tag:
        resolved_version = git_tag.lstrip("v").split("-", 1)[0]
    return {
        "app_version": resolved_version,
        "git_tag": git_tag or f"v{resolved_version}",
        "git_commit": git_commit or "unknown",
        "github_repo": github_repo,
        "latest_github_tag": latest_github_tag,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
    }


async def list_github_releases(repo: str, limit: int = 15) -> list[dict[str, object]]:
    """Fetch available releases (or git tags fallback) from GitHub for `owner/repo`."""
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo.strip()):
        return []
    clean_repo = repo.strip()
    headers = {"Accept": "application/vnd.github+json"}
    items: list[dict[str, object]] = []
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{clean_repo}/releases?per_page={limit}",
                headers=headers,
            )
            if resp.status_code == 200:
                items = [
                    {
                        "tag": r.get("tag_name", ""),
                        "name": r.get("name") or r.get("tag_name", ""),
                        "published_at": (r.get("published_at") or "")[:10],
                        "prerelease": bool(r.get("prerelease", False)),
                    }
                    for r in resp.json()
                    if r.get("tag_name")
                ]
            elif resp.status_code != 404:
                logger.warning(
                    "GitHub releases lookup for %s returned HTTP %s", clean_repo, resp.status_code
                )
            if not items:
                tag_resp = await client.get(
                    f"https://api.github.com/repos/{clean_repo}/tags?per_page={limit}",
                    headers=headers,
                )
                if tag_resp.status_code == 200:
                    items = [
                        {
                            "tag": t.get("name", ""),
                            "name": t.get("name", ""),
                            "published_at": "git tag",
                            "prerelease": False,
                        }
                        for t in tag_resp.json()
                        if t.get("name")
                    ]
            if resp.status_code == 200 or items:
                items.append(
                    {
                        "tag": "main",
                        "name": "main (Latest Commit)",
                        "published_at": "branch",
                        "prerelease": False,
                    }
                )
            return items
    except Exception as exc:
        logger.debug("Failed to list GitHub releases for %s: %s", repo, exc)
        return []


_PROFILES_SINCE_74 = ("standard", "lite")
# Release asset per install profile (hydra-sound-<name>.tar.gz); others use the full bundle.
_RELEASE_BUNDLES = {"dba_slave": "arm64-dba-slave", "aes67_bridge": "arm64-aes67-bridge", "lite": "arm64-lite"}


def install_github_release(repo: str, tag: str, install_profile: str = "full") -> dict[str, object]:
    """Checkout a selected GitHub release tag (or `main` branch) and reinstall requirements."""
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo.strip()):
        return {"ok": False, "error": "Invalid GitHub repository format (expected owner/repo)."}
    clean_tag = tag.strip()
    if not re.match(r"^[A-Za-z0-9_.-]+$", clean_tag):
        return {"ok": False, "error": "Invalid release tag format."}

    if install_profile in _PROFILES_SINCE_74 and clean_tag != "main":
        version = version_tuple(clean_tag)
        if version and tuple(version[:2]) < (7, 4):
            return {
                "ok": False,
                "error": f"Releases before v7.4 do not know the {install_profile} profile; choose v7.4 or newer.",
            }

    repo_root = Path(__file__).resolve().parents[3]
    remote_url = f"https://github.com/{repo.strip()}.git"
    logger.info("Installing release %s from %s", clean_tag, repo.strip())
    try:
        fetch_cmd = [
            "git",
            "-C",
            str(repo_root),
            "fetch",
            "-4",
            "--force",
            remote_url,
            clean_tag if clean_tag == "main" else f"refs/tags/{clean_tag}:refs/tags/{clean_tag}",
        ]
        fetch = None
        for attempt in (1, 2):
            try:
                fetch = subprocess.run(
                    fetch_cmd,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if fetch.returncode == 0:
                    break
            except subprocess.TimeoutExpired:
                if attempt == 2:
                    raise
            logger.warning("Release git fetch attempt %d failed/timed out; retrying...", attempt)
        if fetch is None or fetch.returncode != 0:
            err = (fetch.stderr.strip() if fetch else "") or "git fetch failed"
            logger.error("Release install fetch failed: %s", err)
            return {"ok": False, "error": err}

        target_ref = "FETCH_HEAD" if clean_tag == "main" else f"tags/{clean_tag}"
        checkout_cmd = (
            ["git", "-C", str(repo_root), "checkout", "-f", "-B", "main", "FETCH_HEAD"]
            if clean_tag == "main"
            else ["git", "-C", str(repo_root), "checkout", "-f", target_ref]
        )
        checkout = subprocess.run(
            checkout_cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if checkout.returncode != 0:
            err = checkout.stderr.strip() or "git checkout failed"
            logger.error("Release install checkout failed: %s", err)
            return {"ok": False, "error": err}

        # Ensure shell scripts remain executable after git checkout
        for pattern in ("scripts/*.sh", "scripts/modules/*.sh", "scripts/hooks/*.sh"):
            for sh_file in repo_root.glob(pattern):
                sh_file.chmod(0o755)

        pip_bin = Path("/opt/hydrasound/venv/bin/pip")
        req_file = repo_root / "backend" / "requirements.txt"
        if pip_bin.exists() and req_file.exists():
            pip_res = subprocess.run(
                [str(pip_bin), "install", "-r", str(req_file)],
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            if pip_res.returncode != 0:
                logger.warning(
                    "pip install requirements exited %s: %s",
                    pip_res.returncode,
                    (pip_res.stderr or pip_res.stdout).strip()[-400:],
                )

        # Also update prebuilt ARM64 streaming binaries if attached to this release tag
        if clean_tag != "main" and platform.machine() == "aarch64":
            curl = "curl -4 --connect-timeout 15 -fsSL"

            def _run_bundle_script(script: str, label: str, timeout: int = 180) -> None:
                try:
                    res = subprocess.run(
                        ["bash", "-c", script],
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        check=False,
                    )
                    if res.returncode != 0:
                        logger.warning(
                            "%s bundle update exited %s: %s",
                            label,
                            res.returncode,
                            (res.stderr or res.stdout).strip()[-300:],
                        )
                except subprocess.TimeoutExpired:
                    logger.warning("%s bundle update timed out after %ss; continuing.", label, timeout)

            is_slim_profile = install_profile in ("dba_slave", "aes67_bridge")
            bundle_label = _RELEASE_BUNDLES.get(install_profile, "arm64-binaries")
            bundle_name = f"hydra-sound-{bundle_label}.tar.gz"
            asset_url = (
                f"https://github.com/{repo.strip()}/releases/download/"
                f"{clean_tag}/{bundle_name}"
            )
            sha_url = f"{asset_url}.sha256"
            _run_bundle_script(
                f'TMP=$(mktemp -d); trap \'rm -rf "$TMP"\' EXIT; '
                f'{curl} "{asset_url}" -o "$TMP/{bundle_name}" '
                f'&& {curl} "{sha_url}" -o "$TMP/{bundle_name}.sha256" '
                f'&& (cd "$TMP" && sha256sum -c {bundle_name}.sha256) '
                f'&& tar -xzf "$TMP/{bundle_name}" -C /usr/local/bin '
                '&& chmod +x /usr/local/bin/librespot /usr/local/bin/pibuz /usr/local/bin/go-librespot 2>/dev/null || true '
                '&& ([ ! -f /usr/local/bin/libasound_module_pcm_cdsp.so ] || '
                '(mkdir -p /usr/lib/aarch64-linux-gnu/alsa-lib && '
                'mv -f /usr/local/bin/libasound_module_pcm_cdsp.so /usr/lib/aarch64-linux-gnu/alsa-lib/libasound_module_pcm_cdsp.so)) '
                '&& ([ -s /usr/local/bin/go-librespot.version ] || '
                f'([ "{is_slim_profile}" = "True" ] || ({curl} https://api.github.com/repos/devgianlu/go-librespot/releases/latest '
                '| sed -n \'s/.*"tag_name": *"\\([^"]*\\)".*/\\1/p\' > /usr/local/bin/go-librespot.version || true)))',
                bundle_label,
            )
            # Also refresh optional prebuilt bundles if already installed on this Pi (full profile only)
            if not is_slim_profile and shutil.which("bluealsa"):
                bash_script = Path(repo_root) / "scripts" / "modules" / "update_bluealsa.sh"
                if bash_script.is_file():
                    bt_url = f"https://github.com/{repo.strip()}/releases/download/{clean_tag}/bluealsa-arm64.tar.gz"
                    _run_bundle_script(
                        f'TMP=$(mktemp -d); trap \'rm -rf "$TMP"\' EXIT; '
                        f'{curl} "{bt_url}" -o "$TMP/bluealsa-arm64.tar.gz" '
                        f'&& {curl} "{bt_url}.sha256" -o "$TMP/bluealsa-arm64.tar.gz.sha256" '
                        '&& (cd "$TMP" && sha256sum -c bluealsa-arm64.tar.gz.sha256) '
                        '&& mkdir -p "$TMP/ex" /etc/dbus-1/system.d '
                        '&& tar -xzf "$TMP/bluealsa-arm64.tar.gz" -C "$TMP/ex" '
                        # copy to a temp name and rename: overwriting a running binary fails
                        # with "Text file busy", a rename onto it does not.
                        '&& for f in "$TMP/ex"/bluealsa*; do b=$(basename "$f"); '
                        'cp -a "$f" "/usr/bin/.$b.new" && mv -f "/usr/bin/.$b.new" "/usr/bin/$b" || exit 1; done '
                        '&& rm -f /usr/bin/bluealsa.conf /usr/bin/bluealsa.version '
                        '&& for f in "$TMP/ex"/lib*.so*; do b=$(basename "$f"); '
                        'cp -a "$f" "/usr/lib/.$b.new" && mv -f "/usr/lib/.$b.new" "/usr/lib/$b" || exit 1; done '
                        '&& ([ ! -f "$TMP/ex/bluealsa.conf" ] || cp -a "$TMP/ex/bluealsa.conf" /etc/dbus-1/system.d/bluealsa.conf) '
                        '&& ldconfig '
                        '&& (systemctl restart bluealsa.service || true)',
                        "bluealsa",
                    )
            if not is_slim_profile and shutil.which("shanocast"):
                sc_url = f"https://github.com/{repo.strip()}/releases/download/{clean_tag}/shanocast-arm64.tar.gz"
                _run_bundle_script(
                    f'TMP=$(mktemp -d); trap \'rm -rf "$TMP"\' EXIT; '
                    f'{curl} "{sc_url}" -o "$TMP/shanocast-arm64.tar.gz" '
                    f'&& {curl} "{sc_url}.sha256" -o "$TMP/shanocast-arm64.tar.gz.sha256" '
                    '&& (cd "$TMP" && sha256sum -c shanocast-arm64.tar.gz.sha256) '
                    '&& tar -xzf "$TMP/shanocast-arm64.tar.gz" -C /usr/local/bin shanocast shanocast.version '
                    '&& chmod +x /usr/local/bin/shanocast',
                    "shanocast",
                )
        return {"ok": True, "tag": clean_tag, "restart_required": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _read_pi_model() -> str:
    model_path = Path("/proc/device-tree/model")
    if model_path.is_file():
        try:
            return model_path.read_text(encoding="utf-8", errors="replace").replace("\x00", "").strip()
        except Exception:
            pass
    return ""


def _parse_rpi_eeprom_output(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        for key in ("BOOTLOADER", "CURRENT", "LATEST", "RELEASE"):
            prefix = f"{key}:"
            if s.startswith(prefix):
                parsed[key.lower()] = s[len(prefix):].strip()
                break
    return parsed


def get_pi_firmware_info(refresh: bool = False) -> dict[str, object]:
    """Return Raspberry Pi 4/5 EEPROM bootloader firmware status."""
    model = _read_pi_model()
    if not shutil.which("rpi-eeprom-update"):
        return {
            "supported": False,
            "model": model or platform.machine(),
            "status": "unavailable",
            "current": "Unknown",
            "latest": "Unknown",
            "release": "",
            "update_available": False,
            "reboot_required": False,
            "message": "rpi-eeprom-update is only available on Raspberry Pi 4 / 5 running Raspberry Pi OS.",
        }

    if refresh and shutil.which("apt-get"):
        try:
            subprocess.run(
                ["bash", "-c", "apt-get update -qq && apt-get install -y -qq --only-upgrade rpi-eeprom"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except Exception as exc:
            logger.debug("rpi-eeprom refresh failed: %s", exc)

    try:
        res = subprocess.run(
            ["rpi-eeprom-update"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    except Exception as exc:
        return {
            "supported": False,
            "model": model or "Raspberry Pi",
            "status": "error",
            "current": "Unknown",
            "latest": "Unknown",
            "release": "",
            "update_available": False,
            "reboot_required": False,
            "message": str(exc),
        }

    parsed = _parse_rpi_eeprom_output(out)
    status = parsed.get("bootloader", "unknown")
    current = parsed.get("current", "")
    latest = parsed.get("latest", "")
    release = parsed.get("release", "")
    supported = "not supported" not in status.lower() and bool(current or latest)
    update_available = "update available" in status.lower()
    reboot_required = "reboot" in status.lower() or "staged" in status.lower()

    return {
        "supported": supported,
        "model": model or "Raspberry Pi",
        "status": status,
        "current": current or "Unknown",
        "latest": latest or "Unknown",
        "release": release,
        "update_available": update_available,
        "reboot_required": reboot_required,
        "message": "" if supported else (out.splitlines()[0] if out else "Bootloader EEPROM not supported."),
    }


def update_pi_firmware() -> dict[str, object]:
    """Upgrade rpi-eeprom and stage the latest official Raspberry Pi 4/5 bootloader firmware."""
    if not shutil.which("rpi-eeprom-update"):
        return {"ok": False, "error": "rpi-eeprom-update is not available on this host (Pi 4 / 5 only)."}

    logger.info("Starting Raspberry Pi EEPROM firmware update...")
    if shutil.which("apt-get"):
        try:
            subprocess.run(
                ["bash", "-c", "apt-get update -qq && apt-get install -y -qq rpi-eeprom"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except Exception as exc:
            logger.warning("apt-get upgrade of rpi-eeprom failed (continuing with local archive): %s", exc)

    try:
        res = subprocess.run(
            ["rpi-eeprom-update", "-a"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        if res.returncode != 0:
            logger.error("rpi-eeprom-update -a failed (exit=%s): %s", res.returncode, out[-400:])
            return {"ok": False, "error": out or f"rpi-eeprom-update exited {res.returncode}"}
        logger.info("Raspberry Pi EEPROM firmware update staged: %s", out.splitlines()[-1] if out else "ok")
        info = get_pi_firmware_info(refresh=False)
        return {
            "ok": True,
            "reboot_required": True,
            "output": out[-1000:],
            "firmware": info,
        }
    except Exception as exc:
        logger.exception("Raspberry Pi EEPROM firmware update failed")
        return {"ok": False, "error": str(exc)}


def get_pi_hardware_info() -> dict[str, object]:
    """Return summary hardware info for the host Raspberry Pi (model, RAM, storage, CPU, OS)."""
    import time

    model = _read_pi_model() or platform.node() or "Unknown"
    revision = ""
    serial = ""
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        try:
            for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" not in line:
                    continue
                k, v = [p.strip() for p in line.split(":", 1)]
                if k == "Revision" and not revision:
                    revision = v
                elif k == "Serial" and not serial:
                    serial = v
        except Exception:
            pass

    mem = psutil.virtual_memory()
    ram_gb = round(mem.total / (1024 ** 3), 2)

    disk_total_gb = None
    disk_used_gb = None
    disk_free_gb = None
    try:
        du = shutil.disk_usage("/")
        disk_total_gb = round(du.total / (1024 ** 3), 1)
        disk_used_gb = round(du.used / (1024 ** 3), 1)
        disk_free_gb = round(du.free / (1024 ** 3), 1)
    except Exception:
        pass

    cpu_max_mhz = None
    max_freq_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    if max_freq_path.is_file():
        try:
            cpu_max_mhz = round(int(max_freq_path.read_text(encoding="utf-8").strip()) / 1000)
        except Exception:
            pass

    os_pretty = platform.platform()
    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        try:
            for line in os_rel.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("PRETTY_NAME="):
                    os_pretty = line.split("=", 1)[1].strip().strip('"')
                    break
        except Exception:
            pass

    from app.system import cooling

    uptime_s = None
    try:
        uptime_s = max(0, int(time.time() - psutil.boot_time()))
    except Exception:
        pass

    cpu_temp_c = get_cpu_temperature_c()
    cpu_temp_f = round(cpu_temp_c * 9 / 5 + 32, 1) if cpu_temp_c is not None else None
    rp1_temp_c = cooling.read_board_c()
    rp1_temp_f = round(rp1_temp_c * 9 / 5 + 32, 1) if rp1_temp_c is not None else None
    fan = cooling.read_fan()

    return {
        "model": model,
        "revision": revision,
        "serial": serial,
        "arch": platform.machine(),
        "cpu_cores": os.cpu_count() or 1,
        "cpu_max_mhz": cpu_max_mhz,
        "ram_total_gb": ram_gb,
        "ram_used_percent": round(mem.percent, 1),
        "storage_total_gb": disk_total_gb,
        "storage_used_gb": disk_used_gb,
        "storage_free_gb": disk_free_gb,
        "os": os_pretty,
        "kernel": platform.release(),
        "uptime_seconds": uptime_s,
        "cpu_temp_c": cpu_temp_c,
        "cpu_temp_f": cpu_temp_f,
        "rp1_temp_c": rp1_temp_c,
        "rp1_temp_f": rp1_temp_f,
        "fan": fan,
    }


_os_update_lock = threading.Lock()
_os_update_state: dict[str, object] = {
    "running": False,
    "ok": None,
    "reboot_required": False,
    "lines": [],
    "error": "",
}


def get_os_package_update_status() -> dict[str, object]:
    """Return live status and buffered console output for OS package updates."""
    with _os_update_lock:
        lines = list(_os_update_state["lines"])  # type: ignore[arg-type]
        return {
            "running": bool(_os_update_state["running"]),
            "ok": _os_update_state["ok"],
            "reboot_required": bool(_os_update_state["reboot_required"]),
            "output": "\n".join(lines),
            "line_count": len(lines),
            "error": str(_os_update_state["error"] or ""),
        }


def start_os_package_update() -> dict[str, object]:
    """Start non-interactive `apt-get update && apt-get upgrade -y` in the background."""
    if not shutil.which("apt-get"):
        return {"ok": False, "error": "apt-get is not available on this host."}

    with _os_update_lock:
        if _os_update_state["running"]:
            return {"ok": True, "already_running": True}
        _os_update_state["running"] = True
        _os_update_state["ok"] = None
        _os_update_state["reboot_required"] = False
        _os_update_state["lines"] = ["$ apt-get update && apt-get upgrade -y"]
        _os_update_state["error"] = ""

    cmd = (
        "DEBIAN_FRONTEND=noninteractive apt-get update && "
        "DEBIAN_FRONTEND=noninteractive apt-get upgrade -y "
        '-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"'
    )
    if hasattr(os, "geteuid") and os.geteuid() != 0 and shutil.which("sudo"):
        cmd = (
            "sudo DEBIAN_FRONTEND=noninteractive apt-get update && "
            "sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -y "
            '-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"'
        )

    def _runner() -> None:
        logger.info("Starting OS package update (apt-get update && apt-get upgrade -y)...")
        try:
            proc = subprocess.Popen(
                ["bash", "-c", cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            if proc.stdout:
                for line in proc.stdout:
                    clean = line.rstrip("\r\n")
                    with _os_update_lock:
                        buf = _os_update_state["lines"]  # type: ignore[assignment]
                        buf.append(clean)
                        if len(buf) > 500:
                            del buf[: len(buf) - 500]
            rc = proc.wait(timeout=1200)
            reboot_req = Path("/var/run/reboot-required").exists()
            with _os_update_lock:
                _os_update_state["running"] = False
                _os_update_state["ok"] = rc == 0
                _os_update_state["reboot_required"] = reboot_req
                if rc != 0:
                    _os_update_state["error"] = f"apt-get exited with code {rc}"
            if rc == 0:
                logger.info("OS package update completed (reboot_required=%s).", reboot_req)
            else:
                logger.error("OS package update failed (exit=%s).", rc)
        except Exception as exc:
            logger.exception("OS package update failed")
            with _os_update_lock:
                _os_update_state["running"] = False
                _os_update_state["ok"] = False
                _os_update_state["error"] = str(exc)

    threading.Thread(target=_runner, daemon=True, name="os-apt-upgrade").start()
    return {"ok": True, "running": True}


_SSH_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def _list_login_users() -> list[str]:
    users: list[str] = []
    passwd_path = Path("/etc/passwd")
    if not passwd_path.is_file():
        return users
    try:
        for line in passwd_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split(":")
            if len(parts) < 7:
                continue
            name, _, uid_s, _, _, _, shell = parts[:7]
            if shell.endswith(("nologin", "false", "sync", "halt", "shutdown")):
                continue
            try:
                uid = int(uid_s)
            except ValueError:
                continue
            if uid == 0 or (1000 <= uid < 60000):
                users.append(name)
    except Exception:
        pass
    return users


def get_ssh_status() -> dict[str, object]:
    """Return current SSH service status (enabled/active) and available login users."""
    if not shutil.which("systemctl"):
        return {
            "supported": False,
            "enabled": False,
            "active": False,
            "status": "unavailable",
            "users": [],
            "default_user": "",
            "message": "systemctl is not available on this host.",
        }

    unit = "ssh"
    enabled = False
    active = False
    try:
        en_res = subprocess.run(
            ["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=3,
            check=False,
        )
        en_out = (en_res.stdout or "").strip().lower()
        if en_res.returncode != 0 and "not-found" in ((en_res.stderr or "") + en_out).lower():
            unit = "sshd"
            en_res = subprocess.run(
                ["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=3,
                check=False,
            )
            en_out = (en_res.stdout or "").strip().lower()
        enabled = en_out in ("enabled", "static", "alias")

        ac_res = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=3,
            check=False,
        )
        active = (ac_res.stdout or "").strip().lower() == "active"
    except Exception as exc:
        return {
            "supported": False,
            "enabled": False,
            "active": False,
            "status": "error",
            "users": [],
            "default_user": "",
            "message": str(exc),
        }

    users = _list_login_users()
    non_root = [u for u in users if u != "root"]
    default_user = non_root[0] if non_root else ("root" if "root" in users else "pi")
    return {
        "supported": True,
        "unit": unit,
        "enabled": enabled,
        "active": active,
        "status": "active" if active else ("enabled" if enabled else "disabled"),
        "users": users,
        "default_user": default_user,
    }


def set_ssh_enabled(enabled: bool) -> dict[str, object]:
    """Enable or disable the OpenSSH daemon via systemctl."""
    if not shutil.which("systemctl"):
        return {"ok": False, "error": "systemctl is not available on this host."}
    cur = get_ssh_status()
    unit = str(cur.get("unit") or "ssh")
    try:
        if enabled:
            if shutil.which("ssh-keygen"):
                subprocess.run(["ssh-keygen", "-A"], capture_output=True, text=True, timeout=15, check=False)
            res = subprocess.run(
                ["systemctl", "enable", "--now", unit],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        else:
            res = subprocess.run(
                ["systemctl", "disable", "--now", unit],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            return {"ok": False, "error": err or f"systemctl exited {res.returncode}"}
        logger.info("SSH service %s (%s).", "enabled" if enabled else "disabled", unit)
        return {"ok": True, "ssh": get_ssh_status()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def set_ssh_credentials(username: str, password: str) -> dict[str, object]:
    """Set password for an existing Linux user (or create the user if absent)."""
    user = username.strip()
    if not _SSH_USER_RE.match(user):
        return {
            "ok": False,
            "error": "Invalid username. Use lowercase letters, digits, '-' or '_' (max 32 chars).",
        }
    if not password or "\n" in password or "\r" in password:
        return {"ok": False, "error": "Password must be non-empty and single-line."}
    if not shutil.which("chpasswd"):
        return {"ok": False, "error": "chpasswd is not available on this host."}

    created = False
    try:
        id_res = subprocess.run(["id", "-u", user], capture_output=True, text=True, timeout=3, check=False)
        if id_res.returncode != 0:
            if not shutil.which("useradd"):
                return {"ok": False, "error": f"User '{user}' does not exist and useradd is unavailable."}
            add_res = subprocess.run(
                ["useradd", "-m", "-s", "/bin/bash", "-G", "sudo", user],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if add_res.returncode != 0:
                err = (add_res.stderr or add_res.stdout).strip()
                return {"ok": False, "error": err or f"Failed to create user '{user}'."}
            created = True

        pw_res = subprocess.run(
            ["chpasswd"],
            input=f"{user}:{password}\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if pw_res.returncode != 0:
            err = (pw_res.stderr or pw_res.stdout).strip()
            return {"ok": False, "error": err or f"chpasswd exited {pw_res.returncode}"}

        logger.info("SSH credentials updated for user '%s' (created=%s).", user, created)
        return {"ok": True, "username": user, "created": created, "ssh": get_ssh_status()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
