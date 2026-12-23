"""Measure how much a project's reclaimable directories are actually holding.

Directory sizing is the expensive operation in this tool -- it is the reason
the GUI must not do its work on the main thread. Everything here is a pure
function so the caller is free to run it in a worker.
"""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import freshness as freshness_mod
from . import policy as policy_mod
from .discovery import EngineInstall, Project

# Sizing hundreds of projects one at a time -- each an os.walk over a
# directory tree that can hold tens of thousands of small build-cache files
# -- is the single slowest part of a scan. Both the CLI and GUI size
# projects across this many threads in parallel; shared here so they can't
# quietly drift to different numbers.
SCAN_WORKERS = 8


@dataclass(frozen=True)
class TargetSize:
    target: policy_mod.Target | policy_mod.EngineTarget
    path: Path
    bytes: int
    identity: tuple[int, int] | None = None


@dataclass
class ProjectReport:
    project: Project
    policy: policy_mod.Policy
    freshness: freshness_mod.Freshness
    sizes: list[TargetSize] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    error: str | None = None
    base_policy: policy_mod.Policy = policy_mod.DEFAULT_POLICY

    @property
    def reclaimable_bytes(self) -> int:
        return sum(s.bytes for s in self.sizes)

    @property
    def age_days(self) -> float | None:
        return self.freshness.age_days

    @property
    def age_eligible(self) -> bool:
        age = self.age_days
        return age is not None and age >= self.policy.min_age_days


@dataclass
class EngineReport:
    engine: EngineInstall
    sizes: list[TargetSize] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)

    @property
    def reclaimable_bytes(self) -> int:
        return sum(s.bytes for s in self.sizes)

    @property
    def locked_bytes(self) -> int:
        """Space that exists but is not safe to reclaim on this engine kind."""
        total = 0
        for path, _ in self.skipped:
            try:
                policy_mod._assert_deletable(self.engine.root, path)
            except (OSError, ValueError):
                continue
            total += directory_size(path)
        return total


def total_reclaimable(reports) -> int:
    """Descriptors sharing one project folder also share its cache directories."""
    sizes = {size.path: size.bytes for report in reports for size in report.sizes}
    return sum(sizes.values())


def scan_engine(
    engine: EngineInstall, enabled_keys=None
) -> EngineReport:
    resolution = policy_mod.resolve_engine_targets(
        engine.root, engine.installed_build, enabled_keys
    )
    sizes = _measure_targets(resolution)
    return EngineReport(engine=engine, sizes=sizes, skipped=resolution.skipped)


def directory_size(path: Path) -> int:
    """Logical file bytes, counting each inode once and never traversing links."""
    total = 0
    seen: set[tuple[int, int]] = set()
    pending = [path]
    while pending:
        directory = pending.pop()
        try:
            if policy_mod.is_link_like(directory.lstat()):
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if policy_mod.is_link_like(st):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        if st.st_nlink > 1:
                            key = (st.st_dev, st.st_ino)
                            if key in seen:
                                continue
                            seen.add(key)
                        total += st.st_size
        except OSError:
            continue
    return total


def _measure_targets(resolution: policy_mod.Resolution) -> list[TargetSize]:
    sizes = []
    for target, path in resolution.targets:
        try:
            st = path.lstat()
        except OSError as exc:
            resolution.skipped.append((path, str(exc)))
            continue
        sizes.append(TargetSize(target, path, directory_size(path), (st.st_dev, st.st_ino)))
    return sorted(sizes, key=lambda size: size.bytes, reverse=True)


def free_bytes(path: Path) -> int:
    """Free space on the volume holding `path`."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def scan_project(
    project: Project, base_policy: policy_mod.Policy = policy_mod.DEFAULT_POLICY
) -> ProjectReport:
    """Everything the reporter and the cleaner both need, computed once."""
    try:
        policy = policy_mod.load_policy(project.root, base_policy)
    except ValueError as exc:
        policy = base_policy
        fresh = freshness_mod.Freshness(None, None)
        return ProjectReport(project, policy, fresh, error=str(exc))

    try:
        fresh = freshness_mod.measure(project.root)
        resolution = policy_mod.resolve_targets(
            project.root, policy, project.is_cpp, fresh.age_days
        )
    except OSError as exc:
        return ProjectReport(project, policy, freshness_mod.Freshness(None, None), error=str(exc))

    sizes = _measure_targets(resolution)
    return ProjectReport(
        project, policy, fresh, sizes=sizes, skipped=resolution.skipped, base_policy=base_policy
    )


def human(num_bytes: int) -> str:
    magnitude = abs(num_bytes)
    divisor = 1
    for unit in ("B", "K", "M", "G", "T"):
        if magnitude < divisor * 1024 or unit == "T":
            break
        divisor *= 1024
    scale = 1 if unit in ("B", "K") else 10
    value, remainder = divmod(magnitude * scale, divisor)
    # Round ties to even, as in the original numeric format.
    if remainder * 2 > divisor or (remainder * 2 == divisor and value % 2):
        value += 1
    sign = "-" if num_bytes < 0 else ""
    if scale == 1:
        return f"{sign}{value:,}{unit}"
    return f"{sign}{value // 10:,}.{value % 10}{unit}"
