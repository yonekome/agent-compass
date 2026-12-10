import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
from unittest.mock import AsyncMock

from agent_compass.providers.common import Failure, ProviderError
from agent_compass.providers.opencode import (
    MODEL, OpenCodeProvider, OpenCodeTurn, arguments, installation, parse_result, permission_config, quota_unavailable,
)
from agent_compass.telemetry import Store


class OpenCodeTests(unittest.IsolatedAsyncioTestCase):
    def test_version_and_pinned_cli_arguments(self):
        with patch("agent_compass.providers.opencode.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 0, b"opencode v2.4.5\n", b"")):
            self.assertEqual(installation("/usr/bin/opencode"), (True, "2.4.5"))
        args = arguments("prompt", {}, analysis=True)
        self.assertIn(MODEL, args)
        self.assertIn("--standalone", args)
        self.assertIn("--title", args)
        self.assertNotIn("--auto", args)

    async def test_unverified_catalog_blocks_analysis_before_launch(self):
        from unittest.mock import Mock
        from agent_compass.providers.opencode import CATALOG

        response = Mock()
        response.geturl.return_value = CATALOG
        response.read.return_value = b"<p>deepseek-v4.1-flash-free is no longer free</p>"
        runner = AsyncMock()
        with (
            patch("agent_compass.providers.opencode.shutil.which", return_value="/mock/opencode"),
            patch("agent_compass.providers.opencode.installation", return_value=(True, "2.4.5")),
            patch("agent_compass.providers.opencode.urlopen") as fetch,
        ):
            fetch.return_value.__enter__.return_value = response
            with self.assertRaises(ProviderError) as error:
                await OpenCodeProvider().analyze(Path("."), "approved", runner=runner)
            self.assertEqual(error.exception.kind, Failure.FREE_MODEL_UNVERIFIED)
            fetch.assert_called_once()
            self.assertIsNone(fetch.call_args.args[0].data)
        runner.assert_not_awaited()

    def test_quota_is_explicitly_unavailable(self):
        report = quota_unavailable()
        self.assertEqual(report.failure, Failure.UNAVAILABLE)
        self.assertIsNone(report.buckets[0].remaining_fraction)
        self.assertIsNone(report.buckets[0].resets_at)

    def test_router_does_not_recommend_unknown_opencode_free_quota(self):
        from datetime import datetime, timezone
        from agent_compass.router import TaskFacts, recommend_providers

        now = datetime.now(timezone.utc)
        result = recommend_providers(TaskFacts(safe=True, mechanical=False, size="large", context="low",
            independent=True, verifiable=True, handoff_burden="low", downstream_ai=False,
            delegate_available=True, delegate_safe=True), {
                "codex": {"provider": "Codex", "observed_at": now.isoformat(), "failure": None,
                    "buckets": [{"label": "weekly", "remaining_fraction": "0", "resets_at": None}]},
                "opencode": {"provider": "OpenCode", "observed_at": now.isoformat(), "failure": "unavailable",
                    "buckets": [{"label": "free", "remaining_fraction": None, "resets_at": None}]},
            }, now=now)
        self.assertEqual(result.provider, None)
        self.assertIn("opencode", result.exclusions)

    def test_native_permission_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            analysis = permission_config(root, analysis=True)
            self.assertEqual(analysis["model"], MODEL)
            rules = analysis["agents"]["agent_compass"]["permissions"]
            self.assertTrue(any(r["action"] == "*" and r["effect"] == "deny" for r in rules))
            self.assertFalse(any(r["effect"] == "allow" for r in rules))
            editing = permission_config(root, ["src/a.py"])
            self.assertTrue(any(r["action"] == "edit" and r["resource"] == "src/a.py"
                                and r["effect"] == "allow" for r in editing["agents"]["agent_compass"]["permissions"]))
            self.assertTrue(any(r["action"] == "edit" and r["resource"] == str(root / "src/a.py")
                                and r["effect"] == "allow" for r in editing["agents"]["agent_compass"]["permissions"]))
            with self.assertRaises(ProviderError):
                permission_config(root, ["../outside"])

    def test_parse_usage_and_model_metadata(self):
        stdout = b'\n'.join((
            json.dumps({"type": "text", "part": {"text": "answer"}}).encode(),
            json.dumps({"type": "step_finish", "part": {"modelID": "deepseek-v4.1-flash-free",
                "cost": 0, "tokens": {"input": 10, "output": 4, "reasoning": 2,
                "cache": {"read": 3, "write": 1}}}}).encode(),
        ))
        turn = parse_result(0, stdout, b"")
        self.assertEqual(turn.response, "answer")
        self.assertEqual(turn.model, MODEL)
        self.assertEqual(turn.tokens["cache"]["read"], 3)
        self.assertEqual(turn.cost, 0)

    def test_rate_limit_and_paid_fallback_are_rejected(self):
        with self.assertRaises(ProviderError) as error:
            parse_result(1, b"", b"HTTP 429 rate limit")
        self.assertEqual(error.exception.kind, Failure.LIMIT)
        paid = json.dumps({"type": "step_finish", "part": {"modelID": "deepseek-v4.1-flash",
            "cost": 0.01}}).encode()
        with self.assertRaises(ProviderError) as error:
            parse_result(0, paid, b"")
        self.assertEqual(error.exception.kind, Failure.UNAVAILABLE)
        billed = json.dumps({"type": "step_finish", "part": {"modelID": "deepseek-v4.1-flash-free",
            "providerID": "opencode", "cost": 0.01}}).encode()
        with self.assertRaises(ProviderError) as error:
            parse_result(0, billed, b"")
        self.assertEqual(error.exception.kind, Failure.PAID_ENABLED)

    async def test_invocation_uses_temp_config_without_live_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            async def runner(argv, *, cwd, env):
                self.assertEqual(Path(cwd), Path(directory))
                config_path = Path(env["OPENCODE_CONFIG"])
                config = json.loads(config_path.read_text())
                self.assertEqual(config["model"], MODEL)
                self.assertEqual(config["agents"]["title"]["model"], MODEL)
                self.assertIn("--model", argv)
                self.assertIn(MODEL, argv)
                self.assertIn("--standalone", argv)
                self.assertEqual(Path(argv[0]).name, "opencode")
                return subprocess.CompletedProcess(argv, 0,
                    json.dumps({"type": "text", "part": {"text": "ok"}}).encode(), b"")
            with patch("agent_compass.providers.opencode.shutil.which", return_value="/usr/bin/opencode"), \
                    patch("agent_compass.providers.opencode.installation", return_value=(True, "2.4.5")), \
                    patch("agent_compass.providers.opencode.verify_free_model") as verify:
                turn = await OpenCodeProvider().analyze(Path(directory), "approved materials", runner=runner)
            verify.assert_called_once()
            self.assertEqual(turn.response, "ok")
            self.assertEqual(turn.cli_version, "2.4.5")

    async def test_analysis_dispatch_records_provider_model_tool_and_usage(self):
        from agent_compass.analyze import preview, run_analysis

        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "metrics.sqlite")) as store:
            request = {"provider": "opencode", "instruction": "analyze", "materials": {"sample": "fixture"}}
            review = preview(request)
            turn = OpenCodeTurn(json.dumps({"conclusion": "ok", "evidence": "fixture", "uncertainty": "none"}),
                                MODEL, {"input": 9, "output": 4}, 0.0, "2.4.5")
            with patch.object(OpenCodeProvider, "analyze", new=AsyncMock(return_value=turn)) as invoke:
                result = await run_analysis(review, review["review_sha256"], store)
            self.assertTrue(result["success"])
            self.assertEqual(result["execution_tool"], "opencode")
            self.assertEqual(result["provider_model"], MODEL)
            invoke.assert_awaited_once()
            metrics = store.read(work=result["work_id"])[0]["metrics"]
            self.assertEqual(metrics["execution_tool"], "opencode")
            self.assertEqual(metrics["provider"], "opencode")
            self.assertEqual(metrics["provider_model"], MODEL)
            self.assertEqual(metrics["tokens"]["usage"]["input"], 9)

    async def test_direct_dispatch_requires_scope_and_records_model(self):
        from agent_compass.direct import run_edit

        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "metrics.sqlite")) as store:
            root = Path(directory) / "project"
            root.mkdir()
            target = root / "README.md"
            target.write_text("before\n")
            for command in (("init", "-q"), ("add", "README.md"), ("commit", "-qm", "fixture")):
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *command],
                               cwd=root, check=True, capture_output=True)
            with self.assertRaises(ValueError):
                await run_edit(root, "edit", store, provider="opencode")

            async def editor(project, prompt, paths):
                self.assertEqual(paths, ["README.md"])
                target.write_text("after\n")
                return OpenCodeTurn('{"summary":"changed"}', MODEL, {"input": 2}, 0.0, "2.4.5")

            with patch.object(OpenCodeProvider, "edit", new=AsyncMock(side_effect=editor)):
                result = await run_edit(root, "edit", store, provider="opencode", allow_dirty=True,
                                        edit_files=("README.md",))
            self.assertTrue(result["success"])
            self.assertEqual(result["provider_model"], MODEL)
            metrics = store.read(work=result["work_id"])[0]["metrics"]
            self.assertEqual(metrics["execution_tool"], "opencode")
            self.assertEqual(metrics["provider"], "opencode")


if __name__ == "__main__":
    unittest.main()
