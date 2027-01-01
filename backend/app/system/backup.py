"""Backup and restore for Hydra Sound configuration, Audio Path layouts, Room EQ impulse files and the
snapshots of a Focusrite interface."""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from app.audio import room_plan
from app.audio.eq import default_impulses_dir
from app.config import ConfigStore, HydraConfig
from app.layouts import LayoutError, LayoutStore
from app.lipsync import store as lipsync_store

logger = logging.getLogger(__name__)

SNAPSHOTS = "focusrite_snapshots"  # the folder next to config.json, and in the archive
_SAFE_BACKUP_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.zip$")


def get_backups_dir(config_store: ConfigStore) -> Path:
    bdir = config_store.path.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    return bdir


def _sanitize_version_tag(version: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]", "", (version or "unknown").strip())
    if not clean:
        return "vunknown"
    return clean if clean.startswith("v") else f"v{clean}"


def build_backup_filename(app_version: str) -> str:
    ver = _sanitize_version_tag(app_version)
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"hydrasound-backup-{ver}-{ts}.zip"


def _collect_impulse_files(cfg: HydraConfig, impulses_dir: Path) -> list[Path]:
    seen: set[Path] = set()
    files: list[Path] = []
    for preset in cfg.eq.presets:
        for raw_path in (preset.left_impulse_path, preset.right_impulse_path):
            if raw_path:
                p = Path(raw_path)
                if p.is_file() and p not in seen:
                    seen.add(p)
                    files.append(p)
    if impulses_dir.is_dir():
        for p in sorted(impulses_dir.iterdir()):
            if p.is_file() and p not in seen:
                seen.add(p)
                files.append(p)
    return files


def _snapshot_files(config_store: ConfigStore) -> list[Path]:
    folder = config_store.path.parent / SNAPSHOTS
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def _restore_snapshots(zf: zipfile.ZipFile, config_store: ConfigStore) -> int:
    """Only the files: nothing is written to the interface. Snapshots that are not in the backup stay."""
    from app.audio.focusrite import _safe_snapshot_name

    count = 0
    folder = config_store.path.parent / SNAPSHOTS
    for member in zf.namelist():
        if not (member.startswith(f"{SNAPSHOTS}/") and member.endswith(".json")):
            continue
        try:
            data = json.loads(zf.read(member).decode("utf-8"))
            if not isinstance(data.get("controls"), list):
                raise TypeError("no controls")
            stem = _safe_snapshot_name(Path(member).stem)
            if not stem.strip("."):
                raise ValueError("no name")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{stem}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
            count += 1
        except (ValueError, TypeError, AttributeError, OSError) as exc:
            logger.warning("Backup restore: interface snapshot '%s' was not restored (%s)", Path(member).name, exc)
    return count


def create_backup_bytes(
    config_store: ConfigStore,
    app_version: str,
    git_tag: str = "",
) -> tuple[str, bytes]:
    """Create a zip archive containing manifest, config.json, layouts.json, room_plan.json, lipsync.json, Room EQ
    impulse files and interface snapshots."""
    cfg = config_store.get()
    impulses_dir = default_impulses_dir()
    impulse_files = _collect_impulse_files(cfg, impulses_dir)

    snapshots = _snapshot_files(config_store)
    layouts = LayoutStore(config_store.path.parent).backup_text()

    filename = build_backup_filename(app_version)
    manifest = {
        "app_version": app_version,
        "git_tag": git_tag or app_version,
        "created_at": datetime.now(UTC).isoformat(),
        "hostname": cfg.network.hostname,
        "impulse_files": [p.name for p in impulse_files],
        "interface_snapshots": [p.stem for p in snapshots],
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        zf.writestr("config.json", cfg.storage_json())
        if layouts is not None:
            zf.writestr("layouts.json", layouts)
        if (plan := config_store.path.parent / room_plan.FILE).is_file():
            zf.write(plan, arcname=room_plan.FILE)
        if (lipsync := config_store.path.parent / lipsync_store.FILE).is_file():
            zf.write(lipsync, arcname=lipsync_store.FILE)
        for imp in impulse_files:
            zf.write(imp, arcname=f"impulses/{imp.name}")
        for snap in snapshots:
            zf.write(snap, arcname=f"{SNAPSHOTS}/{snap.name}")
    logger.info(
        "Backup %s made: settings, %d impulse file(s), %d interface snapshot(s)%s",
        filename,
        len(impulse_files),
        len(snapshots),
        f": {', '.join(p.stem for p in snapshots)}" if snapshots else "",
    )
    return filename, buf.getvalue()


def save_backup_to_server(
    config_store: ConfigStore,
    app_version: str,
    git_tag: str = "",
) -> dict[str, object]:
    """Create a backup archive and store it in the server's backups directory."""
    filename, data = create_backup_bytes(config_store, app_version, git_tag)
    bdir = get_backups_dir(config_store)
    dest = bdir / filename
    dest.write_bytes(data)
    return {
        "ok": True,
        "filename": filename,
        "size_bytes": len(data),
        "app_version": app_version,
        "path": str(dest),
    }


def list_server_backups(config_store: ConfigStore) -> list[dict[str, object]]:
    """List backup archives stored on the Hydra Sound server, newest first."""
    bdir = get_backups_dir(config_store)
    entries: list[dict[str, object]] = []
    for p in sorted(bdir.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
        stat = p.stat()
        backup_ver = ""
        created_at = ""
        try:
            with zipfile.ZipFile(p, mode="r") as zf:
                if "manifest.json" in zf.namelist():
                    m = json.loads(zf.read("manifest.json").decode("utf-8"))
                    backup_ver = str(m.get("app_version") or "")
                    created_at = str(m.get("created_at") or "")
        except Exception:
            pass
        entries.append(
            {
                "filename": p.name,
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                "app_version": backup_ver,
                "created_at": created_at,
            }
        )
    return entries


def resolve_server_backup(config_store: ConfigStore, filename: str) -> Path:
    if not _SAFE_BACKUP_NAME_RE.match(filename):
        raise ValueError("Invalid backup filename.")
    bdir = get_backups_dir(config_store)
    target = (bdir / filename).resolve()
    if target.parent != bdir.resolve() or not target.is_file():
        raise FileNotFoundError(f"Backup not found: {filename}")
    return target


def restore_backup_bytes(
    data: bytes,
    config_store: ConfigStore,
    current_version: str,
    force: bool = False,
    prepare: Callable[[HydraConfig], None] | None = None,
) -> dict[str, object]:
    """Validate and restore HydraConfig + Room EQ impulses from backup zip bytes."""
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(data), mode="r")
    except zipfile.BadZipFile as exc:
        return {"ok": False, "error": f"Invalid backup archive: {exc}"}

    with zf_ctx as zf:
        names = set(zf.namelist())
        if "config.json" not in names:
            return {"ok": False, "error": "Backup archive is missing config.json."}

        backup_version = "unknown"
        if "manifest.json" in names:
            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                backup_version = str(manifest.get("app_version") or "unknown")
            except Exception:
                pass

        norm_backup = _sanitize_version_tag(backup_version)
        norm_current = _sanitize_version_tag(current_version)
        version_mismatch = (
            backup_version != "unknown"
            and current_version != "unknown"
            and norm_backup != norm_current
        )
        if version_mismatch and not force:
            return {
                "ok": False,
                "version_mismatch": True,
                "backup_version": backup_version,
                "current_version": current_version,
                "warning": (
                    f"Version mismatch: this backup was created on Hydra Sound {norm_backup}, "
                    f"but you are currently running {norm_current}."
                ),
            }

        try:
            raw_cfg = json.loads(zf.read("config.json").decode("utf-8"))
            restored_cfg = HydraConfig.model_validate(raw_cfg)
        except Exception as exc:
            return {"ok": False, "error": f"Invalid config.json in backup: {exc}"}

        impulses_dir = default_impulses_dir()
        impulses_dir.mkdir(parents=True, exist_ok=True)
        restored_impulses = 0
        for member in names:
            if not member.startswith("impulses/") or member.endswith("/"):
                continue
            fname = Path(member).name
            if not fname:
                continue
            (impulses_dir / fname).write_bytes(zf.read(member))
            restored_impulses += 1

        # Remap preset impulse paths to the local host's impulses_dir
        for preset in restored_cfg.eq.presets:
            if preset.left_impulse_path:
                cand = impulses_dir / Path(preset.left_impulse_path).name
                preset.left_impulse_path = str(cand) if cand.is_file() else None
                if preset.left_impulse_path is None:
                    preset.left_impulse_source = None
            if preset.right_impulse_path:
                cand = impulses_dir / Path(preset.right_impulse_path).name
                preset.right_impulse_path = str(cand) if cand.is_file() else None
                if preset.right_impulse_path is None:
                    preset.right_impulse_source = None

        for f in restored_cfg.mimo.filters:  # a missing file is noticed when they are to be played
            f.left_path, f.right_path = (str(impulses_dir / Path(p).name) for p in (f.left_path, f.right_path))

        if prepare is not None:
            prepare(restored_cfg)
        config_store.save(restored_cfg)

        # Older backups have no layouts.json: the layouts on this box then stay as they are.
        restored_layouts, layouts_error = False, ""
        if "layouts.json" in names:
            try:
                LayoutStore(config_store.path.parent).restore_text(zf.read("layouts.json").decode("utf-8"))
                restored_layouts = True
            except (LayoutError, UnicodeDecodeError, OSError) as exc:
                layouts_error = str(exc)
                logger.warning("Backup restore: the Audio Path layouts were not restored (%s)", exc)

        if room_plan.FILE in names:
            try:
                room_plan.save(config_store.path.parent, room_plan.parse(json.loads(zf.read(room_plan.FILE))))
            except (ValueError, OSError) as exc:
                logger.warning("Backup restore: the floor plan was not restored (%s)", exc)
        if lipsync_store.FILE in names:
            try:
                lipsync_store.save(config_store.path.parent, lipsync_store.parse(json.loads(zf.read(lipsync_store.FILE))))
            except (ValueError, OSError) as exc:
                logger.warning("Backup restore: the lip-sync results were not restored (%s)", exc)

        restored_snapshots = _restore_snapshots(zf, config_store)

    logger.info(
        "Backup restored: from %s, %d impulse file(s), %d interface snapshot(s), layouts %s",
        backup_version,
        restored_impulses,
        restored_snapshots,
        "restored" if restored_layouts else "not restored" if layouts_error else "not in this backup",
    )
    return {
        "ok": True,
        "backup_version": backup_version,
        "current_version": current_version,
        "version_mismatch": version_mismatch,
        "restored_impulses": restored_impulses,
        "restored_snapshots": restored_snapshots,
        "restored_layouts": restored_layouts,
        "layouts_error": layouts_error,
        "config": restored_cfg,
    }
