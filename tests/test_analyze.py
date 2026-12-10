import io
from decimal import Decimal
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch

from agent_compass.analyze import command, preview, run_analysis
from agent_compass.billing import BillingState
from agent_compass.providers.common import Failure, ProviderError
from agent_compass.providers.copilot_quota import CopilotQuota
from agent_compass.quality import Assessment
from agent_compass.router import Route, TaskFacts, recommend_providers
from agent_compass.providers.common import utcnow
from agent_compass.telemetry import Store


REQUEST = {
    "provider": "antigravity",
    "instruction": "合成ログの失敗理由を要約",
    "materials": {"log.txt": "fixture: missing input"},
}


class AnalyzeTests(TestCase):
    def test_preview_binds_provider_instruction_and_material(self):
        result = preview(REQUEST)
        self.assertTrue(result["available"])
        self.assertIn(REQUEST["instruction"], result["prompt"])
        self.assertIn("fixture: missing input", result["prompt"])
        for change in ({"provider": "copilot"}, {"instruction": "別の指示"},
                       {"materials": {"log.txt": "different"}}):
            self.assertNotEqual(result["review_sha256"], preview({**REQUEST, **change})["review_sha256"])

    def test_preview_does_not_start_provider(self):
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(REQUEST).encode()))
        output = io.StringIO()
        with patch("sys.stdin", stdin), patch("sys.stdout", output), patch("subprocess.Popen") as launch:
            self.assertEqual(command(["preview"]), 0)
            launch.assert_not_called()
        self.assertTrue(json.loads(output.getvalue())["available"])

    def test_rejects_file_references_and_oversized_prompt(self):
        for change in ({"materials": ["log.txt"]}, {"materials": {"log.txt": {"path": "log.txt"}}},
                       {"instruction": "x" * (32 * 1024)}, {"provider": "other"}):
            with self.subTest(fields=tuple(change)), self.assertRaises(ValueError):
                preview({**REQUEST, **change})

    def test_cli_run_reads_reviewed_request_and_prints_result(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "measurements.sqlite"
            Store(db).close()
            stdin = io.TextIOWrapper(io.BytesIO(json.dumps(REQUEST).encode()))
            output = io.StringIO()
            with (
                patch("sys.stdin", stdin), patch("sys.stdout", output),
                patch("agent_compass.analyze.antigravity_analyze",
                      return_value=Mock(response=ANSWER, delta=None)) as runner,
            ):
                self.assertEqual(command(["run", "--db", str(db), "--approve",
                                          preview(REQUEST)["review_sha256"]]), 0)
                runner.assert_awaited_once()
            self.assertEqual(json.loads(output.getvalue())["report"]["conclusion"], "missing input")

    def test_interactive_review_uses_one_preview_and_one_invocation(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "measurements.sqlite"
            Store(db).close()
            raw = json.dumps(REQUEST, ensure_ascii=False).encode()
            for accepted in (False, True):
                with (
                    patch("sys.stdin", io.TextIOWrapper(io.BytesIO(raw))),
                    patch("sys.stdout", io.StringIO()),
                    patch("agent_compass.analyze.confirm_on_terminal", return_value=accepted) as confirm,
                    patch("agent_compass.analyze.antigravity_analyze",
                          return_value=Mock(response=ANSWER, delta=None)) as runner,
                ):
                    self.assertEqual(command(["review", "--db", str(db)]), int(not accepted))
                    confirm.assert_called_once_with(preview(REQUEST))
                    self.assertEqual(runner.await_count, int(accepted))
            store = Store(db, existing=True)
            self.addCleanup(store.close)
            row, = store.read()
            measures = row["metrics"]["workflow"]
            self.assertEqual(measures["request_json_bytes"], len(raw))
            self.assertEqual(measures["prompt_utf8_bytes"], preview(REQUEST)["prompt_bytes"])
            self.assertEqual(measures["provider_response_text_utf8_bytes"], len(ANSWER.encode()))
            self.assertGreaterEqual(measures["through_report_seconds"], measures["approval_wait_seconds"])

    def test_fixture_allows_only_named_relocated_python_runtime_paths(self):
        from experiments.readonly import python_runtime_readonly

        with TemporaryDirectory() as directory:
            prefix = Path(directory)
            lib = prefix / "lib"
            stdlib = lib / "python3.13"
            stdlib.mkdir(parents=True)
            shared = lib / "libpython3.13.so.1.0"
            shared.touch()
            (lib / "libpython3.13.so").symlink_to(shared.name)
            (lib / "unrelated.so").touch()
            values = {"Py_ENABLE_SHARED": 1, "LDLIBRARY": "libpython3.13.so",
                      "INSTSONAME": shared.name, "LIBDIR": str(prefix / "old-build-location")}
            with (
                patch("experiments.readonly.sys.base_prefix", str(prefix)),
                patch("experiments.readonly.sys.base_exec_prefix", str(prefix)),
                patch("experiments.readonly.sysconfig.get_path", return_value=str(stdlib)),
                patch("experiments.readonly.sysconfig.get_config_var", side_effect=values.get),
            ):
                self.assertEqual(set(python_runtime_readonly()), {shared.resolve(), stdlib.resolve()})

    @skipUnless(sys.platform == "linux", "requires a Linux controlling terminal")
    def test_review_without_terminal_cannot_use_stdin_as_approval(self):
        raw = json.dumps(REQUEST).encode()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agent_compass", "analyze", "review", "--db", "unused.sqlite"],
            input=raw, capture_output=True, start_new_session=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("確認用の端末がありません", result.stderr.decode())
        self.assertEqual(result.stdout, b"")

    def test_route_excludes_analysis_even_with_verified_quota(self):
        now = utcnow()

        def observation(provider, remaining, **fields):
            return {"provider": provider, "observed_at": now.isoformat(),
                    "buckets": [{"label": "月間", "remaining_fraction": remaining}], **fields}

        observations = {
            "codex": observation("Codex", "0"),
            "antigravity": observation("Antigravity", ".9", billing_state="user_confirmed"),
            "copilot": observation("GitHub Copilot", ".9", billing_state="user_confirmed",
                                   remaining_aic="90", eligibility_failure=None),
        }
        facts = dict(safe=True, mechanical=False, size="large", context="low", independent=True,
                     verifiable=True, handoff_burden="low", downstream_ai=False,
                     delegate_available=True, delegate_safe=True)
        normal = recommend_providers(TaskFacts(**facts), observations, now=now)
        self.assertEqual((normal.route, normal.provider), (Route.DELEGATE, "antigravity"))
        analysis = recommend_providers(TaskFacts(**facts, analysis_only=True), observations, now=now)
        self.assertEqual((analysis.route, analysis.provider), (Route.HOLD, None))
        self.assertEqual(set(analysis.exclusions), {"antigravity", "copilot"})
        enabled = recommend_providers(TaskFacts(**facts, analysis_only=True), observations, now=now,
                                     analysis_available=True)
        self.assertEqual((enabled.route, enabled.provider), (Route.DELEGATE, "antigravity"))
        observations["codex"] = observation("Codex", ".02")
        analysis = recommend_providers(TaskFacts(**facts, analysis_only=True), observations, now=now)
        self.assertEqual((analysis.route, analysis.provider), (Route.DIRECT, "codex"))

    @skipUnless(sys.platform == "linux" and platform.machine() == "x86_64"
                and getattr(os, "geteuid", lambda: 0)() != 0, "unprivileged Linux x86-64 required")
    def test_existing_landlock_boundary_against_fixture(self):
        # Run only the local fixture worker. It uses Python as its child and never starts agy.
        worker = Path(__file__).resolve().parents[1] / "experiments" / "agy_stream.py"
        probe = """
import ctypes, runpy, sys
abi = ctypes.CDLL(None, use_errno=True).syscall(444, 0, 0, 1)
if abi < 3:
    sys.exit(77)
sys.argv = [sys.argv[1], 'check']
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = subprocess.run([sys.executable, "-B", "-I", "-c", probe, str(worker)],
                                capture_output=True, text=True, timeout=20)
        if result.returncode == 77:
            self.skipTest("Landlock ABI 3 unavailable")
        self.assertEqual(result.returncode, 0, result.stderr)


class MCPAnalyzeTests(IsolatedAsyncioTestCase):
    async def test_route_reports_disabled_providers_without_exposing_execution(self):
        from agent_compass.mcp import Server

        server = Server(Mock(), Mock())
        self.assertNotIn("analyze", server.tools)
        self.assertNotIn("direct_edit", server.tools)
        self.assertIn("analysis_only", server.tools["route"]["inputSchema"]["properties"]["task"]["properties"])
        with (
            patch("agent_compass.mcp.cached_observations", return_value={}),
            patch("agent_compass.mcp.read_mode", return_value="savings"),
        ):
            result, _, _ = await server.call("route", {
                "task": {"safe": True, "mechanical": False, "analysis_only": True},
            })
        self.assertEqual(result["route"], Route.HOLD)
        self.assertEqual(set(result["exclusions"]), {"antigravity", "copilot"})
        server.store.append.assert_not_called()

    async def test_mcp_preview_without_approval_does_not_run_or_check_db(self):
        from agent_compass.mcp import Server

        store = Mock()
        server = Server(store, Mock(), allow_analysis=True)
        with patch("agent_compass.analyze.antigravity_analyze") as runner:
            self.assertEqual(await server.call("analyze", REQUEST), (preview(REQUEST), None, None))
            runner.assert_not_called()
        store.check_append.assert_not_called()
        store.append.assert_not_called()

    async def test_mcp_rejects_changes_to_reviewed_materials_instruction_or_model(self):
        from agent_compass.mcp import Server

        store = Mock()
        server = Server(store, Mock(), allow_analysis=True)
        request = {**REQUEST, "provider": "opencode"}
        review, _, _ = await server.call("analyze", request)
        approved = {**request, "approved": review["review_sha256"]}
        with patch("agent_compass.analyze.OpenCodeProvider.analyze") as runner:
            for change in ({"materials": {"log.txt": "changed"}}, {"instruction": "changed"}):
                with self.assertRaisesRegex(ValueError, "承認ハッシュ"):
                    await server.call("analyze", {**approved, **change})
            with patch("agent_compass.analyze.OPENCODE_MODEL", "opencode/new-model"):
                with self.assertRaisesRegex(ValueError, "承認ハッシュ"):
                    await server.call("analyze", approved)
            runner.assert_not_called()
        store.check_append.assert_not_called()

    async def test_enabled_mcp_checks_approval_before_provider(self):
        from agent_compass.mcp import Server

        store = Mock()
        server = Server(store, Mock(), allow_analysis=True)
        review = preview(REQUEST)
        with patch("agent_compass.analyze.antigravity_analyze", new_callable=AsyncMock) as runner:
            with self.assertRaises(ValueError):
                await server.call("analyze", {**REQUEST, "approved": "wrong"})
            runner.assert_not_awaited()
            store.append.assert_not_called()
            runner.return_value = Mock(response=ANSWER, delta=None)
            result, _, work = await server.call("analyze", {**REQUEST, "approved": review["review_sha256"]})
        self.assertEqual(result["report"]["evidence"], "fixture")
        self.assertEqual(result["work_id"], work)
        self.assertEqual(store.append.call_args.args[:5], (server.run, server.connection, None, work, "analysis"))


ANSWER = '{"conclusion":"missing input","evidence":"fixture","uncertainty":"origin unknown"}'


class AnalyzeRunTests(IsolatedAsyncioTestCase):
    async def test_db_write_failure_blocks_provider(self):
        from agent_compass.analyze import MeasurementError

        review = preview(REQUEST)
        with TemporaryDirectory() as directory:
            db = Path(directory) / "measurements.sqlite"
            Store(db).close()
            store = Store(db, readonly=True)
            self.addCleanup(store.close)
            with patch("agent_compass.analyze.antigravity_analyze") as runner:
                with self.assertRaisesRegex(MeasurementError, "計測DBに書き込めません"):
                    await run_analysis(review, review["review_sha256"], store)
                runner.assert_not_called()
            self.assertEqual(store.read(), [])

    async def test_limit_returns_action_and_records_one_attempt(self):
        review = preview(REQUEST)
        store = Mock()
        with patch("agent_compass.analyze.antigravity_analyze",
                   side_effect=ProviderError(Failure.LIMIT)) as runner:
            result = await run_analysis(review, review["review_sha256"], store)
        runner.assert_awaited_once()
        self.assertEqual(result["failure"], "limit")
        self.assertIn("利用枠", result["next_action"])
        store.append.assert_called_once()

    async def test_antigravity_checks_quota_sets_permissions_and_records_quality(self):
        review = preview(REQUEST)
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "measurements.sqlite")
            self.addCleanup(store.close)
            with (
                patch("agent_compass.analyze.shutil.which", return_value="/mock/agy"),
                patch("agent_compass.analyze.os.geteuid", return_value=1000),
                patch("agent_compass.analyze.BillingSettings.read", return_value=None),
                patch("agent_compass.analyze.FixtureFactory.check_quota", new_callable=AsyncMock) as quota,
                patch("agent_compass.analyze.AntigravitySingleShot") as cli,
            ):
                cli.return_value.turn = AsyncMock(return_value=Mock(response=ANSWER, delta=None))
                result = await run_analysis(review, review["review_sha256"], store)
                argv, = cli.call_args.args
                cwd = cli.call_args.kwargs["cwd"]
                self.assertNotEqual(cwd, Path.cwd())
                self.assertFalse(cwd.exists())
                self.assertEqual(quota.call_args.args[0].cwd, cwd)
                permissions = json.loads(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--settings=")))
                self.assertFalse(permissions["useG1Credits"])
                self.assertTrue({"command(*)", "write_file(*)", "read_file(*)"}
                                <= set(permissions["permissions"]["deny"]))
                cli.return_value.turn.assert_awaited_once_with(review["prompt"])
                quota.side_effect = ProviderError(Failure.LIMIT)
                denied = await run_analysis(review, review["review_sha256"], store)
                self.assertEqual(denied["failure"], Failure.LIMIT)
                cli.assert_called_once()
            self.assertTrue(result["success"])
            self.assertTrue(store.record_quality(result["work_id"], Assessment("no_changes", "user")))
            row, = store.read(work=result["work_id"], include_quality=True)
            self.assertEqual(row["quality"].rating, "no_changes")
            self.assertNotIn("missing input", json.dumps(row["metrics"]))

    async def test_copilot_checks_account_and_restricts_tools(self):
        review = preview({**REQUEST, "provider": "copilot"})
        store = Mock()
        report = CopilotQuota("GitHub Copilot", utcnow(), authenticated=True, account="fixture",
                             account_host="github.com", monthly_limit=Decimal(100), used=Decimal(1))
        event = {"type": "assistant.message", "data": {"content": ANSWER}}
        finished = subprocess.CompletedProcess([], 0, json.dumps(event).encode(), b"")
        with (
            patch("agent_compass.providers.copilot.shutil.which", return_value="/mock/copilot"),
            patch("agent_compass.providers.copilot.CopilotProvider.quota", return_value=report),
            patch("agent_compass.providers.copilot.BillingSettings.effective",
                  return_value=BillingState.USER_CONFIRMED) as billing,
            patch("agent_compass.providers.copilot.run_cli", return_value=finished) as launch,
            patch.dict(os.environ, {"COPILOT_HOME": "/mock/copilot-home"}, clear=True),
        ):
            result = await run_analysis(review, review["review_sha256"], store)
            self.assertTrue(result["success"])
            argv, = launch.call_args.args
            self.assertIn("--available-tools=view", argv)
            self.assertIn("--deny-tool=read,write,shell,url", argv)
            self.assertNotIn("--allow-all-tools", argv)
            self.assertFalse(launch.call_args.kwargs["cwd"].exists())
            billing.assert_called_once_with("copilot", "fixture")
            billing.return_value = BillingState.PAID_ENABLED
            denied = await run_analysis(review, review["review_sha256"], store)
            self.assertEqual(denied["failure"], Failure.PAID_ENABLED)
            launch.assert_awaited_once()
