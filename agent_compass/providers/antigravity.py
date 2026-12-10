"""Antigravity quota reader and single-flight stream session."""

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
import subprocess
import os
import signal
import tempfile
import time

from ..measurement import Usage, antigravity_tokens, usage_delta
from .common import (
    Bucket, Failure, JsonProcess, ProviderError, QuotaReport, check_error,
    decimal_number, decode, reset_time, utcnow,
)

WINDOWS = {"daily": "日間", "weekly": "週間", "monthly": "月間"}


def parse_quota(response):
    status = response.get("status")
    if status not in (None, "SUCCESS"):
        check_error(response, default=Failure.UNKNOWN if status == "ERROR" else Failure.PROTOCOL)
    command = response.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ProviderError(Failure.PROTOCOL)
    buckets = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            raise ProviderError(Failure.PROTOCOL)
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict):
                raise ProviderError(Failure.PROTOCOL)
            window = bucket.get("window")
            label = WINDOWS.get(window, "利用枠") if isinstance(window, str) else "利用枠"
            buckets.append(Bucket(
                f"{label} {len(buckets) + 1}",
                decimal_number(bucket.get("remaining_fraction"), 1),
                reset_time(bucket.get("reset_time")),
            ))
    return QuotaReport("Antigravity", utcnow(), tuple(buckets))


class AntigravityProvider:
    def __init__(self, argv=("agy", "usage", "--output-format", "json"), timeout=30, *, cwd=None, env=None):
        self.cwd = cwd
        self.env = env
        self.argv = argv
        self.timeout = timeout

    async def quota(self):
        return await asyncio.to_thread(self._quota)

    def _quota(self):
        try:
            result = subprocess.run(
                self.argv, cwd=self.cwd, env=self.env, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                timeout=self.timeout, check=False,
            )
            if result.returncode and not result.stdout.strip():
                raise ProviderError(Failure.PROCESS)
            report = parse_quota(decode(result.stdout))
            if result.returncode:
                raise ProviderError(Failure.PROCESS)
            return report
        except subprocess.TimeoutExpired:
            return QuotaReport("Antigravity", utcnow(), failure=Failure.TIMEOUT)
        except OSError:
            return QuotaReport("Antigravity", utcnow(), failure=Failure.PROCESS)
        except ProviderError as error:
            return QuotaReport("Antigravity", utcnow(), failure=error.kind)


STREAM_ARGS = (
    "--print=", "--input-format", "stream-json", "--output-format", "stream-json",
    "--model", "gemini-4-hydrogen-low", "--mode", "plan", "--sandbox",
    "--disable-slash-commands",
)


SINGLE_ARGS = (
    "--model", "gemini-4-hydrogen-low", "--effort", "low", "--mode", "plan",
    "--sandbox", "--output-format", "json",
)


class AntigravitySingleShot:
    """A fresh print process for each request, with no live stdin."""

    def __init__(self, argv, *, wrapped=False, cwd=None, env=None, frames=None, timeout=110):
        self.argv = argv
        self.wrapped = wrapped
        self.cwd = cwd
        self.env = env
        self.frames = frames
        self.timeout = timeout

    async def turn(self, prompt):
        # The Landlock worker receives the prompt, then builds the same agy argv.
        print_arg = f"--print={prompt}"
        argv = (*self.argv, prompt if self.wrapped else print_arg)
        start = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except (OSError, ValueError):
            raise ProviderError(Failure.PROCESS) from None
        if self.frames is not None:
            self.frames.add("sent", len(os.fsencode(print_arg)) + 1)
        exchange = asyncio.create_task(process.communicate())
        try:
            stdout, _ = await asyncio.wait_for(asyncio.shield(exchange), self.timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, _ = await exchange
            if self.frames is not None:
                self.frames.add("received", len(stdout), frame=False)
            if isinstance(exc, TimeoutError):
                raise ProviderError(Failure.TIMEOUT) from None
            raise
        if self.frames is not None:
            self.frames.add("received", len(stdout), frame=bool(stdout))
        return single_result(stdout, process.returncode, time.monotonic() - start)


def single_result(stdout, exit_code, elapsed):
    try:
        result = stdout if isinstance(stdout, dict) else decode(stdout)
    except ProviderError:
        if exit_code:
            raise ProviderError(Failure.PROCESS) from None
        raise
    status = result.get("status")
    if status == "ERROR" or result.get("error"):
        check_error(result, default=Failure.PROCESS if exit_code else Failure.UNKNOWN)
    if exit_code:
        raise ProviderError(Failure.PROCESS)
    if status != "SUCCESS":
        raise ProviderError(Failure.PROTOCOL)
    session_id = result.get("conversation_id")
    response = result.get("response")
    if response is None:
        response = ""
    if not isinstance(session_id, str) or not session_id or not isinstance(response, str):
        raise ProviderError(Failure.PROTOCOL)
    usage = stream_usage(result)
    return Turn(session_id, response, usage, usage, elapsed, exit_code)


def user_frame(prompt):
    return {
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }


def terminal_payload(event):
    kind = event.get("event", event.get("type"))
    if kind == "error" or event.get("is_error") is True:
        check_error(event, default=Failure.UNKNOWN)
    if kind != "result":
        return None
    nested = event.get("result")
    payload = nested if isinstance(nested, dict) else event
    if (payload.get("status") not in (None, "SUCCESS")
            or payload.get("subtype") not in (None, "success")
            or payload.get("is_error") is True):
        check_error(payload, default=Failure.UNKNOWN)
    return payload


def stream_usage(payload):
    duration = payload.get("duration_seconds")
    if isinstance(duration, Decimal):
        payload = {**payload, "duration_seconds": float(duration)}
    return antigravity_tokens(payload)


@dataclass(frozen=True)
class Turn:
    session_id: str = field(repr=False)
    response: str = field(repr=False)
    cumulative: Usage
    delta: Usage
    elapsed_seconds: float
    exit_code: int | None = None


class AntigravitySession:
    """One fresh process, scoped to a private scratch directory."""

    def __init__(self, *, workspace=None, timeout=60, _mock_argv=None, _launcher=None, frames=None):
        if workspace is not None:
            raise ProviderError(Failure.WORKSPACE)
        # This stage exposes execution only to subprocess mocks. Live launch
        # requires a separately verified filesystem and billing policy.
        self._mock_argv = _mock_argv
        self._launcher = _launcher
        self._frames = frames
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._process = None
        self._scratch = None
        self._closed = False
        self._session_id = None
        self._previous = None

    async def __aenter__(self):
        async with self._lock:
            if self._closed or self._process is not None:
                raise ProviderError(Failure.CLOSED)
            if self._mock_argv is None and self._launcher is None:
                raise ProviderError(Failure.WORKSPACE)
            self._scratch = tempfile.TemporaryDirectory(prefix="agent-compass-")
            try:
                if self._launcher is not None:
                    self._process = await self._launcher(self._frames)
                else:
                    self._process = await JsonProcess.start(
                        (*self._mock_argv, *STREAM_ARGS), cwd=self._scratch.name, frames=self._frames,
                    )
            except BaseException:
                await self._close()
                raise
        return self

    async def __aexit__(self, *exc):
        async with self._lock:
            await self._close()

    async def _close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._process is not None:
                await self._process.close()
        finally:
            if self._scratch is not None:
                self._scratch.cleanup()

    async def turn(self, prompt: str) -> Turn:
        async with self._lock:
            if self._closed or self._process is None:
                raise ProviderError(Failure.CLOSED)
            try:
                start = time.monotonic()
                async with asyncio.timeout(self._timeout):
                    await self._process.send(user_frame(prompt))
                    result = await self._terminal()
                return self._record(result, time.monotonic() - start)
            except TimeoutError:
                await self._close()
                raise ProviderError(Failure.TIMEOUT) from None
            except (ProviderError, asyncio.CancelledError):
                await self._close()
                raise

    async def _terminal(self):
        # Google documents text_delta as incremental, even on DONE steps.
        # Keep fragments for this turn only and prefer the terminal answer.
        fragments = []
        while True:
            event = await self._process.receive()
            result = terminal_payload(event)
            if result is not None:
                response = result.get("response", result.get("result"))
                if response is None or (isinstance(response, str) and not response.strip()):
                    session_id = result.get("conversation_id", result.get("session_id"))
                    response = "".join(
                        text for conversation, text in fragments
                        if conversation is None or conversation == session_id
                    )
                    return {**result, "response": response if response.strip() else ""}
                return result
            if event.get("event") == "step_update":
                step = event.get("step_update")
                if isinstance(step, dict) and step.get("step_type") == "agent_response":
                    text = step.get("text_delta")
                    if isinstance(text, str):
                        fragments.append((step.get("conversation_id"), text))

    def _record(self, result, elapsed):
        session_id = result.get("conversation_id", result.get("session_id"))
        response = result.get("response", result.get("result"))
        if not isinstance(session_id, str) or not session_id or not isinstance(response, str):
            raise ProviderError(Failure.PROTOCOL)
        if self._session_id is not None and session_id != self._session_id:
            raise ProviderError(Failure.PROTOCOL)
        current = stream_usage(result)
        delta = current if self._previous is None else usage_delta(self._previous, current)
        self._session_id = session_id
        self._previous = current
        return Turn(session_id, response, current, delta, elapsed)
