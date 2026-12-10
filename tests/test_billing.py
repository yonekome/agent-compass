from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agent_compass.__main__ import main
from agent_compass.billing import BillingSettings, BillingState
from agent_compass.providers.common import Failure, ProviderError
from agent_compass.providers.copilot import CopilotProvider
from agent_compass.providers.copilot_quota import CopilotQuota, parse_account_usage


class BillingTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.settings = BillingSettings(self.directory / "billing")

    def test_local_confirmation_is_private_and_scoped_to_provider_and_account(self):
        self.settings.save("copilot", "Example", BillingState.USER_CONFIRMED)
        settings = BillingSettings(self.settings.directory)
        self.assertEqual(settings.path("copilot").stat().st_mode & 0o777, 0o600)
        self.assertEqual(settings.effective("copilot", "example"), BillingState.USER_CONFIRMED)
        self.assertEqual(settings.effective("antigravity", "example"), BillingState.UNVERIFIED)
        self.assertEqual(settings.effective("copilot", "different"), BillingState.UNVERIFIED)
        self.assertEqual(settings.effective("copilot", None), BillingState.UNVERIFIED)
        self.assertEqual(settings.effective("copilot", "example", BillingState.AUTOMATIC), BillingState.AUTOMATIC)
        self.assertEqual(settings.effective("copilot", "example", BillingState.PAID_ENABLED), BillingState.PAID_ENABLED)
        with self.assertRaises(ValueError):
            settings.save("copilot", "example", BillingState.AUTOMATIC)

    def test_cli_confirmation_paid_and_revocation_round_trip(self):
        def command(action, *options):
            buffer = StringIO()
            with patch.object(sys, "argv", ["agent-compass", "billing", action, "--provider", "copilot", *options]), (
                patch("agent_compass.__main__.BillingSettings", return_value=self.settings)
            ), redirect_stdout(buffer):
                self.assertEqual(main(), 0)
            return buffer.getvalue()

        self.assertIn("未確認", command("show"))
        self.assertIn("自動検証ではありません", command("confirm", "--account", "example"))
        self.assertIn("登録アカウント example", command("show"))
        self.assertIn("追加課金有効", command("paid", "--account", "example"))
        self.assertEqual(self.settings.effective("copilot", "example"), BillingState.PAID_ENABLED)
        self.assertIn("未確認", command("revoke"))
        self.assertIsNone(self.settings.read("copilot"))

    def test_invalid_local_settings_fail_closed(self):
        self.settings.save("copilot", "example", BillingState.USER_CONFIRMED)
        self.settings.path("copilot").write_text('{"account":"example","state":"automatic"}')
        self.assertEqual(self.settings.effective("copilot", "example"), BillingState.UNVERIFIED)

    def test_conflicting_identity_and_quota_account_are_rejected(self):
        report = parse_account_usage("Active account (credentials & quota) second (GitHub)\n"
                                     "Active account/provider usage\n0 / 200 AIC",
                                     "Signed in to https://github.com as first (GitHub).")
        self.assertIsNone(report.account)
        self.assertIsNone(report.account_host)

    async def test_live_runner_requires_current_identity_confirmation_and_remaining_credits(self):
        def report(account="example", host="github.com", used=1, failure=None):
            return CopilotQuota("GitHub Copilot", datetime.now(timezone.utc), authenticated=True,
                                account=account, account_host=host, monthly_limit=Decimal(200),
                                used=Decimal(used) if used is not None else None, failure=failure)

        provider = CopilotProvider(self.settings)
        runner = AsyncMock(return_value=subprocess.CompletedProcess([], 0,
                           b'{"type":"assistant.message","data":{"content":"updated"}}\n', b""))
        self.settings.save("copilot", "example", BillingState.USER_CONFIRMED)
        with patch.dict("os.environ", {"COPILOT_HOME": str(self.directory)}, clear=True), patch(
            "agent_compass.providers.copilot.shutil.which", return_value="/bin/copilot",
        ), patch.object(provider, "quota") as quota, patch("agent_compass.providers.copilot.run_cli", runner):
            for observed, expected in (
                (report(account="other"), Failure.BILLING_UNVERIFIED),
                (report(account=None), Failure.AUTH),
                (report(host=None), Failure.AUTH),
                (report(host="other.ghe.com"), Failure.AUTH),
                (report(used=None), Failure.UNAVAILABLE),
                (report(used=200), Failure.LIMIT),
                (report(failure=Failure.TIMEOUT), Failure.TIMEOUT),
            ):
                with self.subTest(expected=expected):
                    quota.return_value = observed
                    with self.assertRaises(ProviderError) as error:
                        await provider.edit(self.directory, "edit", ["README.md"])
                    self.assertEqual(error.exception.kind, expected)
                    runner.assert_not_awaited()
            quota.return_value = report()
            self.settings.save("copilot", "example", BillingState.PAID_ENABLED)
            with self.assertRaises(ProviderError) as error:
                await provider.edit(self.directory, "edit", ["README.md"])
            self.assertEqual(error.exception.kind, Failure.PAID_ENABLED)
            runner.assert_not_awaited()
            self.settings.save("copilot", "example", BillingState.USER_CONFIRMED)
            turn = await provider.edit(self.directory, "edit", ["README.md"])
            self.assertEqual(turn.response, "updated")
            runner.assert_awaited_once()
            self.assertEqual(quota.call_args.kwargs["env"], runner.call_args.kwargs["env"])
            self.assertEqual(quota.call_args.kwargs["executable"], runner.call_args.args[0][0])
