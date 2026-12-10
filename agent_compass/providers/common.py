"""Shared quota reports and bounded JSON subprocess I/O."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
import json
import os
import signal
from typing import Protocol


class Failure(StrEnum):
    TIMEOUT = "timeout"
    PROCESS = "process"
    JSON = "json"
    PROTOCOL = "protocol"
    LIMIT = "limit"
    WORKSPACE = "workspace"
    CLOSED = "closed"
    VM_UNAVAILABLE = "vm_unavailable"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNKNOWN = "unknown"
    AUTH = "auth"
    INTERRUPTED = "interrupted"
    FREE_MODEL_UNVERIFIED = "free_model_unverified"
    BILLING_UNVERIFIED = "billing_unverified"
    PAID_ENABLED = "paid_enabled"
    UNAVAILABLE = "unavailable"


class ProviderError(Exception):
    def __init__(self, kind: Failure, *, reason: Failure | None = None):
        self.kind = kind
        self.reason = kind if reason is None else reason
        super().__init__(kind.value)


@dataclass(frozen=True)
class Bucket:
    label: str
    remaining_fraction: Decimal | None
    resets_at: datetime | None


@dataclass(frozen=True)
class QuotaReport:
    provider: str
    observed_at: datetime
    buckets: tuple[Bucket, ...] = ()
    plan: str | None = None
    failure: Failure | None = None

    def is_stale(self, now: datetime, max_age: timedelta) -> bool:
        return now - self.observed_at >= max_age


class QuotaProvider(Protocol):
    async def quota(self) -> QuotaReport: ...


def utcnow():
    return datetime.now(timezone.utc)


def reset_time(value):
    try:
        if type(value) is int and value >= 0:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        if isinstance(value, str):
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is not None:
                return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def decimal_number(value, maximum):
    if type(value) not in (int, Decimal):
        return None
    number = Decimal(value)
    return number if number.is_finite() and 0 <= number <= maximum else None


def decode(data):
    try:
        value = json.loads(data, parse_float=Decimal)
    except (ValueError, UnicodeError, RecursionError):
        raise ProviderError(Failure.JSON) from None
    if not isinstance(value, dict):
        raise ProviderError(Failure.PROTOCOL)
    return value


def check_error(value, *, default=Failure.PROTOCOL):
    if isinstance(value, dict):
        if error_is_limit(value):
            raise ProviderError(Failure.LIMIT)
        detail = value.get("error")
        if isinstance(detail, dict) and error_is_limit(detail):
            raise ProviderError(Failure.LIMIT)
    elif isinstance(value, str) and error_is_limit({"message": value}):
        raise ProviderError(Failure.LIMIT)
    raise ProviderError(default)


def error_is_limit(value):
    for key in ("code", "status", "type", "subtype", "message", "error", "response", "result"):
        item = value.get(key)
        if item == 429:
            return True
        if isinstance(item, str) and any(marker in item.lower() for marker in (
            "rate limit", "rate_limit", "ratelimit", "quota exceeded",
            "quota exhausted", "resource_exhausted", "insufficient_quota",
            "usage limit", "too many requests",
        )):
            return True
    return False


class JsonProcess:
    def __init__(self, process, frames=None):
        self.process = process
        self.frames = frames

    @classmethod
    async def start(cls, argv, *, cwd=None, env=None, frames=None):
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True, limit=8 * 1024 * 1024,
            )
        except OSError:
            raise ProviderError(Failure.PROCESS) from None
        return cls(process, frames)

    async def send(self, value):
        try:
            line = json.dumps(value, ensure_ascii=False).encode() + b"\n"
            self.process.stdin.write(line)
            if self.frames is not None:
                self.frames.add("sent", len(line))
            await self.process.stdin.drain()
        except (OSError, RuntimeError):
            raise ProviderError(Failure.PROCESS) from None

    async def receive(self):
        try:
            line = await self.process.stdout.readline()
        except ValueError:
            raise ProviderError(Failure.JSON) from None
        if not line:
            raise ProviderError(Failure.PROCESS)
        if self.frames is not None:
            self.frames.add("received", len(line))
        return decode(line)

    async def close(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.stdin.close()
        # Drain before wait so a full pipe cannot delay reaping.
        while chunk := await self.process.stdout.read(65536):
            if self.frames is not None:
                self.frames.add("received", len(chunk), frame=False)
        await self.process.wait()
