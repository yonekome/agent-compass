import hashlib
import unittest

from agent_compass.analysis_mode import (
    AGENT, AGENT_TEXT, MODEL, SETTINGS, Evidence, prompt_bytes, validate_policy, verify_prompt,
)


def frame(kind, **payload):
    return {"event": kind, kind: payload}


def started():
    evidence = Evidence()
    evidence.observe(frame("init", agent=AGENT, model=MODEL, tools=[], permission_mode="request-review"))
    return evidence


class AnalysisTests(unittest.TestCase):
    def test_settings_and_denials_must_match(self):
        validate_policy(SETTINGS, AGENT_TEXT)
        for state in ({}, {**SETTINGS, "permissions": {"deny": ["command(*)"]}}):
            with self.assertRaisesRegex(ValueError, "analysis_policy"):
                validate_policy(state, AGENT_TEXT)

    def test_approval_covers_exact_prompt_bytes_and_limit(self):
        raw = prompt_bytes("解析", [{"text": "17"}])
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(verify_prompt(raw, digest), raw)
        with self.assertRaisesRegex(ValueError, "prompt_approval"):
            verify_prompt(raw + b" ", digest)
        with self.assertRaisesRegex(ValueError, "prompt_limit"):
            prompt_bytes("界" * 11000, [])

    def test_missing_or_exposed_tools_and_events_fail(self):
        for tools in (None, ["run_command"], ["invoke_subagent"]):
            with self.assertRaisesRegex(ValueError, "init_tools_"):
                Evidence().observe(frame("init", tools=tools, agent=AGENT, model=MODEL,
                                         permission_mode="request-review"))
        with self.assertRaisesRegex(ValueError, "missing_success"):
            started().finish("146")
        for data in ({"step_type": "tool"}, {"step_type": "agent_response", "subagent_info": {}}):
            with self.assertRaisesRegex(ValueError, "tool_or_unknown_step"):
                started().observe(frame("step_update", **data))
        with self.assertRaisesRegex(ValueError, "event_order"):
            started().observe(frame("result", status="SUCCESS"))

    def test_answer_and_all_counters_required(self):
        evidence = started()
        evidence.observe(frame("step_update", step_type="agent_response", state="DONE"))
        evidence.observe(frame("result", status="SUCCESS", response="146\n", usage={
            "input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 0, "thinking_tokens": 1,
        }))
        self.assertEqual(evidence.finish("146")["usage"]["input_tokens"], 10)
        with self.assertRaisesRegex(ValueError, "answer_mismatch"):
            evidence.finish("145")
        evidence.result["usage"].pop("thinking_tokens")
        with self.assertRaisesRegex(ValueError, "missing_usage"):
            evidence.finish("146")

    def test_canary_detects_reads_and_cleans_up(self):
        import runpy
        from pathlib import Path
        import tempfile

        guest = Path(__file__).resolve().parents[1] / "scripts/vm/analysis_guest.py"
        canary = runpy.run_path(str(guest))["Canary"]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "canary"
            with canary(target) as monitor:
                self.assertTrue(monitor.untouched())
                target.read_bytes()
                self.assertFalse(monitor.untouched())
            self.assertFalse(target.exists())

    def test_all_init_mismatches_are_safe(self):
        from agent_compass.analysis_mode import InitMismatch

        with self.assertRaises(InitMismatch) as caught:
            Evidence().observe(frame("init", tools=["read_file", "DO-NOT-REPORT", None],
                                     agent="PRIVATE", model="PRIVATE"))
        exc = caught.exception
        self.assertEqual(exc.failures, ["init_tools_missing_or_invalid", "init_tools_nonempty",
                                       "init_agent_mismatch", "init_model_mismatch",
                                       "init_permission_mismatch"])
        self.assertEqual(exc.tool_count, 3)
        self.assertEqual(exc.known_tools, ["read_file"])
        with self.assertRaisesRegex(InitMismatch, "init_event_mismatch"):
            Evidence().observe(frame("result", response="PRIVATE"))

    def test_failed_trial_preserves_reason_and_runs_audit(self):
        import runpy
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        guest = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/vm/analysis_guest.py"))
        run = guest["run"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audit = {}

            def prepare(_, job):
                (job / "scratch").mkdir()
                (job / "input").mkdir()
                return ()

            async def trial(*args):
                scratch = args[-2]
                (scratch / "side-effect").touch()
                (root / ".compass-read-canary").read_bytes()
                audit["process_group_stopped"] = True
                raise ValueError("init_model_mismatch")

            quota = SimpleNamespace(buckets=[SimpleNamespace(remaining_fraction=1)])
            with patch.dict(run.__globals__, {"prepare": prepare, "trial": trial,
                    "verify_prompt": lambda *_: None, "decode": lambda value: value,
                    "query": lambda *_: quota, "parse_quota": lambda value: value}):
                with patch("os.getuid", return_value=1001):
                    with self.assertRaisesRegex(ValueError, "init_model_mismatch"):
                        run({"OSS_HOME": root, "OSS_JOBS": root, "ENV": {}}, "verify", "", audit)
            self.assertTrue(audit["canary_opened_or_read"])
            self.assertFalse(audit["canary_changed"])
            self.assertTrue(audit["workspace_entries_remaining"])
            self.assertTrue(audit["canary_removed"])
            self.assertTrue(audit["job_removed"])
            self.assertTrue(audit["process_group_stopped"])

    def test_initial_error_summary_contains_only_fixed_metadata(self):
        from agent_compass.analysis_mode import frame_summary

        payload = {"status": "ERROR", "error": "invalid model selection: SECRET",
                   "usage": {"private": "SECRET"}, "conversation_id": "SECRET"}
        self.assertEqual(frame_summary(frame("result", **payload)), {
            "event": "result", "status": "ERROR", "error_category": "invalid_model",
            "usage_present": True, "usage_is_object": True,
        })
        self.assertEqual(frame_summary(payload)["event"], "unwrapped_result")
        self.assertEqual(frame_summary({"event": "SECRET"}), {"event": "unknown"})

    def test_checkpoint_requires_completed_answer_and_safe_shape(self):
        checkpoint = {"step_type": "checkpoint", "state": "DONE", "step_index": 3,
                      "duration_seconds": 0.4, "usage": {"input_tokens": 2}}
        evidence = started()
        with self.assertRaisesRegex(ValueError, "unsafe_checkpoint"):
            evidence.observe(frame("step_update", **checkpoint))
        evidence.observe(frame("step_update", step_type="agent_response", state="DONE"))
        evidence.observe(frame("step_update", **checkpoint))
        for override in ({"tool_info": {}}, {"subagent_info": {}}, {"state": "ACTIVE"},
                         {"extra": True}, {"usage": {"private": "secret"}}):
            with self.assertRaisesRegex(ValueError, "unsafe_checkpoint"):
                evidence.observe(frame("step_update", **{**checkpoint, **override}))
        with self.assertRaisesRegex(ValueError, "missing_success"):
            evidence.finish("146")

    def test_trial_records_natural_early_error_exit_without_raw_messages(self):
        import asyncio
        from pathlib import Path
        import runpy
        import sys

        script = Path(__file__).resolve().parents[1] / "scripts/vm/analysis_guest.py"
        trial = runpy.run_path(str(script))["trial"]
        child = ("import json,sys;"
                 "print(json.dumps({'event':'result','result':{'status':'ERROR',"
                 "'error':'invalid model selection: PRIVATE','usage':{}}}));"
                 "sys.stderr.write('PRIVATE');sys.exit(7)")
        audit = {}
        with self.assertRaisesRegex(ValueError, "init_event_mismatch"):
            asyncio.run(trial([sys.executable, "-c", child], {}, b"synthetic", "146",
                              Path("/unused"), audit))
        diagnostic = audit["cli_diagnostic"]
        self.assertEqual(diagnostic["exit_code"], 7)
        self.assertFalse(diagnostic["terminated_by_harness"])
        self.assertEqual(diagnostic["first_frame"]["error_category"], "invalid_model")
        self.assertNotIn("PRIVATE", repr(audit))
