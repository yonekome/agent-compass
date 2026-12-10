from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_compass.agent_mode import (
    Decision, Job, JobMetrics, MockReport, TestResult, record_review, run_job, validate_review,
)
from agent_compass.measurement import Evidence, Reading
from agent_compass.telemetry import Store, new_id


class AgentModeTests(unittest.TestCase):
    def setUp(self):
        self.job = Job("Fix the synthetic increment", (
            ("main.py", b"def step(n):\n    return n\n"),
            ("test.txt", b"step(1) should equal 2\n"),
        ), ("main.py",), new_id())
        self.approval = self.job.approval_hash()
        self.workspace = None

    def mock(self, workspace, purpose):
        self.workspace = workspace
        self.assertEqual(purpose, self.job.purpose)
        self.assertEqual((workspace.parent / "baseline" / "main.py").stat().st_mode & 0o777, 0o400)
        (workspace / "main.py").write_text("def step(n):\n    return n + 1\n")
        return MockReport("Correct the increment", "Worker claims tests passed")

    def test_roundtrip_with_separate_evidence_and_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "metrics.sqlite")
            self.addCleanup(store.close)
            metrics = JobMetrics(store, new_id(), new_id())
            metrics.record("routing", Reading(0.1, Evidence.ESTIMATED))
            packet = run_job(self.job, self.approval, self.mock, metrics=metrics,
                             test=lambda root: TestResult(
                                 "return n + 1" in (root / "main.py").read_text(), "Python text check"))
            self.assertFalse(self.workspace.parent.exists())
            self.assertEqual(packet.worker.tests, "Worker claims tests passed")
            self.assertTrue(packet.controller_test.passed)
            self.assertIn("+    return n + 1", packet.changes[0].diff)
            self.assertNotEqual(packet.changes[0].before_sha256, packet.changes[0].after_sha256)
            approved = record_review(packet, Decision.APPROVE, metrics=metrics)
            validate_review(approved, packet, self.job)
            rejected = record_review(packet, Decision.REJECT)
            with self.assertRaises(ValueError):
                validate_review(rejected, packet, self.job)
            rows = store.read(metrics.run, work=metrics.work)
            self.assertEqual([row["kind"] for row in rows], [
                "synthetic_agent_routing", "synthetic_agent_preparation",
                "synthetic_agent_execution", "synthetic_agent_review",
            ])
            self.assertEqual(rows[0]["metrics"]["elapsed_seconds"]["evidence"], "estimated")
            self.assertEqual(rows[2]["metrics"]["worker_tokens"]["evidence"], "unavailable")
            self.assertNotIn("Worker claims", repr(rows))
            self.assertNotIn("return n", repr(rows))

    def test_approval_binds_instruction_material_and_edit_scope(self):
        for job in (replace(self.job, purpose="Changed"),
                    replace(self.job, files=(("main.py", b"x"), ("test.txt", b"")),),
                    replace(self.job, editable=("test.txt",))):
            with self.subTest(job=job), self.assertRaisesRegex(ValueError, "approval mismatch"):
                run_job(job, self.approval, self.mock)
        with self.assertRaises(ValueError):
            replace(self.job, files=(("../main.py", b"x"),)).approval_hash()
        self.assertIsNone(self.workspace)

    def test_refuses_scope_links_and_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory) / "outside"
            outside.write_bytes(b"outside")
            def add_file(root):
                extra = root / "extra"
                extra.touch(mode=0o600)
                extra.write_text("added")

            for mutate, reason in (
                (lambda root: (root / "test.txt").write_text("changed"), "scope"),
                (add_file, "addition"),
                (lambda root: (root / "main.py").unlink(), "deletion"),
                (lambda root: (root / "extra").symlink_to(outside), "entry"),
                (lambda root: os.link(outside, root / "extra"), "links"),
                (lambda root: (root / "main.py").write_bytes(b"\0"), "without control characters"),
                (lambda root: (root / "main.py").chmod(0o700), "mode"),
            ):
                def worker(root, _):
                    self.workspace = root
                    mutate(root)
                    return MockReport("Attempt")
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    run_job(self.job, self.approval, worker)
                self.assertFalse(self.workspace.parent.exists())
                self.assertEqual(outside.read_bytes(), b"outside")

    def test_abort_cleans_workspace_without_retry(self):
        calls = []

        def fail(root, _):
            calls.append(root)
            raise RuntimeError("mock failed")

        with self.assertRaisesRegex(RuntimeError, "mock failed"):
            run_job(self.job, self.approval, fail)
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0].parent.exists())

    def test_review_rejects_changed_artifact_baseline_and_target(self):
        packet = run_job(self.job, self.approval, self.mock)
        review = record_review(packet, Decision.APPROVE)
        changed = replace(packet, changes=(replace(packet.changes[0], diff="altered"),))
        for artifact, target in (
            (changed, self.job), (replace(packet, worker=MockReport("altered")), self.job),
            (packet, replace(self.job, target_id=new_id())),
            (packet, replace(self.job, files=(("main.py", b"modified"), ("test.txt", b"note")))),
        ):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                validate_review(review, artifact, target)
        self.assertEqual(record_review(packet, Decision.REQUEST_CHANGES).decision, Decision.REQUEST_CHANGES)

    def test_diff_limit_and_failed_controller_test(self):
        with patch("agent_compass.agent_mode.MAX_DIFF", 10):
            with self.assertRaisesRegex(ValueError, "diff size limit"):
                run_job(self.job, self.approval, self.mock)
        packet = run_job(self.job, self.approval, self.mock, test=lambda _: TestResult(False, "test"))
        with self.assertRaisesRegex(ValueError, "controller test failed"):
            record_review(packet, Decision.APPROVE)
