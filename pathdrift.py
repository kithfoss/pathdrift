#!/usr/bin/env python3
"""pathdrift — find commands with multiple installs on PATH, flag version drift.

`which -a` lists every match on PATH. `pathdrift` runs `--version` on each and
tells you when two installs of the same command disagree.

Motivated by a real incident: npm-global had `openclaw` at one version, the
system had `openclaw` at another, cron picked one, interactive shell picked
the other, and they disagreed on config schema. `which -a openclaw` was
truthful but not loud enough — drift was the real signal.

Stdlib only. Python 3.8+.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

# Commands that don't respond to --version; try the right flag or skip.
VERSION_FLAG_OVERRIDES = {
    "java": "-version",   # Java writes version to stderr; flag differs
    "ssh": "-V",          # ssh -V, not --version
    "scp": "-V",
    "sftp": "-V",
}

# Commands where --version might hang or open a pager; skip entirely.
SKIP_COMMANDS = {
    "less", "more", "vi", "vim", "nvim", "emacs", "nano",
    "tmux", "screen",
}


def path_entries() -> list[str]:
    """Return PATH entries in order, de-duplicated, existing-dir only."""
    seen = set()
    out = []
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        if not raw:
            continue
        p = os.path.abspath(raw)
        if p in seen:
            continue
        seen.add(p)
        if os.path.isdir(p):
            out.append(p)
    return out


def scan(dirs: list[str]) -> dict[str, list[str]]:
    """Map command name -> list of full paths where it exists, in PATH order.

    Only includes executable files (or symlinks to them).
    """
    by_name: dict[str, list[str]] = defaultdict(list)
    for d in dirs:
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for name in entries:
            full = os.path.join(d, name)
            if not os.access(full, os.X_OK):
                continue
            if os.path.isdir(full):
                continue
            # Resolve symlink to its target for equality comparison later.
            by_name[name].append(full)
    return by_name


def _resolve(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def probe_version(full_path: str, name: str, timeout: float = 3.0) -> str | None:
    """Run the command's version flag; return a one-line version string or None."""
    if name in SKIP_COMMANDS:
        return None
    flag = VERSION_FLAG_OVERRIDES.get(name, "--version")
    try:
        result = subprocess.run(
            [full_path, flag],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError, PermissionError):
        return None
    combined = (result.stdout + "\n" + result.stderr).strip()
    if not combined:
        return None
    # First non-empty line is usually the tool's self-identification.
    for line in combined.splitlines():
        line = line.strip()
        if line:
            return line[:160]
    return None


def extract_version_number(version_line: str) -> str | None:
    """Pull a semver-ish token out of a version line for drift comparison."""
    if not version_line:
        return None
    # Common shapes: "tool 1.2.3", "v1.2.3", "Python 3.11.4", "1.2.3-rc1"
    m = re.search(r"\bv?(\d+(?:\.\d+){1,3}(?:[._+-][A-Za-z0-9]+)?)\b", version_line)
    return m.group(1) if m else None


def group_by_realpath(paths: list[str]) -> list[list[str]]:
    """Group paths that resolve to the same underlying file."""
    by_target: dict[str, list[str]] = defaultdict(list)
    for p in paths:
        by_target[_resolve(p)].append(p)
    return list(by_target.values())


def classify(name: str, paths: list[str], timeout: float = 3.0) -> tuple[str, list[tuple[str, str | None, str | None]]]:
    """Return (status, [(path, version_line, version_number), ...]).

    status:
      "unique"     — only one actual target (may be multiple symlinks)
      "same"       — multiple targets, all report same version
      "drift"      — multiple targets, versions differ
      "unknown"    — multiple targets, can't probe versions
    """
    groups = group_by_realpath(paths)
    probed: list[tuple[str, str | None, str | None]] = []
    for group in groups:
        # Use the first path in PATH order; they resolve to the same file.
        representative = group[0]
        line = probe_version(representative, name, timeout=timeout)
        num = extract_version_number(line) if line else None
        probed.append((representative, line, num))

    if len(probed) <= 1:
        return "unique", probed

    versions = {p[2] for p in probed if p[2] is not None}
    if len(versions) > 1:
        return "drift", probed
    if versions and len(versions) == 1:
        return "same", probed
    return "unknown", probed


def report_command(name: str, status: str, probed: list, show_same: bool, quiet: bool) -> bool:
    """Print one command's report. Returns True if drift was emitted."""
    if status == "unique":
        return False
    if status == "same" and not show_same:
        return False
    if status == "unknown" and quiet:
        return False

    badge = {
        "drift":   "DRIFT  ",
        "same":    "same   ",
        "unknown": "unknown",
    }.get(status, "?      ")

    print(f"[{badge}] {name}")
    for path, line, num in probed:
        ver = num or "(no version detected)"
        print(f"           {path}")
        print(f"             version: {ver}")
        if line and line.strip() != ver:
            print(f"             reported: {line}")
    print()
    return status == "drift"


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="pathdrift",
        description="Scan PATH for commands with multiple installs; flag version drift.",
    )
    ap.add_argument(
        "name",
        nargs="?",
        help="Check only this command (default: scan all commands on PATH).",
    )
    ap.add_argument(
        "--all",
        action="store_true",
        help="Show commands with multiple installs even when versions match.",
    )
    ap.add_argument(
        "--quiet",
        action="store_true",
        help="Hide unknown-status commands (can't probe --version).",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Per-command --version timeout in seconds (default: 3.0).",
    )
    ap.add_argument(
        "--path",
        default=None,
        help="Override PATH (colon-separated) to scan a specific environment.",
    )
    args = ap.parse_args()

    if args.path:
        os.environ["PATH"] = args.path

    dirs = path_entries()
    if not dirs:
        print("pathdrift: PATH is empty or all entries are invalid", file=sys.stderr)
        return 2

    by_name = scan(dirs)

    if args.name:
        if args.name not in by_name:
            print(f"pathdrift: {args.name} not found on PATH", file=sys.stderr)
            return 1
        names = [args.name]
    else:
        # Only check names with more than one path; unique ones are uninteresting.
        names = sorted(n for n, paths in by_name.items() if len(paths) > 1)

    # Probe in parallel — stdlib ThreadPool. I/O bound (subprocesses).
    results: dict[str, tuple[str, list]] = {}
    with ThreadPoolExecutor(max_workers=min(16, max(4, len(names) or 1))) as ex:
        futures = {ex.submit(classify, n, by_name[n], args.timeout): n for n in names}
        for fut in as_completed(futures):
            n = futures[fut]
            try:
                results[n] = fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"pathdrift: {n}: probe failed: {e}", file=sys.stderr)

    drift_count = 0
    for name in names:  # deterministic output order
        if name not in results:
            continue
        status, probed = results[name]
        if report_command(name, status, probed, show_same=args.all, quiet=args.quiet):
            drift_count += 1

    if drift_count == 0 and not args.name:
        print("No drift detected.")
    return 1 if drift_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
