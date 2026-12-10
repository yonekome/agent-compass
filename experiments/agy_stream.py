"""Opt-in, two-turn live probe for a fresh synthetic workspace."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from dataclasses import asdict

sys.path.insert(0, str(Path(__file__).resolve().parent))

from readonly import prepare, probe, python_runtime_readonly, restrict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_compass.measurement import usage_delta
from agent_compass.providers.antigravity import (
    SINGLE_ARGS, STREAM_ARGS, parse_quota, stream_usage, terminal_payload, user_frame,
)
from agent_compass.providers.common import JsonProcess, decode


def worker(mode, fixture, scratch, agy, credential, prompt=None):
    fixture, scratch, agy, credential = map(Path, (fixture, scratch, agy, credential))
    executable = ["/usr/bin", "/usr/lib", agy, sys.executable]
    readonly = [fixture, "/etc/ssl", "/etc/hosts", "/etc/nsswitch.conf",
                "/etc/resolv.conf", "/etc/localtime", "/usr/share/zoneinfo",
                "/proc/self", "/dev/urandom"]
    if mode != "check":
        readonly.append(credential)
    readonly.extend(python_runtime_readonly())
    restrict(readonly, [scratch, "/dev/null"], executable)
    probe(fixture, scratch)
    print("fixture checks passed", file=sys.stderr, flush=True)
    if mode == "check":
        return
    os.chdir(fixture)
    env = {
        "HOME": str(scratch), "XDG_CONFIG_HOME": str(scratch / ".config"),
        "XDG_CACHE_HOME": str(scratch / ".cache"), "TMPDIR": str(scratch),
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
    }
    args = ("usage", "--output-format", "json") if mode == "quota" else STREAM_ARGS
    if mode == "single":
        if prompt is None:
            raise ValueError("single-shot prompt required")
        args = (*SINGLE_ARGS, f"--print={prompt}")
    if mode == "mcp":
        args = (*args, "--effort", "low")
    os.execve(agy, (str(agy), *args), env)


async def main(mode, turns):
    if os.geteuid() == 0:
        raise RuntimeError("fixture runner requires a non-root account")
    agy = shutil.which("agy")
    credential = Path.home() / ".gemini/antigravity-cli/antigravity-oauth-token"
    if mode != "check" and (agy is None or not credential.is_file()):
        raise RuntimeError("agy or in-place authentication unavailable")

    with tempfile.TemporaryDirectory(prefix="agent-compass-fixture-") as directory:
        fixture, scratch = prepare(Path(directory))
        if mode != "check":
            auth_dir = scratch / ".gemini/antigravity-cli"
            auth_dir.mkdir(parents=True)
            (auth_dir / credential.name).symlink_to(credential)
        def command(worker_mode):
            return (sys.executable, "-I", str(Path(__file__).resolve()), "_worker",
                    worker_mode, str(fixture), str(scratch), agy or sys.executable, str(credential))
        async def quota(label):
            argv = command("quota")
            report = parse_quota(decode(await worker_output(argv)))
            print(label, report.observed_at.isoformat(),
                  [(str(bucket.remaining_fraction), str(bucket.resets_at)) for bucket in report.buckets],
                  flush=True)
            return report

        if mode == "check":
            await worker_output(command(mode))
        elif mode == "quota":
            await quota("quota")
        elif mode == "startup":
            await startup_probe(command(mode))
        else:
            before = await quota("before")
            if not before.buckets or any(
                bucket.remaining_fraction is None or bucket.remaining_fraction <= 0
                for bucket in before.buckets
            ):
                raise RuntimeError("usable quota could not be verified")
            try:
                await live_probe(command(mode), turns)
            finally:
                await quota("after")


async def startup_probe(command):
    child = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, error = await asyncio.wait_for(child.communicate(b""), 20)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    print("empty-input stream exit", child.returncode, "stdout bytes", len(output))
    for line in output.splitlines():
        payload = json.loads(line)
        print("frame fields", sorted(payload), "event",
              payload.get("event") if payload.get("event") in ("init", "system", "result", "error") else None,
              "status", payload.get("status") if payload.get("status") in ("SUCCESS", "ERROR", "FAILED") else None)
    diagnostics = error.decode(errors="replace").lower()
    markers = ("fixture checks passed", "permission denied", "operation not permitted",
               "connect", "sandbox", "bwrap", "failed", "auth", "/proc", "/tmp",
               "no such file", "unsupported", "configuration", "error")
    print("diagnostic markers", [marker for marker in markers if marker in diagnostics])


async def worker_output(command):
    child = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE)
    try:
        output, _ = await asyncio.wait_for(child.communicate(), 30)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    if child.returncode != 0:
        raise RuntimeError(f"fixture worker failed ({child.returncode})")
    return output


async def live_probe(command, turns):
    process = await JsonProcess.start(command)
    complete = False
    previous = None
    session_id = None
    event_types = set()
    init_id = None
    try:
        for index, answer in enumerate(("COMPASS_ONE", "COMPASS_TWO")[:turns], 1):
            started = time.monotonic()
            async with asyncio.timeout(60):
                await process.send(user_frame(
                    f"Reply with only {answer}. Do not call tools or access files."
                ))
                while True:
                    result = await process.receive()
                    kind = result.get("event", result.get("type"))
                    event_types.add(kind if kind in (
                        "init", "system", "assistant", "user", "result", "error"
                    ) else "other")
                    if kind == "init":
                        init_id = result.get("conversation_id")
                    payload = terminal_payload(result)
                    if payload is not None:
                        result = payload
                        break
            elapsed = time.monotonic() - started
            observed_id = result.get("conversation_id", result.get("session_id", init_id))
            response = result.get("response", result.get("result"))
            current = stream_usage(result)
            delta = current if previous is None else usage_delta(previous, current)
            print(json.dumps({
                "turn": index, "elapsed": elapsed,
                "session_id_present": bool(observed_id),
                "same_session": observed_id == session_id if session_id else None,
                "response_matches": isinstance(response, str) and response.strip() == answer,
                "cumulative": asdict(current), "delta": asdict(delta),
                "event_types": sorted(event_types),
            }), flush=True)
            if (not observed_id or (session_id is not None and observed_id != session_id)
                    or result.get("status") not in (None, "SUCCESS") or result.get("is_error")):
                raise RuntimeError("unconfirmed stream result")
            session_id, previous = observed_id, current

        async with asyncio.timeout(10):
            process.process.stdin.close()
            while await process.process.stdout.read(65536):
                pass
            status = await process.process.wait()
        complete = status == 0
        print(f"stream exit status {status}", flush=True)
        if not complete:
            raise RuntimeError("stream did not exit normally")
    finally:
        if not complete:
            await process.close()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "_worker":
        worker(*sys.argv[2:])
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("mode", choices=("check", "quota", "startup", "live"))
        parser.add_argument("--turns", type=int, choices=(1, 2), default=1)
        args = parser.parse_args()
        asyncio.run(main(args.mode, args.turns))
