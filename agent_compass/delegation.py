"""Provider-neutral delegation and application-payload measurements."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
from enum import StrEnum
import json
from pathlib import Path
import time
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from .failures import EMPTY_RESPONSE, INVALID_REPORT, failure_code
from .measurement import Usage
from .providers.common import ProviderError


if TYPE_CHECKING:
    from collections.abc import Iterable
    from .handoff import Extractor, Handoff, Source


class Mode(StrEnum):
    NORMAL = "normal"
    LIGHTWEIGHT = "lightweight"


class Lifetime(StrEnum):
    FRESH = "fresh"
    CONTINUED = "continued"


class Status(StrEnum):
    COMPLETE = "complete"
    ESCALATE = "escalate"
    FAILED = "failed"


@dataclass(frozen=True)
class Model:
    name: str
    effort: str


@dataclass(frozen=True)
class Condition:
    mode: Mode
    lifetime: Lifetime
    model: Model


def comparison_conditions(model: Model) -> dict[str, Condition]:
    return {
        "A": Condition(Mode.NORMAL, Lifetime.FRESH, model),
        "B": Condition(Mode.NORMAL, Lifetime.CONTINUED, model),
        "C": Condition(Mode.LIGHTWEIGHT, Lifetime.FRESH, model),
        "D": Condition(Mode.LIGHTWEIGHT, Lifetime.CONTINUED, model),
    }


@dataclass(frozen=True)
class Task:
    instruction: str
    success_criteria: str


@dataclass(frozen=True)
class CommonContext:
    context: str
    constraints: tuple[str, ...]


@dataclass(frozen=True)
class Size:
    characters: int
    bytes: int

    @classmethod
    def of(cls, text: str):
        return cls(len(text), len(text.encode("utf-8")))

    def __sub__(self, other):
        return Size(self.characters - other.characters, self.bytes - other.bytes)


class Reply(Protocol):
    @property
    def response(self) -> str: ...
    @property
    def delta(self) -> Usage: ...


class Session(Protocol):
    async def turn(self, prompt: str) -> Reply: ...


SessionFactory = Callable[[Model], AbstractAsyncContextManager[Session]]


@dataclass(frozen=True)
class Summary:
    status: Status
    conclusion: str
    evidence: tuple[str, ...] = ()
    escalation: str | None = None
    detail_sections: tuple[str, ...] = ()


@dataclass(frozen=True)
class Metrics:
    caller_instruction: Size
    delegate_instruction: Size | None
    python_added: Size
    delegate_result: Size | None
    returned_result: Size | None
    caller_tokens: Usage | None
    delegate_tokens: Usage | None
    elapsed_seconds: float
    status: Status
    rework_of: str | None
    provider_exit_code: int | None = None


@dataclass(frozen=True)
class Work:
    work_id: str
    result: str = field(repr=False)
    metrics: Metrics
    error: str | None = None
    failure: str | None = None


@dataclass(frozen=True)
class Transfer:
    request_size: Size
    response_size: Size


@dataclass(frozen=True)
class Retrieval:
    payload: str = field(repr=False)
    transfer: Transfer


@dataclass(frozen=True)
class Followups:
    retrievals: tuple[Transfer, ...]
    reworks: int
    additional_ai_round_trips: int

    @property
    def additional_round_trips(self) -> int:
        return len(self.retrievals) + self.additional_ai_round_trips


@dataclass(frozen=True)
class Priming:
    instruction: Size
    response: Size
    tokens: Usage
    elapsed_seconds: float


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("委託結果に重複するキーがあります")
        result[key] = value
    return result


def parse_report(text: str) -> tuple[Summary, dict[str, str]]:
    data = json.loads(text, object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError("JSONオブジェクトが必要です")
    status = Status(data.get("status"))
    conclusion = data.get("conclusion")
    evidence = data.get("evidence")
    sections = data.get("details")
    escalation = data.get("escalation")
    if (not isinstance(conclusion, str) or not conclusion.strip()
            or not isinstance(evidence, list)
            or any(not isinstance(item, str) or not item.strip() for item in evidence)
            or not isinstance(sections, dict)
            or any(not key.strip() or not isinstance(value, str) or not value.strip()
                   for key, value in sections.items())
            or (status == Status.COMPLETE and (not evidence or not sections))
            or (status == Status.ESCALATE and
                (not isinstance(escalation, str) or not escalation.strip()))
            or (status != Status.ESCALATE and escalation is not None)):
        raise ValueError("委託結果の形式が不正です")
    return Summary(status, conclusion, tuple(evidence), escalation, tuple(sections)), sections


class Delegation:
    """One condition and shared context. All provider calls are explicit."""

    def __init__(self, condition: Condition, common: CommonContext,
                 session_factory: SessionFactory, results_dir: Path | None):
        self.condition = condition
        self._common = common
        self._factory = session_factory
        self._results_dir = results_dir
        self._details: dict[str, dict[str, str]] = {}
        self._stack = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._session = None
        self._active = False
        self._closed = False
        self._broken = False
        self._primed = False
        self._work: dict[str, Work] = {}
        self._retrievals: dict[str, list[Transfer]] = {}
        self._reworks: dict[str, list[bool]] = {}

    async def __aenter__(self):
        if self._active or self._closed:
            raise RuntimeError("委託セッションは再利用できません")
        if self._results_dir is not None:
            self._results_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._active = True
        return self

    async def __aexit__(self, *exc):
        async with self._lock:
            self._active, self._closed = False, True
            await self._stack.__aexit__(*exc)
        return False

    def _usable(self):
        if not self._active or self._broken:
            raise RuntimeError("委託セッションは使用できません")

    def _shared(self):
        return {
            "context": self._common.context,
            "constraints": tuple(dict.fromkeys(self._common.constraints)),
        }

    async def prime(self) -> Priming:
        """Explicit, identical setup for continued conditions B and D."""
        async with self._lock:
            self._usable()
            if self.condition.lifetime != Lifetime.CONTINUED or self._session is not None:
                raise RuntimeError("継続セッションの開始時に一度だけ準備できます")
            prompt = json_text({"shared": self._shared(), "reply": "OK"})
            started = time.monotonic()
            try:
                self._session = await self._stack.enter_async_context(
                    self._factory(self.condition.model))
                reply = await self._session.turn(prompt)
                if reply.response.strip() != "OK":
                    raise RuntimeError("共通コンテキストの受領を確認できません")
            except BaseException:
                self._broken = True
                await self._stack.aclose()
                raise
            self._primed = True
            return Priming(Size.of(prompt), Size.of(reply.response), reply.delta,
                           time.monotonic() - started)

    def _render(self, work_id, task):
        cutoff = "重要な判断や不足情報があれば処理を止め、確認事項を明示してください。"
        if self.condition.mode == Mode.NORMAL:
            original = f"{task.instruction}\n\n完了条件\n{task.success_criteria}"
            constraints = "\n".join(self._shared()["constraints"])
            extra = (
                f"\n\n共通情報\n{self._common.context}\n{constraints}\n\n"
                "調査結果は結論と根拠、位置情報、再現に必要な技術的詳細が伝わる形で報告してください。"
                f"{cutoff} 確認が必要な場合は回答の先頭に「要確認:」、実行不能の場合は「失敗:」と記してください。"
            )
            return original, original + extra

        task_json = json_text({"instruction": task.instruction, "success_criteria": task.success_criteria})
        shared = {"shared_ref": "shared"} if self._primed else {"shared": self._shared()}
        extra = json_text({
            "work_id": work_id,
            **shared,
            "report": (
                "コードフェンスや前置きを付けず、JSONオブジェクトを1個だけ返してください。"
                "status は complete、escalate、failed のいずれか。"
                "conclusion は空でない結論の文字列。evidence は根拠と位置を含む空でない文字列の配列、"
                "details は空でない項目名から空でない詳細文字列へのオブジェクトです。"
                "complete では evidence と details にそれぞれ1件以上を入れてください。"
                "escalate または failed でも evidence と details は必須で、項目がなければ [] と {} を使ってください。"
                "escalate の場合に限り escalation に空でない確認事項を入れ、"
                "それ以外では escalation を省略するか null にしてください。"
                + cutoff
            ),
        })
        return task_json, '{"task":' + task_json + "," + extra[1:]

    async def submit(self, task: Task, *, caller_tokens: Usage | None = None,
                     rework_of: str | None = None) -> Work:
        async with self._lock:
            self._usable()
            if rework_of is not None and rework_of not in self._work:
                raise KeyError(rework_of)
            if self.condition.lifetime == Lifetime.CONTINUED and not self._primed:
                raise RuntimeError("継続条件では先に共通コンテキストを準備してください")
            work_id = uuid4().hex
            original, prompt = self._render(work_id, task)
            started = time.monotonic()
            reply = None
            attempted = False
            error = None
            provider_reason = None
            details = {}
            try:
                if self.condition.lifetime == Lifetime.FRESH:
                    async with self._factory(self.condition.model) as session:
                        attempted = True
                        reply = await session.turn(prompt)
                else:
                    attempted = True
                    reply = await self._session.turn(prompt)
            except ProviderError as exc:
                error = exc.kind.value
                provider_reason = exc.reason
                if self.condition.lifetime == Lifetime.CONTINUED:
                    self._broken = True
                    await self._stack.aclose()
            except asyncio.CancelledError:
                if self.condition.lifetime == Lifetime.CONTINUED:
                    self._broken = True
                    await self._stack.aclose()
                raise

            status, result = Status.FAILED, "委託先の応答を取得できませんでした。"
            if reply is not None and error is None:
                if not reply.response.strip():
                    error = EMPTY_RESPONSE
                    result = "委託先から回答本文が返りませんでした。"
                elif self.condition.mode == Mode.NORMAL:
                    result = reply.response
                    if result.lstrip().startswith("要確認:"):
                        status = Status.ESCALATE
                    elif result.lstrip().startswith("失敗:"):
                        status = Status.FAILED
                    else:
                        status = Status.COMPLETE
                else:
                    try:
                        summary, details = parse_report(reply.response)
                        status = summary.status
                        result = json_text({
                            "work_id": work_id, "status": status, "conclusion": summary.conclusion,
                            "evidence": summary.evidence, "escalation": summary.escalation,
                            "detail_sections": summary.detail_sections,
                        })
                    except (ValueError, RecursionError):
                        error = INVALID_REPORT
                        details = {"未解析の応答": reply.response}
                        result = json_text({
                            "work_id": work_id, "status": status,
                            "conclusion": "委託先の応答を解析できませんでした。",
                            "detail_sections": list(details),
                        })
            if details:
                self._save(work_id, details)
            original_size, prompt_size = Size.of(original), Size.of(prompt)
            failure = failure_code(provider_reason or error) if status == Status.FAILED else None
            work = Work(work_id, result, Metrics(
                original_size, prompt_size if attempted else None, prompt_size - original_size,
                Size.of(reply.response) if reply is not None else None, Size.of(result),
                caller_tokens, reply.delta if reply is not None else None,
                time.monotonic() - started, status, rework_of, getattr(reply, "exit_code", None),
            ), error, failure)
            self._work[work_id] = work
            if rework_of is not None:
                self._reworks.setdefault(rework_of, []).append(attempted)
            return work

    def _save(self, work_id, details):
        if self._results_dir is None:
            self._details[work_id] = details
            return
        directory = self._results_dir / work_id
        directory.mkdir(mode=0o700)
        try:
            with (directory / "details.json").open("x", encoding="utf-8") as output:
                output.write(json_text(details))
        except BaseException:
            (directory / "details.json").unlink(missing_ok=True)
            directory.rmdir()
            raise

    def retrieve(self, work_id: str, sections: tuple[str, ...]) -> Retrieval:
        requested = tuple(dict.fromkeys(sections))
        if not requested:
            raise ValueError("取得する詳細項目を指定してください")
        details = (self._details[work_id] if self._results_dir is None else
                   json.loads(self._detail_path(work_id).read_text(encoding="utf-8")))
        payload = json_text({"work_id": work_id, "details": {name: details[name] for name in requested}})
        request = json_text({"work_id": work_id, "sections": sections})
        transfer = Transfer(Size.of(request), Size.of(payload))
        self._retrievals.setdefault(work_id, []).append(transfer)
        return Retrieval(payload, transfer)

    def handoff(
        self, work_id: str, extract: "Extractor", sources: "Iterable[Source]", *,
        required: "Iterable[str]" = (), sections: tuple[str, ...] = (),
    ) -> "Handoff":
        from .handoff import prepare_handoff

        work = self._work[work_id]
        details = {}
        unavailable = ()
        if sections and work.metrics.status != Status.FAILED:
            try:
                details = json.loads(self.retrieve(work_id, sections).payload)["details"]
            except KeyError:
                unavailable = tuple(dict.fromkeys(sections))
        return prepare_handoff(
            work_id, work.metrics.status, work.result, extract, sources,
            required=required, details=details,
            unavailable_sections=unavailable,
        )

    def _detail_path(self, work_id):
        if len(work_id) != 32 or any(char not in "0123456789abcdef" for char in work_id):
            raise KeyError(work_id)
        path = self._results_dir / work_id / "details.json"
        if not path.is_file():
            raise KeyError(work_id)
        return path

    def followups(self, work_id: str) -> Followups:
        if work_id not in self._work:
            self._detail_path(work_id)
        reworks = self._reworks.get(work_id, ())
        return Followups(tuple(self._retrievals.get(work_id, ())), len(reworks), sum(reworks))
