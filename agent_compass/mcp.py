"""Small MCP stdio server for a single connection's isolated work sessions."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path
import sqlite3
import sys
import subprocess
import time

from . import __version__
from .benchmark import quota_delta
from . import analyze
from .config import ConfigError, add_project_argument, load_settings, require_enabled
from .direct import run_edit
from .delegation import CommonContext, Delegation, Task, comparison_conditions, json_text
from .fixture import Execution, FIXTURE_MODEL, FixtureFactory, Transport
from .vm import VMConfig
from .providers import DEFAULT_DELEGATE, DELEGATE_LABELS
from .providers import DEFAULT_MAIN_PROVIDER, PROVIDER_LABELS, SelfDelegationError, validate_delegate, validate_main_provider
from .providers.antigravity import AntigravityProvider
from .providers.codex import CodexProvider
from .providers.common import ProviderError, utcnow
from .providers.copilot import CopilotProvider, delegation_status
from .providers.copilot_quota import CopilotQuota
from .providers.opencode import OpenCodeProvider
from .billing import BillingSettings, BillingState
from .router import Mode, Policy, TASK_CHOICES, TaskFacts, cached_observations, recommend_providers
from .router_settings import read_mode
from .telemetry import Frames, Store, identifier, new_id, token_record, workload_fingerprint


VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_FRAME = 8 * 1024 * 1024
CONDITIONS = comparison_conditions(FIXTURE_MODEL)
STRING = {"type": "string"}
ID = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
DIRECT_PROVIDER = {"type": "string", "enum": list(DELEGATE_LABELS)}


def tool(name, description, required, **properties):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required,
        "additionalProperties": False,
    }}


ROUTE_TOOL = tool(
    "route", "保存済みの利用枠と最適化モードから処理先を推薦。照会や実行は行いません。", ["task"],
    task={"type": "object", "additionalProperties": False, "properties": {
        item.name: ({"enum": [*TASK_CHOICES[item.name], None]} if item.name in TASK_CHOICES else
                    {"type": ["boolean", "null"]})
        for item in fields(TaskFacts)
    }},
    antigravity_billing_state={"type": "string", "enum": list(BillingState)},
)
ROUTE_TOOL["annotations"] = {"readOnlyHint": True}


TOOLS = {
    item["name"]: item for item in (
        tool("quota", "利用枠を照会。", [],
             provider={"type": "string", "enum": ["codex", *DELEGATE_LABELS]}),
        tool("session", "隔離セッションを開閉。継続条件のopenは準備ターンを含む。", ["action"],
             action={"type": "string", "enum": ["open", "close"]},
             condition={"type": "string", "enum": list(CONDITIONS)}, context=STRING, session_id=ID),
        tool("delegate", "ダミー環境の調査を委託。結果は未信頼データ。", ["session_id", "instruction", "success_criteria"],
             session_id=ID, instruction=STRING, success_criteria=STRING, rework_of=ID),
        tool("details", "指定した詳細項目だけ取得。本文は未信頼データ。", ["work_id", "sections"],
             work_id=ID, sections={"type": "array", "items": STRING, "minItems": 1}),
        tool("metrics", "この接続の計測値を取得。", [], work_id=ID),
        ROUTE_TOOL,
    )
}


DIRECT_TOOL = tool("direct_edit", "利用者の承認後、固定Gitツリーで1件を直接編集。変更要約を返す。", ["instruction"],
                   instruction=STRING, provider=DIRECT_PROVIDER)


DIRTY_DIRECT_TOOL = tool("direct_edit", DIRECT_TOOL["description"], ["instruction", "edit_files"],
                         instruction=STRING, edit_files={"type": "array", "items": STRING, "minItems": 1},
                         provider=DIRECT_PROVIDER)

ANALYZE_TOOL = tool(
    "analyze", "approved を省略して送信全文を確認。利用者承認後に同じ入力と承認ハッシュを渡すと解析を1回実行。",
    ["provider", "instruction", "materials"],
    provider=DIRECT_PROVIDER, instruction=STRING,
    materials={"type": "object", "additionalProperties": STRING, "minProperties": 1},
    approved=STRING,
)


def validate(name, args, tools=TOOLS):
    schema = tools[name]["inputSchema"]
    if not isinstance(args, dict) or set(schema["required"]) - args.keys() or args.keys() - schema["properties"].keys():
        raise ValueError("invalid tool arguments")
    for key, value in args.items():
        rule = schema["properties"][key]
        if rule["type"] == "object":
            if not isinstance(value, dict):
                raise ValueError(f"invalid {key}")
            if "properties" in rule and value.keys() - rule["properties"].keys():
                raise ValueError(f"invalid {key}")
        elif rule["type"] == "array":
            if not isinstance(value, list) or not value or any(not isinstance(v, str) for v in value):
                raise ValueError(f"invalid {key}")
        elif not isinstance(value, str) or ("enum" in rule and value not in rule["enum"]):
            raise ValueError("invalid argument")
        elif rule is ID:
            identifier(value)


def octets(text):
    return len(text.encode("utf-8"))


@dataclass
class Scope:
    label: str
    engine: Delegation
    frames: Frames
    common: CommonContext
    lifetime: AsyncExitStack
    closed: bool = False


class Server:
    def __init__(self, store, factory, *, run=None, condition=None, results_dir=None,
                 quotas=None, direct_project=None, direct_attempts=1, allow_dirty=False,
                 direct_provider=DEFAULT_DELEGATE, allow_analysis=False,
                 main_provider=DEFAULT_MAIN_PROVIDER, settings_loader=None):
        self.main_provider = validate_main_provider(main_provider)
        self.settings_loader = settings_loader
        self.store = store
        self.factory = factory
        self.execution = getattr(factory, "execution", Execution.ISOLATED)
        self.transport = getattr(factory, "transport", Transport.NDJSON)
        self.run = run or new_id()
        self.connection = new_id()
        self.condition = condition
        self.results_dir = results_dir
        self.quota_providers = {
            "codex": CodexProvider(),
            "antigravity": getattr(factory, "vm", None) or AntigravityProvider(),
            "copilot": CopilotProvider(),
            "opencode": OpenCodeProvider(),
        }
        defaults = tuple(("codex", "antigravity", "copilot", "opencode") if direct_provider in ("copilot", "opencode")
                         else ("codex", "antigravity"))
        self.quotas = quotas or tuple(self.quota_providers[key] for key in dict.fromkeys((*defaults, main_provider)))
        self.direct_provider = direct_provider
        self.quota_start = {}
        self.sessions = {}
        self.work = {}
        self.initialized = False
        self.ready = False
        self.direct_project = direct_project
        self.direct_remaining = direct_attempts
        self.direct_active = False
        self.allow_dirty = allow_dirty
        direct_tool = DIRTY_DIRECT_TOOL if allow_dirty else DIRECT_TOOL
        self.tools = dict(TOOLS)
        if main_provider != DEFAULT_MAIN_PROVIDER:
            for name in ("session", "delegate", "details"):
                self.tools.pop(name)
        if direct_project is not None:
            self.tools["direct_edit"] = direct_tool
        if allow_analysis:
            self.tools["analyze"] = ANALYZE_TOOL

    def record(self, kind, metrics, *, condition=None, work=None):
        self.store.append(self.run, self.connection, condition or self.condition, work, kind, metrics)

    async def close(self):
        for scope in self.sessions.values():
            await self.close_scope(scope)

    async def close_scope(self, scope):
        if scope.closed:
            return
        before = asdict(scope.frames)
        await scope.lifetime.aclose()
        scope.closed = True
        extra = Frames(**{key: value - before[key] for key, value in asdict(scope.frames).items()})
        if extra.sent_bytes or extra.received_bytes:
            self.record("provider_close", extra.breakdown(), condition=scope.label)

    async def open_session(self, args):
        label = args["condition"]
        if "session_id" in args or (self.condition and self.condition != label):
            raise ValueError("invalid session condition")
        condition = CONDITIONS[label]
        if self.transport == Transport.JSON and label in ("B", "D"):
            raise ValueError("単発JSONは継続構成を実行できません")
        frames = Frames()
        life = AsyncExitStack()
        session_id = new_id()
        directory = self.results_dir / self.connection / session_id if self.results_dir is not None else None
        common = CommonContext(args.get("context", ""), ("読み取り専用のダミー環境を調査する",))
        engine = Delegation(
            condition, common,
            lambda model: self.factory(model, frames), directory,
        )
        started = time.monotonic()
        try:
            await life.enter_async_context(engine)
            if label in ("B", "D"):
                priming = await engine.prime()
                self.record("priming", {
                    "elapsed_seconds": priming.elapsed_seconds,
                    "tokens": token_record(priming.tokens, "antigravity_stream"),
                    "wire": frames.breakdown(priming.instruction.bytes, priming.response.bytes),
                    "round_trips": 1, "execution": self.execution,
                }, condition=label)
        except BaseException:
            await life.aclose()
            if label in ("B", "D"):
                self.record("priming_failed", {
                    "elapsed_seconds": time.monotonic() - started,
                    "wire": frames.breakdown(), "tokens": token_record(None, "antigravity_stream"),
                }, condition=label)
            raise
        self.sessions[session_id] = Scope(label, engine, frames, common, life)
        return {"session_id": session_id, "condition": label}, label, None

    async def delegate(self, args):
        scope = self.sessions[args["session_id"]]
        if scope.closed:
            raise ValueError("closed session")
        prior = args.get("rework_of")
        before = asdict(scope.frames)
        task = Task(args["instruction"], args["success_criteria"])
        job = await scope.engine.submit(task, rework_of=prior)
        self.work[job.work_id] = scope
        metrics = job.metrics
        frames = Frames(**{key: value - before[key] for key, value in asdict(scope.frames).items()})
        measured = asdict(metrics)
        measured["failure"] = job.failure
        measured["caller_tokens"] = token_record(metrics.caller_tokens, "codex_session_jsonl")
        measured["delegate_tokens"] = token_record(metrics.delegate_tokens, "antigravity_json" if self.transport == Transport.JSON
                                                   else "antigravity_stream")
        measured["wire"] = frames.breakdown(
            metrics.delegate_instruction.bytes if metrics.delegate_instruction and frames.sent_frames else 0,
            metrics.delegate_result.bytes if metrics.delegate_result and frames.received_frames else 0,
        )
        if self.transport == Transport.JSON:
            measured["wire"]["source"] = ("ssh_json_payload" if self.execution == Execution.VM
                                            else "argv_prompt_and_stdout_json")
        profile = scope.engine.condition
        measured.update(workload=workload_fingerprint(self.run, task, scope.common),
                        model=profile.model.name, effort=profile.model.effort,
                        session=profile.lifetime, mode=profile.mode, execution=self.execution,
                        transport=self.transport,
                        round_trips=int(metrics.delegate_result is not None),
                        reworks=int(prior is not None))
        self.record("delegation", measured, condition=scope.label, work=job.work_id)
        return {"work_id": job.work_id, "status": metrics.status, "untrusted": True,
                "report": job.result, "error": job.error}, scope.label, job.work_id

    async def call(self, name, args):
        if name == "direct_edit" and self.direct_project is None:
            raise ValueError("direct edit is disabled")
        validate(name, args, self.tools)
        needs_settings = name in ("analyze", "route", "direct_edit", "delegate") or (
            name == "session" and args["action"] == "open")
        settings = self.settings_loader() if needs_settings and self.settings_loader else None
        if settings and settings.main_provider != self.main_provider:
            raise ConfigError("メインAI設定が変更されました。MCPサーバーを再起動してください。")
        disabled = settings.disabled_delegates if settings else frozenset()
        if name == "analyze":
            require_enabled(args["provider"], disabled)
            started = time.monotonic()
            review = analyze.preview({key: args[key] for key in ("provider", "instruction", "materials")},
                                     main_provider=self.main_provider)
            if "approved" not in args:
                return review, None, None
            result = await analyze.run_analysis(
                review, args["approved"], self.store, run=self.run, connection=self.connection,
                workflow={"preparation_seconds": time.monotonic() - started},
            )
            return result, None, result["work_id"]
        if name == "route":
            reports = cached_observations(self.store)
            if "antigravity_billing_state" in args and "antigravity" in reports:
                reports["antigravity"]["billing_state"] = args["antigravity_billing_state"]
            result = recommend_providers(TaskFacts(**args["task"]), reports, now=utcnow(),
                                         policy=Policy(mode=settings.mode if settings else read_mode()),
                                         analysis_available="analyze" in self.tools,
                                         main_provider=self.main_provider, disabled_delegates=disabled)
            summary = {name: getattr(result, name) for name in (
                "mode", "route", "provider", "reasons", "exclusions", "uncertainty",
            )}
            if self.main_provider != DEFAULT_MAIN_PROVIDER:
                summary["main_provider"] = self.main_provider
            return summary, None, None
        if name == "direct_edit":
            provider = args.get("provider", self.direct_provider)
            validate_delegate(self.main_provider, provider)
            require_enabled(provider, disabled)
            if provider in ("copilot", "opencode") and not self.allow_dirty:
                raise ValueError(f"{DELEGATE_LABELS[provider]} requires explicit edit scope (--allow-dirty)")
            if self.direct_remaining < 1 or self.direct_active:
                raise ValueError("direct edit is disabled, busy or out of attempts")
            self.direct_remaining -= 1
            self.direct_active = True
            try:
                options = {"allow_dirty": True, "edit_files": args["edit_files"]} if self.allow_dirty else {}
                if provider != DEFAULT_DELEGATE:
                    options["provider"] = provider
                if self.main_provider != DEFAULT_MAIN_PROVIDER:
                    options["main_provider"] = self.main_provider
                result = await run_edit(self.direct_project, args["instruction"], self.store,
                                        run=self.run, connection=self.connection, **options)
                return result, None, result["work_id"]
            finally:
                self.direct_active = False
        if name == "quota":
            selected = (self.quota_providers[args["provider"]],) if "provider" in args else self.quotas
            reports = await asyncio.gather(*(provider.quota() for provider in selected))
            readings = []
            for report in reports:
                baseline = self.quota_start.setdefault(report.provider, report)
                readings.append({
                    "provider": report.provider, "observed_at": report.observed_at.isoformat(),
                    "failure": report.failure,
                    "buckets": [{
                        "label": bucket.label,
                        "remaining_fraction": str(bucket.remaining_fraction)
                        if bucket.remaining_fraction is not None else None,
                        "resets_at": bucket.resets_at.isoformat() if bucket.resets_at else None,
                    } for bucket in report.buckets],
                    "delta": quota_delta(baseline if baseline is not report else None, report),
                })
                if isinstance(report, CopilotQuota):
                    state, failure = delegation_status(report, BillingSettings())
                    readings[-1].update(
                        billing_state=state,
                        eligibility_failure=failure,
                        remaining_aic=str(report.remaining) if report.remaining is not None else None,
                        reset_in=report.reset_in,
                    )
                if report.provider == "OpenCode":
                    readings[-1].update(execution_tool="opencode", provider_model="opencode/deepseek-v4.1-flash-free",
                                        quota_remaining=None, quota_reset_at=None)
            self.record("quota_observation", {"source": "provider_account_quota", "reports": readings})
            return [asdict(report) for report in reports], None, None
        if name == "session":
            if args["action"] == "open":
                require_enabled(DEFAULT_DELEGATE, disabled)
                return await self.open_session(args)
            if set(args) != {"action", "session_id"}:
                raise ValueError("invalid session close")
            scope = self.sessions[args["session_id"]]
            await self.close_scope(scope)
            return {"closed": True}, scope.label, None
        if name == "delegate":
            require_enabled(DEFAULT_DELEGATE, disabled)
            return await self.delegate(args)
        if name == "details":
            work = args["work_id"]
            scope = self.work[work]
            item = scope.engine.retrieve(work, tuple(args["sections"]))
            self.record("retrieval", {**asdict(item.transfer), "local_round_trips": 1},
                        condition=scope.label, work=work)
            return {"untrusted": True, "detail": json.loads(item.payload)}, scope.label, work
        work = args.get("work_id")
        scope = self.work.get(work) if work else None
        records = self.store.read(self.run, connection=self.connection)
        if work:
            records = [row for row in records if row["work_id"] == work
                       or row["metrics"].get("rework_of") == work]
            if scope is None and not records:
                raise KeyError(work)
        return {"run_id": self.run, "connection_id": self.connection, "records": records}, (
            scope.label if scope else None), work

    async def message(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return error(None, -32600, "Invalid Request"), None, None, "other", 0
        name = request.get("method")
        if not isinstance(name, str):
            return error(request.get("id"), -32600, "Invalid Request"), None, None, "other", 0
        phase = {"initialize": "initialization", "notifications/initialized": "initialization",
                 "tools/list": "tool_definitions"}.get(name, "other")
        params = request.get("params", {})
        if "id" not in request:
            if name == "notifications/initialized" and self.initialized:
                self.ready = True
            return None, None, None, phase, 0

        rid = request["id"]
        if type(rid) not in (str, int):
            return error(None, -32600, "Invalid Request"), None, None, phase, 0
        condition = work = None
        payload = 0
        try:
            if not isinstance(params, dict):
                raise ValueError("invalid params")
            if name == "initialize" and not self.initialized:
                version = params.get("protocolVersion")
                if not isinstance(version, str):
                    raise ValueError("protocol version required")
                self.initialized = True
                result = {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "agent-compass", "version": __version__}}
            elif name == "ping":
                result = {}
            elif not self.ready:
                return error(rid, -32002, "Server not initialized"), None, None, phase, 0
            elif name == "tools/list":
                result = {"tools": list(self.tools.values())}
            elif name == "tools/call" and isinstance(params.get("name"), str) and params["name"] in self.tools:
                phase = params["name"]
                args = params.get("arguments", {})
                try:
                    value, condition, work = await self.call(phase, args)
                    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
                    payload = octets(text)
                    result = {"content": [{"type": "text", "text": text}]}
                except (analyze.ApprovalError, analyze.MeasurementError, SelfDelegationError, ConfigError) as exc:
                    result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
                except (KeyError, ValueError, RuntimeError, ProviderError, OSError, sqlite3.Error,
                        subprocess.SubprocessError):
                    result = {"isError": True, "content": [{"type": "text", "text": "操作を完了できませんでした。"}]}
            else:
                return error(rid, -32601, "Method not found"), None, None, phase, 0
        except ValueError:
            return error(rid, -32602, "Invalid params"), None, None, phase, 0
        return {"jsonrpc": "2.0", "id": rid, "result": result}, condition, work, phase, payload

    async def serve(self, reader, writer):
        try:
            while line := await reader():
                if len(line) > MAX_FRAME:
                    self.record("mcp_invalid", Frames(received_bytes=len(line), received_frames=1).breakdown())
                    return
                started = time.monotonic()
                incoming = 0
                try:
                    request = json.loads(line.decode("utf-8"))
                    json_text(request).encode("utf-8")
                except (UnicodeError, ValueError, RecursionError):
                    reply, condition, work, phase, sent = error(None, -32700, "Parse error"), None, None, "invalid", 0
                else:
                    reply, condition, work, phase, sent = await self.message(request)
                    incoming = request_payload(request, phase)
                count = Frames(received_bytes=len(line), received_frames=1)
                if reply is not None:
                    frame = json_text(reply).encode("utf-8") + b"\n"
                    writer(frame)
                    count.add("sent", len(frame))
                if phase != "route":
                    self.record("mcp_" + phase, {
                        **count.breakdown(sent, incoming), "elapsed_seconds": time.monotonic() - started,
                        "round_trips": int(reply is not None),
                    }, condition=condition, work=work)
        finally:
            await self.close()


def request_payload(request, phase):
    if phase not in ("delegate", "session", "details", "direct_edit", "analyze") or not isinstance(request, dict):
        return 0
    args = request["params"].get("arguments", {})
    if not isinstance(args, dict):
        return 0
    values = [args.get(key) for key in ("instruction", "success_criteria", "context")]
    materials = args.get("materials")
    if phase == "analyze" and isinstance(materials, dict):
        values.extend(materials)
        values.extend(materials.values())
    sections = args.get("sections")
    if isinstance(sections, list):
        values.extend(sections)
    edit_files = args.get("edit_files")
    if isinstance(edit_files, list):
        values.extend(edit_files)
    return sum(octets(value) for value in values if isinstance(value, str))


def error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def main():
    parser = argparse.ArgumentParser(description="Agent Compass MCP stdio サーバー")
    parser.add_argument("--db", type=Path, required=True, help="計測用SQLite")
    parser.add_argument("--run", type=identifier, help="比較実験ID")
    parser.add_argument("--condition", choices=CONDITIONS, help="この接続の比較条件")
    parser.add_argument("--fixture-turns", type=int, choices=range(0, 21), default=0,
                        help="無料枠ダミー実行を明示許可するターン数（準備も含む）")
    parser.add_argument("--save-details", type=Path, help="詳細本文の保存先（既定はメモリのみ）")
    parser.add_argument("--execution", choices=list(Execution), default=Execution.ISOLATED,
                        help="ダミー環境の実行方式")
    parser.add_argument("--allow-native-fixture", action="store_true",
                        help="通常のCLI設定を使うダミー実験を許可（無料枠を事前確認）")
    parser.add_argument("--transport", choices=list(Transport), default=Transport.NDJSON,
                        help="Antigravityの通信方式")
    parser.add_argument("--allow-vm-fixture", action="store_true", help="VMで合成データの試験のみ許可")
    parser.add_argument("--vm-identity", type=Path, help="VM委託専用SSH秘密鍵の絶対パス")
    parser.add_argument("--vm-known-hosts", type=Path, help="固定したVMホスト鍵のファイル")
    parser.add_argument("--main-provider", choices=PROVIDER_LABELS)
    parser.add_argument("--mode", choices=list(Mode), help="このサーバーの最適化モード")
    add_project_argument(parser)
    parser.add_argument("--direct-provider", choices=DELEGATE_LABELS, default=DEFAULT_DELEGATE)
    parser.add_argument("--direct-project", type=Path, help="直接編集に明示承認したGitツリー")
    parser.add_argument("--allow-project-edit", action="store_true",
                        help="この接続で直接編集を許可")
    parser.add_argument("--direct-attempts", type=int, choices=range(1, 21), default=1,
                        metavar="1..20", help="直接編集の試行上限（既定1、失敗も含む）")
    parser.add_argument("--allow-dirty", action="store_true", help="直接編集で既存変更と重複しない編集範囲を指定")
    parser.add_argument("--allow-analysis", action="store_true", help="承認済み資料の解析委託ツールを公開")
    args = parser.parse_args()
    if (args.direct_project is not None) != args.allow_project_edit:
        parser.error("--direct-project と --allow-project-edit は同時に指定してください")
    if args.direct_provider in ("copilot", "opencode") and not (args.direct_project and args.allow_dirty):
        parser.error(f"{DELEGATE_LABELS[args.direct_provider]}には --direct-project と --allow-dirty が必要です")
    if args.allow_dirty and args.direct_project is None:
        parser.error("--allow-dirty には直接編集の有効化が必要です")
    if args.direct_attempts != 1 and args.direct_project is None:
        parser.error("--direct-attempts で複数回を指定するには直接編集の有効化が必要です")
    if args.direct_project is not None:
        args.direct_project = args.direct_project.resolve()
        if args.db.resolve().is_relative_to(args.direct_project):
            parser.error("計測DBは直接編集する作業ツリーの外に置いてください")
    if args.execution == Execution.VM and (not args.allow_vm_fixture or args.transport != Transport.JSON
                                            or not args.vm_identity or not args.vm_known_hosts):
        parser.error("VMには --transport json、--allow-vm-fixture、専用SSH鍵・ホスト鍵の指定が必要です")
    if args.transport == Transport.JSON and args.condition in ("B", "D"):
        parser.error("単発JSONは継続構成を実行できません")
    if args.execution == Execution.NATIVE and not args.allow_native_fixture:
        parser.error("Nativeには --allow-native-fixture が必要です")
    def load_project_settings(project):
        return load_settings(project, main_provider=args.main_provider, mode=args.mode)

    try:
        settings = load_project_settings(args.config_project or args.direct_project)
        vm = VMConfig(args.vm_identity, args.vm_known_hosts) if args.execution == Execution.VM else None
        factory = FixtureFactory(args.fixture_turns, execution=args.execution,
                                 allow_native=args.allow_native_fixture, transport=args.transport,
                                 vm=vm, allow_vm=args.allow_vm_fixture)
    except ValueError as exc:
        parser.error(str(exc))
    store = Store(args.db)
    server = Server(store, factory, run=args.run, condition=args.condition, results_dir=args.save_details,
                    direct_project=args.direct_project, direct_attempts=args.direct_attempts,
                    allow_dirty=args.allow_dirty, direct_provider=args.direct_provider,
                    allow_analysis=args.allow_analysis, main_provider=settings.main_provider,
                    settings_loader=lambda: load_project_settings(settings.project))

    async def reader():
        return await asyncio.to_thread(sys.stdin.buffer.readline, MAX_FRAME + 1)

    def writer(frame):
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()

    try:
        asyncio.run(server.serve(reader, writer))
    finally:
        store.close()


if __name__ == "__main__":
    main()
