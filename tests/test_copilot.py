import asyncio
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from agent_compass.__main__ import main
from agent_compass.billing import BillingSettings, BillingState
from agent_compass.mcp import Server
from agent_compass.providers.common import Failure, ProviderError, QuotaReport
from agent_compass.providers.copilot import CopilotProvider, edit_arguments, installation, parse_result
from agent_compass.providers.copilot_quota import CopilotQuota
from agent_compass.telemetry import Store, new_id


def event(kind, **data):
    return json.dumps({"type": kind, "data": data}).encode() + b"\n"


def account_quota(account="example", *, host="github.com", used=0):
    return CopilotQuota("GitHub Copilot", datetime.now(timezone.utc), authenticated=True,
                        account=account, account_host=host, monthly_limit=Decimal(200), used=Decimal(used))


class CopilotTests(unittest.IsolatedAsyncioTestCase):
    def test_installation_probe_only_runs_version(self):
        with patch("shutil.which", return_value=None), patch("subprocess.run") as run:
            self.assertEqual(installation(), (False, None))
            run.assert_not_called()
        with patch("shutil.which", return_value="/bin/copilot"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"GitHub Copilot CLI 1.1.3\n"),
        ) as run:
            self.assertEqual(installation(), (True, "1.1.3"))
            self.assertEqual(run.call_args.args[0], ["/bin/copilot", "--version"])
            self.assertEqual(run.call_args.kwargs["env"]["COPILOT_AUTO_UPDATE"], "false")

    def setUp(self):
        self.settings = BillingSettings(Path(self.enterContext(TemporaryDirectory())))
        self.env = self.enterContext(patch.dict("os.environ", {"COPILOT_HOME": str(self.settings.directory)}, clear=True))
        self.enterContext(patch("agent_compass.providers.copilot.shutil.which", return_value="/bin/copilot"))

    async def test_public_adapter_fails_closed_without_transport_and_quota(self):
        with patch("shutil.which", return_value="/bin/copilot"), patch("subprocess.run") as run:
            unavailable = CopilotQuota("GitHub Copilot", datetime.now(timezone.utc), failure=Failure.UNAVAILABLE)
            with patch("agent_compass.providers.copilot.query_quota", return_value=unavailable):
                report = await CopilotProvider().quota(version="1.0.123")
            self.assertEqual((report.plan, report.buckets, report.failure), (None, (), Failure.UNAVAILABLE))
            with patch.object(CopilotProvider, "quota", return_value=account_quota()):
                with self.assertRaises(ProviderError) as result:
                    await CopilotProvider(self.settings).edit(Path("."), "edit", ["README.md"])
            self.assertEqual(result.exception.kind, Failure.BILLING_UNVERIFIED)
            run.assert_not_called()

    def test_permissions_use_exact_approved_arguments(self):
        argv = edit_arguments("edit", ["src/file with spaces.py", "README.md"])
        self.assertIn("--prompt=edit", argv)
        self.assertIn("--available-tools=view,edit,apply_patch", argv)
        self.assertIn("--allow-tool=write(src/file with spaces.py)", argv)
        self.assertIn("--allow-tool=write(README.md)", argv)
        self.assertIn("--deny-tool=shell,url", argv)
        self.assertNotIn("--allow-all-tools", argv)
        for paths in ([], ["README.md),shell("], ["*.md"]):
            with self.subTest(paths=paths), self.assertRaises(ProviderError):
                edit_arguments("edit", paths)

    async def test_failure_mapping_and_unavailable_usage(self):
        for exit_code, stdout, stderr, failure in (
            (1, b"", b"not logged in", Failure.AUTH),
            (1, b"", b"connection refused", Failure.PROCESS),
            (130, b"", b"", Failure.INTERRUPTED),
            (0, event("session.error", statusCode=429), b"", Failure.LIMIT),
            (1, event("session.error", message="AI credits exhausted"), b"", Failure.LIMIT),
            (0, b"broken JSON", b"", Failure.JSON),
        ):
            with self.subTest(failure=failure), self.assertRaises(ProviderError) as result:
                parse_result(exit_code, stdout, stderr)
            self.assertEqual(result.exception.kind, failure)
        turn = parse_result(0, event("assistant.message", content="done"), b"")
        self.assertEqual((turn.response, turn.model_tokens, turn.nano_ai_units), ("done", {}, None))
        runner = AsyncMock(side_effect=TimeoutError)
        self.settings.save("copilot", "example", BillingState.USER_CONFIRMED)
        with patch.object(CopilotProvider, "quota", return_value=account_quota()):
            with self.assertRaises(ProviderError) as result:
                await CopilotProvider(self.settings).edit(Path("."), "edit", ["README.md"], runner=runner)
        self.assertEqual(result.exception.kind, Failure.TIMEOUT)

    async def test_mcp_direct_edit_and_metrics_use_shared_work_records(self):
        with TemporaryDirectory() as temp, closing(Store(Path(temp) / "metrics.sqlite")) as store:
            root = Path(temp) / "project"
            root.mkdir()
            file = root / "README.md"
            file.write_text("original\n")
            for arguments in (("init", "-q"), ("add", "README.md"), ("commit", "-qm", "fixture")):
                subprocess.run(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments],
                    cwd=root, check=True, capture_output=True,
                )
            server = Server(store, None, direct_project=root, allow_dirty=True, direct_provider="copilot")
            with patch.object(CopilotProvider, "quota", return_value=account_quota()), patch(
                "agent_compass.providers.copilot.BillingSettings", return_value=self.settings,
            ):
                blocked, _, work = await server.call("direct_edit", {"instruction": "edit", "edit_files": ["README.md"]})
            self.assertEqual(blocked["failure"], Failure.BILLING_UNVERIFIED)
            self.assertEqual(store.read(work=work)[0]["metrics"]["provider"], "copilot")
            self.assertEqual(file.read_text(), "original\n")

            async def mock_cli(argv, *, cwd, env):
                self.assertEqual(cwd, root)
                self.assertIn("--allow-tool=write(README.md)", argv)
                file.write_text("updated\n")
                output = event("assistant.message", content='{"summary":"updated"}')
                output += event("session.shutdown", totalNanoAiu=12, modelMetrics={
                    "model-a": {"usage": {"inputTokens": 21, "cacheReadTokens": 7, "cacheWriteTokens": 3,
                                          "outputTokens": 5, "reasoningTokens": 2}},
                    "model-b": {"usage": {"inputTokens": 5, "outputTokens": 0}},
                })
                return subprocess.CompletedProcess(argv, 0, output, b"")

            server = Server(store, None, direct_project=root, allow_dirty=True, direct_provider="copilot")
            self.settings.save("copilot", "example", BillingState.USER_CONFIRMED)
            edit = partial(CopilotProvider(self.settings).edit, runner=mock_cli)
            with patch("agent_compass.direct.CopilotProvider.edit", side_effect=edit), patch.object(
                CopilotProvider, "quota", return_value=account_quota(),
            ):
                result, _, work = await server.call("direct_edit", {"instruction": "edit", "edit_files": ["README.md"]})
            self.assertTrue(result["success"])
            self.assertGreaterEqual(result["elapsed_seconds"], 0)
            self.assertEqual(result["changes"][0]["path"], "README.md")
            records, _, _ = await server.call("metrics", {"work_id": work})
            metrics = records["records"][0]["metrics"]
            self.assertEqual(metrics["nano_ai_units"], 12)
            models = metrics["tokens"]["models"]
            self.assertEqual(models["model-a"]["uncached_input"], 11)
            self.assertIsNone(models["model-b"]["uncached_input"])
            self.assertEqual(models["model-b"]["output"], 0)

            legacy = new_id()
            store.append(new_id(), new_id(), None, legacy, "native_direct", {"failure": None})
            def command(name, *args):
                output = StringIO()
                with patch.object(sys, "argv", ["agent-compass", name, "--db", str(Path(temp) / "metrics.sqlite"),
                                                *args]), redirect_stdout(output):
                    self.assertEqual(main(), 0)
                return output.getvalue()

            command("rate", "--work-id", work, "--rating", "no_changes", "--reviewer", "main_ai")
            history = command("history", "--provider", "copilot", "--limit", "1")
            self.assertIn(work, history)
            self.assertIn("GitHub Copilot トークン（model-a）", history)
            self.assertIn("12 nano-AIU", history)
            self.assertIn("成果物の品質 修正不要", history)
            self.assertIn(legacy, command("history", "--provider", "antigravity", "--limit", "1"))

            reports = (QuotaReport("GitHub Copilot", datetime.now(timezone.utc)),)
            with patch("agent_compass.__main__.fetch_quotas", return_value=reports) as quota:
                status = await asyncio.to_thread(command, "status", "--provider", "copilot",
                                                 "--delegate-provider", "copilot", "--run", server.run)
            quota.assert_awaited_once_with("copilot")
            self.assertIn("委託回数 1件", status)
            self.assertIn("評価件数 1件", status)
            self.assertIn("修正不要率 100.0%", status)
