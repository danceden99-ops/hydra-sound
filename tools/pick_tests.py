#!/usr/bin/env python3
"""Which tests to run before a push, from the files that changed.

    python3 tools/pick_tests.py                    changes against origin/main
    python3 tools/pick_tests.py --major            a major release (new first number): all tests
    python3 tools/pick_tests.py --files a.py b.js  these files
    python3 tools/pick_tests.py --history 47 6b6e464   how past commits would have been judged

The rule: a file that is on no list below counts as sound code, and all tests run. GitHub runs all
tests on every push whatever this says.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Files that cannot change what the speakers get: pages, status screen, logging, diagnostics,
# network discovery and documents. ``*`` also covers folders below.
NOT_SOUND = (
    "frontend/*",
    "tools/ui_e2e/*",
    "docs/*",
    "*.md",
    "backend/app/kiosk/*",
    "backend/app/api/kiosk.py",
    "backend/app/lipsync/*",  # reads videos, sends no sound
    "backend/app/api/lipsync.py",
    "backend/app/api/web_logs.py",
    "backend/app/api/web_network.py",
    "backend/app/network/dba_discovery.py",
    "backend/app/system/diagnostics.py",
    "backend/app/system/docs_viewer.py",
    "backend/app/system/latency_report.py",
    "backend/app/system/logger.py",
    "backend/app/system/logheader.py",
    "backend/app/system/rollup.py",
    "backend/app/system/setup_report.py",
    "backend/app/system/speedtest.py",
    # Display, network and other settings; the sound settings are in config_sound.py. Many tests
    # import this file, so most of the main group runs for it anyway.
    "backend/app/config.py",
)

# Always run, whatever changed: volume and start safety, the output checker, the boundary.
SAFETY_SET = (
    "test_volume_safety_review.py",
    "test_start_volume.py",
    "test_audit_v80.py",
    "test_output_check.py",
    "test_output_boundary.py",
    "test_pick_tests.py",
)

PAGE_FILES = ("frontend/*", "tools/ui_e2e/*", "backend/app/api/kiosk.py")


def _matches(path: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def _is_test(path: str) -> bool:
    return fnmatch.fnmatchcase(path, "backend/tests/test_*.py")


def sound_files(files: list[str]) -> list[str]:
    """The changed files that call for all tests."""
    return sorted(f for f in files if not _is_test(f) and not _matches(f, NOT_SOUND))


def tests_for(files: list[str], root: Path = ROOT) -> list[str]:
    """Test files that changed, or that import a changed module or name a changed file."""
    folder = root / "backend" / "tests"
    found = {Path(f).name for f in files if _is_test(f) and (root / f).exists()}
    patterns = []
    for f in files:
        if f.startswith("backend/app/") and f.endswith(".py"):
            parts = f[len("backend/"):-3].removesuffix("/__init__").split("/")
            dotted, parent, name = ".".join(parts), ".".join(parts[:-1]), parts[-1]
            patterns.append(rf"\b{re.escape(dotted)}\b")
            if parent:
                patterns.append(rf"from {re.escape(parent)} import (\([^)]*|[^\n]*)\b{name}\b")
    for test in sorted(folder.glob("test_*.py")):
        text = test.read_text(encoding="utf-8")
        if any(re.search(p, text) for p in patterns):
            found.add(test.name)
    return sorted(found)


def pick(files: list[str], major: bool = False, root: Path = ROOT) -> dict:
    sound = sound_files(files)
    if major or sound or not files:
        why = ("a major release" if major else "no changed files were found" if not files
               else "sound code, or a file on no list: " + ", ".join(sound[:6]) + (f" and {len(sound) - 6} more" if len(sound) > 6 else ""))
        return {"group": "all", "why": why, "tests": [], "pages": True}
    tests = sorted(set(tests_for(files, root)) | {t for t in SAFETY_SET if (root / "backend/tests" / t).exists()})
    return {"group": "targeted", "why": "no sound code changed", "tests": tests,
            "pages": any(_matches(f, PAGE_FILES) for f in files)}


def _git(*args: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


def changed_files(base: str) -> list[str]:
    """Committed since ``base``, not yet committed, and new files."""
    return sorted(set(_git("diff", "--name-only", "--no-renames", f"{base}...HEAD"))
                  | set(_git("diff", "--name-only", "--no-renames", "HEAD"))
                  | set(_git("ls-files", "--others", "--exclude-standard")))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--major", action="store_true")
    ap.add_argument("--files", nargs="+")
    ap.add_argument("--history", nargs=2, metavar=("COUNT", "COMMIT"))
    a = ap.parse_args(argv)
    if a.history:
        count, seen, totals = int(a.history[0]), 0, {}
        for commit in _git("rev-list", "--no-merges", a.history[1]):
            files = _git("diff-tree", "--root", "--no-commit-id", "--name-only", "--no-renames", "-r", commit)
            if all(_matches(f, ("docs/*", "*.md")) for f in files):
                continue  # no code in it
            group = pick(files)["group"]
            totals[group] = totals.get(group, 0) + 1
            print(commit[:7], group, _git("log", "-1", "--format=%s", commit)[0][:70])
            seen += 1
            if seen == count:
                break
        print(totals)
        return 0
    got = pick(a.files or changed_files(a.base), a.major)
    print(f"Group: {got['group']}\nWhy: {got['why']}")
    if got["group"] == "all":
        print("Run: ruff check backend/app backend/tests, pytest backend/tests (with CAMILLADSP_BIN), tools/ui_e2e/smoke.sh")
    else:
        print("Run: ruff check backend/app backend/tests")
        print("Run: pytest " + " ".join(f"backend/tests/{t}" for t in got["tests"]))
        if got["pages"]:
            print("Run: tools/ui_e2e/smoke.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
