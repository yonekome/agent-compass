from contextlib import asynccontextmanager, closing
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_compass.benchmark import Benchmark, CodexScope, Phase, Plan, compare, quota_delta
from agent_compass.delegation import CommonContext, Model, Task
from agent_compass.fixture import FIXTURE_MODEL
from agent_compass.mcp import Server
from agent_compass.measurement import Evidence, Reading, UNAVAILABLE, Usage, measured
from agent_compass.providers.antigravity import AntigravitySession
from agent_compass.providers.common import Bucket, QuotaReport
from agent_compass.telemetry import Store, new_id


TASK = Task("秘密のダミー課題", "根拠がある")
COMMON = CommonContext("初期情報", ("読み取り専用のダミー環境を調査する",))
TOKENS = Usage(measured(100), measured(4), measured(20))

MOCK = r'''
import json, sys
for index, line in enumerate(sys.stdin, 1):
    event = json.loads(line)
    assert event["event"] == "user"
    text = event["message"]["content"][0]["text"]
    if '"reply":"OK"' in text:
        response = "OK"
    else:
        response = json.dumps({
            "status": "complete", "conclusion": "結論", "evidence": ["行1"],
            "details": {"根拠": "秘密の詳細", "手順": "秘密の手順"},
        }, ensure_ascii=False)
    print(json.dumps({"event":"result","result":{
        "conversation_id": "provider-private-id", "status": "SUCCESS",
        "response": response, "num_turns": index, "duration_seconds": index,
        "usage": {"input_tokens": 6*index, "output_tokens": 4*index, "cache_read_tokens": 3*index}
    }}, ensure_ascii=False))
'''


def frame(method, params=None, rid=None):
    request = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        request["params"] = params
    if rid is not None:
        request["id"] = rid
    return json.dumps(request, ensure_ascii=False).encode() + b"\r\n"


class MCPAndBenchmarkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "telemetry.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.launched = []

    @asynccontextmanager
    async def factory(self, model, frames):
        self.launched.append(model)
        async with AntigravitySession(
            _mock_argv=(sys.executable, "-u", "-c", MOCK), frames=frames,
        ) as session:
            yield session

    async def connect(self, run, label, **options):
        server = Server(self.store, self.factory, run=run, condition=label, **options)
        feed, output = asyncio.Queue(), asyncio.Queue()
        process = asyncio.create_task(server.serve(feed.get, output.put_nowait))
        self.addAsyncCleanup(self.disconnect, feed, process)

        async def send(method, params=None, rid=None):
            raw = frame(method, params, rid)
            await feed.put(raw)
            if rid is None:
                return
            reply = await asyncio.wait_for(output.get(), 3)
            return json.loads(reply), len(raw), len(reply)

        handshake = await send("initialize", {"protocolVersion": "2024-11-05"}, 1)
        self.assertEqual(handshake[0]["result"]["protocolVersion"], "2024-11-05")
        await send("notifications/initialized")
        definitions = await send("tools/list", {}, 2)
        expected_tools = {"quota", "session", "delegate", "details", "metrics", "route"}
        if options.get("direct_project"):
            expected_tools.add("direct_edit")
        self.assertEqual({item["name"] for item in definitions[0]["result"]["tools"]}, expected_tools)

        async def call(name, **args):
            message, received, sent = await send(
                "tools/call", {"name": name, "arguments": args}, 3)
            result = message["result"]
            return result, json.loads(result["content"][0]["text"]) if not result.get("isError") else None, received, sent

        return server, call

    @staticmethod
    async def disconnect(feed, process):
        await feed.put(b"")
        await asyncio.wait_for(process, 3)

    async def test_end_to_end_frames_privacy_and_scored_comparison(self):
        benchmark = Benchmark(self.store, Plan(TASK, COMMON, Model("codex", "low"), FIXTURE_MODEL))
        server, call = await self.connect(benchmark.run, "D")
        session = (await call("session", action="open", condition="D", context=COMMON.context))[1]["session_id"]
        _, job, raw_in, raw_out = await call(
            "delegate", session_id=session, instruction=TASK.instruction, success_criteria=TASK.success_criteria)
        work = job["work_id"]
        self.assertTrue(job["untrusted"])
        self.assertEqual(self.launched, [FIXTURE_MODEL])
        _, excerpt, _, _ = await call("details", work_id=work, sections=["根拠"])
        self.assertEqual(excerpt["detail"]["details"], {"根拠": "秘密の詳細"})
        self.assertNotIn("秘密の手順", json.dumps(excerpt, ensure_ascii=False))
        _, metrics, _, _ = await call("metrics", work_id=work)
        self.assertEqual(metrics["connection_id"], server.connection)
        rows = {row["kind"]: row["metrics"] for row in metrics["records"]}
        self.assertEqual(rows["mcp_delegate"]["received_bytes"], raw_in)
        self.assertEqual(rows["mcp_delegate"]["sent_bytes"], raw_out)
        self.assertGreater(rows["mcp_delegate"]["sent"]["overhead_bytes"], 0)
        self.assertEqual(rows["delegation"]["wire"]["sent_frames"], 1)
        self.assertEqual(rows["delegation"]["wire"]["received_frames"], 1)
        self.assertEqual(rows["delegation"]["delegate_tokens"]["readings"]["cached_input"]["value"], 3)
        self.assertEqual(rows["retrieval"]["local_round_trips"], 1)

        phases = (Phase("instruction", TOKENS, 1), Phase("review", TOKENS, 2), Phase.skipped_revision())
        benchmark.record("D", phases=phases, passed=True, mcp_connection=server.connection)
        self.assertIsNone(compare(self.store, benchmark.run)["D"]["equivalent_outcome_saving_fraction"])
        benchmark.record("S", phases=(Phase("solve", TOKENS, 8), Phase("review", TOKENS, 3),
                                      Phase.skipped_revision()), passed=True)
        result = compare(self.store, benchmark.run)
        self.assertAlmostEqual(result["D"]["equivalent_outcome_saving_fraction"], -20 / 240)
        self.assertIsNone(result["C"]["uncached_input_plus_output"])
        records = self.store.read(benchmark.run)
        text = json.dumps(records, ensure_ascii=False)
        for forbidden in (TASK.instruction, COMMON.context, "秘密の詳細", "秘密の手順", "provider-private-id"):
            self.assertNotIn(forbidden, text)
            self.assertNotIn(forbidden.encode(), self.path.read_bytes())

        _, other_call = await self.connect(benchmark.run, "D")
        result, *_ = await other_call("details", work_id=work, sections=["根拠"])
        self.assertTrue(result["isError"])
        result, *_ = await other_call("delegate", session_id=session, instruction="x", success_criteria="y")
        self.assertTrue(result["isError"])
        await call("session", action="close", session_id=session)

    async def test_no_saving_for_failure_or_non_measured_baseline(self):
        plan = Plan(TASK, COMMON, Model("codex", "low"), FIXTURE_MODEL)
        for passed, usage in (
            (False, TOKENS), (True, Usage(Reading(8, Evidence.ESTIMATED), UNAVAILABLE, measured(3))),
        ):
            bench = Benchmark(self.store, plan)
            server, call = await self.connect(bench.run, "C")
            session = (await call("session", action="open", condition="C", context=COMMON.context))[1]["session_id"]
            await call("delegate", session_id=session, instruction=TASK.instruction,
                       success_criteria=TASK.success_criteria)
            bench.record("S", phases=(Phase("solve", usage, 1), Phase("review", TOKENS, 1),
                                      Phase.skipped_revision()), passed=True)
            bench.record("C", phases=(Phase("instruction", TOKENS, 1), Phase("review", TOKENS, 1),
                                      Phase.skipped_revision()), passed=passed, mcp_connection=server.connection)
            self.assertIsNone(compare(self.store, bench.run)["C"]["equivalent_outcome_saving_fraction"])

    async def test_workload_mismatch_does_not_enter_comparison(self):
        plan = Plan(TASK, COMMON, Model("codex", "low"), FIXTURE_MODEL)
        bench = Benchmark(self.store, plan)
        server, call = await self.connect(bench.run, "C")
        session = (await call("session", action="open", condition="C", context="異なる初期情報"))[1]["session_id"]
        await call("delegate", session_id=session, instruction=TASK.instruction,
                   success_criteria=TASK.success_criteria)
        with self.assertRaises(ValueError):
            bench.record("C", phases=(Phase("instruction", TOKENS, 1), Phase("review", TOKENS, 1),
                                      Phase.skipped_revision()), passed=True, mcp_connection=server.connection)

    async def test_explicit_quota_calls_preserve_account_evidence(self):
        now = datetime.now(timezone.utc)
        reset = now + timedelta(days=1)
        samples = iter((
            QuotaReport("Codex", now, (Bucket("週間", Decimal("0.99"), reset),)),
            QuotaReport("Codex", now + timedelta(seconds=1), (Bucket("週間", Decimal("0.98"), reset),)),
        ))

        class QuotaMock:
            async def quota(self):
                return next(samples)

        run = new_id()
        _, call = await self.connect(run, "A", quotas=(QuotaMock(),))
        await call("quota")
        await call("quota")
        observations = [row for row in self.store.read(run) if row["kind"] == "quota_observation"]
        delta = observations[-1]["metrics"]["reports"][0]["delta"]
        self.assertEqual(delta["evidence"], "estimated")
        self.assertEqual(delta["buckets"][0]["account_remaining_fraction_delta"], "0.01")
        self.assertEqual(self.launched, [])

    def test_executable_stdio_handshake_without_inference(self):
        db = self.path.with_name("wire.sqlite")
        result = subprocess.run(
            [sys.executable, "-m", "agent_compass.mcp", "--db", str(db)],
            input=(frame("initialize", {"protocolVersion": "2025-11-25"}, 1)
                   + frame("notifications/initialized") + frame("tools/list", {}, 2)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=5,
        )
        lines = result.stdout.splitlines()
        self.assertEqual([json.loads(line)["id"] for line in lines], [1, 2])
        self.assertEqual(result.stderr, b"")

    def test_codex_scope_and_quota_guardrails(self):
        path = self.path.with_suffix(".jsonl")
        session = new_id()

        def write(tokens):
            path.write_text("\n".join(json.dumps(event) for event in (
                {"type": "session_meta", "payload": {"id": session}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": tokens, "cached_input_tokens": 0, "output_tokens": 0}
                }}},
            )) + "\n")
        write(5)
        scope = CodexScope(path, session)
        before = scope.snapshot()
        write(9)
        self.assertEqual(scope.phase("review", before, scope.snapshot()).tokens.uncached_input, measured(4))
        with self.assertRaises(ValueError):
            CodexScope(path, new_id()).snapshot()
        with self.assertRaises(ValueError):
            CodexScope(path, session, development_session_ids=(session,))

        now = datetime.now(timezone.utc)
        reset = now + timedelta(days=1)
        earlier = QuotaReport("Codex", now, (Bucket("週間", Decimal("0.99"), reset),))
        later = QuotaReport("Codex", now + timedelta(seconds=1), (Bucket("週間", Decimal("0.97"), reset),))
        self.assertEqual(quota_delta(earlier, later)["evidence"], "estimated")
        self.assertEqual(quota_delta(later, earlier)["evidence"], "unavailable")
        crossed = QuotaReport("Codex", reset, (Bucket("週間", Decimal("0.96"), reset),))
        self.assertEqual(quota_delta(earlier, crossed)["evidence"], "unavailable")

    async def test_mcp_keeps_recovered_body_and_fails_empty_body_with_usage(self):
        for text, expected_status in (("本文と根拠", "complete"), ("", "failed")):
            with self.subTest(text=text):
                script = f"""
import json
input()
print(json.dumps({{"event": "step_update", "step_update": {{
    "step_type": "agent_response", "text_delta": {text!r},
}}}}))
print(json.dumps({{"event": "result", "result": {{
    "conversation_id": "mock", "status": "SUCCESS", "response": "",
    "usage": {{"input_tokens": 8, "output_tokens": 12}}, "num_turns": 1,
}}}}))
"""

                @asynccontextmanager
                async def factory(model, frames):
                    async with AntigravitySession(
                        _mock_argv=(sys.executable, "-u", "-c", script), frames=frames,
                    ) as session:
                        yield session

                self.factory = factory
                _, call = await self.connect(new_id(), "A")
                session = (await call("session", action="open", condition="A"))[1]["session_id"]
                _, job, _, _ = await call("delegate", session_id=session,
                                          instruction=TASK.instruction, success_criteria=TASK.success_criteria)
                self.assertEqual(job["status"], expected_status)
                if text:
                    self.assertEqual(job["report"], text)
                else:
                    self.assertEqual(job["error"], "empty_response")
                _, metrics, _, _ = await call("metrics", work_id=job["work_id"])
                row, = [r["metrics"] for r in metrics["records"] if r["kind"] == "delegation"]
                self.assertEqual(row["delegate_tokens"]["readings"]["output"]["value"], 12)
                self.assertEqual(row["round_trips"], 1)
                self.assertEqual(row["reworks"], 0)

    async def test_single_json_mcp_refuses_reuse_and_records_empty_turn(self):
        from agent_compass.fixture import Transport
        from agent_compass.providers.antigravity import AntigravitySingleShot

        script = """
import json
print(json.dumps({'status':'SUCCESS','response':'','conversation_id':'fixture',
      'usage':{'input_tokens':8,'output_tokens':12}}))
"""

        @asynccontextmanager
        async def factory(model, frames):
            yield AntigravitySingleShot((sys.executable, "-c", script), frames=frames)

        factory.transport = Transport.JSON
        self.factory = factory
        _, reuse = await self.connect(new_id(), "B")
        self.assertTrue((await reuse("session", action="open", condition="B"))[0]["isError"])
        _, call = await self.connect(new_id(), "A")
        session = (await call("session", action="open", condition="A"))[1]["session_id"]
        _, job, _, _ = await call("delegate", session_id=session, instruction=TASK.instruction,
                                  success_criteria=TASK.success_criteria)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "empty_response")
        _, metrics, _, _ = await call("metrics", work_id=job["work_id"])
        row, = [r["metrics"] for r in metrics["records"] if r["kind"] == "delegation"]
        self.assertEqual(row["transport"], "json")
        self.assertEqual(row["session"], "fresh")
        self.assertEqual(row["provider_exit_code"], 0)
        self.assertEqual(row["wire"]["source"], "argv_prompt_and_stdout_json")
        self.assertEqual(row["delegate_tokens"]["readings"]["output"]["value"], 12)


class MCPDirectTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_tool_is_opt_in_pinned_and_once_with_shared_metrics(self):
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            store = Store(Path(tmp) / "measurements.sqlite")
            self.addCleanup(store.close)
            disabled = Server(store, None)
            disabled.ready = True
            enabled = Server(store, None, direct_project=project)
            enabled.ready = True

            async def message(server, method, **params):
                reply, _, _, _, _ = await server.message({
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                })
                return reply

            tools = await message(disabled, "tools/list")
            self.assertNotIn("direct_edit", {item["name"] for item in tools["result"]["tools"]})
            tools = await message(enabled, "tools/list")
            self.assertIn("direct_edit", {item["name"] for item in tools["result"]["tools"]})
            self.assertIn("error", await message(disabled, "tools/call",
                          name="direct_edit", arguments={"instruction": "test"}))
            malformed = await message(enabled, "tools/call", name="direct_edit",
                                      arguments={"instruction": "test", "project": "/other"})
            self.assertTrue(malformed["result"]["isError"])
            work = new_id()

            async def edit(root, instruction, db, *, run, connection):
                self.assertEqual(root, project)
                self.assertEqual(instruction, "test")
                db.append(run, connection, None, work, "native_direct", {"elapsed_seconds": 1})
                return {"work_id": work, "success": False, "report_untrusted": True}

            with patch("agent_compass.mcp.run_edit", new=AsyncMock(side_effect=edit)) as editor:
                response = await message(enabled, "tools/call", name="direct_edit",
                                         arguments={"instruction": "test"})
                self.assertEqual(json.loads(response["result"]["content"][0]["text"])["work_id"], work)
                again = await message(enabled, "tools/call", name="direct_edit",
                                      arguments={"instruction": "test"})
                self.assertTrue(again["result"]["isError"])
                editor.assert_awaited_once()
            metrics = await message(enabled, "tools/call", name="metrics", arguments={"work_id": work})
            self.assertEqual(json.loads(metrics["result"]["content"][0]["text"])["records"][0]["kind"],
                             "native_direct")

    async def test_multiple_direct_attempts_are_serial_and_measured_separately(self):
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "measurements.sqlite")) as store:
            project = Path(tmp) / "project"
            server = Server(store, None, direct_project=project, direct_attempts=2)
            started = asyncio.Event()
            release = asyncio.Event()

            async def edit(root, instruction, db, *, run, connection):
                self.assertEqual(root, project)
                work = new_id()
                success = instruction == "first"
                if success:
                    started.set()
                    await release.wait()
                db.append(run, connection, None, work, "native_direct",
                          {"failure": None if success else "timeout", "elapsed_seconds": 1})
                return {"work_id": work, "success": success, "summary": instruction}

            with patch("agent_compass.mcp.run_edit", new=AsyncMock(side_effect=edit)) as editor:
                task = asyncio.create_task(server.call("direct_edit", {"instruction": "first"}))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    with self.assertRaisesRegex(ValueError, "busy"):
                        await server.call("direct_edit", {"instruction": "concurrent"})
                finally:
                    release.set()
                first, _, first_id = await task
                second, _, second_id = await server.call("direct_edit", {"instruction": "second"})
                with self.assertRaisesRegex(ValueError, "out of attempts"):
                    await server.call("direct_edit", {"instruction": "third"})
                self.assertEqual(editor.await_count, 2)

            self.assertTrue(first["success"])
            self.assertFalse(second["success"])
            self.assertNotEqual(first_id, second_id)
            for work, failure in ((first_id, None), (second_id, "timeout")):
                metrics, _, _ = await server.call("metrics", {"work_id": work})
                self.assertEqual(len(metrics["records"]), 1)
                self.assertEqual(metrics["records"][0]["metrics"]["failure"], failure)

    async def test_dirty_direct_requires_per_call_paths_and_forwards_scope(self):
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "db.sqlite")) as store:
            project = Path(tmp) / "project"
            plain = Server(store, None, direct_project=project)
            scoped = Server(store, None, direct_project=project, allow_dirty=True)
            self.assertNotIn("edit_files", plain.tools["direct_edit"]["inputSchema"]["properties"])
            self.assertIn("edit_files", scoped.tools["direct_edit"]["inputSchema"]["required"])
            with patch("agent_compass.mcp.run_edit", new=AsyncMock(return_value={"work_id": new_id()})) as edit:
                with self.assertRaises(ValueError):
                    await scoped.call("direct_edit", {"instruction": "test"})
                await scoped.call("direct_edit", {"instruction": "test", "edit_files": ["app.py"]})
                edit.assert_awaited_once_with(project, "test", store, run=scoped.run,
                                              connection=scoped.connection, allow_dirty=True, edit_files=["app.py"])

    async def test_direct_provider_override_preserves_scope_and_attempt_budget(self):
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "db.sqlite")) as store:
            project = Path(tmp) / "project"
            plain = Server(store, None, direct_project=project)
            scoped = Server(store, None, direct_project=project, allow_dirty=True, direct_attempts=2)
            with patch("agent_compass.mcp.run_edit", new=AsyncMock(return_value={"work_id": new_id()})) as edit:
                with self.assertRaises(ValueError):
                    await plain.call("direct_edit", {"provider": "copilot", "instruction": "test"})
                with self.assertRaises(ValueError):
                    await scoped.call("direct_edit", {"provider": "codex", "instruction": "test",
                                                       "edit_files": ["app.py"]})
                self.assertEqual((plain.direct_remaining, scoped.direct_remaining), (1, 2))
                await scoped.call("direct_edit", {"provider": "copilot", "instruction": "test",
                                                   "edit_files": ["app.py"]})
                self.assertEqual(edit.await_args.kwargs["provider"], "copilot")
                await scoped.call("direct_edit", {"instruction": "test", "edit_files": ["app.py"]})
                self.assertNotIn("provider", edit.await_args.kwargs)
                self.assertEqual(scoped.direct_remaining, 0)
                copilot_default = Server(store, None, direct_project=project, allow_dirty=True,
                                         direct_provider="copilot", direct_attempts=2)
                for args, expected in (({}, "copilot"), ({"provider": "antigravity"}, None)):
                    await copilot_default.call("direct_edit", {
                        "instruction": "test", "edit_files": ["app.py"], **args,
                    })
                    self.assertEqual(edit.await_args.kwargs.get("provider"), expected)

    async def test_quota_provider_selection_and_cached_copilot_eligibility(self):
        from unittest.mock import AsyncMock, patch
        from agent_compass.billing import BillingState
        from agent_compass.providers.copilot_quota import CopilotQuota

        with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "db.sqlite")) as store:
            now = datetime.now(timezone.utc)
            server = Server(store, None)
            for adapter in server.quota_providers.values():
                adapter.quota = AsyncMock()
            copilot = server.quota_providers["copilot"]
            copilot.quota.return_value = CopilotQuota(
                "GitHub Copilot", now, (Bucket("月間", Decimal(".9"), None),),
                authenticated=True, account="private-login", account_host="github.com",
                monthly_limit=Decimal(200), used=Decimal(20), reset_in="22 days",
            )
            with patch("agent_compass.mcp.delegation_status", return_value=(BillingState.USER_CONFIRMED, None)):
                await server.call("quota", {"provider": "copilot"})
            copilot.quota.assert_awaited_once()
            server.quota_providers["codex"].quota.assert_not_awaited()
            server.quota_providers["antigravity"].quota.assert_not_awaited()
            row, = store.read(server.run, kinds=("quota_observation",))
            report, = row["metrics"]["reports"]
            self.assertEqual((report["billing_state"], report["remaining_aic"], report["reset_in"]),
                             ("user_confirmed", "180", "22 days"))
            self.assertIsNone(report["eligibility_failure"])
            self.assertNotIn("private-login", str(row))

    async def test_route_over_mcp_reads_cache_and_mode_without_writes_or_provider_calls(self):
        from unittest.mock import AsyncMock, patch
        from agent_compass.router import Mode

        with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "db.sqlite")) as store:
            server = Server(store, None)
            observed = datetime.now(timezone.utc).isoformat()
            store.append(server.run, server.connection, None, None, "quota_observation", {
                "reports": [
                    {"provider": "Codex", "observed_at": observed,
                     "buckets": [{"label": "週間", "remaining_fraction": ".15"}]},
                    {"provider": "Antigravity", "observed_at": observed,
                     "buckets": [{"label": "週間", "remaining_fraction": ".8"}]},
                ],
            })
            server.initialized = server.ready = True
            task = {"safe": True, "mechanical": False, "size": "large", "difficulty": "low",
                    "context": "low", "independent": True, "verifiable": True, "handoff_burden": "low",
                    "downstream_ai": False, "delegate_available": True, "delegate_safe": True}
            request = frame("tools/call", {"name": "route", "arguments": {
                "task": task, "antigravity_billing_state": "user_confirmed",
            }}, 1)
            out = []

            reader = AsyncMock(side_effect=[request, b""])
            rows_before = store.read()
            for adapter in server.quota_providers.values():
                adapter.quota = AsyncMock(side_effect=AssertionError("implicit quota call"))
            with patch("agent_compass.mcp.read_mode", return_value=Mode.SAVINGS):
                await server.serve(reader, out.append)
            summary = json.loads(json.loads(out[0])["result"]["content"][0]["text"])
            self.assertEqual((summary["mode"], summary["provider"]), ("savings", "antigravity"))
            self.assertEqual(set(summary), {"mode", "route", "provider", "reasons", "exclusions", "uncertainty"})
            self.assertEqual(store.read(), rows_before)
            self.assertEqual(server.direct_remaining, 1)
            self.assertTrue(server.tools["route"]["annotations"]["readOnlyHint"])
