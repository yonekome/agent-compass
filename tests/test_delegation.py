from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
import unittest

from agent_compass.delegation import (
    CommonContext, Delegation, Mode, Model, Size, Status, Task, comparison_conditions,
)
from agent_compass.measurement import Evidence, Reading, UNAVAILABLE, Usage, measured
from agent_compass.providers.antigravity import Turn
from agent_compass.providers.common import Failure, ProviderError


MODEL = Model("gemini-4-hydrogen-low", "low")
TASK = Task("依存関係を確認", "設定箇所を特定")
COMMON = CommonContext("ダミー環境", ("読み取りのみ", "読み取りのみ"))
TOKENS = Usage(measured(5), measured(3), measured(2))
REPORT = json.dumps({
    "status": "complete", "conclusion": "設定あり", "evidence": ["a.txt:2"],
    "details": {"根拠": "設定の技術情報", "手順": "再現手順"},
}, ensure_ascii=False)


class MockProvider:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.prompts = []
        self.sessions = []
        self.closed = 0

    @asynccontextmanager
    async def open(self, model):
        self.sessions.append(model)
        try:
            yield self
        finally:
            self.closed += 1

    async def turn(self, prompt):
        self.prompts.append(prompt)
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return Turn("mock", answer, TOKENS, TOKENS, 0.1)


class DelegationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.conditions = comparison_conditions(MODEL)

    async def test_matrix_keeps_model_effort_and_task_while_isolating_sessions(self):
        prep_prompts = []
        for label, condition in self.conditions.items():
            with self.subTest(label=label):
                answer = "詳細な回答" if condition.mode == Mode.NORMAL else REPORT
                continued = label in ("B", "D")
                provider = MockProvider(*(["OK"] if continued else []), answer, answer)
                async with Delegation(condition, COMMON, provider.open, self.root) as engine:
                    if continued:
                        with self.assertRaises(RuntimeError):
                            await engine.submit(TASK)
                        priming = await engine.prime()
                        prep_prompts.append(provider.prompts[0])
                        self.assertEqual(priming.tokens, TOKENS)
                    jobs = [await engine.submit(TASK) for _ in range(2)]
                self.assertEqual(provider.sessions, [MODEL] * (1 if continued else 2))
                self.assertEqual(provider.closed, len(provider.sessions))
                for job, prompt in zip(jobs, provider.prompts[-2:], strict=True):
                    self.assertIn(TASK.instruction, prompt)
                    self.assertIn(TASK.success_criteria, prompt)
                    self.assertEqual(job.metrics.delegate_instruction, Size.of(prompt))
                    self.assertEqual(job.metrics.delegate_tokens, TOKENS)
                    self.assertEqual(job.metrics.status, Status.COMPLETE)
                    if label == "D":
                        self.assertNotIn(COMMON.context, prompt)
                        self.assertEqual(json.loads(prompt)["shared_ref"], "shared")
                    else:
                        self.assertIn(COMMON.context, prompt)
                        self.assertEqual(prompt.count("読み取りのみ"), 1)
        self.assertEqual(prep_prompts[0], prep_prompts[1])

    async def test_lightweight_saves_details_and_meters_selective_retrieval(self):
        provider = MockProvider(REPORT)
        estimated = Usage(Reading(9, Evidence.ESTIMATED), UNAVAILABLE, UNAVAILABLE)
        condition = self.conditions["C"]
        async with Delegation(condition, COMMON, provider.open, self.root) as engine:
            job = await engine.submit(TASK, caller_tokens=estimated)
            self.assertEqual(job.metrics.caller_tokens, estimated)
            self.assertEqual(job.metrics.delegate_result, Size.of(REPORT))
            self.assertEqual(job.metrics.returned_result, Size.of(job.result))
            self.assertEqual(job.metrics.python_added,
                             Size.of(provider.prompts[0]) - job.metrics.caller_instruction)
            self.assertGreater(job.metrics.caller_instruction.bytes,
                               job.metrics.caller_instruction.characters)
            self.assertEqual(json.loads(job.result)["evidence"], ["a.txt:2"])
            self.assertNotIn("再現手順", job.result)
            self.assertNotIn(job.result, repr(job))
        async with Delegation(condition, COMMON, provider.open, self.root) as reader:
            item = reader.retrieve(job.work_id, ("手順", "手順"))
            self.assertEqual(json.loads(item.payload)["details"], {"手順": "再現手順"})
            self.assertEqual(item.transfer.response_size, Size.of(item.payload))
            self.assertEqual(reader.followups(job.work_id).additional_round_trips, 1)
            self.assertEqual(reader.followups(job.work_id).additional_ai_round_trips, 0)
            self.assertEqual(reader.followups(job.work_id).retrievals, (item.transfer,))
            with self.assertRaises(KeyError):
                reader.retrieve("../outside", ("手順",))
            with self.assertRaises(KeyError):
                reader.retrieve(job.work_id, ("未登録",))
        self.assertEqual(len(provider.prompts), 1)

    async def test_escalation_failure_and_explicit_rework(self):
        escalation = json.dumps({
            "status": "escalate", "conclusion": "情報不足", "evidence": [],
            "details": {}, "escalation": "設定の世代を確認してください",
        }, ensure_ascii=False)
        provider = MockProvider(escalation, ProviderError(Failure.TIMEOUT), REPORT)
        async with Delegation(self.conditions["C"], COMMON, provider.open, self.root) as engine:
            first = await engine.submit(TASK)
            self.assertEqual(first.metrics.status, Status.ESCALATE)
            self.assertIn("設定の世代", first.result)
            failed = await engine.submit(TASK, rework_of=first.work_id)
            self.assertEqual(len(provider.prompts), 2)
            self.assertEqual(failed.metrics.status, Status.FAILED)
            self.assertEqual(failed.error, "timeout")
            self.assertIsNone(failed.metrics.delegate_tokens)
            self.assertEqual(engine.followups(first.work_id).reworks, 1)
            self.assertEqual(engine.followups(first.work_id).additional_ai_round_trips, 1)
            completed = await engine.submit(TASK, rework_of=failed.work_id)
            self.assertEqual(completed.metrics.rework_of, failed.work_id)
            self.assertEqual(completed.metrics.status, Status.COMPLETE)

    async def test_invalid_lightweight_report_is_available_for_review(self):
        provider = MockProvider("不正な形式だが技術情報あり")
        async with Delegation(self.conditions["C"], COMMON, provider.open, self.root) as engine:
            job = await engine.submit(TASK)
            self.assertEqual(job.error, "invalid_report")
            self.assertEqual(job.metrics.status, Status.FAILED)
            self.assertNotIn("技術情報", job.result)
            self.assertIn("技術情報", engine.retrieve(job.work_id, ("未解析の応答",)).payload)

    async def test_continued_transport_failure_stops_further_turns(self):
        provider = MockProvider("OK", ProviderError(Failure.PROCESS))
        async with Delegation(self.conditions["D"], COMMON, provider.open, self.root) as engine:
            await engine.prime()
            self.assertEqual((await engine.submit(TASK)).metrics.status, Status.FAILED)
            with self.assertRaises(RuntimeError):
                await engine.submit(TASK)
        self.assertEqual(len(provider.prompts), 2)
        self.assertEqual(provider.closed, 1)

    async def test_lightweight_instructions_match_validator_for_each_status(self):
        complete = json.loads(REPORT)
        escalation = {"status": "escalate", "conclusion": "情報不足", "evidence": [],
                      "details": {}, "escalation": "追加ログを確認してください"}
        failed = {"status": "failed", "conclusion": "実行できません", "evidence": [],
                  "details": {}, "escalation": None}
        payloads = (complete, escalation, failed, {**complete, "details": {}},
                    {**escalation, "escalation": None}, {**failed, "escalation": "確認"})
        provider = MockProvider(*(json.dumps(item) for item in payloads))
        async with Delegation(self.conditions["C"], COMMON, provider.open, self.root) as engine:
            jobs = [await engine.submit(TASK) for _ in payloads]
        self.assertEqual([job.metrics.status for job in jobs[:3]],
                         [Status.COMPLETE, Status.ESCALATE, Status.FAILED])
        self.assertTrue(all(job.error is None for job in jobs[:3]))
        self.assertTrue(all(job.error == "invalid_report" for job in jobs[3:]))
        instructions = json.loads(provider.prompts[0])["report"]
        for term in ("コードフェンス", "それぞれ1件以上", "[] と {}", "省略するか null"):
            self.assertIn(term, instructions)

    async def test_handoff_retrieves_only_explicit_details(self):
        from agent_compass.handoff import Finding, Source

        provider = MockProvider(REPORT)

        def extract(report, details):
            return [Finding(name, text, ("example",)) for name, text in details.items()]

        async with Delegation(self.conditions["C"], COMMON, provider.open, self.root) as engine:
            job = await engine.submit(TASK)
            sources = [Source("example", "original line")]
            without = engine.handoff(job.work_id, extract, sources, required=("根拠",))
            self.assertEqual(without.missing_fields, ("根拠",))
            self.assertEqual(engine.followups(job.work_id).retrievals, ())
            selected = engine.handoff(job.work_id, extract, sources, sections=("根拠", "根拠"))
            self.assertEqual(selected.findings, (Finding("根拠", "設定の技術情報", ("example",)),))
            self.assertEqual(len(engine.followups(job.work_id).retrievals), 1)
            absent = engine.handoff(job.work_id, extract, sources, sections=("未取得",))
            self.assertEqual(absent.unavailable_sections, ("未取得",))
            self.assertEqual(len(provider.prompts), 1)
