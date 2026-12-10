"""Codex App Server read-only quota exchange."""

import asyncio
from decimal import Decimal, localcontext

from .. import __version__
from .common import (
    Bucket, Failure, JsonProcess, ProviderError, QuotaReport, check_error,
    decimal_number, reset_time, utcnow,
)

PLANS = frozenset((
    "free", "go", "plus", "pro", "prolite", "team", "business", "enterprise",
    "edu", "guest", "unknown",
))
WINDOWS = {300: "5時間", 10080: "週間"}


def parse_quota(result):
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise ProviderError(Failure.PROTOCOL)
    plan = limits.get("planType")
    windows = {}
    for key in ("primary", "secondary"):
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        minutes = window.get("windowDurationMins")
        if type(minutes) is not int or minutes not in WINDOWS:
            continue
        used = decimal_number(window.get("usedPercent"), 100)
        remaining = None
        if used is not None:
            with localcontext() as context:
                context.prec = max(28, 4 - used.as_tuple().exponent)
                remaining = (Decimal(100) - used).scaleb(-2)
        windows[minutes] = Bucket(WINDOWS[minutes], remaining, reset_time(window.get("resetsAt")))
    buckets = tuple(windows.get(minutes, Bucket(label, None, None))
                    for minutes, label in WINDOWS.items())
    return QuotaReport("Codex", utcnow(), buckets, plan if isinstance(plan, str) and plan in PLANS else None)


class CodexProvider:
    def __init__(self, argv=("codex", "app-server"), timeout=30):
        self.argv = argv
        self.timeout = timeout

    async def quota(self):
        process = None
        try:
            async with asyncio.timeout(self.timeout):
                process = await JsonProcess.start(self.argv)
                await process.send({
                    "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": "agent-compass", "version": __version__}},
                })
                await self._response(process, 1)
                await process.send({"method": "initialized"})
                await process.send({"id": 2, "method": "account/rateLimits/read"})
                return parse_quota(await self._response(process, 2))
        except TimeoutError:
            return QuotaReport("Codex", utcnow(), failure=Failure.TIMEOUT)
        except ProviderError as error:
            return QuotaReport("Codex", utcnow(), failure=error.kind)
        finally:
            if process is not None:
                await process.close()

    @staticmethod
    async def _response(process, request_id):
        while True:
            message = await process.receive()
            if not isinstance(message.get("id"), int) or message["id"] != request_id:
                continue
            if "error" in message:
                check_error(message["error"])
            result = message.get("result")
            if not isinstance(result, dict):
                raise ProviderError(Failure.PROTOCOL)
            return result
