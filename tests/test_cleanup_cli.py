"""Offline exercises of the CLI, including its persistent side effects."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from custodian import cli, discovery, safedelete, share, stats


class CleanupCLI(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.sandbox = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.home = self.sandbox / "home"
        self.home.mkdir()
        self.project = self.sandbox / "Jeux été" / "Game With Spaces"
        self.project.mkdir(parents=True)
        (self.project / "Actual Name.uproject").write_text("{}", encoding="utf-8")
        self.target = self.project / "Intermediate"
        self.target.mkdir()
        (self.target / "file").write_bytes(b"cache")
        self.payload = self.project / "Saved" / "SaveGames" / "slot"
        self.payload.parent.mkdir(parents=True)
        self.payload.write_bytes(b"player progress")
        stack.enter_context(patch.dict(os.environ, {
            "CUSTODIAN_PROJECT_SCAN_ROOT": str(self.sandbox),
            "CUSTODIAN_ENGINE_SCAN_ROOT": str(self.sandbox),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home),
            "XDG_DATA_HOME": str(self.home),
        }))
        stack.enter_context(patch.object(discovery, "_index_search", return_value=None))
        self.processes = stack.enter_context(patch.object(safedelete, "_editor_processes",
                                                          return_value=[]))
        self.share = stack.enter_context(patch.object(share, "report_anonymously"))
        self.clean = ["clean", "--only", "Jeux été", "--ignore-pressure", "--permanent"]

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = cli.main(["-q", *args])
        return status, output.getvalue()

    def snapshot(self):
        entries = [self.sandbox, *self.sandbox.rglob("*")]
        return {
            p.relative_to(self.sandbox): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in entries
        }

    def test_preview_including_permanent_and_report_flags_is_read_only(self):
        before = self.snapshot()
        status, output = self.invoke(*self.clean, "--report-savings")
        self.assertEqual(status, 0)
        self.assertIn("Dry run. 5B would be reclaimed", output)
        self.assertEqual(self.snapshot(), before)
        self.share.assert_not_called()

    def test_apply_removes_only_selected_target_and_records_bytes_once(self):
        for name in ("Other", "Saved/StagedBuilds/Windows/Decoy"):
            root = self.sandbox / name
            (root / "Intermediate").mkdir(parents=True)
            (root / "Other.uproject").write_text("{}")
            (root / "Intermediate" / "x").write_bytes(b"x")
        status, output = self.invoke(*self.clean, "--apply", "--report-savings")
        self.assertEqual(status, 0)
        self.assertIn("Permanently deleted 5B", output)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.payload.read_bytes(), b"player progress")
        self.assertTrue((self.sandbox / "Other/Intermediate/x").exists())
        self.assertEqual(stats.load_total_reclaimed(), 5)
        self.share.assert_called_once_with(5, 1)
        self.assertEqual(self.invoke(*self.clean, "--apply")[0], 0)
        self.assertEqual(stats.load_total_reclaimed(), 5)

    def test_failure_after_scan_reports_partial_success_and_nonzero(self):
        cache = self.project / "DerivedDataCache"
        cache.mkdir()
        (cache / "blob").write_bytes(b"second")
        remove = safedelete.delete_permanently

        def remove_except_locked(path, parent_fd):
            if path == self.target:
                raise PermissionError("locked by another user")
            remove(path, parent_fd)

        with patch.object(safedelete, "delete_permanently", side_effect=remove_except_locked):
            status, output = self.invoke(*self.clean, "--apply")
        self.assertEqual(status, 1)
        self.assertIn("FAILED: locked by another user", output)
        self.assertTrue(self.target.exists())
        self.assertFalse(cache.exists())
        self.assertEqual(stats.load_total_reclaimed(), 6)

    def test_project_policy_and_project_volume_control_pressure(self):
        (self.project / ".ueclean.json").write_text('{"min_free_gb": 1}')
        with patch.object(cli, "free_bytes", return_value=2 * cli.GB) as free:
            status, output = self.invoke("clean", "--only", "Actual", "--min-free-gb", "9")
        self.assertEqual(status, 0)
        free.assert_called_once_with(self.project)
        self.assertIn("enough free space", output)
        self.assertNotIn("Intermediate", output)

    def test_unreadable_process_list_or_editor_lock_keeps_cache(self):
        self.processes.side_effect = PermissionError("process list denied")
        status, output = self.invoke(*self.clean, "--apply")
        self.assertEqual(status, 0)
        self.assertIn("SKIP", output)
        self.processes.side_effect = None
        lock = self.project / "Saved/Editor.lock"
        lock.touch()
        self.assertIn("SKIP", self.invoke(*self.clean, "--apply")[1])
        self.assertTrue(self.target.exists())
        self.assertFalse(stats.stats_path().exists())

    def test_relative_project_argument_with_different_descriptor_name_blocks(self):
        self.processes.return_value = ['UnrealEditor "Actual Name.uproject"']
        self.assertIn("SKIP", self.invoke(*self.clean, "--apply")[1])
        self.assertTrue(self.target.exists())

    def test_report_and_clean_reject_invalid_policy_without_touching_project(self):
        for data in (["enabled"], {"enabled": "false"}, {"targets": None},
                     {"min_free_gb": -1}, {"targets": [{"invalid": True}]}):
            (self.project / ".ueclean.json").write_text(json.dumps(data))
            for args in (["report"], [*self.clean, "--apply"]):
                with self.subTest(data=data, args=args):
                    status, output = self.invoke(*args)
                    self.assertEqual(status, 1)
                    self.assertIn("ERROR", output)
                    self.assertTrue(self.target.exists())

    def test_report_only_scopes_engine_detail_and_total(self):
        engine = self.sandbox / "Other Engine/Engine"
        (engine / "Build/BatchFiles").mkdir(parents=True)
        (engine / "Build/Build.version").write_text('{"MajorVersion": 5}')
        (engine / "DerivedDataCache").mkdir()
        (engine / "DerivedDataCache/blob").write_bytes(b"abcd")
        for needle, expected, excluded in (("Actual", "5B", "Other Engine"),
                                            ("Other Engine", "4B", "Actual Name")):
            with self.subTest(needle=needle):
                status, output = self.invoke("report", "--only", needle, "--detail")
                self.assertEqual(status, 0)
                self.assertIn("TOTAL RECLAIMABLE: " + expected, output)
                self.assertNotIn(excluded, output)

    def test_two_descriptors_share_one_cache_in_report_preview_and_apply(self):
        (self.project / "Second.uproject").write_text("{}")
        self.assertIn("TOTAL RECLAIMABLE: 5B", self.invoke("report")[1])
        self.assertIn("Dry run. 5B would be reclaimed", self.invoke(*self.clean)[1])
        status, output = self.invoke(*self.clean, "--apply")
        self.assertEqual(status, 0)
        self.assertIn("Permanently deleted 5B", output)
        self.assertEqual(stats.load_total_reclaimed(), 5)

    def test_new_opt_out_after_scan_blocks_apply(self):
        def opt_out():
            (self.project / ".ueclean.json").write_text('{"enabled": false}')
            return []
        self.processes.side_effect = opt_out
        status, output = self.invoke(*self.clean, "--apply")
        self.assertEqual(status, 1)
        self.assertIn("project policy changed", output)
        self.assertTrue(self.target.exists())

    def test_separate_apply_runs_retain_separate_logs(self):
        for size in (5, 6):
            self.target.mkdir(exist_ok=True)
            (self.target / "file").write_bytes(b"x" * size)
            self.assertEqual(self.invoke(*self.clean, "--apply")[0], 0)
        logs = list(self.home.rglob("clean-*.log"))
        self.assertEqual(len(logs), 2)
        self.assertEqual(sum("Permanently deleted 5B" in p.read_text() for p in logs), 1)

    def test_invalid_cli_arguments_are_usage_errors(self):
        for args in (["clean", "--only", ""], ["clean", "--min-free-gb", "nan"],
                     ["clean", "--min-age-days", "-1"], ["roots", "--all", "--set", "."]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                self.invoke(*args)
            self.assertEqual(exc.exception.code, 2)
