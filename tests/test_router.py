from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_compass.providers.common import Bucket, QuotaReport
from agent_compass.router import Route, TaskFacts, quota_from_observation, recommend
from agent_compass.telemetry import Store, new_id


NOW = datetime(2026, 12, 6, 19, 41, 51, tzinfo=timezone.utc)
INDEPENDENT = TaskFacts(
    safe=True, mechanical=False, size="large", context="low", independent=True,
    verifiable=True, handoff_burden="low", downstream_ai=False,
    delegate_available=True, delegate_safe=True,
)


def quota(value, *, observed=NOW):
    return QuotaReport("test", observed, (Bucket("週間", Decimal(value), None),))


class RouterTests(unittest.TestCase):
    def test_route_matrix(self):
        cases = (
            ("Python", TaskFacts(safe=True, mechanical=True), None, None, Route.PYTHON),
            ("small", replace(INDEPENDENT, size="small"), quota(".03"), quota(".80"), Route.DIRECT),
            ("large with healthy main", INDEPENDENT, quota(".80"), quota(".80"), Route.DIRECT),
            ("large with constrained main", INDEPENDENT, quota(".03"), quota(".80"), Route.DELEGATE),
            ("continuation", replace(INDEPENDENT, context="high"), quota(".03"), quota(".80"), Route.DIRECT),
            ("main exhausted", INDEPENDENT, quota("0"), quota(".80"), Route.DELEGATE),
            ("needs main afterwards", replace(INDEPENDENT, downstream_ai=True), quota(".03"), quota(".80"), Route.HANDOFF),
            ("main exhausted and needed later", replace(INDEPENDENT, downstream_ai=True), quota("0"), quota(".80"), Route.HOLD),
            ("delegate exhausted", INDEPENDENT, quota(".03"), quota("0"), Route.DIRECT),
            ("both exhausted", INDEPENDENT, quota("0"), quota("0"), Route.HOLD),
            ("delegate environment unsafe", replace(INDEPENDENT, delegate_safe=False), quota("0"), quota(".80"), Route.HOLD),
            ("unknown safety", replace(INDEPENDENT, safe=None), quota(".80"), quota(".80"), Route.HOLD),
            ("unknown task type", TaskFacts(safe=True), quota(".80"), quota(".80"), Route.HOLD),
        )
        for name, task, main, delegate, expected in cases:
            with self.subTest(name=name):
                result = recommend(task, main=main, delegate=delegate, now=NOW)
                self.assertEqual(result.route, expected)
                self.assertTrue(result.reasons and result.references and result.limits)

    def test_stale_or_missing_observation_and_incomplete_facts(self):
        old = quota(".50", observed=NOW - timedelta(minutes=6))
        output = recommend(INDEPENDENT, main=old, delegate=quota(".8"), now=NOW)
        self.assertEqual(output.route, Route.HOLD)
        self.assertIn("メインAIの有効な利用枠観測", output.missing)
        output = recommend(replace(INDEPENDENT, verifiable=None), main=quota("0"),
                           delegate=None, now=NOW)
        self.assertEqual(output.route, Route.HOLD)
        self.assertIn("成果物の検証可能性", output.missing)
        self.assertIn("委託先の有効な利用枠観測", output.missing)
        expired = QuotaReport("Codex", NOW - timedelta(seconds=20), (Bucket("5時間", Decimal(".12"), NOW),))
        self.assertEqual(recommend(INDEPENDENT, main=expired, delegate=None, now=NOW).route, Route.HOLD)

    def test_benchmark_account_snapshots_do_not_imply_delegation(self):
        # Reported after the v0.0.1 S/A/C benchmark, considered at that time.
        main = quota_from_observation({"provider": "Codex", "observed_at": "2026-12-06T19:41:47Z",
                                      "buckets": [{"remaining_fraction": "0.28"}, {"remaining_fraction": "0.89"}]})
        delegate = quota_from_observation({"provider": "Antigravity", "observed_at": "2026-12-06T19:41:50Z",
                                          "buckets": [{"remaining_fraction": "0.8476719856262207"}]})
        output = recommend(INDEPENDENT, main=main, delegate=delegate, now=NOW)
        self.assertEqual(output.route, Route.DIRECT)
        self.assertEqual(output.references["main_quota"]["minimum_remaining_fraction"], "0.28")
        self.assertEqual(recommend(INDEPENDENT, main=main, delegate=delegate,
                                   now=NOW + timedelta(days=1)).route, Route.HOLD)

    def test_cli_reads_mcp_quota_observations_without_changing_database(self):
        from agent_compass.providers.common import utcnow

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "metrics.sqlite"
            db = Store(path)
            run, scope = new_id(), new_id()
            db.append(run, scope, None, None, "quota_observation", {
                "reports": [{"provider": "Codex", "observed_at": utcnow().isoformat(),
                             "buckets": [{"label": "週間", "remaining_fraction": "0.50"}]}],
            })
            db.close()
            before = path.read_bytes()
            output = subprocess.run(
                [sys.executable, "-m", "agent_compass", "route", "-", "--db", str(path), "--run", run],
                input=json.dumps({"task": {"safe": True, "mechanical": False}}),
                capture_output=True, text=True, check=True, timeout=5,
            )
            result = json.loads(output.stdout)
            self.assertEqual(result["route"], Route.DIRECT)
            self.assertEqual(path.read_bytes(), before)


class MultiProviderRouterTests(unittest.TestCase):
    def observation(self, provider, fraction, **fields):
        return {
            "provider": provider, "observed_at": NOW.isoformat(),
            "buckets": [{"label": "月間" if provider == "GitHub Copilot" else "週間",
                         "remaining_fraction": fraction}],
            **fields,
        }

    def test_fixed_tie_break_and_historical_quality_is_not_a_ranking(self):
        from agent_compass.router import recommend_providers

        observations = {
            "codex": self.observation("Codex", ".02"),
            "antigravity": self.observation("Antigravity", ".11", billing_state="user_confirmed"),
            "copilot": self.observation("GitHub Copilot", ".99", billing_state="user_confirmed",
                                        eligibility_failure=None, remaining_aic="198"),
        }
        history = {"antigravity": [{"rating": "major_changes"}],
                   "copilot": [{"rating": "no_changes"}]}
        result = recommend_providers(INDEPENDENT, observations, now=NOW, history=history)
        self.assertEqual((result.route, result.provider), (Route.DELEGATE, "antigravity"))
        self.assertEqual(result.references["history"], history)
        self.assertTrue(any("性能差" in entry for entry in result.uncertainty))
        direct = recommend_providers(replace(INDEPENDENT, difficulty="high"), observations, now=NOW)
        self.assertEqual((direct.route, direct.provider), (Route.DIRECT, "codex"))

    def test_delegate_exclusions_and_copilot_fallback(self):
        from agent_compass.router import recommend_providers

        observations = {
            "codex": self.observation("Codex", "0"),
            "antigravity": self.observation("Antigravity", ".9", authenticated=False,
                                            billing_state="paid_enabled"),
            "copilot": self.observation("GitHub Copilot", ".9", billing_state="user_confirmed",
                                        eligibility_failure=None, remaining_aic="180"),
        }
        output = recommend_providers(INDEPENDENT, observations, now=NOW)
        self.assertEqual(output.provider, "copilot")
        self.assertIn("認証異常", output.exclusions["antigravity"])
        self.assertIn("課金防止: paid_enabled", output.exclusions["antigravity"])
        for override in (
            {"remaining_aic": None}, {"remaining_aic": "0"}, {"billing_state": "unverified"},
            {"eligibility_failure": "auth"},
            {"observed_at": (NOW - timedelta(minutes=6)).isoformat()},
            {"buckets": [{"label": "月間", "remaining_fraction": ".9", "resets_at": NOW.isoformat()}]},
        ):
            with self.subTest(override=override):
                blocked = {**observations, "copilot": {**observations["copilot"], **override}}
                output = recommend_providers(INDEPENDENT, blocked, now=NOW)
                self.assertEqual(output.route, Route.HOLD)
                self.assertIsNone(output.provider)
                self.assertTrue(output.exclusions["copilot"])

    def test_cli_merges_single_provider_cache_and_loads_quality_history(self):
        from agent_compass.providers.common import utcnow
        from agent_compass.quality import Assessment

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "metrics.sqlite"
            store = Store(path)
            run, connection, work = new_id(), new_id(), new_id()
            for report in (
                self.observation("Codex", ".02"),
                self.observation("GitHub Copilot", ".9", billing_state="user_confirmed",
                                 eligibility_failure=None, remaining_aic="180"),
            ):
                report["observed_at"] = utcnow().isoformat()
                store.append(run, connection, None, None, "quota_observation", {"reports": [report]})
            store.append(run, connection, None, work, "native_direct", {
                "provider": "copilot", "elapsed_seconds": 42, "failure": None,
                "tokens": {"models": {}}, "nano_ai_units": None,
            })
            store.record_quality(work, Assessment("minor_changes", "main_ai", None, 1))
            store.close()
            before = path.read_bytes()
            output = subprocess.run(
                [sys.executable, "-m", "agent_compass", "route", "-", "--db", str(path)],
                input=json.dumps({"task": INDEPENDENT.__dict__}),
                capture_output=True, text=True, check=True, timeout=5,
            )
            result = json.loads(output.stdout)
            self.assertEqual(result["provider"], "copilot")
            record, = result["references"]["history"]["copilot"]
            self.assertEqual((record["rating"], record["rework_count"], record["elapsed"]["value"]),
                             ("minor_changes", 1, 42))
            self.assertEqual(path.read_bytes(), before)

    def test_optimization_modes_adjust_existing_decisions(self):
        from agent_compass.router import Mode, Policy, recommend_providers

        observations = {
            "codex": self.observation("Codex", ".15"),
            "antigravity": self.observation("Antigravity", ".15", billing_state="user_confirmed"),
        }
        task = replace(INDEPENDENT, difficulty="medium")

        def route(facts, mode):
            result = recommend_providers(facts, observations, now=NOW, policy=Policy(mode=mode))
            self.assertEqual(result.mode, mode)
            self.assertGreaterEqual(len(result.reasons), 2)
            return result.route

        default = recommend_providers(task, observations, now=NOW)
        self.assertEqual(default.mode, Mode.BALANCED)
        self.assertEqual(route(task, Mode.BALANCED), default.route)
        self.assertEqual(default.route, Route.DIRECT)
        self.assertEqual(route(task, Mode.SAVINGS), Route.DELEGATE)
        self.assertEqual(route(replace(task, size="small"), Mode.SAVINGS), Route.DIRECT)
        observations["codex"] = self.observation("Codex", ".03")
        self.assertEqual(route(INDEPENDENT, Mode.QUALITY), Route.DIRECT)
        self.assertEqual(route(task, Mode.QUALITY), Route.DELEGATE)
        self.assertEqual(route(task, Mode.SPEED), Route.DIRECT)
        self.assertEqual(route(replace(task, delegation_faster=True, downstream_ai=True), Mode.SPEED), Route.HANDOFF)
        self.assertEqual(route(replace(task, delegation_faster=True, handoff_burden="high"), Mode.SPEED),
                         Route.DIRECT)
        observations["codex"] = self.observation("Codex", "0")
        self.assertEqual(route(INDEPENDENT, Mode.QUALITY), Route.HOLD)
        self.assertEqual(route(task, Mode.SPEED), Route.DELEGATE)

    def test_modes_do_not_bypass_safety_auth_quota_or_billing(self):
        from agent_compass.router import Mode, Policy, recommend_providers

        task = replace(INDEPENDENT, difficulty="low", delegation_faster=True)
        codex = self.observation("Codex", "0")
        copilot = self.observation("GitHub Copilot", ".9", billing_state="user_confirmed",
                                   eligibility_failure=None, remaining_aic="180")
        for mode in Mode:
            policy = Policy(mode=mode)
            for fault in (
                {"billing_state": "paid_enabled"}, {"billing_state": "unverified"},
                {"authenticated": False}, {"eligibility_failure": "auth"},
                {"remaining_aic": None}, {"buckets": [{"remaining_fraction": "0"}]},
                {"observed_at": (NOW - timedelta(minutes=6)).isoformat()},
            ):
                with self.subTest(mode=mode, fault=fault):
                    output = recommend_providers(task, {"codex": codex, "copilot": {**copilot, **fault}},
                                                 now=NOW, policy=policy)
                    self.assertEqual(output.route, Route.HOLD)
                    self.assertIn("copilot", output.exclusions)
            for facts in (replace(task, safe=False), replace(task, delegate_safe=False),
                          replace(task, downstream_ai=True)):
                output = recommend_providers(facts, {"codex": codex, "copilot": copilot}, now=NOW, policy=policy)
                self.assertEqual(output.route, Route.HOLD)

    def test_cli_persists_mode_and_temporary_override(self):
        import os

        with tempfile.TemporaryDirectory() as folder:
            env = {**os.environ, "XDG_CONFIG_HOME": folder}

            def run(*args, input=None, check=True):
                return subprocess.run([sys.executable, "-m", "agent_compass", *args], input=input,
                                      env=env, capture_output=True, text=True, check=check, timeout=5)

            self.assertEqual(run("route-mode", "show").stdout.strip(), "balanced")
            self.assertEqual(list(Path(folder).iterdir()), [])
            self.assertEqual(run("route-mode", "set", "quality").stdout.strip(), "quality")
            self.assertNotEqual(run("route-mode", "set", "invalid", check=False).returncode, 0)
            task = json.dumps({"task": {"safe": True, "mechanical": True}})
            self.assertEqual(json.loads(run("route", "-", input=task).stdout)["mode"], "quality")
            self.assertEqual(json.loads(run("route", "-", "--mode", "speed", input=task).stdout)["mode"], "speed")
            self.assertEqual(run("route-mode", "show").stdout.strip(), "quality")
