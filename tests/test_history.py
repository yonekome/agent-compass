from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_compass.__main__ import main
from agent_compass.measurement import Evidence, Reading, UNAVAILABLE, Usage, measured
from agent_compass.telemetry import Store, new_id, token_record


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "測定 ?.sqlite"
        self.run_id, self.connection = new_id(), new_id()

    def append(self, store, kind, day, **metrics):
        work = new_id()
        now = datetime(2026, 12, day, 2, 3, 4, tzinfo=timezone.utc)
        with patch("agent_compass.telemetry.datetime") as clock:
            clock.now.return_value = now
            store.append(self.run_id, self.connection, None, work, kind, metrics)
        return work

    def invoke(self, *options, command="history"):
        output, errors = StringIO(), StringIO()
        with (
            patch.object(sys, "argv", ["agent-compass", command, "--db", str(self.db), *options]),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            code = main()
        return code, output.getvalue(), errors.getvalue()

    def rate(self, work, rating, reviewer, *options):
        return self.invoke("--work-id", work, "--rating", rating, "--reviewer", reviewer,
                           *options, command="rate")

    def test_registers_and_replaces_quality_independently_of_execution(self):
        with closing(Store(self.db)) as store:
            work = self.append(store, "native_direct", 9, failure=None)
            other = self.append(store, "delegation", 8, delegate_result=None)
            measurements = store.read()
        code, output, errors = self.rate(work, "rejected", "main_ai", "--reason", "要件不足\n再確認済み",
                                         "--rework-count", "0")
        self.assertEqual((code, errors), (0, ""))
        self.assertIn(work, output)
        self.assertEqual(self.rate(other, "minor_changes", "user")[0], 0)
        before = self.db.read_bytes()
        code, output, errors = self.invoke("--limit", "1")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertNotIn(other, output)
        for line in ("実行結果 成功（実測）", "成果物の品質 採用不可", "評価者 メインAI",
                     r"評価理由 要件不足\n再確認済み", "手直し回数 0回"):
            self.assertIn(line, output)
        self.assertEqual(self.rate(work, "unrated", "user")[0], 0)
        _, output, _ = self.invoke()
        self.assertIn("実行結果 成功（実測）\n  成果物の品質 未評価\n    評価者 利用者", output)
        self.assertIn("実行結果 失敗（実測）\n  成果物の品質 軽微な修正\n    評価者 利用者", output)
        self.assertNotIn("評価理由", output)
        self.assertNotIn("手直し回数", output)
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual(store.read(), measurements)

    def test_quality_registration_rejects_missing_database_and_non_work_ids(self):
        self.assertEqual(self.rate(new_id(), "no_changes", "user")[0], 1)
        self.assertFalse(self.db.exists())
        with closing(Store(self.db)) as store:
            non_work = self.append(store, "case", 9, passed=True)
        before = self.db.read_bytes()
        for work in (non_work, new_id()):
            with self.subTest(work=work):
                self.assertEqual(self.rate(work, "no_changes", "user"),
                                 (1, "", "指定した作業IDの委託履歴がありません\n"))
        self.assertEqual(self.db.read_bytes(), before)

    def test_quality_registration_validates_id_reviewer_rating_and_count(self):
        for work, rating, reviewer, options in (
            ("invalid", "no_changes", "user", ()),
            (new_id(), "no_changes", "antigravity", ()),
            (new_id(), "passed", "user", ()),
            (new_id(), "minor_changes", "user", ("--rework-count", "-1")),
            (new_id(), "minor_changes", "user", ("--rework-count", str(2**63))),
        ):
            with self.subTest(work=work, rating=rating, reviewer=reviewer, options=options):
                with self.assertRaises(SystemExit) as result:
                    self.rate(work, rating, reviewer, *options)
                self.assertEqual(result.exception.code, 2)
        self.assertFalse(self.db.exists())

    def test_orders_by_timestamp_then_record_sequence_and_limits_after_filter(self):
        with closing(Store(self.db)) as store:
            first = self.append(store, "native_direct", 9, failure=None)
            excluded = self.append(store, "quota_observation", 10)
            older = self.append(store, "delegation", 8)
            second = self.append(store, "delegation", 9)
        before = self.db.read_bytes()
        code, output, errors = self.invoke("--provider", "antigravity", "--limit", "2")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertLess(output.index(second), output.index(first))
        self.assertNotIn(older, output)
        self.assertNotIn(excluded, output)
        self.assertEqual(output.count("Provider Antigravity"), 2)
        self.assertEqual(self.invoke("--provider", "codex"), (0, "該当する委託履歴はありません。\n", ""))

    def test_direct_failure_and_measured_optional_metrics(self):
        usage = Usage(measured(1234), measured(0), measured(9), measured(2))
        with closing(Store(self.db)) as store:
            work = self.append(
                store, "native_direct", 9, model="gemini-4-hydrogen-low", elapsed_seconds=1.25,
                elapsed_evidence="measured", failure="scope_violation", changed_files=0,
                tokens=token_record(usage, "antigravity_json"),
            )
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (0, ""))
        for line in (
            "委託日時 2026-12-09 02:03:04", f"作業ID {work}", "モデル gemini-4-hydrogen-low",
            "実行結果 失敗（実測）", "実行時間 1.25秒（実測）", "変更ファイル数 0件（実測）",
            "失敗理由 許可範囲外の変更", "入力（非キャッシュ） 1,234（実測）",
            "入力（キャッシュ） 0（実測）", "出力 9（実測）", "推論出力 2（実測）",
            "成果物の品質 未評価",
        ):
            self.assertIn(line, output)
        self.assertNotIn("Codex トークン", output)

    def test_delegation_outcome_and_token_evidence_without_private_fields(self):
        agy = Usage(measured(10), UNAVAILABLE, measured(3))
        codex = Usage(Reading(20, Evidence.ESTIMATED), UNAVAILABLE, UNAVAILABLE)
        with closing(Store(self.db)) as store:
            self.append(
                store, "delegation", 9, status="failed", delegate_result={"bytes": 12},
                elapsed_seconds=2, elapsed_evidence="estimated",
                delegate_tokens=token_record(agy, "antigravity_stream"),
                caller_tokens=token_record(codex, "codex_session_jsonl"),
                instruction="PRIVATE_INSTRUCTION", raw_log="PRIVATE_LOG",
                credentials="PRIVATE_KEY", model="bad\nPRIVATE_PAYLOAD",
            )
        _, output, _ = self.invoke()
        self.assertIn("実行結果 成功（実測）", output)
        self.assertIn("実行時間 2.00秒（推定）", output)
        self.assertIn("Antigravity トークン\n    入力（非キャッシュ） 10（実測）", output)
        self.assertIn("Codex トークン（委託元）\n    入力（非キャッシュ） 20（推定）", output)
        self.assertIn("入力（キャッシュ） 未取得", output)
        self.assertIn("モデル 未取得", output)
        self.assertNotIn("30（", output)
        self.assertNotIn("PRIVATE_", output)

    def test_legacy_missing_fields_and_unknown_failure_reason(self):
        with closing(Store(self.db)) as store:
            self.append(store, "native_direct", 9, failure="PRIVATE_RAW_ERROR")
            self.append(store, "delegation", 8)
            self.append(store, "delegation", 7, delegate_result=None)
        _, output, _ = self.invoke()
        self.assertIn("実行結果 未取得", output)
        self.assertIn("実行時間 未取得", output)
        self.assertIn("変更ファイル数 未取得", output)
        self.assertIn("Antigravity トークン 未取得", output)
        self.assertEqual(output.count("失敗理由 未取得"), 2)
        self.assertEqual(output.count("成果物の品質 未評価"), 3)
        self.assertNotIn("PRIVATE_RAW_ERROR", output)

    def test_missing_database_and_invalid_limits(self):
        code, output, errors = self.invoke()
        self.assertEqual((code, output, errors), (1, "", "計測SQLiteを読み取れません\n"))
        self.assertFalse(self.db.exists())
        for limit in ("0", "-1", str(2**63)):
            with self.subTest(limit=limit), self.assertRaises(SystemExit) as result:
                self.invoke("--limit", limit)
            self.assertEqual(result.exception.code, 2)
