import asyncio
from contextlib import redirect_stdout
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
import sys
import unittest

from agent_compass.__main__ import print_report
from agent_compass.measurement import measured
from agent_compass.providers.antigravity import AntigravityProvider, AntigravitySession
from agent_compass.providers.codex import CodexProvider
from agent_compass.providers.common import Failure, ProviderError


def mock(script):
    return (sys.executable, "-u", "-c", script)


class QuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_quota_handshake_and_allowlist(self):
        report = await CodexProvider(mock("""
import json, sys
init = json.loads(input())
assert init["method"] == "initialize"
print(json.dumps({"id": init["id"], "result": {}}))
assert json.loads(input()) == {"method": "initialized"}
request = json.loads(input())
assert request["method"] == "account/rateLimits/read"
print('{"method":"account/rateLimits/updated","params":{}}')
print('{"id":2,"result":{"rateLimits":{"planType":"plus", "accountId":"private",'
      '"primary":{"usedPercent":12.3456789012345678901234567890123,'
      '"windowDurationMins":300,"resetsAt":1700000000}}}}')
""")).quota()
        self.assertIsNone(report.failure)
        self.assertEqual(report.plan, "plus")
        self.assertEqual(report.buckets[0].remaining_fraction,
                         Decimal("0.876543210987654321098765432109877"))
        self.assertIsNone(report.buckets[1].remaining_fraction)
        self.assertNotIn("private", repr(report))
        self.assertTrue(report.is_stale(report.observed_at + timedelta(seconds=10), timedelta(seconds=10)))

    async def test_antigravity_rfc3339_and_precise_display(self):
        report = await AntigravityProvider(mock("""
print('{"status":"SUCCESS","command":{"data":{"groups":[{"buckets":['
      '{"id":"secret","window":"weekly","remaining_fraction":0.12345678901234567890123456789,'
      '"reset_time":"2026-12-13T16:05:02+01:00"}]}]}}}')
""")).quota()
        self.assertIsNone(report.failure)
        self.assertIsNone(report.plan)
        output = StringIO()
        with redirect_stdout(output):
            print_report(report, report.observed_at, timedelta(seconds=300))
        self.assertIn("12.345678901234567890123456789%", output.getvalue())
        self.assertIn("2026-12-13T15:05:02+00:00", output.getvalue())
        self.assertNotIn("secret", output.getvalue() + repr(report))

    async def test_quotas_do_not_turn_failures_into_zero(self):
        for script, reason in (
            ("print('broken')", Failure.JSON),
            ("raise SystemExit(2)", Failure.PROCESS),
            ('print(\'{"status":"ERROR","error":{"code":429}}\')', Failure.LIMIT),
            ("import time; time.sleep(5)", Failure.TIMEOUT),
        ):
            with self.subTest(reason=reason):
                report = await AntigravityProvider(mock(script), timeout=0.4).quota()
                self.assertEqual(report.failure, reason)
                self.assertEqual(report.buckets, ())


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_session_deltas_and_scratch_cleanup(self):
        session = AntigravitySession(_mock_argv=mock("""
import json, os, sys
assert os.path.basename(os.getcwd()).startswith("agent-compass-")
assert os.listdir() == []
assert sys.argv[1:6] == ["--print=", "--input-format", "stream-json", "--output-format", "stream-json"]
for index, line in enumerate(sys.stdin, 1):
    request = json.loads(line)
    assert request["event"] == "user"
    assert request["message"]["content"][0]["text"] == f"質問{index}"
    print('{"event":"assistant"}')
    print(json.dumps({"event": "result", "result": {
        "status": "SUCCESS", "conversation_id": "private-session",
        "response": "answer", "num_turns": index, "duration_seconds": 1.25 * index,
        "usage": {"input_tokens": 10 * index, "output_tokens": 2 * index,
                  "cache_read_tokens": 40 * (index - 1)},
    }}))
"""))
        async with session:
            first, second = await asyncio.gather(session.turn("質問1"), session.turn("質問2"))
            scratch = session._scratch.name
        self.assertEqual(first.session_id, second.session_id)
        self.assertNotIn("private-session", repr(first))
        self.assertEqual(second.cumulative.uncached_input, measured(20))
        self.assertEqual(second.delta.uncached_input, measured(10))
        self.assertEqual(second.delta.cached_input, measured(40))
        self.assertEqual(second.delta.duration_seconds, measured(1.25))
        self.assertGreater(second.elapsed_seconds, 0)
        self.assertFalse(Path(scratch).exists())

    async def test_failure_closes_session_without_retry(self):
        for script, reason in (
            ("input(); print('bad json')", Failure.JSON),
            ("input(); raise SystemExit(1)", Failure.PROCESS),
            ('input(); print(\'{"type":"result","status":"ERROR","error":{"code":429}}\')', Failure.LIMIT),
            ("input(); import time; time.sleep(10)", Failure.TIMEOUT),
            ('input(); print(\'{"type":"result","status":"SUCCESS"}\')', Failure.PROTOCOL),
        ):
            with self.subTest(reason=reason):
                async with AntigravitySession(_mock_argv=mock(script), timeout=0.5) as session:
                    with self.assertRaises(ProviderError) as error:
                        await session.turn("fixture")
                    self.assertEqual(error.exception.kind, reason)
                    with self.assertRaises(ProviderError) as error:
                        await session.turn("fixture")
                    self.assertEqual(error.exception.kind, Failure.CLOSED)

    async def test_real_workspace_and_live_launch_are_rejected(self):
        with self.assertRaises(ProviderError) as error:
            AntigravitySession(workspace="/path/to/real-project", _mock_argv=mock("pass"))
        self.assertEqual(error.exception.kind, Failure.WORKSPACE)
        with self.assertRaises(ProviderError) as error:
            async with AntigravitySession():
                self.fail("live launch")
        self.assertEqual(error.exception.kind, Failure.WORKSPACE)


class StreamResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_text_uses_terminal_or_answer_deltas_and_keeps_usage(self):
        reasoning = {"event": "step_update", "step_update": {
            "step_type": "thinking", "text_delta": "internal reasoning",
        }}
        first = {"event": "step_update", "step_update": {
            "step_type": "agent_response", "step_index": 1, "state": "ACTIVE",
            "conversation_id": "fixture", "text_delta": "根拠",
        }}
        second = {"event": "step_update", "step_update": {
            "step_type": "agent_response", "step_index": 1, "state": "DONE",
            "conversation_id": "fixture", "text_delta": "あり",
        }}
        foreign = {"event": "step_update", "step_update": {
            "step_type": "agent_response", "conversation_id": "other", "text_delta": "別の会話",
        }}
        other = {"event": "step_update", "step_update": {
            "step_type": "tool", "text_delta": "tool payload",
        }}
        for frames, response, expected in (
            ([], "最終回答", "最終回答"),
            ([first, second], "最終回答", "最終回答"),
            ([reasoning, first, other, foreign, second], "", "根拠あり"),
            ([first, second], "  ", "根拠あり"),
            ([reasoning, other], "", ""),
        ):
            with self.subTest(response=response, expected=expected):
                terminal = {"event": "result", "result": {
                    "conversation_id": "fixture", "status": "SUCCESS", "response": response,
                    "usage": {"input_tokens": 8, "output_tokens": 12}, "num_turns": 1,
                }}
                lines = [*frames, terminal]
                script = f"import json\ninput()\nfor event in {lines!r}: print(json.dumps(event))"
                async with AntigravitySession(_mock_argv=mock(script)) as session:
                    turn = await session.turn("synthetic task")
                self.assertEqual(turn.response, expected)
                self.assertEqual(turn.delta.output, measured(12))
