from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_compass.__main__ import main
from agent_compass.providers.common import Bucket, Failure, QuotaReport
from agent_compass.quality import Assessment
from agent_compass.telemetry import Store, new_id


NOW = datetime(2026, 12, 9, 2, tzinfo=timezone.utc)
CODEX = QuotaReport("Codex", NOW, (Bucket("5時間", Decimal("0.70"), NOW + timedelta(hours=3)),))
ANTIGRAVITY = QuotaReport("Antigravity", NOW, (Bucket("週間 1", None, None),))


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "metrics.sqlite"
        self.run_id, self.connection = new_id(), new_id()

    def invoke(self, *args, antigravity=ANTIGRAVITY):
        output, errors = StringIO(), StringIO()
        with (
            patch.object(sys, "argv", ["agent-compass", "status", *args]),
            patch("agent_compass.__main__.CodexProvider.quota", return_value=CODEX) as codex,
            patch("agent_compass.__main__.AntigravityProvider.quota", return_value=antigravity) as agy,
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            code = main()
        return code, output.getvalue(), errors.getvalue(), (codex.await_count, agy.await_count)

    def add(self, store, kind, metrics, *, run=None, connection=None):
        work = new_id()
        store.append(run or self.run_id, connection or self.connection, None, work, kind, metrics)
        return work

    def test_cached_summary_and_json_distinguish_provider_states(self):
        from agent_compass.config import set_setting

        with closing(Store(self.db)) as store:
            work = self.add(store, "analysis", {"provider": "antigravity", "failure": "limit"})
            store.append(self.run_id, self.connection, None, None, "quota_observation", {"reports": [
                {"provider": "Codex", "failure": "limit", "buckets": [{"remaining_fraction": "0"}]},
                {"provider": "Antigravity", "failure": "process"},
                {"provider": "GitHub Copilot", "failure": "auth"},
            ]})
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.db.parent / "config")):
            project = self.db.parent
            set_setting(project, "delegate.antigravity", "disabled")
            opts = ("--cached", "--db", str(self.db), "--config-project", str(project))
            code, output, errors, calls = self.invoke(*opts)
            self.assertEqual((code, errors, calls), (0, "", (0, 0)))
            self.assertIn("Antigravity  利用不可 / 委託は設定で無効", output)
            self.assertIn(work, output)
            code, output, errors, calls = self.invoke(*opts, "--json")
        self.assertEqual((code, errors, calls), (0, "", (0, 0)))
        payload = json.loads(output)
        self.assertEqual(payload["quota_source"], "cached")
        states = {entry["provider"]: entry["state"] for entry in payload["providers"]}
        self.assertEqual(states, {"codex": "利用上限", "antigravity": "利用不可",
                                  "copilot": "認証エラー", "opencode": "未取得"})
        self.assertEqual(payload["recent_delegations"][0]["work_id"], work)

    def test_reports_both_providers_and_unavailable_metrics(self):
        code, output, errors, calls = self.invoke()
        self.assertEqual((code, errors, calls), (0, "", (1, 1)))
        self.assertIn("Codex\n  取得時刻 2026-12-09 02:00:00", output)
        self.assertIn("残量 70%（実測）\n    リセット 2026-12-09 05:00:00", output)
        self.assertIn("Antigravity\n  取得時刻 2026-12-09 02:00:00", output)
        self.assertIn("週間 1\n    残量 未取得\n    リセット 未取得", output)
        self.assertIn("委託回数 未取得", output)
        self.assertIn("実行成功率 未取得", output)
        self.assertIn("平均実行時間 未取得", output)
        self.assertIn("評価件数 未取得", output)

    def test_filters_and_counts_execution_independently_of_report_status(self):
        with closing(Store(self.db)) as store:
            for status in ("complete", "escalate", "failed"):
                self.add(store, "delegation", {
                    "status": status, "delegate_result": {"bytes": 10}, "elapsed_seconds": 2,
                    "caller_tokens": {"value": 1234}, "delegate_tokens": {"value": 4321},
                })
            self.add(store, "delegation", {
                "status": "failed", "delegate_result": None, "elapsed_seconds": 6,
                "rework_of": new_id(),
            })
            self.add(store, "native_direct", {"failure": None, "elapsed_seconds": 4})
            self.add(store, "native_direct", {"failure": "scope_violation"})
            self.add(store, "native_direct", {"elapsed_seconds": 999, "elapsed_evidence": "unavailable"})
            self.add(store, "mcp_tool_call", {"elapsed_seconds": 100})
            self.add(store, "case", {"passed": True})
            self.add(store, "native_direct", {"failure": None}, connection=new_id())
            self.add(store, "native_direct", {"failure": None}, run=new_id())
        before = self.db.read_bytes()
        code, output, errors, calls = self.invoke(
            "--db", str(self.db), "--run", self.run_id,
            "--connection", self.connection, "--provider", "codex",
        )
        self.assertEqual((code, errors, calls), (0, "", (1, 0)))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertIn("委託回数 7件（実測）", output)
        self.assertIn("実行成功率 66.7%（実測）", output)
        self.assertIn("成功 4 / 判定可能 6件", output)
        self.assertIn("判定未取得 1件", output)
        self.assertIn("平均実行時間 3.20秒（実測）", output)
        self.assertIn("集計対象 5 / 7件", output)
        self.assertIn("成果物の品質 未評価", output)
        self.assertIn("評価件数 0件", output)
        self.assertIn("未評価件数 7件", output)
        self.assertIn("成果物採用率 未評価", output)
        self.assertIn("修正不要率 未評価", output)
        self.assertIn("利用枠の節約効果 未評価", output)
        self.assertNotIn("5555", output)

    def test_quality_rates_use_current_evaluations_in_selected_scope(self):
        with closing(Store(self.db)) as store:
            for rating, kind in (("no_changes", "delegation"), ("minor_changes", "native_direct"),
                                 ("major_changes", "delegation"), ("rejected", "native_direct"),
                                 ("unrated", "delegation")):
                work = self.add(store, kind, {"delegate_result": {}, "failure": None})
                store.record_quality(work, Assessment("no_changes", "main_ai"))
                store.record_quality(work, Assessment(rating, "user", "QUALITY_REASON"))
            self.add(store, "delegation", {"passed": True, "delegate_result": {}, "quality": "no_changes"})
            for scope in ({"run": new_id()}, {"connection": new_id()}):
                work = self.add(store, "native_direct", {"failure": None}, **scope)
                store.record_quality(work, Assessment("rejected", "user"))
        before = self.db.read_bytes()
        code, output, errors, _ = self.invoke(
            "--db", str(self.db), "--run", self.run_id, "--connection", self.connection,
        )
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.db.read_bytes(), before)
        for line in ("実行成功率 100.0%（実測）", "評価件数 4件", "未評価件数 2件",
                     "成果物採用率 75.0%（3 / 評価済み 4件）", "修正不要率 25.0%（1 / 評価済み 4件）",
                     "利用枠の節約効果 未評価"):
            self.assertIn(line, output)
        self.assertNotIn("QUALITY_REASON", output)

    def test_all_runs_and_estimated_duration(self):
        with closing(Store(self.db)) as store:
            self.add(store, "delegation", {"elapsed_seconds": 2, "delegate_result": None})
            self.add(store, "native_direct", {
                "elapsed_seconds": 4, "elapsed_evidence": "estimated", "failure": None,
            }, run=new_id())
        code, output, _, _ = self.invoke("--db", str(self.db))
        self.assertEqual(code, 0)
        self.assertIn("委託回数 2件（実測）", output)
        self.assertIn("平均実行時間 3.00秒（推定）", output)

    def test_empty_store_differs_from_unreadable_store(self):
        with closing(Store(self.db)):
            pass
        code, output, _, _ = self.invoke("--db", str(self.db))
        self.assertEqual(code, 0)
        self.assertIn("委託回数 0件（実測）", output)
        missing = self.db.with_name("missing.sqlite")
        code, output, errors, _ = self.invoke("--db", str(missing))
        self.assertEqual(code, 1)
        self.assertIn("委託回数 未取得", output)
        self.assertIn("計測SQLiteを読み取れません", errors)
        self.assertFalse(missing.exists())

    def test_failed_quota_preserves_successful_provider(self):
        report = QuotaReport("Antigravity", NOW, failure=Failure.TIMEOUT)
        code, output, _, _ = self.invoke(antigravity=report)
        self.assertEqual(code, 1)
        self.assertIn("残量 70%（実測）", output)
        self.assertIn("Antigravity\n  取得時刻 未取得\n  照会時刻 2026-12-09 02:00:00", output)
        self.assertIn("利用枠 未取得\n  タイムアウト", output)

    def test_quota_cli_saves_successful_observation_for_router_and_skips_failures(self):
        from agent_compass.providers.common import utcnow
        from agent_compass.router import cached_observations

        with closing(Store(self.db)) as store:
            pass
        output, errors = StringIO(), StringIO()
        with (
            patch.object(sys, "argv", ["agent-compass", "quota", "--provider", "codex", "--db", str(self.db)]),
            patch("agent_compass.__main__.CodexProvider.quota", return_value=CODEX) as fetch,
            redirect_stdout(output), redirect_stderr(errors),
        ):
            self.assertEqual(main(), 0)
        fetch.assert_awaited_once()
        with closing(Store(self.db, readonly=True)) as store:
            observations = cached_observations(store)
            self.assertEqual(observations["codex"]["observed_at"], CODEX.observed_at.isoformat())
            count = len(store.read(kinds=("quota_observation",)))
        self.assertEqual(count, 1)
        failed = QuotaReport("Codex", utcnow(), failure=Failure.TIMEOUT)
        with (
            patch.object(sys, "argv", ["agent-compass", "quota", "--provider", "codex", "--db", str(self.db)]),
            patch("agent_compass.__main__.CodexProvider.quota", return_value=failed),
            redirect_stdout(StringIO()), redirect_stderr(StringIO()),
        ):
            self.assertEqual(main(), 1)
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual(len(store.read(kinds=("quota_observation",))), 1)
