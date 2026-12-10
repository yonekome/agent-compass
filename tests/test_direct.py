import asyncio
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from agent_compass.direct import project_lock, run_edit
from agent_compass.providers.common import Failure, ProviderError
from agent_compass.telemetry import Store, new_id


class DirectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.root.mkdir()
        self.git("init", "-q")
        (self.root / "app.py").write_text("print(1)\n")
        self.git("add", "app.py")
        self.git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
                 "commit", "-qm", "fixture")
        self.store = Store(Path(temporary.name) / "metrics.sqlite")
        self.addCleanup(self.store.close)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def test_edit_returns_counts_without_persisting_source_or_report(self):
        async def mock(root, prompt):
            self.assertEqual(root, self.root)
            self.assertIn("synthetic input", prompt)
            (root / "app.py").write_text("print(2)\n")
            (root / "note").write_text("fixture")
            return SimpleNamespace(response='{"summary":"changed","tests":"not run","unresolved":""}', delta=None)

        report = asyncio.run(run_edit(self.root, "synthetic input", self.store, editor=mock))
        self.assertTrue(report["success"])
        self.assertEqual(report["changes"][0], {"path": "app.py", "added": 1, "removed": 1})
        self.assertEqual(report["changes"][1]["bytes"], 7)
        self.assertEqual(report["tests"]["source"], "antigravity_self_report")
        self.assertEqual((self.root / "app.py").read_text(), "print(2)\n")
        rows = self.store.read(report["work_id"])
        for private in ("app.py", "synthetic input", "not run", "print(2)"):
            self.assertNotIn(private, str(rows))

    def test_dirty_and_concurrent_jobs_never_launch(self):
        async def forbidden(*args):
            self.fail("editor launched")
        with project_lock(self.root):
            with self.assertRaisesRegex(ValueError, "実行中"):
                asyncio.run(run_edit(self.root, "fixture", self.store, editor=forbidden))
        (self.root / "app.py").write_text("dirty\n")
        with self.assertRaisesRegex(ValueError, "未コミット"):
            asyncio.run(run_edit(self.root, "fixture", self.store, editor=forbidden))
        self.assertEqual((self.root / "app.py").read_text(), "dirty\n")

    def test_partial_changes_survive_failure_without_retry(self):
        calls = []

        async def mock(root, _):
            calls.append(root)
            (root / "app.py").write_text("partial\n")
            raise ProviderError(Failure.TIMEOUT)

        report = asyncio.run(run_edit(self.root, "fixture", self.store, editor=mock))
        self.assertFalse(report["success"])
        self.assertEqual(report["failure"], "timeout")
        self.assertEqual(report["changes"][0]["path"], "app.py")
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.root / "app.py").read_text(), "partial\n")

    def test_empty_response_and_unclassified_error_are_recorded(self):
        async def empty(*_):
            return SimpleNamespace(response="  ", delta=None)

        report = asyncio.run(run_edit(self.root, "fixture", self.store, editor=empty))
        self.assertFalse(report["success"])
        self.assertEqual(report["failure"], "empty_response")
        self.assertEqual(self.store.read(report["work_id"])[0]["metrics"]["failure"], "empty_response")

        async def unexpected(*_):
            raise RuntimeError("PRIVATE_ERROR")

        run = new_id()
        with self.assertRaises(RuntimeError):
            asyncio.run(run_edit(self.root, "fixture", self.store, editor=unexpected, run=run))
        row, = self.store.read(run)
        self.assertEqual(row["metrics"]["failure"], "unknown")
        self.assertNotIn("PRIVATE_ERROR", str(row))

    def test_official_launch_is_sandboxed_and_checks_quota(self):
        import json
        from unittest.mock import AsyncMock, patch
        from agent_compass.direct import official_edit

        turn = AsyncMock(return_value="result")
        with (
            patch("agent_compass.direct.shutil.which", return_value="/usr/bin/agy"),
            patch("agent_compass.direct.os.geteuid", return_value=1000),
            patch("agent_compass.direct.FixtureFactory.check_quota", new_callable=AsyncMock) as quota,
            patch("agent_compass.direct.AntigravitySingleShot") as single,
        ):
            single.return_value.turn = turn
            self.assertEqual(asyncio.run(official_edit(self.root, "fixture")), "result")
        quota.assert_awaited_once()
        args = single.call_args.args[0]
        self.assertIn("--sandbox", args)
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertEqual(single.call_args.kwargs["cwd"], self.root)
        settings = json.loads(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--settings=")))
        self.assertFalse(settings["useG1Credits"])
        self.assertIn("command(*)", settings["permissions"]["deny"])
        turn.assert_awaited_once_with("fixture")

    def test_summary_accepts_fenced_json_and_plain_text_without_inventing_tests(self):
        from agent_compass.direct import summary

        self.assertEqual(summary('```json\n{"summary":"changed","tests":"not run"}\n```')["summary"],
                         "changed")
        self.assertEqual(summary("Changed one line.\nSecond line."), {
            "summary": "Changed one line.", "tests": None, "unresolved": None,
        })
        self.assertIsNone(summary('{"tests":"passed"}')["summary"])

    def dirty_fixture(self):
        for name in ("second.py", "staged.py", "unstaged.py"):
            (self.root / name).write_text("base\n")
        self.git("add", "--", "second.py", "staged.py", "unstaged.py")
        self.git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
                 "commit", "-qm", "scoped fixture")
        (self.root / "staged.py").write_text("staged original\n")
        self.git("add", "--", "staged.py")
        (self.root / "staged.py").write_text("worktree original\n")
        (self.root / "unstaged.py").write_text("unstaged original\n")
        (self.root / "untracked.txt").write_text("untracked original\n")

    def test_dirty_mode_keeps_staged_unstaged_untracked_and_supports_second_edit(self):
        self.dirty_fixture()

        async def run_two():
            ids = []
            for name in ("app.py", "second.py"):
                async def mock(root, prompt):
                    self.assertIn(f'["{name}"]', prompt)
                    (root / name).write_text("delegated innocent change\n")
                    return SimpleNamespace(response="changed", delta=None)

                report = await run_edit(self.root, "edit", self.store, editor=mock,
                                        allow_dirty=True, edit_files=[name])
                self.assertTrue(report["success"])
                self.assertFalse(report["index_changed"])
                self.assertFalse(report["scope_violation"])
                self.assertEqual([row["path"] for row in report["changes"]], [name])
                metrics = self.store.read(report["work_id"])[0]["metrics"]
                self.assertEqual(metrics["preflight"]["preexisting_paths"], 3 + len(ids))
                self.assertNotIn("original", str(metrics))
                self.assertNotIn("staged.py", str(metrics))
                ids.append(report["work_id"])
            self.assertEqual(len(set(ids)), 2)

        asyncio.run(run_two())
        for name, text in (("staged.py", "worktree original\n"), ("unstaged.py", "unstaged original\n"),
                           ("untracked.txt", "untracked original\n")):
            self.assertEqual((self.root / name).read_text(), text)
        staged = subprocess.check_output(["git", "show", ":staged.py"], cwd=self.root, text=True)
        self.assertEqual(staged, "staged original\n")

    def test_dirty_scope_rejects_overlap_untracked_and_nonregular_before_invocation(self):
        self.dirty_fixture()

        async def forbidden(*args):
            self.fail("editor launched")

        for paths, reason in ((["staged.py"], "重複"), (["unstaged.py"], "重複"),
                              (["untracked.txt"], "追跡済み"), (["../app.py"], "追跡済み"),
                              ([], "指定")):
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, reason):
                asyncio.run(run_edit(self.root, "edit", self.store, editor=forbidden,
                                     allow_dirty=True, edit_files=paths))
        (self.root / "linked").hardlink_to(self.root / "app.py")
        with self.assertRaisesRegex(ValueError, "通常ファイル"):
            asyncio.run(run_edit(self.root, "edit", self.store, editor=forbidden,
                                 allow_dirty=True, edit_files=["app.py"]))

    def test_dirty_mode_reports_only_new_damage_even_on_timeout(self):
        self.dirty_fixture()

        async def mock(root, _):
            (root / "app.py").write_text("partial\n")
            (root / "unstaged.py").write_text("different content, same Git status\n")
            (root / "untracked.txt").unlink()
            (root / "second.py").write_text("outside scope\n")
            raise ProviderError(Failure.TIMEOUT)

        report = asyncio.run(run_edit(self.root, "edit", self.store, editor=mock,
                                      allow_dirty=True, edit_files=["app.py"]))
        self.assertFalse(report["success"])
        self.assertEqual(report["failure"], "timeout")
        self.assertTrue(report["scope_violation"])
        rows = {row["path"]: row for row in report["changes"]}
        self.assertNotIn("staged.py", rows)
        self.assertEqual(rows["second.py"]["violation"], "outside_edit_scope")
        self.assertEqual(rows["unstaged.py"]["violation"], "existing_change_modified")
        self.assertEqual(rows["untracked.txt"]["violation"], "existing_change_modified")
        self.assertIsNone(rows["unstaged.py"]["added"])
        self.assertFalse((self.root / "untracked.txt").exists())

    def test_dirty_mode_marks_scope_and_staging_changes_failed(self):
        self.dirty_fixture()

        async def outside(root, _):
            (root / "second.py").write_text("outside scope\n")
            return SimpleNamespace(response="changed", delta=None)

        report = asyncio.run(run_edit(self.root, "edit", self.store, editor=outside,
                                      allow_dirty=True, edit_files=["app.py"]))
        self.assertEqual(report["failure"], "scope_violation")
        self.assertFalse(report["success"])

        async def stage(root, _):
            (root / "app.py").write_text("approved path but forbidden staging\n")
            self.git("add", "--", "app.py")
            return SimpleNamespace(response="changed", delta=None)

        report = asyncio.run(run_edit(self.root, "edit", self.store, editor=stage,
                                      allow_dirty=True, edit_files=["app.py"]))
        self.assertEqual(report["failure"], "index_changed")
        self.assertTrue(report["index_changed"])
        self.assertFalse(report["success"])

    def test_dirty_mode_reports_replacement_by_symlink(self):
        self.dirty_fixture()

        async def replace(root, _):
            (root / "app.py").unlink()
            (root / "app.py").symlink_to("untracked.txt")
            return SimpleNamespace(response="changed", delta=None)

        report = asyncio.run(run_edit(self.root, "edit", self.store, editor=replace,
                                      allow_dirty=True, edit_files=["app.py"]))
        self.assertFalse(report["success"])
        self.assertEqual(report["failure"], "scope_violation")
        self.assertEqual(report["changes"][0]["violation"], "edit_type_or_mode_changed")
        self.assertEqual((self.root / "untracked.txt").read_text(), "untracked original\n")
