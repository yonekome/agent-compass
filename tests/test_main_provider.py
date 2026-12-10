from dataclasses import replace
import io
import json
import subprocess
import sys
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

from agent_compass.__main__ import route_command
from agent_compass.analyze import preview, run_analysis
from agent_compass.direct import run_edit
from agent_compass.mcp import Server
from agent_compass.providers.common import utcnow
from agent_compass.router import Mode, Policy, Route, TaskFacts, recommend_providers


REQUEST = {"provider": "antigravity", "instruction": "summarize", "materials": {"log": "fixture"}}
TASK = TaskFacts(safe=True, mechanical=False, size="large", context="low", independent=True,
                 verifiable=True, handoff_burden="low", downstream_ai=False, delegate_available=True,
                 delegate_safe=True)


def observation(label, fraction, now, **fields):
    return {"provider": label, "observed_at": now.isoformat(), "billing_state": "user_confirmed",
            "buckets": [{"remaining_fraction": fraction}], **fields}


class MainProviderRoutingTests(TestCase):
    def test_savings_uses_selected_main_quota_and_excludes_self(self):
        now = utcnow()
        reports = {
            "codex": observation("Codex", ".99", now),
            "antigravity": observation("Antigravity", ".15", now),
            "copilot": observation("GitHub Copilot", ".99", now, remaining_aic="99", eligibility_failure=None),
        }
        options = dict(now=now, main_provider="antigravity", policy=Policy(mode=Mode.SAVINGS))
        result = recommend_providers(TASK, reports, **options)
        self.assertEqual((result.main_provider, result.route, result.provider),
                         ("antigravity", Route.DELEGATE, "copilot"))
        self.assertIn("自身", result.exclusions["antigravity"][0])
        self.assertIn("codex", result.exclusions)
        direct = recommend_providers(replace(TASK, size="small"), reports, **options)
        self.assertEqual((direct.route, direct.provider), (Route.DIRECT, "antigravity"))

    def test_main_requires_eligible_observations(self):
        now = utcnow()
        for provider, data in (
            ("antigravity", observation("Antigravity", ".99", now) | {"billing_state": "paid_enabled"}),
            ("antigravity", observation("Codex", ".99", now)),
            ("opencode", observation("OpenCode", ".99", now)),
            ("copilot", None),
        ):
            with self.subTest(provider=provider, observation=data):
                result = recommend_providers(TASK, {provider: data, "codex": observation("Codex", ".99", now)},
                                             now=now, main_provider=provider)
                self.assertEqual(result.route, Route.HOLD)

    def test_cli_analysis_rejects_self_delegation(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "agent_compass", "analyze", "preview",
             "--main-provider", "antigravity"],
            input=json.dumps(REQUEST), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("メインAI自身には委託できません", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_cli_selects_main_and_keeps_savings(self):
        now = utcnow()
        payload = {"task": {"safe": True, "mechanical": False},
                   "provider_quotas": {"antigravity": observation("Antigravity", ".9", now)}}
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", output):
            self.assertEqual(route_command(["-", "--main-provider", "antigravity", "--mode", "savings"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["main_provider"], result["provider"], result["mode"]),
                         ("antigravity", "antigravity", "savings"))


class MainProviderExecutionTests(IsolatedAsyncioTestCase):
    async def test_mcp_blocks_self_before_using_attempt_or_store(self):
        store = Mock()
        server = Server(store, Mock(), main_provider="antigravity", allow_analysis=True,
                        direct_project=Mock())
        self.assertNotIn("delegate", server.tools)
        for tool, request in (("analyze", REQUEST), ("direct_edit", {"instruction": "edit"})):
            with self.assertRaisesRegex(ValueError, "自身"):
                await server.call(tool, request)
        self.assertEqual(server.direct_remaining, 1)
        store.append.assert_not_called()

    async def test_approval_scope_and_native_edit_guard(self):
        old = preview(REQUEST)
        current = preview(REQUEST, main_provider="copilot")
        store = Mock()
        self.assertNotEqual(old["review_sha256"], current["review_sha256"])
        changed_delegate = preview({**REQUEST, "provider": "opencode"})
        for changed in (current, changed_delegate):
            with self.assertRaisesRegex(ValueError, "承認ハッシュ"):
                await run_analysis(changed, old["review_sha256"], store)
        with self.assertRaisesRegex(ValueError, "自身"):
            await run_edit(Mock(), "edit", store, main_provider="antigravity")
        store.check_append.assert_not_called()
        store.append.assert_not_called()
