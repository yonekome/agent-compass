from contextlib import asynccontextmanager, closing, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from agent_compass.fixture import FixtureFactory
from agent_compass.history import command as history
from agent_compass.mcp import Server
from agent_compass.providers.antigravity import parse_quota, single_result, terminal_payload
from agent_compass.providers.common import Bucket, Failure, ProviderError, QuotaReport
from agent_compass.telemetry import Store, new_id


class FailureRecordingTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_persists_only_codes_and_old_rows_remain_readable(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "metrics.sqlite"
        store = self.enterContext(closing(Store(path)))
        attempts = (
            ProviderError(Failure.LIMIT), ProviderError(Failure.TIMEOUT),
            ProviderError(Failure.PROTOCOL), ProviderError(Failure.PROCESS),
            "", "PRIVATE_MALFORMED_BODY", "失敗: PRIVATE_EXPLANATION",
            "要確認: PRIVATE_ESCALATION",
            ProviderError(Failure.LIMIT, reason=Failure.BUDGET_EXHAUSTED),
        )
        turn = AsyncMock(side_effect=[
            item if isinstance(item, Exception) else SimpleNamespace(response=item, delta=None)
            for item in attempts
        ])

        @asynccontextmanager
        async def factory(*_):
            yield SimpleNamespace(turn=turn)

        server = Server(store, factory)
        self.addAsyncCleanup(server.close)
        old = new_id()
        store.append(server.run, server.connection, "A", old, "delegation", {
            "delegate_result": None, "status": "failed",
        })
        normal = (await server.call("session", {"action": "open", "condition": "A"}))[0]["session_id"]
        light = (await server.call("session", {"action": "open", "condition": "C"}))[0]["session_id"]
        for index, code in enumerate((
            "limit", "timeout", "protocol", "process", "empty_response",
            "invalid_report", "unknown", None, "budget_exhausted",
        )):
            with self.subTest(code=code):
                job, *_ = await server.call("delegate", {
                    "session_id": light if index == 5 else normal,
                    "instruction": "PRIVATE_PROMPT", "success_criteria": "fixture",
                })
                response, *_ = await server.call("metrics", {"work_id": job["work_id"]})
                row, = response["records"]
                self.assertEqual(row["metrics"]["failure"], code)
                expected_error = "limit" if index == 8 else code if index < 6 else None
                self.assertEqual(job["error"], expected_error)
                self.assertNotIn("PRIVATE_", str(row))

        self.assertEqual(turn.await_count, len(attempts))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(history(["--db", str(path)]), 0)
        for label in (
            "利用上限到達", "タイムアウト", "応答形式エラー", "CLIの起動失敗または異常終了",
            "応答本文なし", "報告形式エラー", "原因不明", "未取得", "ローカル試行上限到達",
        ):
            self.assertIn(f"失敗理由 {label}", output.getvalue())
        self.assertIn(old, output.getvalue())
        self.assertNotIn("PRIVATE_", output.getvalue())
        self.assertNotIn("failure", store.read(server.run, work=old)[0]["metrics"])

    async def test_quota_distinguishes_exhausted_and_missing_readings(self):
        fixture = FixtureFactory(1)
        now = datetime.now(timezone.utc)
        for buckets, failure, expected in (
            ((), None, Failure.UNKNOWN),
            ((Bucket("week", None, None),), None, Failure.UNKNOWN),
            ((Bucket("week", Decimal(0), None),), None, Failure.LIMIT),
            ((), Failure.TIMEOUT, Failure.TIMEOUT),
        ):
            provider = Mock(quota=AsyncMock(return_value=QuotaReport("Antigravity", now, buckets, failure=failure)))
            with self.subTest(expected=expected), self.assertRaises(ProviderError) as result:
                await fixture.check_quota(provider)
            self.assertEqual(result.exception.kind, expected)
            provider.quota.assert_awaited_once()

    def test_provider_errors_require_evidence_for_specific_causes(self):
        for output, exit_code, expected in (
            (b"PRIVATE_LOG", 9, Failure.PROCESS),
            (b"PRIVATE_LOG", 0, Failure.JSON),
            ({"status": "ERROR", "error": {"code": 429}}, 9, Failure.LIMIT),
            ({"status": "ERROR", "error": "PRIVATE_PROVIDER_ERROR"}, 0, Failure.UNKNOWN),
            ({"status": "SUCCESS", "conversation_id": "test", "response": []}, 0, Failure.PROTOCOL),
        ):
            with self.subTest(expected=expected), self.assertRaises(ProviderError) as result:
                single_result(output, exit_code, 0.0)
            self.assertEqual(result.exception.kind, expected)
        with self.assertRaises(ProviderError) as result:
            terminal_payload({"event": "error", "error": "PRIVATE_PROVIDER_ERROR"})
        self.assertEqual(result.exception.kind, Failure.UNKNOWN)
        with self.assertRaises(ProviderError) as result:
            parse_quota({"status": "ERROR", "error": "PRIVATE_QUOTA_ERROR"})
        self.assertEqual(result.exception.kind, Failure.UNKNOWN)
        self.assertEqual(single_result({"status": "SUCCESS", "conversation_id": "test"}, 0, 0.0).response, "")
