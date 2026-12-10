"""OpenCode CLI adapter, pinned to its explicitly free DeepSeek model."""

import asyncio
from dataclasses import dataclass
import json
from html import unescape
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from decimal import Decimal
from urllib.request import Request, urlopen

from .common import Bucket, Failure, ProviderError, QuotaReport, decode, utcnow


MODEL = "opencode/deepseek-v4.1-flash-free"
PROVIDER = "OpenCode"
CATALOG = "https://opencode.ai/docs/console/models/"
CATALOG_LIMIT = 512 * 1024


def verify_free_model():
    request = Request(CATALOG, headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"})
    try:
        with urlopen(request, timeout=8) as response:
            if response.geturl() != CATALOG:
                raise ValueError("unexpected catalog URL")
            data = response.read(CATALOG_LIMIT + 1)
        if len(data) > CATALOG_LIMIT:
            raise ValueError("catalog size limit")
        page = " ".join(unescape(re.sub(r"<[^>]+>", "", data.decode("utf-8"))).split())
        if not (re.search(r"(?<![\w.-])" + re.escape(MODEL.split("/", 1)[1]) + r"(?![\w.-])", page)
                and "DeepSeek V4.1 Flash Free is free on OpenCode for a limited time" in page):
            raise ValueError("free offering could not be confirmed")
    except (OSError, ValueError):
        raise ProviderError(Failure.FREE_MODEL_UNVERIFIED) from None


@dataclass(frozen=True)
class OpenCodeTurn:
    response: str
    model: str
    tokens: dict
    cost: float | None
    cli_version: str


@dataclass(frozen=True)
class OpenCodeQuota(QuotaReport):
    execution_tool: str = "opencode"
    model: str = MODEL
    cli_version: str | None = None


def installation(executable=None):
    executable = executable or shutil.which("opencode")
    if executable is None:
        return False, None
    try:
        result = subprocess.run([executable, "--version"], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=5, check=True, env=os.environ.copy())
    except (OSError, subprocess.SubprocessError):
        return True, None
    match = re.search(rb"\bv?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)\b", result.stdout)
    return True, match[1].decode("ascii") if match else None


def quota_unavailable(version=None, failure=Failure.UNAVAILABLE):
    # OpenCode does not expose the DeepSeek free-tier remaining balance or reset time.
    return OpenCodeQuota(PROVIDER, utcnow(), (Bucket("DeepSeek V4.1 Flash Free", None, None),),
                         failure=failure, cli_version=version)


def permission_config(root, paths=(), *, analysis=False):
    root = Path(root).resolve()
    # Wildcard permissions also cover extension/MCP actions whose names are dynamic.
    rules = [{"action": "*", "resource": "*", "effect": "deny"}]
    rules.append({"action": "external_directory", "resource": "*", "effect": "deny"})
    if not analysis:
        rules.extend([
            # OpenCode checks project reads with location-relative paths and
            # canonical absolute paths outside the active location.
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "glob", "resource": "*", "effect": "allow"},
            {"action": "grep", "resource": "*", "effect": "allow"},
            {"action": "edit", "resource": "*", "effect": "deny"},
        ])
        for path in paths:
            target = (root / path).resolve()
            if not target.is_relative_to(root) or not path or any(c in path for c in "*?[]\n\r"):
                raise ProviderError(Failure.WORKSPACE)
            rules.extend({"action": "edit", "resource": resource, "effect": "allow"}
                         for resource in (path.replace("\\", "/"), str(target)))
    # Re-pin auxiliary title requests as well as the primary run to avoid paid title models.
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": MODEL,
        "default_agent": "agent_compass",
        "update": "disable",
        "agents": {"agent_compass": {
            "description": "Agent Compass delegated work",
            "mode": "primary", "model": MODEL,
            "permissions": rules,
        }, "title": {"model": MODEL}},
        "mcp": {"servers": {}}, "plugins": [], "permissions": rules,
    }


def arguments(prompt, config, *, analysis=False):
    return ("opencode", "--standalone", "run", "--format", "json", "--model", MODEL,
            "--agent", "agent_compass", "--title", "Agent Compass delegation", prompt)


class OpenCodeProvider:
    async def quota(self, **_kwargs):
        executable = shutil.which("opencode")
        if executable is None:
            return quota_unavailable(failure=Failure.PROCESS)
        _, version = await asyncio.to_thread(installation, executable)
        if version is None:
            return quota_unavailable(failure=Failure.UNAVAILABLE)
        return quota_unavailable(version)

    async def edit(self, root, prompt, paths, *, runner=None):
        return await self._run(root, prompt, paths, analysis=False, runner=runner)

    async def analyze(self, root, prompt, *, runner=None):
        return await self._run(root, prompt, (), analysis=True, runner=runner)

    async def _run(self, root, prompt, paths, *, analysis, runner):
        executable = shutil.which("opencode")
        if executable is None:
            raise ProviderError(Failure.PROCESS)
        _, version = await asyncio.to_thread(installation, executable)
        try:
            parsed_version = tuple(int(piece) for piece in version.split(".")[:3]) if version else ()
        except ValueError:
            parsed_version = ()
        if parsed_version < (2, 4, 5):
            raise ProviderError(Failure.UNAVAILABLE)
        if analysis:
            try:
                await asyncio.wait_for(asyncio.to_thread(verify_free_model), timeout=10)
            except TimeoutError:
                raise ProviderError(Failure.FREE_MODEL_UNVERIFIED) from None
        try:
            config = permission_config(root, paths, analysis=analysis)
        except (OSError, ValueError):
            raise ProviderError(Failure.WORKSPACE) from None
        env = os.environ.copy()
        # OpenCode consumes auth from its normal user store; only execution settings are temporary.
        env["OPENCODE_AUTO_UPDATE"] = "0"
        env.pop("OPENCODE_CONFIG", None)
        try:
            with tempfile.TemporaryDirectory(prefix="agent-compass-opencode-") as directory:
                config_path = Path(directory) / "opencode.json"
                config_path.write_text(json.dumps(config, separators=(",", ":")), encoding="utf-8")
                config_path.chmod(0o600)
                env["OPENCODE_CONFIG"] = str(config_path)
                argv = (str(Path(executable).resolve()), *arguments(prompt, config, analysis=analysis)[1:])
                try:
                    result = await (runner or run_cli)(argv, cwd=root, env=env)
                except (TimeoutError, subprocess.TimeoutExpired):
                    raise ProviderError(Failure.TIMEOUT) from None
                except OSError:
                    raise ProviderError(Failure.PROCESS) from None
                turn = parse_result(result.returncode, result.stdout, result.stderr)
                return OpenCodeTurn(turn.response, turn.model, turn.tokens, turn.cost, version)
        except OSError:
            raise ProviderError(Failure.PROCESS) from None


async def run_cli(argv, *, cwd, env):
    process = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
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


def classify_error(stderr, returncode):
    text = stderr.decode("utf-8", errors="replace").lower()
    if returncode in (130, 143, -2, -15):
        return Failure.INTERRUPTED
    if any(word in text for word in ("429", "rate limit", "too many requests", "quota exhausted", "limit reached",
                                     "usage limit", "free tier limit", "daily request limit",
                                     "insufficient quota", "no free requests remaining")):
        return Failure.LIMIT
    if any(word in text for word in ("401", "unauthorized", "not authenticated", "not logged in")):
        return Failure.AUTH
    if "model unavailable" in text or "model not found" in text:
        return Failure.UNAVAILABLE
    if returncode:
        return Failure.PROCESS
    return None


def parse_result(returncode, stdout, stderr):
    response, model, token_data, cost = [], MODEL, {}, None
    try:
        for line in stdout.splitlines():
            if not line.strip():
                continue
            event = decode(line)
            part = event.get("part") if isinstance(event.get("part"), dict) else event
            if event.get("type") in ("text", "assistant.message"):
                value = part.get("text", part.get("content"))
                if isinstance(value, str):
                    response.append(value)
            if event.get("type") in ("step_finish", "session.idle", "assistant.message"):
                if isinstance(part.get("modelID"), str):
                    model = part["modelID"]
                if isinstance(part.get("providerID"), str) and part["providerID"] != "opencode":
                    raise ProviderError(Failure.UNAVAILABLE)
                tokens_value = part.get("tokens")
                if isinstance(tokens_value, dict):
                    token_data = tokens_value
                value = part.get("cost")
                if type(value) in (int, float, Decimal) and value >= 0 and Decimal(value).is_finite():
                    cost = float(value)
            if event.get("type") in ("error", "session.error"):
                message = json.dumps(event, ensure_ascii=False).lower()
                raise ProviderError(Failure.LIMIT if any(t in message for t in ("429", "quota", "rate limit"))
                                    else Failure.PROTOCOL)
    except ProviderError:
        raise
    except (ValueError, RecursionError):
        raise ProviderError(Failure.JSON) from None
    failure = classify_error(stderr, returncode)
    if failure is not None:
        raise ProviderError(failure)
    # Refuse any provider/model override or paid fallback, including auxiliary output.
    if model not in (MODEL, "deepseek-v4.1-flash-free"):
        raise ProviderError(Failure.UNAVAILABLE)
    if cost not in (None, 0, 0.0):
        raise ProviderError(Failure.PAID_ENABLED)
    return OpenCodeTurn("".join(response), MODEL, token_data, cost, "unknown")
