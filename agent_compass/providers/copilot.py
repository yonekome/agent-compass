"""GitHub Copilot CLI diagnostics and mock-tested direct-edit adapter."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import os
import re
import shutil
import signal
import subprocess

from ..billing import BillingSettings, BillingState
from ..measurement import counter
from .common import Failure, ProviderError, decode, error_is_limit, utcnow
from .copilot_quota import CopilotQuota, query_quota


@dataclass(frozen=True)
class CopilotTurn:
    response: str
    model_tokens: dict
    nano_ai_units: int | None


def installation(executable=None):
    executable = executable or shutil.which("copilot")
    if executable is None:
        return False, None
    try:
        result = subprocess.run(
            [executable, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=5, check=True, env={**os.environ, "COPILOT_AUTO_UPDATE": "false"},
        )
    except (OSError, subprocess.SubprocessError):
        return True, None
    match = re.search(rb"\b[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?\b", result.stdout)
    return True, match[0].decode("ascii") if match else None


class CopilotProvider:
    def __init__(self, settings=None):
        self.settings = settings if settings is not None else BillingSettings()

    async def quota(self, version=None, *, executable=None, env=None):
        executable = executable or shutil.which("copilot")
        if executable is None:
            return CopilotQuota("GitHub Copilot", utcnow(), failure=Failure.PROCESS)
        if version is None:
            _, version = await asyncio.to_thread(installation, executable)
        return await query_quota(executable, version, env=env)

    async def edit(self, root, prompt, paths, *, runner=None):
        argv = edit_arguments(prompt, paths)
        return await self._run_checked(root, argv, runner)

    async def analyze(self, root, prompt, *, runner=None):
        argv = (
            "copilot", f"--prompt={prompt}", "--output-format=json", "--model=auto", "--mode=interactive",
            "--no-ask-user", "--no-auto-update", "--no-color", "--no-custom-instructions",
            "--sync-session=off", "--disable-builtin-mcps", "--disable-mcp-server=computer-use",
            "--disallow-temp-dir", "--available-tools=view", "--deny-tool=read,write,shell,url",
        )
        return await self._run_checked(root, argv, runner)

    async def _run_checked(self, root, argv, runner):
        executable = shutil.which("copilot")
        env = {key: value for key, value in os.environ.items() if key not in {
            "COPILOT_ALLOW_ALL", "COPILOT_ASSISTED_APPROVAL", "GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS",
        }}
        env["COPILOT_AUTO_UPDATE"] = "false"
        if executable is None:
            raise ProviderError(Failure.PROCESS)
        config = Path(env.get("COPILOT_HOME") or Path.home() / ".copilot").resolve()
        if any(value and (key.startswith("COPILOT_PROVIDER_") or key == "COPILOT_PROVIDERS_CONFIG")
               for key, value in env.items()) or (config / "providers.json").exists():
            raise ProviderError(Failure.AUTH)
        env["COPILOT_HOME"] = str(config)
        executable = str(Path(executable).resolve())
        report = await self.quota(executable=executable, env=env)
        _, failure = delegation_status(report, self.settings)
        if failure is not None:
            raise ProviderError(failure)
        try:
            result = await (runner or run_cli)((executable, *argv[1:]), cwd=root, env=env)
        except (TimeoutError, subprocess.TimeoutExpired):
            raise ProviderError(Failure.TIMEOUT) from None
        except OSError:
            raise ProviderError(Failure.PROCESS) from None
        return parse_result(result.returncode, result.stdout, result.stderr)


def delegation_status(report, settings):
    identity = report.account if report.authenticated is True and report.account_host == "github.com" else None
    state = settings.effective("copilot", identity)
    if identity is None:
        return state, Failure.AUTH
    if state == BillingState.PAID_ENABLED:
        return state, Failure.PAID_ENABLED
    if state not in (BillingState.AUTOMATIC, BillingState.USER_CONFIRMED):
        return state, Failure.BILLING_UNVERIFIED
    if report.failure is not None:
        return state, report.failure
    if report.remaining is None:
        return state, Failure.UNAVAILABLE
    if report.remaining <= 0:
        return state, Failure.LIMIT
    return state, None


async def run_cli(argv, *, cwd, env):
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 300)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.communicate()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def edit_arguments(prompt, paths):
    if not paths or any(not path or any(c in path for c in ",()*?[]\\\r\n") for path in paths):
        raise ProviderError(Failure.WORKSPACE)
    return (
        "copilot", f"--prompt={prompt}", "--output-format=json", "--model=auto", "--mode=interactive",
        "--no-ask-user", "--no-auto-update", "--no-color", "--no-custom-instructions", "--sync-session=off",
        "--disable-builtin-mcps", "--disallow-temp-dir", "--available-tools=view,edit,apply_patch",
        "--allow-tool=read", *(f"--allow-tool=write({path})" for path in paths),
        "--deny-tool=shell,url",
    )


def classify_error(error, default):
    if error_is_limit(error):
        return Failure.LIMIT
    if error.get("statusCode") in (402, 429):
        return Failure.LIMIT
    if error.get("statusCode") == 401 or error.get("status") == 401:
        return Failure.AUTH
    for key in ("errorType", "code", "message"):
        value = error.get(key)
        if not isinstance(value, str):
            continue
        value = value.lower()
        if any(text in value for text in ("credits exhausted", "insufficient credits", "ai_credit_limit")):
            return Failure.LIMIT
        if any(text in value for text in ("authentication failed", "not logged in", "unauthorized")):
            return Failure.AUTH
    return default


def parse_result(returncode, stdout, stderr):
    if returncode in (130, 143, -2, -15):
        raise ProviderError(Failure.INTERRUPTED)
    failure = classify_error({"message": stderr.decode("utf-8", errors="replace")}, None)
    if returncode and failure is not None:
        raise ProviderError(failure)
    response = ""
    usage = {}
    try:
        for line in stdout.splitlines():
            if not line.strip():
                continue
            event = decode(line)
            data = event.get("data")
            if not isinstance(data, dict):
                continue
            if event.get("type") == "session.error":
                raise ProviderError(classify_error(data, Failure.PROTOCOL))
            if event.get("type") == "assistant.message" and not (data.get("parentToolCallId") or data.get("toolRequests")):
                content = data.get("content")
                if isinstance(content, str) and content.strip():
                    response = content
            if event.get("type") == "session.shutdown":
                usage = data
    except ProviderError as exc:
        if returncode and exc.kind == Failure.JSON:
            raise ProviderError(Failure.PROCESS) from None
        raise
    if returncode:
        raise ProviderError(Failure.PROCESS)
    return CopilotTurn(response, model_tokens(usage.get("modelMetrics")), counter(usage.get("totalNanoAiu")))


def model_tokens(models):
    readings = {}
    if not isinstance(models, dict):
        return readings
    for model, record in models.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model) or not isinstance(record, dict):
            continue
        usage = record.get("usage")
        if not isinstance(usage, dict):
            continue
        total, read, write = (counter(usage.get(key)) for key in ("inputTokens", "cacheReadTokens", "cacheWriteTokens"))
        uncached = total - read - write if None not in (total, read, write) and total >= read + write else None
        readings[model] = {
            "uncached_input": uncached, "cached_input": read, "cache_write": write,
            "output": counter(usage.get("outputTokens")), "reasoning_output": counter(usage.get("reasoningTokens")),
        }
    return readings
