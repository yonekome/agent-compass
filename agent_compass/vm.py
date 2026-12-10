"""Fixed-command SSH transport for the synthetic-only VM fixture."""

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path
import re
import signal
import time
import os

from .delegation import json_text
from .providers.antigravity import parse_quota, single_result
from .providers.common import Failure, ProviderError, QuotaReport, decode, utcnow

COMMAND = "agent-compass-vm-v1"
MAX_REQUEST = 192 * 1024
MAX_REPLY = 1024 * 1024
MAX_PROMPT = 32 * 1024
MAX_MATERIAL = 96 * 1024
MAX_FILES = 16
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", re.ASCII)


def validate_materials(materials):
    if len(materials) > MAX_FILES:
        raise ValueError("too many VM fixture files")
    total = 0
    result = {}
    for name, data in materials:
        if not isinstance(name, str) or not FILE_NAME.fullmatch(name) or name in result:
            raise ValueError("invalid or duplicate VM fixture filename")
        if not isinstance(data, bytes):
            raise ValueError("VM fixture files must contain bytes")
        total += len(data)
        if total > MAX_MATERIAL:
            raise ValueError("VM fixture payload is too large")
        result[name] = data
    return result


@dataclass(frozen=True)
class VMConfig:
    identity: Path
    known_hosts: Path

    def argv(self):
        files = [self.identity, self.known_hosts]
        if any(not p.is_absolute() or any(c.isspace() or c in '%$"' for c in str(p)) for p in files):
            raise ValueError("VM SSH paths must be literal absolute paths without whitespace")
        return (
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", "22222", "-i", str(self.identity),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "CertificateFile=none", "-o", "PreferredAuthentications=publickey",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
            "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=5",
            "-o", "ConnectionAttempts=1", "agy@127.0.0.1", COMMAND,
        )


class VMClient:
    def __init__(self, config, timeout=120):
        self.argv = config.argv()
        self.timeout = timeout

    async def request(self, operation, fields=None, *, frames=None, lease=False):
        request = {"version": 1, "scope": "synthetic", "operation": operation}
        if fields:
            if request.keys() & fields.keys():
                raise ProviderError(Failure.PROTOCOL)
            request.update(fields)
        wire = json_text(request).encode() + b"\n"
        if len(wire) > MAX_REQUEST:
            raise ProviderError(Failure.WORKSPACE)
        try:
            process = await asyncio.create_subprocess_exec(
                *self.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
            )
        except OSError:
            raise ProviderError(Failure.PROCESS) from None
        if frames is not None:
            frames.add("sent", len(wire))
        async def leased_exchange():
            try:
                process.stdin.write(wire)
                await process.stdin.drain()
                stdout = await process.stdout.read()
                await process.wait()
                return stdout, b""
            finally:
                process.stdin.close()

        exchange = asyncio.create_task(leased_exchange() if lease else process.communicate(wire))
        try:
            stdout, _ = await asyncio.wait_for(asyncio.shield(exchange), self.timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, _ = await exchange
            if frames is not None:
                frames.add("received", len(stdout), frame=False)
            if isinstance(exc, TimeoutError):
                raise ProviderError(Failure.TIMEOUT) from None
            raise
        if frames is not None:
            frames.add("received", len(stdout), frame=bool(stdout))
        if process.returncode == 255:
            raise ProviderError(Failure.VM_UNAVAILABLE)
        if process.returncode:
            raise ProviderError(Failure.PROCESS)
        if len(stdout) > MAX_REPLY:
            raise ProviderError(Failure.PROTOCOL)
        result = decode(stdout)
        if set(result) == {"error"} and isinstance(result["error"], str):
            try:
                failure = Failure(result["error"])
            except ValueError:
                raise ProviderError(Failure.PROTOCOL) from None
            raise ProviderError(failure)
        if set(result) != {"result", "exit_code"} or not isinstance(result["result"], dict):
            raise ProviderError(Failure.PROTOCOL)
        exit_code = result["exit_code"]
        if type(exit_code) is not int or not -255 <= exit_code <= 255:
            raise ProviderError(Failure.PROTOCOL)
        return result["result"], exit_code

    async def quota(self):
        try:
            result, exit_code = await self.request("quota")
            if exit_code:
                raise ProviderError(Failure.PROCESS)
            return parse_quota(result)
        except ProviderError as exc:
            return QuotaReport("Antigravity", utcnow(), failure=exc.kind)


class VMSession:
    def __init__(self, client, frames, materials=(("sample.txt", b"synthetic fixture\n"),)):
        self.client = client
        self.frames = frames
        self.files = [{"name": name, "base64": base64.b64encode(data).decode("ascii")}
                      for name, data in validate_materials(materials).items()]

    async def turn(self, prompt):
        if not prompt.strip() or "\0" in prompt or len(prompt.encode()) > MAX_PROMPT:
            raise ProviderError(Failure.WORKSPACE)
        started = time.monotonic()
        result, exit_code = await self.client.request(
            "delegate", {"prompt": prompt, "files": self.files}, frames=self.frames,
        )
        return single_result(result, exit_code, time.monotonic() - started)
