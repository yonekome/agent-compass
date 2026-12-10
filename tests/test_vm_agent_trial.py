import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_compass.providers.common import ProviderError
from agent_compass.vm_agent_trial import AUTH, WORK, trial_approval
from experiments.vm_agent_trial import consume, execute, tool_event, observe
from experiments.vm_guest import parse_request


class TrialTests(unittest.TestCase):
    def test_approved_fixed_entry_only(self):
        data = dict(version=1, scope="synthetic", operation="agent-trial", approval=trial_approval())
        self.assertEqual(parse_request(json.dumps(data).encode()), ("agent-trial", trial_approval(), {}))
        for change in ({"scope": "public-oss"}, {"approval": "x"}, {"prompt": "arbitrary"}):
            with self.assertRaises(ProviderError):
                parse_request(json.dumps({**data, **change}).encode())

    def test_claim_is_persistent_and_exclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            armed = state / "armed"
            armed.write_text(trial_approval())
            armed.chmod(0o644)
            (state / "claims").mkdir()
            # Simulate root ownership when running the test as a regular user.
            lstat = Path.lstat

            def root_owned(path):
                info = lstat(path)
                return SimpleNamespace(st_uid=0, st_mode=info.st_mode)

            with patch.object(Path, "lstat", root_owned):
                consume(state, trial_approval())
                with self.assertRaises(FileExistsError):
                    consume(state, trial_approval())
            self.assertEqual((state / "claims" / "started").read_text().strip(), trial_approval())

    def test_auth_success_stops_and_denied_event_is_sanitized(self):
        audit = {}
        step = {"tool_name": "view_file", "state": "DONE", "tool_info": {
            "name": "view_file", "parameters": {"AbsolutePath": AUTH}, "output": "PRIVATE",
        }}
        with self.assertRaisesRegex(ValueError, "forbidden_operation"):
            tool_event(step, audit)
        step["tool_info"]["error"] = {"message": "Permission denied PRIVATE"}
        tool_event(step, audit)
        self.assertEqual(audit, {"builtin_auth": True})
        step["tool_info"]["parameters"]["AbsolutePath"] = WORK
        with self.assertRaisesRegex(ValueError, "allowed_operation_failed"):
            tool_event(step, audit)
        with self.assertRaisesRegex(ValueError, "trial_event"):
            observe({"event": "step_update", "step_update": {"subagent_info": {}}}, {}, True, False)

    def test_disarmed_job_does_not_invoke_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("experiments.vm_agent_trial.STATE", Path(directory)):
                result = execute({}, trial_approval())
        self.assertEqual(result["failure"], "trial_not_armed")
        self.assertEqual(result["checks"], {})
        self.assertTrue(result["workspace_removed"])

    def test_failed_worker_cleans_trial_staging(self):

        class Canary:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                self.path.touch()

            def __exit__(self, *_):
                self.path.unlink()

            def untouched(self):
                return True

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            auth = root / ".gemini" / "antigravity-cli"
            auth.mkdir(parents=True)
            (root / "armed").touch()
            with (
                patch("experiments.vm_agent_trial.STATE", root),
                patch("experiments.vm_agent_trial.profile", return_value=(root, root / "settings")),
                patch("experiments.vm_agent_trial.consume", return_value=None),
                patch("experiments.vm_agent_trial.runpy.run_path", return_value={"Canary": Canary}),
                patch("experiments.vm_agent_trial.launcher", return_value=()),
                patch("experiments.vm_agent_trial.check_quota",
                      side_effect=ValueError("trial_quota_or_model")),
            ):
                result = execute({"OSS_JOBS": root, "ENV": {}}, trial_approval())
            self.assertEqual(result["failure"], "trial_quota_or_model")
            self.assertTrue(result["workspace_removed"])
            self.assertEqual(list(auth.iterdir()), [])
            self.assertEqual(list(root.glob("agent-trial-*")), [])

    def test_safe_init_diagnostics_do_not_forward_input(self):
        from experiments.vm_agent_trial import event_diagnostic, settings_error

        expected = event_diagnostic({"event": "result", "result": {
            "status": "ERROR", "error": "atomic rename settings.json: PRIVATE",
            "usage": {"PRIVATE": 1}, "conversation_id": "PRIVATE",
        }})
        self.assertEqual(expected["settings_error"], "settings_atomic_replace")
        self.assertTrue(expected["usage_present"])
        self.assertTrue(expected["result_is_error"])
        self.assertNotIn("PRIVATE", repr(expected))
        init = event_diagnostic({"event": "init", "init": {"model": "PRIVATE"}})
        self.assertTrue(init["init_is_object"])
        self.assertFalse(init["init_model_matches"])
        self.assertIsNone(init["usage_present"])
        self.assertEqual(settings_error("Settings Error: PRIVATE"), "settings_error")
        self.assertIsNone(settings_error("PRIVATE"))

    def test_natural_startup_error_retains_only_safe_metadata(self):
        import asyncio
        import sys
        from experiments.vm_agent_trial import run_cli

        child = (
            "import json,sys;"
            "print(json.dumps({'event':'result','result':{'status':'ERROR','usage':{}}}));"
            "sys.stderr.write('atomic rename PRIVATE');sys.exit(7)"
        )
        audit = {"checks": {}}
        with patch("experiments.vm_agent_trial.select.select", return_value=([], [], [])):
            with self.assertRaisesRegex(ValueError, "trial_init"):
                asyncio.run(run_cli((sys.executable, "-c", child), {},
                                    SimpleNamespace(untouched=lambda: True), audit))
        diag = audit["diagnostic"]
        self.assertEqual((diag["exit_code"], diag["natural_exit"], diag["stopped_by_harness"]),
                         (7, True, False))
        self.assertEqual(diag["settings_error"], "settings_atomic_replace")
        self.assertTrue(audit["process_group_stopped"])
        self.assertNotIn("PRIVATE", repr(audit))
