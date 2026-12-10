"""Normalize provider counters without retaining raw CLI output."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from enum import StrEnum
import math


class Evidence(StrEnum):
    MEASURED = "measured"
    ESTIMATED = "estimated"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class Reading:
    value: int | float | None
    evidence: Evidence

    def __post_init__(self):
        if (self.value is None) != (self.evidence == Evidence.UNAVAILABLE):
            raise ValueError("値と計測区分が一致しません")


def measured(value):
    return Reading(value, Evidence.MEASURED) if value is not None else UNAVAILABLE


UNAVAILABLE = Reading(None, Evidence.UNAVAILABLE)


def counter(value):
    return value if type(value) is int and value >= 0 else None


def subtract(end, start):
    if end is None or start is None or end < start:
        return None
    return end - start


@dataclass(frozen=True)
class Usage:
    uncached_input: Reading
    cached_input: Reading
    output: Reading
    reasoning_output: Reading = UNAVAILABLE
    turns: Reading = UNAVAILABLE
    duration_seconds: Reading = UNAVAILABLE

    @property
    def uncached_input_plus_output(self) -> Reading:
        readings = (self.uncached_input, self.output)
        if any(reading.value is None for reading in readings):
            return UNAVAILABLE
        evidence = (
            Evidence.ESTIMATED
            if any(reading.evidence == Evidence.ESTIMATED for reading in readings)
            else Evidence.MEASURED
        )
        return Reading(sum(reading.value for reading in readings), evidence)


def codex_tokens(event: Mapping) -> Usage | None:
    """Normalize total_token_usage from a Codex session JSONL event."""
    payload = event.get("payload")
    if event.get("type") != "event_msg" or not isinstance(payload, Mapping):
        return None
    if payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    totals = info.get("total_token_usage") if isinstance(info, Mapping) else None
    if not isinstance(totals, Mapping):
        return None
    cached = counter(totals.get("cached_input_tokens"))
    return Usage(
        uncached_input=measured(subtract(counter(totals.get("input_tokens")), cached)),
        cached_input=measured(cached),
        output=measured(counter(totals.get("output_tokens"))),
        reasoning_output=measured(counter(totals.get("reasoning_output_tokens"))),
    )


def antigravity_tokens(result: Mapping) -> Usage:
    """Normalize a turn result's cumulative counters."""
    usage = result.get("usage")
    if not isinstance(usage, Mapping):
        usage = {}
    duration = result.get("duration_seconds")
    if type(duration) not in (int, float) or duration < 0:
        duration = None
    elif isinstance(duration, float) and not math.isfinite(duration):
        duration = None
    return Usage(
        uncached_input=measured(counter(usage.get("input_tokens"))),
        cached_input=measured(counter(usage.get("cache_read_tokens"))),
        output=measured(counter(usage.get("output_tokens"))),
        reasoning_output=measured(counter(usage.get("thinking_tokens"))),
        turns=measured(counter(result.get("num_turns"))),
        duration_seconds=measured(duration),
    )


def usage_delta(before: Usage, after: Usage) -> Usage:
    """Compare snapshots already verified to belong to the same counter lifetime."""
    readings = [(getattr(before, field.name), getattr(after, field.name)) for field in fields(Usage)]
    if any(start.value is not None and end.value is not None and end.value < start.value
           for start, end in readings):
        return Usage(*(UNAVAILABLE for _ in readings))

    def difference(start, end):
        value = subtract(end.value, start.value)
        if value is None:
            return UNAVAILABLE
        if Evidence.ESTIMATED in (start.evidence, end.evidence):
            return Reading(value, Evidence.ESTIMATED)
        return measured(value)

    return Usage(*(difference(start, end) for start, end in readings))


@dataclass(frozen=True)
class Quota:
    remaining_fraction: Reading
    resets_at: int | None = None


def fraction(value):
    return value if type(value) in (int, float) and 0 <= value <= 1 else None


def codex_quotas(response: Mapping) -> dict[int, Quota]:
    """Index account/rateLimits/read windows by duration in minutes."""
    result = response.get("result")
    limits = result.get("rateLimits") if isinstance(result, Mapping) else None
    if not isinstance(limits, Mapping):
        return {}
    quotas = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if not isinstance(window, Mapping):
            continue
        minutes = counter(window.get("windowDurationMins"))
        percent = window.get("usedPercent")
        if minutes:
            remaining = None
            if type(percent) in (int, float) and 0 <= percent <= 100:
                remaining = (100 - percent) / 100
            quotas[minutes] = Quota(measured(remaining), counter(window.get("resetsAt")))
    return quotas


def antigravity_quotas(response: Mapping) -> tuple[Quota, ...]:
    """Extract usage buckets in provider order, discarding other fields."""
    command = response.get("command")
    data = command.get("data") if isinstance(command, Mapping) else None
    groups = data.get("groups") if isinstance(data, Mapping) else None
    if not isinstance(groups, list):
        return ()
    quotas = []
    for group in groups:
        buckets = group.get("buckets") if isinstance(group, Mapping) else None
        if isinstance(buckets, list):
            quotas.extend(
                Quota(measured(fraction(bucket.get("remaining_fraction"))))
                for bucket in buckets if isinstance(bucket, Mapping)
            )
    return tuple(quotas)
