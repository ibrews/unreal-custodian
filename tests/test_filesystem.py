"""Filesystem boundary and sizing regressions, runnable with unittest alone."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote

from custodian import discovery, policy, safedelete, sizing


class FilesystemTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "Projet β"
        self.root.mkdir()
        self.other = self.base / "Other"
        self.other.mkdir()

    def link(self, path, destination):
        try:
            path.symlink_to(destination, target_is_directory=destination.is_dir())
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest("directory symlink privilege unavailable")
            raise

    def test_project_and_engine_refuse_redirected_paths(self):
        for parent in (self.other, self.root / "Content"):
            (parent / "Logs").mkdir(parents=True)
            saved = self.root / "Saved"
            self.link(saved, parent)
            resolution = policy.resolve_targets(self.root, policy.DEFAULT_POLICY, False, 180)
            self.assertNotIn(saved / "Logs", dict(resolution.targets).values())
            self.assertIn(saved / "Logs", dict(resolution.skipped))
            saved.unlink()

        (self.other / "DerivedDataCache").mkdir()
        (self.other / "DerivedDataCache/blob").write_bytes(b"external")
        self.link(self.root / "Engine", self.other)
        report = sizing.scan_engine(discovery.EngineInstall(self.root, "5.8"))
        self.assertEqual(report.reclaimable_bytes, 0)
        self.assertEqual(report.locked_bytes, 0)
        self.assertIn(self.root / "Engine/DerivedDataCache", dict(report.skipped))

    def test_stale_plan_refuses_parent_redirect_and_replaced_leaf(self):
        target = self.root / "Saved/Logs"
        target.mkdir(parents=True)
        (target / "blob").write_bytes(b"original")
        (self.other / "Logs").mkdir()
        keep = self.other / "Logs/keep"
        keep.write_bytes(b"keep")
        project = discovery.Project(self.root / "Example.uproject", "")
        size, = sizing.scan_project(project).sizes
        saved = self.root / "Saved"
        saved.rename(self.root / "Old")
        self.link(saved, self.other)
        for permanent in (True, False):
            with self.assertRaises(safedelete.DeletionRefused):
                safedelete.reclaim(target, False, permanent, root=self.root, identity=size.identity)
        self.assertEqual(keep.read_bytes(), b"keep")

        saved.unlink()
        target.mkdir(parents=True)
        with self.assertRaises(safedelete.DeletionRefused):
            safedelete.reclaim(target, False, True, root=self.root, identity=size.identity)
        self.assertTrue(target.is_dir())

    def test_permission_denied_or_windows_reparse_ancestor_is_reported(self):
        (self.root / "Saved/Logs").mkdir(parents=True)
        original = Path.lstat
        reparse = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        for metadata in (PermissionError("denied"), reparse):
            def probe(path):
                if path == self.root / "Saved":
                    if isinstance(metadata, OSError):
                        raise metadata
                    return metadata
                return original(path)

            with patch.object(Path, "lstat", probe):
                resolution = policy.resolve_targets(self.root, policy.DEFAULT_POLICY, False, 180)
            self.assertFalse(resolution.targets)
            self.assertIn(self.root / "Saved/Logs", dict(resolution.skipped))

    def test_zen_lock_added_after_scan_refuses_apply(self):
        cache = self.root / "DerivedDataCache"
        (cache / "Zen").mkdir(parents=True)
        resolution = policy.resolve_targets(self.root, policy.DEFAULT_POLICY, False, 99)
        self.assertIn(cache, dict(resolution.targets).values())
        marker = cache / "Zen/.lock"
        marker.touch()
        with self.assertRaisesRegex(safedelete.DeletionRefused, "Zen lock"):
            safedelete.reclaim(cache, False, True, root=self.root)
        self.assertTrue(marker.exists())

    def test_platform_directories_and_authored_build_inputs(self):
        for rel in ("Build/Android/release.keystore", "Binaries/Mac/Game",
                    "Saved/Cooked/Windows/Game", "Intermediate/Build/Linux/obj"):
            path = self.root / rel
            path.parent.mkdir(parents=True)
            path.write_bytes(b"x")
        project = discovery.Project(self.root / "Game.uproject", "")
        report = sizing.scan_project(project)
        self.assertEqual({s.target.key: s.bytes for s in report.sizes},
                         {"intermediate": 1, "cooked": 1})
        enabled = policy.DEFAULT_POLICY.with_overrides({"targets": ["binaries", "build"]})
        self.assertEqual(sizing.scan_project(project, enabled).reclaimable_bytes, 2)

    def test_size_counts_regular_files_once_and_skips_links(self):
        (self.other / "large").write_bytes(b"x" * 100)
        (self.root / "empty").touch()
        self.assertEqual(sizing.directory_size(self.root), 0)
        original = self.root / "three"
        original.write_bytes(b"abc")
        os.link(original, self.root / "same")
        self.link(self.root / "external", self.other)
        self.link(self.root / "external file", self.other / "large")
        self.assertEqual(sizing.directory_size(self.root), 3)
        self.assertEqual(sizing.directory_size(self.root / "external"), 0)
        self.assertEqual(sizing.directory_size(self.base / "missing"), 0)

    def test_unreadable_subdirectory_does_not_hide_readable_siblings(self):
        blocked = self.root / "blocked"
        blocked.mkdir()
        (blocked / "blob").write_bytes(b"denied")
        (self.root / "readable").write_bytes(b"ok")
        scan = os.scandir

        def read(path):
            if path == blocked:
                raise PermissionError("denied")
            return scan(path)

        with patch.object(os, "scandir", read):
            self.assertEqual(sizing.directory_size(self.root), 2)

    def test_integer_format_at_unit_and_rounding_boundaries(self):
        tib = 1024 ** 4
        for size, expected in ((0, "0B"), (-1023, "-1,023B"), (1024, "1K"),
                               (1536, "2K"), (2560, "2K"), (1024 ** 2, "1.0M"),
                               (1024 ** 3, "1.0G"), (tib, "1.0T"),
                               ((10**16 + 1) * tib, "10,000,000,000,000,001.0T")):
            with self.subTest(size=size):
                self.assertEqual(sizing.human(size), expected)

    @unittest.skipIf(os.name == "nt", "POSIX trash backend")
    def test_linux_trash_receipt_round_trips_unicode_and_spaces(self):
        target = self.root / "Café % 100"
        target.mkdir()
        xdg = self.base / "xdg"
        with patch.dict(os.environ, XDG_DATA_HOME=str(xdg)):
            safedelete._trash_linux(target)
        receipt = xdg / "Trash/info" / (target.name + ".trashinfo")
        path_line = receipt.read_text().splitlines()[1]
        self.assertIn("%20", path_line)
        self.assertEqual(unquote(path_line[5:]), str(target))
        self.assertTrue((xdg / "Trash/files" / target.name).is_dir())

    @unittest.skipIf(os.name == "nt", "POSIX trash backend")
    def test_failed_trash_move_does_not_leave_metadata_or_retry_forever(self):
        with patch.dict(os.environ, XDG_DATA_HOME=str(self.other)), \
                patch.object(os, "rename", side_effect=PermissionError("no move")):
            with self.assertRaises(PermissionError):
                safedelete._trash_linux(self.root)
            with self.assertRaises(PermissionError):
                safedelete._move_into_trash(self.root, self.other)
        self.assertEqual(list((self.other / "Trash/info").iterdir()), [])
        self.assertFalse((self.other / self.root.name).exists())
        self.assertTrue(self.root.is_dir())

    @unittest.skipIf(os.name == "nt", "macOS Finder backend")
    def test_finder_receives_quoted_path_as_a_single_argument(self):
        target = self.base / 'Artist "A" 雪'
        target.mkdir()
        with patch.object(Path, "home", return_value=self.other), \
                patch.object(os, "rename", side_effect=OSError(errno.EXDEV, "cross-device")), \
                patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            safedelete._trash_macos(target)
        self.assertEqual(run.call_args.args[0], ["osascript", "-", str(target)])
        self.assertNotIn(str(target), run.call_args.kwargs["input"])
        self.assertFalse((self.other / ".Trash" / target.name).exists())

    def test_platform_editor_paths_match_components_and_quoted_names(self):
        from pathlib import PurePosixPath, PureWindowsPath
        cases = [
            (PureWindowsPath(r'D:\JÉUX\A B'), r'"D:/jéux/A B/Game.uproject"', True),
            (PureWindowsPath(r'\\server\share\A'), r'UE "\\server\share\A\Game.uproject"', True),
            (PureWindowsPath(r'D:\Work\Game'), r'D:\Work\GameTwo\Other.uproject', False),
            (PurePosixPath('/Users/Shared/Jeux été'), 'UE "/Users/Shared/Jeux été/Game.uproject"', True),
        ]
        for root, cmd, expected in cases:
            with self.subTest(root=root):
                self.assertEqual(safedelete._editor_matches(cmd, root, None), expected)

    @unittest.skipUnless(os.name == "nt", "requires native Windows junctions")
    def test_windows_junction_is_not_a_cache_directory(self):
        junction = self.root / "Intermediate"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(self.other)],
                       check=True, capture_output=True)
        try:
            resolution = policy.resolve_targets(self.root, policy.DEFAULT_POLICY, False, 180)
            self.assertIn(junction, dict(resolution.skipped))
            self.assertFalse(resolution.targets)
        finally:
            junction.rmdir()

    def test_source_only_target_rechecks_install_marker_on_apply(self):
        build = self.root / "Engine/Build"
        build.mkdir(parents=True)
        (build / "SourceDistribution.txt").touch()
        binaries = self.root / "Engine/Binaries"
        binaries.mkdir()
        (binaries / "UnrealEditor").write_bytes(b"engine")
        engine = discovery.EngineInstall(self.root, "5.8", installed_build=False)
        report = sizing.scan_engine(engine, {"engine_binaries"})
        (build / "InstalledBuild.txt").touch()
        with self.assertRaises(safedelete.DeletionRefused):
            safedelete.reclaim_target(report, report.sizes[0], dry_run=False, permanent=True)
        self.assertTrue(binaries.exists())

    def test_linked_authored_trees_do_not_age_an_unrelated_project(self):
        (self.other / "old").touch()
        self.link(self.root / "Content", self.other)
        logs = self.other / "Logs"
        logs.mkdir()
        (logs / "Game-backup-2024.01.01-01.02.03.log").touch()
        self.link(self.root / "Saved", self.other)
        report = sizing.scan_project(discovery.Project(self.root / "Game.uproject", ""))
        self.assertIsNone(report.age_days)

    def test_windows_recycle_aborted_operation_reports_failure(self):
        def abort(op):
            op._obj.fAnyOperationsAborted = 1
            return 0
        shell = SimpleNamespace(SHFileOperationW=abort)
        with patch.object(safedelete.ctypes, "windll", SimpleNamespace(shell32=shell), create=True):
            with self.assertRaisesRegex(OSError, "aborted"):
                safedelete._trash_windows(self.root)

    @unittest.skipUnless(os.name == "posix" and sys.version_info >= (3, 11),
                         "requires POSIX fd-relative rmtree")
    def test_permanent_cleanup_stays_with_open_parent_after_rename(self):
        cache = self.root / "Saved/Logs"
        cache.mkdir(parents=True)
        moved = self.root / "Before rename"
        original_rmtree = safedelete.shutil.rmtree

        def rename_parent_then_remove(name, *, dir_fd):
            cache.parent.rename(moved)
            cache.mkdir(parents=True)
            (cache / "new log").touch()
            original_rmtree(name, dir_fd=dir_fd)

        with patch.object(safedelete.shutil, "rmtree", side_effect=rename_parent_then_remove):
            safedelete.reclaim(cache, False, True, root=self.root)
        self.assertTrue((cache / "new log").is_file())
        self.assertFalse((moved / "Logs").exists())

    def test_windows_permission_preflight_never_creates_a_probe(self):
        with patch.object(policy.os, "name", "nt"), \
                patch.object(Path, "touch", side_effect=AssertionError("write during scan")):
            self.assertTrue(policy._is_writable(self.root))
