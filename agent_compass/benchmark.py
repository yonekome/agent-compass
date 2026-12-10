"""Offline benchmark assembly. No subprocesses, inference, or automatic grading."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import time

from .delegation import CommonContext, Model, Task, comparison_conditions
from .measurement import Evidence, Usage, codex_tokens, measured, usage_delta
from .telemetry import Store, identifier, new_id, token_record, workload_fingerprint


REQUIRED = {
    "S": frozenset(("solve", "review", "revision")),
    **{key: frozenset(("instruction", "review", "revision")) for key in "ABCD"},
}


@dataclass(frozen=True)
class Case:
    label: str
    task: Task
    common: CommonContext
    caller: Model
    delegate: Model | None
    mode: str | None
    lifetime: str


@dataclass(frozen=True)
class Plan:
    task: Task
    common: CommonContext
    caller: Model
    delegate: Model

    def cases(self):
        return {"S": Case("S", self.task, self.common, self.caller, None, None, "solo"),
                **{key: Case(key, self.task, self.common, self.caller, self.delegate,
                             value.mode, value.lifetime)
                   for key, value in comparison_conditions(self.delegate).items()}}


@dataclass(frozen=True)
class Snapshot:
    usage: Usage | None
    observed: float
    scope: object


class CodexScope:
    """One explicitly selected benchmark JSONL, validated by session metadata."""

    def __init__(self, path: Path, session_id: str, *, development_session_ids=()):
        forbidden = {*development_session_ids, os.environ.get("CODEX_THREAD_ID"),
                     os.environ.get("CODEX_SESSION_ID")}
        if not session_id or session_id in forbidden or not path.is_absolute():
            raise ValueError("専用のベンチマークセッションを指定してください")
        self._path = path.resolve()
        self._id = session_id
        self._scope = object()

    def snapshot(self):
        identity = None
        latest = None
        with self._path.open("rb") as source:
            for line in source:
                if not line.endswith(b"\n"):
                    break  # The writer may be appending a partial final line.
                event = json.loads(line)
                if event.get("type") == "session_meta":
                    current = event["payload"]["id"]
                    if current != self._id:
                        raise ValueError("CodexのセッションIDが一致しません")
                    identity = current
                usage = codex_tokens(event)
                if usage is not None:
                    latest = usage
        if identity is None:
            raise ValueError("Codexセッションのメタデータがありません")
        return Snapshot(latest, time.monotonic(), self._scope)

    def phase(self, name, start, end):
        if start.scope is not self._scope or end.scope is not self._scope:
            raise ValueError("同じ専用Codexセッションの計測点が必要です")
        if end.observed < start.observed:
            raise ValueError("計測の前後が逆転しています")
        tokens = usage_delta(start.usage, end.usage) if start.usage and end.usage else None
        return Phase(name, tokens, end.observed - start.observed, "codex_session_jsonl")


@dataclass(frozen=True)
class Phase:
    name: str
    tokens: Usage | None
    elapsed_seconds: float
    source: str = "operator_supplied"

    @classmethod
    def skipped_revision(cls):
        return cls("revision", Usage(measured(0), measured(0), measured(0)), 0.0, "not_executed")


def quota_delta(before, after):
    result = {"source": "provider_account_quota", "evidence": "unavailable", "buckets": []}
    if (before is None or after is None or before.failure or after.failure
            or before.provider != after.provider or before.observed_at > after.observed_at):
        return result
    old = {bucket.label: bucket for bucket in before.buckets}
    if set(old) != {bucket.label for bucket in after.buckets}:
        return result
    result.update(provider=before.provider, before=before.observed_at.isoformat(),
                  after=after.observed_at.isoformat())
    for bucket in after.buckets:
        previous = old[bucket.label]
        start, end = previous.remaining_fraction, bucket.remaining_fraction
        reset = bucket.resets_at
        if (start is None or end is None or reset is None or previous.resets_at != reset
                or reset <= after.observed_at or end > start):
            delta = None
        else:
            delta = str(start - end)
        result["buckets"].append({"evidence": "estimated" if delta is not None else "unavailable",
                                  "account_remaining_fraction_delta": delta})
    if any(item["evidence"] == "estimated" for item in result["buckets"]):
        result["evidence"] = "estimated"
    return result


def measured_total(record):
    fields = record.get("readings", {})
    pair = [fields.get(name, {}) for name in ("uncached_input", "output")]
    if any(field.get("evidence") != Evidence.MEASURED or type(field.get("value")) is not int
           for field in pair):
        return None
    return sum(field["value"] for field in pair)


def sum_frames(records):
    if not records:
        return None
    total = {}
    for direction in ("sent", "received"):
        measurements = [record[direction] for record in records]
        total[direction] = {
            field: sum(item[field] for item in measurements)
            if all(item[field] is not None for item in measurements) else None
            for field in ("frame_bytes", "payload_bytes", "overhead_bytes")
        }
    return total


def summarize_transport(rows):
    mcp = [row for row in rows if row["kind"].startswith("mcp_")]
    provider = [row["metrics"]["wire"] for row in rows
                if row["kind"] in ("priming", "delegation")]
    provider.extend(row["metrics"] for row in rows if row["kind"] == "provider_close")
    return {
        "mcp": sum_frames([row["metrics"] for row in mcp]),
        "mcp_setup": sum_frames([row["metrics"] for row in mcp
                                 if row["kind"] in ("mcp_initialization", "mcp_tool_definitions")]),
        "antigravity": sum_frames(provider),
        "mcp_round_trips": sum(row["metrics"].get("round_trips", 0) for row in mcp),
        "additional_ai_round_trips": sum(
            row["metrics"].get("reworks", 0) for row in rows if row["kind"] == "delegation"),
        "detail_round_trips": sum(row["kind"] == "retrieval" for row in rows),
    }


class Benchmark:
    """Assemble independently scored cases from selected, isolated MCP connections."""

    def __init__(self, store: Store, plan: Plan, run=None):
        self.store = store
        self.cases = plan.cases()
        self.run = identifier(run) if run is not None else new_id()

    def record(self, label, *, phases: tuple[Phase, ...], passed: bool,
               mcp_connection=None, quota_pairs=()):
        case = self.cases[label]
        if type(passed) is not bool or len(phases) != len(REQUIRED[label]) or {
            phase.name for phase in phases
        } != REQUIRED[label]:
            raise ValueError("成功判定と各Codex計測区間を指定してください")
        existing = self.store.read(self.run)
        if any(row["kind"] == "case" and row["condition"] == label for row in existing):
            raise ValueError("同一構成は別の実験IDで再試行してください")
        if label == "S":
            if mcp_connection is not None:
                raise ValueError("Codex単独構成にMCP接続は使えません")
            connection, rows = new_id(), []
        else:
            connection = identifier(mcp_connection)
            rows = self.store.read(self.run, connection=connection)
            if any(row["condition"] != label for row in rows):
                raise ValueError("構成ごとに専用のMCPサーバー接続を使用してください")
            kinds = {row["kind"] for row in rows}
            required = {"mcp_initialization", "mcp_tool_definitions", "delegation"}
            if label in "BD":
                required.add("priming")
            if not required <= kinds:
                raise ValueError("MCP初期化・定義・準備・作業の記録を確認してください")
            roots = [row for row in rows if row["kind"] == "delegation"
                     and row["metrics"]["rework_of"] is None]
            fingerprint = workload_fingerprint(self.run, case.task, case.common)
            if len(roots) != 1 or roots[0]["metrics"]["workload"] != fingerprint:
                raise ValueError("課題・完了条件・初期情報が比較条件と一致しません")
            if (sum(row["kind"] == "priming" for row in rows) != int(label in "BD")
                    or "priming_failed" in kinds):
                raise ValueError("準備ターン数が比較条件と一致しません")
            if any(
                row["metrics"]["model"] != case.delegate.name or
                row["metrics"]["effort"] != case.delegate.effort
                for row in rows if row["kind"] == "delegation"
            ):
                raise ValueError("委託モデル・思考量が比較条件と一致しません")
        caller = [{"phase": phase.name, "elapsed_seconds": phase.elapsed_seconds,
                   "tokens": token_record(phase.tokens, phase.source)}
                  for phase in phases]
        delegate = [
            row["metrics"]["tokens"] if row["kind"] == "priming" else row["metrics"]["delegate_tokens"]
            for row in rows if row["kind"] in ("priming", "delegation")
        ]
        totals = [measured_total(item["tokens"]) for item in caller] + [
            measured_total(item) for item in delegate
        ]
        elapsed = {
            "caller_phase_seconds": sum(phase.elapsed_seconds for phase in phases),
            "mcp_setup_seconds": sum(row["metrics"]["elapsed_seconds"] for row in rows
                                     if row["kind"] in ("mcp_initialization", "mcp_tool_definitions")),
            "delegate_work_seconds": sum(row["metrics"]["elapsed_seconds"] for row in rows
                                         if row["kind"] == "delegation"),
            "delegate_priming_seconds": sum(row["metrics"]["elapsed_seconds"] for row in rows
                                            if row["kind"] == "priming"),
        }
        quota = [quota_delta(before, after) for before, after in quota_pairs]
        if not quota:
            observations = [row["metrics"]["reports"] for row in rows if row["kind"] == "quota_observation"]
            if observations:
                quota = [{"provider": reading["provider"], **reading["delta"]}
                         for reading in observations[-1]]
        self.store.append(self.run, connection, label, None, "case", {
            "caller_model": case.caller.name, "caller_effort": case.caller.effort,
            "delegate_model": case.delegate.name if case.delegate else None,
            "delegate_effort": case.delegate.effort if case.delegate else None,
            "mode": case.mode, "session": case.lifetime, "passed": passed,
            "workload": workload_fingerprint(self.run, case.task, case.common),
            "caller_phases": caller, "elapsed": elapsed,
            "transport": summarize_transport(rows),
            "quota": quota,
            "uncached_input_plus_output": sum(totals) if all(total is not None for total in totals) else None,
            "delegate_work_count": sum(row["kind"] == "delegation" for row in rows),
            "reworks": sum(row["metrics"].get("reworks", 0) for row in rows),
        })


def compare(store: Store, run):
    cases = {row["condition"]: row["metrics"] for row in store.read(run) if row["kind"] == "case"}
    baseline = cases.get("S", {})
    reference = baseline.get("uncached_input_plus_output") if baseline.get("passed") else None
    result = {}
    for label in REQUIRED:
        case = cases.get(label, {})
        tokens = case.get("uncached_input_plus_output")
        passed = case.get("passed")
        saving = None
        if (label != "S" and reference and passed is True and tokens is not None
                and case["workload"] == baseline["workload"]
                and case["caller_model"] == baseline["caller_model"]
                and case["caller_effort"] == baseline["caller_effort"]):
            saving = (reference - tokens) / reference
        result[label] = {"passed": passed, "uncached_input_plus_output": tokens,
                         "equivalent_outcome_saving_fraction": saving,
                         "transport": case.get("transport"), "elapsed": case.get("elapsed")}
    return result


def main():
    parser = argparse.ArgumentParser(description="保存済み比較実験の集計")
    parser.add_argument("db", type=Path)
    parser.add_argument("run", type=identifier)
    args = parser.parse_args()
    store = Store(args.db)
    try:
        print(json.dumps(compare(store, args.run), indent=2))
    finally:
        store.close()


if __name__ == "__main__":
    main()
