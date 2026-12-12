"""Command line entry point.

    custodian report              inventory every project and what it is holding
    custodian clean               show exactly what would be reclaimed (default: dry run)
    custodian clean --apply       actually reclaim it, to the Trash / Recycle Bin
"""

from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__
from . import policy as policy_mod
from . import runlog
from . import safedelete
from . import settings as settings_mod
from . import share as share_mod
from . import stats as stats_mod
from .discovery import EVERYTHING_DOWNLOAD_URL, find_engine_installs, find_projects, index_available
from .sizing import (
    SCAN_WORKERS,
    EngineReport,
    ProjectReport,
    free_bytes,
    human,
    scan_engine,
    scan_project,
    total_reclaimable,
)

GB = 1024**3


def _scan_all(
    base_policy: policy_mod.Policy, args: argparse.Namespace
) -> tuple[list[ProjectReport], list[EngineReport]]:
    quiet, only = args.quiet, args.only
    engines = find_engine_installs()
    projects = find_projects(engine_installs=engines)

    if only:
        needle = os.path.normcase(only).casefold()

        def matches(label: str, root: Path) -> bool:
            return needle in label.casefold() or needle in os.path.normcase(str(root)).casefold()

        projects = [p for p in projects if matches(p.name, p.root)]
        engines = [e for e in engines if matches(e.label, e.root)]

    if not quiet and not index_available():
        print("No file index available -- falling back to a filesystem walk, which is much slower.")
        if os.name == "nt":
            print(f"Install Everything ({EVERYTHING_DOWNLOAD_URL}) and put es.exe on your PATH.")
        elif sys.platform == "darwin":
            print("Spotlight indexing appears to be off for this volume.")

    if not quiet:
        print(f"Found {len(engines)} engine install(s), {len(projects)} project(s).")
        for engine in engines:
            print(f"  {engine.label:<12} {engine.root}")
        if projects:
            print("Measuring... (directory sizing is the slow part)", flush=True)

    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        reports = list(pool.map(lambda p: scan_project(p, base_policy), projects))
    reports.sort(key=lambda r: r.reclaimable_bytes, reverse=True)
    return reports, [scan_engine(e, _engine_keys(args)) for e in engines]


def _labels(reports: list[ProjectReport]) -> dict[int, str]:
    """Display names, disambiguated by parent directory when they collide.

    Copied and versioned projects share a name constantly ("StressTest" nine
    times over), and a table that cannot tell them apart is worse than useless
    when the next step is deleting things.
    """
    counts: dict[str, int] = {}
    for report in reports:
        counts[report.project.name] = counts.get(report.project.name, 0) + 1

    labels: dict[int, str] = {}
    for report in reports:
        name = report.project.name
        if counts[name] > 1:
            labels[id(report)] = f"{report.project.root.parent.name}/{name}"
        else:
            labels[id(report)] = name
    return labels


def _print_table(reports: list[ProjectReport]) -> None:
    labels = _labels(reports)
    header = f"{'PROJECT':<38} {'RECLAIM':>9}  {'AGE':>7}  {'KIND':<5} {'NOTES'}"
    print()
    print(header)
    print("-" * len(header))

    for report in reports:
        label = labels[id(report)][:38]
        if report.error:
            print(f"{label:<38} {'-':>9}  {'-':>7}  {'':<5} ERROR: {report.error}")
            continue

        age = report.age_days
        age_text = f"{age:,.0f}d" if age is not None else "-"
        kind = "C++" if report.project.is_cpp else "BP"

        notes = []
        if not report.policy.enabled:
            notes.append("opted out (.ueclean.json)")
        elif not report.age_eligible:
            notes.append(f"too recent (<{report.policy.min_age_days}d)")
        if report.freshness.mtimes_look_rewritten:
            notes.append("mtimes look rewritten by a copy; using log dates")
        if report.project.is_cpp and report.policy.keep_binaries_for_cpp:
            notes.append("Binaries kept (C++ rebuild cost)")
        for path, reason in report.skipped:
            notes.append(f"skipped {path.name} ({reason})")

        print(
            f"{label:<38} {human(report.reclaimable_bytes):>9}  "
            f"{age_text:>7}  {kind:<5} {'; '.join(notes)}"
        )


def _print_detail(reports: list[ProjectReport]) -> None:
    for report in reports:
        if not report.sizes:
            continue
        print(f"\n{report.project.root}")
        for size in report.sizes:
            rel = size.path.relative_to(report.project.root)
            print(
                f"    {human(size.bytes):>9}  {rel.as_posix():<32} "
                f"{size.target.rebuild_cost}"
            )


def _engine_keys(args: argparse.Namespace) -> frozenset[str] | None:
    """Opt in to the expensive engine targets.

    Separate flags because the two are not the same risk: Intermediate is
    purely a compile cache and reclaiming it never affects whether the editor
    launches -- only whether the next engine compile is incremental. Binaries
    IS the compiled editor; without it the editor will not launch until the
    engine is rebuilt from source. Bundling both behind one flag would let
    someone reach for "reclaim the compile cache" and get "brick the editor"
    as a side effect.
    """
    keys = set(t.key for t in policy_mod.ENGINE_TARGETS if t.default_on)
    if getattr(args, "engine_intermediate", False):
        keys.add("engine_intermediate")
    if getattr(args, "engine_binaries", False):
        keys.add("engine_binaries")
    return frozenset(keys)


def _print_engines(reports: list[EngineReport]) -> None:
    if not reports:
        return
    print("\nENGINE INSTALLS")
    print("-" * 70)
    for report in reports:
        engine = report.engine
        print(
            f"  {engine.label} ({engine.kind})  {human(report.reclaimable_bytes):>9} "
            f"reclaimable   {engine.root}"
        )
        for size in report.sizes:
            rel = size.path.relative_to(engine.root).as_posix()
            print(f"      {human(size.bytes):>9}  {rel:<32} {size.target.rebuild_cost}")
        for path, reason in report.skipped:
            rel = path.relative_to(engine.root).as_posix()
            print(f"      {'--':>9}  {rel:<32} SKIPPED: {reason}")


def cmd_report(args: argparse.Namespace) -> int:
    reports, engine_reports = _scan_all(policy_mod.DEFAULT_POLICY, args)
    _print_table(reports)
    if args.detail:
        _print_detail(reports)
    _print_engines(engine_reports)

    total = total_reclaimable([*reports, *engine_reports])
    free = free_bytes(Path.home())
    print()
    print(f"TOTAL RECLAIMABLE: {human(total)}")
    print(f"FREE ON THIS VOLUME: {human(free)}")
    print("\nNothing was deleted. `custodian clean` shows what a cleanup would remove.")
    return int(any(r.error for r in reports))


def cmd_roots(args: argparse.Namespace) -> int:
    """View or change which drives/folders discovery is allowed to search.

    Same setting the GUI's "Search Settings..." dialog edits -- one
    settings.json, whichever surface last wrote it wins. CUSTODIAN_PROJECT_
    SCAN_ROOT / CUSTODIAN_ENGINE_SCAN_ROOT (env vars) still override this
    when set; those are a narrower, explicit mechanism and are untouched.
    """
    current = settings_mod.load_settings()

    if args.all:
        settings_mod.save_settings(current.with_all_drives())
        print("Searching all drives (default).")
        return 0

    if args.set is not None:
        if not args.set:
            print("Pass at least one path with --set, or use --all to search everywhere.")
            return 1
        resolved = [str(Path(raw).expanduser().resolve()) for raw in args.set]
        for raw in resolved:
            if not Path(raw).is_dir():
                print(f"Warning: {raw} does not exist or is not a directory (saved anyway --")
                print("  a drive that's temporarily unmounted is still a valid setting).")
        settings_mod.save_settings(current.with_included_roots(resolved))
        print(f"Searching only: {', '.join(resolved)}")
        return 0

    # No flag: just show the current setting.
    if current.scan_all_drives:
        print("Searching all drives (default). Use --set to restrict, e.g.:")
        print("  custodian roots --set D:\\ E:\\Projects")
    else:
        print("Searching only:")
        for root in current.included_roots:
            print(f"  {root}")
        print("\nUse --all to search every drive again.")
    return 0


def _item_name(report: ProjectReport | EngineReport) -> str:
    return report.project.name if isinstance(report, ProjectReport) else report.engine.label


def _item_root(report: ProjectReport | EngineReport) -> Path:
    return report.project.root if isinstance(report, ProjectReport) else report.engine.root


def _is_eligible_to_clean(report: ProjectReport, explicit: bool) -> bool:
    """Whether an automatic `clean --apply` sweep may act on this project.

    Age is a default, not an absolute block: it protects a project someone
    might resume tomorrow from an unattended, whole-machine sweep with
    nobody there to notice. `--only <name>` names one project explicitly --
    the CLI equivalent of picking a row in the GUI and clicking Clean
    Selected -- so it bypasses the age gate the same way that does. The
    opted-out and nothing-to-reclaim checks are absolute either way.
    """
    return (
        report.policy.enabled
        and report.reclaimable_bytes > 0
        and not report.error
        and (report.age_eligible or explicit)
    )


def cmd_clean(args: argparse.Namespace) -> int:
    base = policy_mod.DEFAULT_POLICY
    if args.min_age_days is not None:
        base = base.with_overrides({"min_age_days": args.min_age_days})
    if args.min_free_gb is not None:
        base = base.with_overrides({"min_free_gb": args.min_free_gb})

    reports, engine_reports = _scan_all(base, args)
    errors = [report for report in reports if report.error]
    for report in errors:
        print(f"ERROR: {report.project.root}: {report.error}", file=sys.stderr)

    for report in [*reports, *engine_reports]:
        for path, reason in report.skipped:
            print(f"  SKIP {path}: {reason}")
    eligible_projects = [r for r in reports if _is_eligible_to_clean(r, explicit=bool(args.only))]
    eligible_engines = [r for r in engine_reports if r.reclaimable_bytes > 0]
    eligible: list[ProjectReport | EngineReport] = [*eligible_projects, *eligible_engines]
    if not eligible:
        print("\nNothing is currently eligible for cleanup.")
        return int(bool(errors))

    # Largest first, projects and engines in one pool: the barbell distribution
    # of Unreal caches means a couple of items usually account for most of the
    # reclaimable space, and a source-built engine is routinely the biggest
    # single item on the machine.
    eligible.sort(key=lambda r: r.reclaimable_bytes, reverse=True)
    projected: dict[int, int] = {}

    verb = "Reclaiming" if args.apply else "Would reclaim"
    destination = (
        "PERMANENTLY (no undo)" if args.permanent else "to the Trash / Recycle Bin"
    )

    log = runlog.RunLog() if args.apply else None

    def emit(line: str = "") -> None:
        print(line)
        if log is not None:
            log.write(line)

    emit(f"\n{verb} {destination} from eligible items:\n")

    reclaimed = 0
    failures = 0
    reclaimed_count = 0
    completed: set[Path] = set()
    for report in eligible:
        name = _item_name(report)
        root = _item_root(report)
        threshold = (report.policy.min_free_gb if isinstance(report, ProjectReport)
                     else base.min_free_gb) * GB
        device = None
        if threshold and not args.ignore_pressure:
            try:
                device = root.stat().st_dev
                if device not in projected:
                    projected[device] = free_bytes(root)
            except OSError as exc:
                emit(f"  FAILED {name}: {exc}")
                failures += 1
                continue
            if projected[device] >= threshold:
                emit(f"  SKIP {name}: enough free space on its volume")
                continue
        descriptor = report.project.uproject if isinstance(report, ProjectReport) else None
        if safedelete.editor_is_running(root, project_file=descriptor):
            emit(f"  SKIP {name}: editor activity or lock could not be ruled out")
            continue

        before = reclaimed
        emit(f"  {name}  ({human(report.reclaimable_bytes)})")
        for size in report.sizes:
            if size.path in completed:
                continue
            rel = size.path.relative_to(root).as_posix()
            emit(f"      {human(size.bytes):>9}  {rel}")
            try:
                safedelete.reclaim_target(
                    report, size, dry_run=not args.apply, permanent=args.permanent,
                )
            except OSError as exc:
                emit(f"      FAILED: {exc}")
                failures += 1
                continue
            completed.add(size.path)
            reclaimed += size.bytes
        if reclaimed > before:
            reclaimed_count += 1
        if device is not None:
            projected[device] += reclaimed - before

    emit()
    if args.apply and args.permanent:
        emit(f"Permanently deleted {human(reclaimed)}. Disk space is freed immediately.")
    elif args.apply:
        emit(
            f"Reclaimed {human(reclaimed)} to the Trash / Recycle Bin (recoverable).\n"
            "Note: on the same volume this frees no disk space until the bin is "
            "emptied. Use --permanent to free it immediately."
        )
    else:
        emit(f"Dry run. {human(reclaimed)} would be reclaimed. Re-run with --apply.")

    if failures:
        emit(f"\n{failures} item(s) failed -- see above for the full list.")
    if log is not None:
        log_path = log.close()
        if not args.quiet:
            print(f"\nFull log: {log_path}")

    if args.apply and reclaimed > 0:
        lifetime_total = stats_mod.record_reclaimed(reclaimed)
        if not args.quiet:
            print(f"Lifetime total on this machine: {human(lifetime_total)}.")
        if args.report_savings:
            ok = share_mod.report_anonymously(reclaimed, reclaimed_count)
            if not args.quiet:
                print(
                    "Reported to the public tally -- thanks!"
                    if ok
                    else "Couldn't reach the public tally this time (no worries, nothing lost)."
                )
        elif not args.quiet:
            print("Add --report-savings to also count this anonymously in the public tally.")

    return int(bool(failures or errors))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="custodian", description="Find and reclaim regeneratable Unreal Engine build caches."
    )
    parser.add_argument(
        "--version", action="version",
        version=f"Unreal Custodian {__version__} — made by @ibrews & @nocxr",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="suppress progress output")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_engine_flags(sub: argparse.ArgumentParser) -> None:
        # Two flags, not one: Intermediate is a compile cache and never
        # affects whether the editor launches. Binaries IS the compiled
        # editor -- without it, the editor will not launch until the engine
        # is rebuilt. Bundling them would let "reclaim the cache" silently
        # also mean "brick the editor".
        sub.add_argument(
            "--engine-intermediate",
            action="store_true",
            help="also reclaim Engine/Intermediate on source-built engines (tens of GB; "
                 "editor still opens -- only the next engine compile becomes a full rebuild)",
        )
        sub.add_argument(
            "--engine-binaries",
            action="store_true",
            help="also reclaim Engine/Binaries on source-built engines "
                 "(EDITOR WILL NOT LAUNCH until the engine is rebuilt, hours)",
        )

    report = sub.add_parser("report", help="inventory projects and reclaimable space")
    report.add_argument("--detail", action="store_true", help="break down by directory")
    report.add_argument("--only", help="limit to projects or engines matching this name or path")
    add_engine_flags(report)
    report.set_defaults(func=cmd_report)

    clean = sub.add_parser("clean", help="reclaim space (dry run unless --apply)")
    clean.add_argument("--apply", action="store_true", help="actually delete (to Trash)")
    clean.add_argument("--only", help="limit to projects or engines matching this name or path")
    clean.add_argument(
        "--permanent",
        action="store_true",
        help="delete outright instead of to the Trash (frees space immediately, no undo)",
    )
    clean.add_argument("--min-age-days", type=int, help="override the age threshold")
    clean.add_argument("--min-free-gb", type=float, help="override the free-space threshold")
    clean.add_argument(
        "--ignore-pressure",
        action="store_true",
        help="clean every eligible project or engine regardless of free space",
    )
    clean.add_argument(
        "--report-savings",
        action="store_true",
        help="opt in to anonymously reporting bytes reclaimed to the public "
             "tally at alexcoulombepresents.com/repos/unreal-custodian (off by default)",
    )
    add_engine_flags(clean)
    clean.set_defaults(func=cmd_clean)

    roots = sub.add_parser(
        "roots", help="view or change which drives/folders discovery searches"
    )
    scope = roots.add_mutually_exclusive_group()
    scope.add_argument(
        "--set", nargs="+", metavar="PATH",
        help="search only these paths from now on (persisted)",
    )
    scope.add_argument(
        "--all", action="store_true", help="search every drive again (the default)"
    )
    roots.set_defaults(func=cmd_roots)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "only", None) is not None and not args.only.strip():
        parser.error("--only requires a non-empty name or path")
    try:
        return args.func(args)
    except ValueError as exc:
        parser.error(str(exc))
    except OSError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
