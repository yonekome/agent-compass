from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agent_compass.providers.common import Failure, ProviderError
from agent_compass.providers.copilot_quota import acp_usage, parse_account_usage, query_quota, terminal_usage


USAGE = """Active account (credentials & quota) example (GitHub)
Current session · all accounts used
AI Credits 0
Active account/provider usage
Plan■■■ 25% used • resets in 22 days
50.5 / 200 AIC
"""


class CopilotQuotaTests(IsolatedAsyncioTestCase):
    def test_monthly_credits_are_separate_from_session_credits(self):
        report = parse_account_usage(USAGE)
        self.assertTrue(report.authenticated)
        self.assertEqual(report.account, "example")
        self.assertIsNone(report.plan)
        self.assertEqual((report.monthly_limit, report.used, report.remaining),
                         (Decimal(200), Decimal("50.5"), Decimal("149.5")))
        self.assertEqual(report.buckets[0].remaining_fraction, Decimal("0.7475"))
        self.assertEqual(report.reset_in, "22 days")
        self.assertIsNone(report.buckets[0].resets_at)

    def test_partial_and_unrecognized_output(self):
        report = parse_account_usage("Active account/provider usage\nPlan 10% used • resets in 1 day",
                                     "Signed in to https://github.com as example (GitHub).")
        self.assertEqual(report.account, "example")
        self.assertIsNone(report.remaining)
        self.assertEqual(report.buckets[0].remaining_fraction, Decimal("0.9"))
        self.assertEqual(parse_account_usage("Session Usage\nRequests: 0 AI Credits").failure, Failure.UNAVAILABLE)
        self.assertEqual(parse_account_usage("", "Not signed in").failure, Failure.AUTH)

    async def test_acp_sends_only_advertised_information_commands(self):
        for commands in (["usage"], []):
            with self.subTest(commands=commands):
                updates = {"sessionId": "sample", "update": {"sessionUpdate": "available_commands_update",
                           "availableCommands": [{"name": name} for name in commands]}}
                frames = [
                    {"id": 1, "result": {"protocolVersion": 1}},
                    {"method": "session/update", "params": updates},
                    {"id": 2, "result": {"sessionId": "sample"}},
                    {"method": "session/update", "params": {"sessionId": "sample", "update": {
                        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": USAGE}}}},
                    {"id": 3, "result": {"stopReason": "end_turn"}},
                ]
                client = AsyncMock()
                client.receive.side_effect = frames
                with patch("agent_compass.providers.copilot_quota.JsonProcess.start", return_value=client):
                    report = await acp_usage("copilot", "/tmp")
                prompts = [call.args[0]["params"]["prompt"][0]["text"] for call in client.send.await_args_list
                           if call.args[0]["method"] == "session/prompt"]
                self.assertEqual(prompts, ["/usage"] if commands else [])
                self.assertEqual(report.account, "example" if commands else None)
                client.close.assert_awaited_once()

    async def test_partial_acp_uses_terminal_only_on_verified_version(self):
        session_only = parse_account_usage("Session Usage")
        total = parse_account_usage(USAGE, "Signed in to https://github.com as example (GitHub).")
        with patch("agent_compass.providers.copilot_quota.acp_usage", return_value=session_only), patch(
            "agent_compass.providers.copilot_quota.terminal_usage", return_value=total,
        ) as terminal:
            self.assertEqual(await query_quota("copilot", "1.0.123"), total)
            terminal.assert_called_once()
            self.assertEqual((await query_quota("copilot", "1.0.124")).failure, Failure.UNAVAILABLE)
            terminal.assert_called_once()
        with patch("agent_compass.providers.copilot_quota.acp_usage", return_value=total), patch(
            "agent_compass.providers.copilot_quota.terminal_usage",
        ) as terminal:
            self.assertEqual(await query_quota("copilot", "1.0.123"), total)
            terminal.assert_not_called()

    def test_terminal_does_not_submit_when_completion_changes(self):
        with patch("pty.openpty", return_value=(10, 11)), patch("fcntl.ioctl"), patch(
            "subprocess.Popen",
        ), patch("os.killpg"), patch("os.close"), patch("os.write") as write, patch(
            "select.select", side_effect=[([10], [], []), ([10], [], []), ([], [], [])],
        ), patch("os.read", side_effect=[
            "❯\nInteractive · Manual Approval · / commands".encode(),
            "❯ /usage\nUnknown completion".encode(),
        ]):
            with self.assertRaises(ProviderError):
                terminal_usage("copilot", "/tmp")
        write.assert_called_once_with(10, b"/usage")
