"""Read Copilot account usage using only the CLI's informational slash commands."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path
import re
import select
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import time

from .common import Bucket, Failure, JsonProcess, ProviderError, QuotaReport, reset_time, utcnow


CLI_OPTIONS = ("--no-auto-update", "--no-custom-instructions", "--disable-builtin-mcps",
               "--sync-session=off", "--no-color")
TERMINAL_CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
ACCOUNT = r"([a-zA-Z0-9][a-zA-Z0-9_.@-]{0,127})"
USAGE_HEADING = "Active account/provider usage"


@dataclass(frozen=True)
class CopilotQuota(QuotaReport):
    authenticated: bool | None = None
    account: str | None = None
    account_host: str | None = None
    monthly_limit: Decimal | None = None
    used: Decimal | None = None
    reset_in: str | None = None

    @property
    def remaining(self):
        if self.monthly_limit is not None and self.used is not None:
            return max(Decimal(0), self.monthly_limit - self.used)
        return None


def parse_account_usage(usage, identity=""):
    authenticated = None
    account = None
    account_host = None
    if signed_in := re.search(r"Signed in to https://([a-zA-Z0-9.-]+) as " + ACCOUNT + r" \(", identity):
        authenticated, account, account_host = True, signed_in[2], signed_in[1].lower()
    elif re.search(r"not (?:signed|logged) in|no active account", identity, re.IGNORECASE):
        authenticated = False
    if authenticated is not False:
        active = re.search(r"Active account \(credentials & quota\)\s+" + ACCOUNT + r" \(", usage)
        if active:
            if account is not None and active[1].lower() != account.lower():
                # Identity changed between the account's usage and identity queries.
                authenticated, account, account_host = None, None, None
            elif account is None:
                authenticated, account = True, active[1]

    # Session credit totals do not describe the account's monthly allowance.
    _, _, section = usage.partition(USAGE_HEADING)
    section = section.split("Current session", 1)[0]
    limit = used = remaining_fraction = reset_in = resets_at = None
    if monthly := re.search(rf"(?<![\d,.])({NUMBER})\s*/\s*({NUMBER})\s+AIC\b", section):
        used, limit = (Decimal(value.replace(",", "")) for value in monthly.groups())
        if limit > 0:
            remaining_fraction = max(Decimal(0), limit - used) / limit
    if remaining_fraction is None:
        percent = re.search(rf"\bPlan[^\r\n]*?({NUMBER})% used\b", section)
        if percent:
            value = Decimal(percent[1].replace(",", ""))
            if 0 <= value <= 100:
                remaining_fraction = 1 - value / 100
    if relative := re.search(r"\bresets in (\d+ (?:days?|hours?|minutes?))\b", section):
        reset_in = relative[1]
    if absolute := re.search(r"\bresets at (\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|[+-]\d\d:\d\d))\b", section):
        resets_at = reset_time(absolute[1])
    buckets = (Bucket("月間", remaining_fraction, resets_at),) if section else ()
    failure = (Failure.AUTH if authenticated is False else Failure.UNAVAILABLE) if (
        remaining_fraction is None and limit is None
    ) else None
    return CopilotQuota("GitHub Copilot", utcnow(), buckets, failure=failure,
                        authenticated=authenticated, account=account, account_host=account_host, monthly_limit=limit,
                        used=used, reset_in=reset_in)


async def acp_usage(executable, cwd, *, env=None):
    client = await JsonProcess.start((executable, "--acp", "--stdio", *CLI_OPTIONS), cwd=cwd, env=env)
    session = None
    advertised = {}
    chunks = []
    chunk_size = 0

    async def receive():
        nonlocal chunk_size
        frame = await client.receive()
        if frame.get("method") == "session/update":
            params = frame.get("params", {})
            if isinstance(params, dict) and isinstance(session_id := params.get("sessionId"), str):
                update = params.get("update")
                if isinstance(update, dict):
                    if update.get("sessionUpdate") == "available_commands_update":
                        items = update.get("availableCommands")
                        advertised[session_id] = {item["name"] for item in items if isinstance(item, dict)
                                    and isinstance(item.get("name"), str)} if isinstance(items, list) else set()
                    if session_id == session and update.get("sessionUpdate") == "agent_message_chunk":
                        content = update.get("content")
                        if isinstance(content, dict) and content.get("type") == "text":
                            if isinstance(content.get("text"), str):
                                chunk_size += len(content["text"])
                                if chunk_size > 256 * 1024:
                                    raise ProviderError(Failure.PROTOCOL)
                                chunks.append(content["text"])
        elif "method" in frame and "id" in frame:
            # An informational command should never request any client tools.
            raise ProviderError(Failure.PROTOCOL)
        return frame

    async def call(request_id, method, params):
        await client.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            frame = await receive()
            if frame.get("id") == request_id and "method" not in frame:
                result = frame.get("result")
                if not isinstance(result, dict):
                    raise ProviderError(Failure.PROTOCOL)
                return result

    try:
        async with asyncio.timeout(8):
            initialized = await call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            if initialized.get("protocolVersion") != 1:
                raise ProviderError(Failure.PROTOCOL)
            started = await call(2, "session/new", {"cwd": cwd, "mcpServers": []})
            session = started.get("sessionId")
            if not isinstance(session, str) or not session:
                raise ProviderError(Failure.PROTOCOL)
            while session not in advertised:
                await receive()
            outputs = []
            for request_id, name, text in ((3, "usage", "/usage"), (4, "user", "/user show")):
                # Unadvertised slash commands can be treated as model prompts.
                if name not in advertised[session]:
                    outputs.append("")
                    continue
                chunks.clear()
                chunk_size = 0
                result = await call(request_id, "session/prompt", {
                    "sessionId": session, "prompt": [{"type": "text", "text": text}],
                })
                outputs.append("".join(chunks) if result.get("stopReason") == "end_turn" else "")
            return parse_account_usage(*outputs)
    finally:
        await client.close()


def terminal_usage(executable, cwd, *, env=None):
    # The PTY fallback is version-specific and uses only public CLI UI commands.
    import fcntl
    import pty
    import termios

    master, slave = pty.openpty()
    process = None
    deadline = time.monotonic() + 12

    def wait_for(pattern):
        output = bytearray()
        while (left := deadline - time.monotonic()) > 0 and select.select([master], [], [], left)[0]:
            output.extend(os.read(master, 8192))
            if len(output) > 256 * 1024:
                raise ProviderError(Failure.PROTOCOL)
            text = TERMINAL_CODES.sub("", output.decode(errors="replace"))
            if re.search(pattern, text):
                return text
        raise ProviderError(Failure.TIMEOUT)

    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
        env = {key: value for key, value in (os.environ if env is None else env).items() if key not in {
            "COPILOT_ALLOW_ALL", "COPILOT_ASSISTED_APPROVAL", "GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS",
        }}
        env.update(TERM="xterm-256color", LC_ALL="C.UTF-8")
        process = subprocess.Popen(
            (executable, *CLI_OPTIONS, "--mode=interactive"), cwd=cwd, env=env, start_new_session=True,
            stdin=slave, stdout=slave, stderr=slave,
        )
        initial = wait_for(r"❯\s*1\. Yes|Manual Approval · / commands")
        if "Confirm folder trust" in initial and cwd in initial:
            # Accept only the temporary, empty folder for this session.
            os.write(master, b"1")
            wait_for(r"Manual Approval · / commands")
        elif "Manual Approval · / commands" not in initial:
            raise ProviderError(Failure.PROTOCOL)
        os.write(master, b"/usage")
        wait_for(r"❯\s*/usage\s*Display session usage metrics")
        os.write(master, b"\r")
        usage = wait_for(r"(?:Current session|Active account/provider usage)[\s\S]*❯")
        report = parse_account_usage(usage)
        try:
            os.write(master, b"/user show")
            wait_for(r"❯\s*/user show\s+Show the active account")
            os.write(master, b"\r")
            identity = wait_for(r"(?:Signed in to|not (?:signed|logged) in|no active account)[\s\S]*❯")
        except (ProviderError, OSError):
            return report
        return parse_account_usage(usage, identity)
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        os.close(slave)
        os.close(master)


async def query_quota(executable, version, *, env=None):
    failure = Failure.UNAVAILABLE
    with TemporaryDirectory(prefix="agent-compass-copilot-") as directory:
        cwd = str(Path(directory).resolve())
        try:
            acp = await acp_usage(executable, cwd, env=env)
            if acp.failure is None and acp.account_host is not None and acp.monthly_limit is not None:
                return acp
        except TimeoutError:
            acp = None
            failure = Failure.TIMEOUT
        except (OSError, ProviderError) as exc:
            acp = None
            failure = exc.kind if isinstance(exc, ProviderError) else Failure.PROCESS

        if version == "1.0.123" and os.name == "posix":
            try:
                return await asyncio.to_thread(terminal_usage, executable, cwd, env=env)
            except ProviderError as exc:
                failure = exc.kind
            except OSError:
                failure = Failure.PROCESS
        if acp is not None and (acp.account is not None or acp.buckets or acp.authenticated is not None):
            return acp
    return CopilotQuota("GitHub Copilot", utcnow(), failure=failure)
