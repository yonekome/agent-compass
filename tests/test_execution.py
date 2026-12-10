"""Execution policy regression tests. All CLI entry points are mocked."""

from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from agent_compass.fixture import Execution, FIXTURE_MODEL, FixtureFactory
from agent_compass.providers.common import Bucket, Failure, ProviderError, QuotaReport
from agent_compass.telemetry import Frames


class ExecutionTests(IsolatedAsyncioTestCase):
    def test_native_requires_explicit_permission(self):
        self.assertEqual(FixtureFactory(1).execution, Execution.ISOLATED)
        with self.assertRaises(ValueError):
            FixtureFactory(1, execution=Execution.NATIVE)

    async def test_isolation_failure_never_calls_native(self):
        factory = FixtureFactory(1)
        with (
            patch("agent_compass.fixture.os.geteuid", return_value=1000),
            patch("agent_compass.fixture.shutil.which", return_value="/mock/agy"),
            patch("agent_compass.fixture.isolated_launch", side_effect=ProviderError(Failure.WORKSPACE)),
            patch("agent_compass.fixture.native_launch") as native,
        ):
            with self.assertRaises(ProviderError):
                async with factory(FIXTURE_MODEL, Frames()):
                    self.fail("unexpected session")
            native.assert_not_called()

    async def test_native_uses_dummy_cwd_shared_transport_and_turn_budget(self):
        factory = FixtureFactory(1, execution=Execution.NATIVE, allow_native=True)
        process = Mock()
        process.send = AsyncMock()
        process.receive = AsyncMock(return_value={"event": "result", "result": {
            "conversation_id": "fixture", "status": "SUCCESS", "response": "answer",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }})
        process.close = AsyncMock()
        report = QuotaReport("Antigravity", datetime.now(timezone.utc), (
            Bucket("週間", Decimal("0.75"), None),
        ))
        meter = Frames()
        with (
            patch.dict(os.environ, {"HOME": "/example/home", "XDG_CONFIG_HOME": "/example/config",
                                    "OPENAI_API_KEY": "mock-key"}, clear=True),
            patch("agent_compass.fixture.os.geteuid", return_value=1000),
            patch("agent_compass.fixture.shutil.which", return_value="/mock/agy"),
            patch("agent_compass.fixture.AntigravityProvider") as quota,
            patch("agent_compass.fixture.JsonProcess.start", new=AsyncMock(return_value=process)) as open_process,
        ):
            quota.return_value.quota = AsyncMock(return_value=report)
            async with factory(FIXTURE_MODEL, meter) as session:
                argv, = open_process.call_args.args
                kwargs = open_process.call_args.kwargs
                self.assertEqual(argv[0], "/mock/agy")
                self.assertIn("--sandbox", argv)
                self.assertNotIn("--dangerously-skip-permissions", argv)
                self.assertEqual(argv[-2:], ("--effort", "low"))
                self.assertIs(kwargs["frames"], meter)
                self.assertEqual(kwargs["env"]["HOME"], "/example/home")
                self.assertEqual(kwargs["env"]["XDG_CONFIG_HOME"], "/example/config")
                self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
                cwd = kwargs["cwd"]
                self.assertTrue(cwd.name.startswith("agent-compass-native-"))
                self.assertEqual(list(cwd.iterdir()), [cwd / "sample"])
                self.assertEqual(quota.call_args.kwargs["cwd"], cwd)
                self.assertEqual((await session.turn("synthetic task")).response, "answer")
                with self.assertRaises(ProviderError) as error:
                    await session.turn("unexpected second turn")
                self.assertEqual(error.exception.kind, Failure.LIMIT)
            self.assertFalse(Path(cwd).exists())
            process.send.assert_awaited_once()
            process.close.assert_awaited_once()

    async def test_native_refuses_unavailable_quota_before_launch(self):
        factory = FixtureFactory(1, execution=Execution.NATIVE, allow_native=True)
        with (
            patch("agent_compass.fixture.os.geteuid", return_value=1000),
            patch("agent_compass.fixture.shutil.which", return_value="/mock/agy"),
            patch("agent_compass.fixture.AntigravityProvider") as quota,
            patch("agent_compass.fixture.JsonProcess.start", new=AsyncMock()) as start,
        ):
            quota.return_value.quota = AsyncMock(return_value=QuotaReport(
                "Antigravity", datetime.now(timezone.utc), failure=Failure.TIMEOUT,
            ))
            with self.assertRaises(ProviderError) as error:
                async with factory(FIXTURE_MODEL, Frames()):
                    self.fail("unexpected session")
            self.assertEqual(error.exception.kind, Failure.TIMEOUT)
            start.assert_not_awaited()


class SingleShotTests(IsolatedAsyncioTestCase):
    async def test_single_json_natural_exit_and_argv_measurement(self):
        import sys
        from agent_compass.providers.antigravity import AntigravitySingleShot

        script = """
import json, sys
assert sys.stdin.read() == ''
assert sys.argv[1] == '--print=ダミー'
print('diagnostic only', file=sys.stderr)
print(json.dumps({'status':'SUCCESS','response':'本文','conversation_id':'fixture',
      'usage':{'input_tokens':9,'output_tokens':7,'thinking_tokens':4}}, indent=2))
"""
        meter = Frames()
        turn = await AntigravitySingleShot((sys.executable, "-c", script), frames=meter).turn("ダミー")
        self.assertEqual(turn.response, "本文")
        self.assertEqual(turn.exit_code, 0)
        self.assertEqual(turn.delta.reasoning_output.value, 4)
        self.assertEqual(turn.delta.uncached_input_plus_output.value, 16)
        self.assertEqual(meter.sent_bytes, len("--print=ダミー".encode()) + 1)
        self.assertEqual(meter.received_frames, 1)

    async def test_single_json_timeout_and_invalid_output(self):
        import sys
        from agent_compass.providers.antigravity import AntigravitySingleShot

        for script, reason in (
            ("import time; time.sleep(3)", Failure.TIMEOUT),
            ("print('broken')", Failure.JSON),
            ("raise SystemExit(7)", Failure.PROCESS),
        ):
            with self.subTest(reason=reason):
                session = AntigravitySingleShot((sys.executable, "-c", script), timeout=0.2)
                with self.assertRaises(ProviderError) as error:
                    await session.turn("fixture")
                self.assertEqual(error.exception.kind, reason)
