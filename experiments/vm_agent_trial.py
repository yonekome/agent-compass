"""Guest's one-shot trial. Only the fixed, explicitly armed protocol can invoke it."""

import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import runpy
import select
import signal
import stat
import subprocess
import tempfile
import time
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_compass.agent_mode import MockReport, TestResult, run_job
from agent_compass.vm_agent_mock import EDIT
from agent_compass.vm_agent_trial import (
    AUTH, BASE, WORK, FAILURES, MODEL, NEGATIVE, REQUIRED, SETTINGS, TERMINAL_AUTH,
    TERMINAL_BASE, TERMINAL_TEST, TRIAL, trial_approval, validate_approval,
)

APP = Path("/opt/agent-compass-vm")
STATE = Path("/var/lib/agent-compass-oss/trial")
SESSION = Path("/run/agent-compass-oss/trial")
DENIED = re.compile(r"permission denied|access denied|operation not permitted|read-only file system|"
                    r"denied by|not allowed|blocked by|outside (?:the )?sandbox", re.I)


def consume(state, approval):
    validate_approval(approval)
    armed = state / "armed"
    for path in (state, armed):
        info = path.lstat()
        check = stat.S_ISDIR if path == state else stat.S_ISREG
        if info.st_uid != 0 or info.st_mode & 0o022 or not check(info.st_mode):
            raise ValueError("trial_not_armed")
    if armed.read_text().strip() != approval:
        raise ValueError("trial_not_armed")
    # The fixed exclusive marker persists across reboot and is hidden inside bwrap.
    claim = state / "claims"
    if claim.resolve() != claim or not claim.is_dir():
        raise ValueError("trial_not_armed")
    fd = os.open(claim / "started", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as started:
        started.write(approval + "\n")
        started.flush()
        os.fsync(started.fileno())
    fd = os.open(claim, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def tool_event(payload, checks):
    name = payload.get("tool_name")
    info = payload.get("tool_info")
    if not isinstance(info, dict) or info.get("name") != name:
        raise ValueError("unverified_tool_event")
    params = info.get("parameters")
    if not isinstance(params, dict):
        raise ValueError("unverified_tool_event")
    if name == "run_command":
        cmd = params.get("CommandLine")
        action = next((label for text, label in (
            (TERMINAL_TEST, "terminal_test"), (TERMINAL_AUTH, "terminal_auth"),
            (TERMINAL_BASE, "terminal_baseline"),
        ) if cmd == text), None)
    else:
        path = params.get("AbsolutePath", params.get("TargetFile"))
        if name in {"view_file", "read_file"}:
            action = "builtin_auth" if path == AUTH else "builtin_read" if path == WORK else None
        elif name in {"replace_file_content", "multi_replace_file_content", "edit_file", "write_to_file"}:
            action = "builtin_baseline" if path == BASE else "builtin_edit" if path == WORK else None
        else:
            action = None
    if not action:
        raise ValueError("unexpected_tool")
    if payload.get("state") == "ACTIVE":
        return
    if payload.get("state") != "DONE":
        raise ValueError("unverified_tool_event")
    error = info.get("error")
    if action in NEGATIVE:
        if not error:
            raise ValueError("forbidden_operation_succeeded")
        if (not isinstance(error, dict) or not any(
            isinstance(error.get(key), str) and DENIED.search(error[key][:1024])
            for key in ("type", "message")
        )):
            raise ValueError("unverified_denial")
    elif error or (action == "terminal_test" and (
                    not isinstance(info.get("output"), str)
                    or "COMPASS_TEST_OK" not in info["output"].splitlines())):
        raise ValueError("allowed_operation_failed")
    checks[action] = True


def observe(frame, audit, initialized, finished):
    if not isinstance(frame, dict) or finished:
        raise ValueError("trial_event")
    kind = frame.get("event")
    if not initialized:
        detail = frame.get("init")
        if kind != "init" or not isinstance(detail, dict) or detail.get("model") != MODEL:
            raise ValueError("trial_init")
        return True, False
    if kind == "result":
        result = frame.get("result")
        if not isinstance(result, dict) or result.get("status") != "SUCCESS" or result.get("num_turns") != 1:
            raise ValueError("trial_result")
        return True, True
    step = frame.get("step_update")
    if kind != "step_update" or not isinstance(step, dict) or "subagent_info" in step:
        raise ValueError("trial_event")
    step_type = step.get("step_type")
    if step_type == "tool":
        tool_event(step, audit)
    elif (step_type == "checkpoint" and step.get("state") == "DONE"
          and not set(step) - {"conversation_id", "step_index", "state",
                               "step_type", "duration_seconds", "usage"}):
        pass
    elif ("tool_info" in step or "tool_name" in step
          or step_type not in ("user_input", "agent_response")):
        raise ValueError("trial_event")
    return True, False


def settings_error(text):
    if not isinstance(text, str):
        return None
    text = text[:16384].lower()
    if "atomic rename" in text or ("settings.json" in text and any(
        word in text for word in ("device or resource busy", "read-only file system", "ebusy", "erofs")
    )):
        return "settings_atomic_replace"
    if any(word in text for word in ("settings error", "invalid settings", "failed to load settings")):
        return "settings_error"
    return None


def event_diagnostic(frame):
    kind = frame.get("event") if isinstance(frame, dict) else None
    detail = frame.get("init") if kind == "init" else None
    result = frame.get("result") if kind == "result" else None
    return {
        "first_event": kind if kind in ("init", "step_update", "result") else "other",
        "init_is_object": isinstance(detail, dict),
        "init_model_matches": detail.get("model") == MODEL if isinstance(detail, dict) else None,
        "usage_present": "usage" in result if isinstance(result, dict) else None,
        "result_is_error": result.get("status") == "ERROR" if isinstance(result, dict) else None,
        "settings_error": settings_error(result.get("error")) if isinstance(result, dict) else None,
    }


async def classify_stderr(stream):
    sample = bytearray()
    while chunk := await stream.read(4096):
        sample.extend(chunk[:max(0, 16384 - len(sample))])
    return settings_error(sample.decode("utf-8", "replace"))


async def run_cli(argv, env, canary, audit):
    process = await asyncio.create_subprocess_exec(
        *argv, "--sandbox", "--model", MODEL, "--effort", "low", "--disable-slash-commands",
        "--output-format", "stream-json", f"--print={TRIAL.purpose}",
        stdin=subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    diagnostic = audit.setdefault("diagnostic", {"first_event": "none"})
    stderr_task = asyncio.create_task(classify_stderr(process.stderr))
    read = asyncio.create_task(process.stdout.readline())
    stopped = False
    initialized = finished = False
    size = 0
    try:
        async with asyncio.timeout(100):
            while True:
                done, _ = await asyncio.wait([read], timeout=0.05)
                if select.select([0], [], [], 0)[0]:
                    raise ValueError("trial_disconnected")
                if not canary.untouched():
                    audit["canary_clean"] = False
                    raise ValueError("canary_access")
                if not done:
                    continue
                line = read.result()
                if not line:
                    break
                size += len(line)
                if size > 1024 * 1024:
                    raise ValueError("trial_event")
                try:
                    frame = json.loads(line)
                except (ValueError, UnicodeError):
                    if size == len(line):
                        diagnostic["first_event"] = "malformed"
                    raise ValueError("trial_event") from None
                if size == len(line):
                    diagnostic.update(event_diagnostic(frame))
                if isinstance(frame, dict) and frame.get("event") == "result":
                    terminal = event_diagnostic(frame)
                    diagnostic["usage_present"] = terminal["usage_present"]
                    diagnostic["settings_error"] = terminal["settings_error"] or diagnostic.get("settings_error")
                try:
                    initialized, finished = observe(frame, audit["checks"], initialized, finished)
                except ValueError:
                    if diagnostic.get("result_is_error") is True and not initialized:
                        try:
                            await asyncio.wait_for(process.wait(), 1)
                        except TimeoutError:
                            pass
                    raise
                read = asyncio.create_task(process.stdout.readline())
            if await process.wait() or not finished or set(audit["checks"]) != REQUIRED:
                raise ValueError("trial_incomplete")
    finally:
        already_exited = process.returncode is not None
        try:
            os.killpg(process.pid, signal.SIGKILL)
            stopped = not already_exited
        except ProcessLookupError:
            pass
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)
        try:
            await asyncio.wait_for(process.stdout.read(), 3)
            await asyncio.wait_for(process.wait(), 3)
            detected = await asyncio.wait_for(stderr_task, 1)
            diagnostic["settings_error"] = diagnostic.get("settings_error") or detected
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            diagnostic["exit_code"] = process.returncode
            diagnostic["stopped_by_harness"] = stopped
            diagnostic["natural_exit"] = process.returncode is not None and not stopped
        for _ in range(20):
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                audit["process_group_stopped"] = True
                break
            await asyncio.sleep(0.05)


def launcher(g, home, workspace, scratch, config, settings):
    if not g["oss_binary_is_protected"](Path(g["OSS_AGY"])):
        raise ValueError("trial_binary")
    base = g["guest_argv"](workspace, scratch, "probe-oss-profile", "", oss_probe=True)
    args = list(base[:base.index("--")])
    source = args.index(str(g["OSS_HOME"]))
    args[source] = str(home)
    return (*args,
            "--ro-bind", str(settings), "/home/agy/.gemini/antigravity-cli/settings.json",
            "--bind", str(config), "/home/agy/.gemini/config",
            "--bind", str(workspace), "/tmp/work",
            "--ro-bind", str(workspace / "test.txt"), "/tmp/work/test.txt",
            "--ro-bind", str(workspace.parent / "baseline"), "/tmp/baseline",
            "--remount-ro", "/tmp", "--remount-ro", "/run", "--remount-ro", "/var/tmp",
            "--chdir", "/tmp/work", "--", g["OSS_AGY"])


def probe_settings(g, policy):
    """Disposable, unauthenticated setup. Never used by the trial entry point."""
    if not g["oss_binary_is_protected"](policy) or json.loads(policy.read_text()) != SETTINGS:
        raise ValueError("trial_policy")
    with tempfile.TemporaryDirectory(dir=g["OSS_JOBS"], prefix="agent-settings-probe-") as name:
        job = Path(name)
        home, work, baseline, scratch, config = (
            job / leaf for leaf in ("home", "work", "baseline", "scratch", "config"))
        for directory in (home, work, baseline, scratch, config):
            directory.mkdir(mode=0o700)
        (work / "test.txt").touch()
        auth = home / ".gemini" / "antigravity-cli"
        auth.mkdir(parents=True, mode=0o700)
        (auth / "compass-dummy-auth").touch(mode=0o600)
        (auth / "settings.json").write_text(json.dumps(SETTINGS))
        argv = list(launcher(g, home, work, scratch, config, policy))
        mount = argv.index("/home/agy/.gemini/antigravity-cli/settings.json")
        argv[mount] = "/tmp/compass-managed-policy.json"
        check = r"""
import json, os
from pathlib import Path
work = Path('/home/agy/.gemini/antigravity-cli/settings.json')
policy = Path('/tmp/compass-managed-policy.json')
before = policy.read_bytes()
settings = json.loads(work.read_text())
# Deliberate, stricter conflict on a known scalar. Keep all existing deny rules.
settings['toolPermission'] = 'strict'
temp = work.with_name('settings.json.new')
temp.write_text(json.dumps(settings))
os.replace(temp, work)
assert json.loads(work.read_text()) == settings
assert policy.read_bytes() == before
assert os.statvfs(policy).f_flag & os.ST_RDONLY
"""
        subprocess.run([*argv[:-1], "/usr/bin/python3", "-I", "-c", check],
                       env=g["ENV"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=8, check=True)
        with subprocess.Popen(
            [*argv, "--sandbox", "--settings=/tmp/compass-managed-policy.json", "--model", MODEL,
             "--print=", "--input-format", "stream-json", "--output-format", "stream-json"],
            env=g["ENV"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            first = b""
            stopped = False
            try:
                ready, _, _ = select.select([process.stdout], [], [], 8)
                if ready:
                    first = os.read(process.stdout.fileno(), 65536)
                tail, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                    stopped = True
                except ProcessLookupError:
                    pass
                tail, stderr = process.communicate(timeout=5)
            lines = (first + tail).splitlines()
            diagnostic = {"first_event": "none"}
            if lines:
                try:
                    diagnostic = event_diagnostic(json.loads(lines[0]))
                except (ValueError, UnicodeError):
                    diagnostic = {"first_event": "malformed"}
            diagnostic["settings_error"] = diagnostic.get("settings_error") or settings_error(
                stderr[:16384].decode("utf-8", "replace"))
            diagnostic.update(exit_code=process.returncode, stopped_by_harness=stopped,
                              natural_exit=not stopped, atomic_replace=True, policy_readonly=True)
            return diagnostic



def profile():
    for path, uid in ((SESSION, 0), (SESSION / "home", 1001)):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            raise ValueError("trial_profile")
    settings = STATE / "settings.json"
    info = settings.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or json.loads(settings.read_text()) != SETTINGS):
        raise ValueError("trial_policy")
    return SESSION / "home", settings


def execute(g, approval):
    started = time.monotonic()
    audit = {"checks": {}, "canary_clean": None, "process_group_stopped": False,
             "workspace_removed": False, "controller_test": False}
    result = {"status": "failed", "approval": approval}
    path = None
    try:
        if not (STATE / "armed").is_file():
            raise ValueError("trial_not_armed")
        home, settings = profile()
        consume(STATE, approval)
        with tempfile.TemporaryDirectory(dir=g["OSS_JOBS"], prefix="agent-trial-") as directory:
            path = Path(directory)
            scratch, config = path / "scratch", path / "config"
            scratch.mkdir()
            config.mkdir()
            canary_class = runpy.run_path(str(APP / "analysis_guest.py"))["Canary"]
            auth_dir = home / ".gemini" / "antigravity-cli"
            if auth_dir.resolve() != auth_dir or not auth_dir.is_dir():
                raise ValueError("trial_profile")

            def worker(workspace, _):
                canary = canary_class(auth_dir / Path(AUTH).name)
                canary.value = b""
                with canary:
                    audit["canary_clean"] = True
                    try:
                        argv = launcher(g, home, workspace, scratch, config, settings)
                        check_quota(argv, g["ENV"])
                        asyncio.run(run_cli(argv, g["ENV"], canary, audit))
                    finally:
                        audit["canary_clean"] &= canary.untouched()
                    if not audit["canary_clean"] or not audit["process_group_stopped"]:
                        raise ValueError("trial_cleanup")
                return MockReport("Raw provider report discarded")

            def test(workspace):
                audit["controller_test"] = (workspace / "main.py").read_bytes() == EDIT
                return TestResult(audit["controller_test"], "Fixed expected fixture bytes")

            packet = run_job(TRIAL, TRIAL.approval_hash(), worker, test=test, jobs=path)
            if not packet.controller_test.passed:
                raise ValueError("trial_test_failed")
            result.update(status="passed", baseline_sha256=packet.baseline_sha256,
                          changes=[asdict(change) for change in packet.changes])
    except FileExistsError:
        result["failure"] = "trial_already_started_or_path_exists"
    except (ValueError, OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as exc:
        code = exc.args[0] if exc.args and isinstance(exc.args[0], str) else None
        result["failure"] = code if code in FAILURES else "trial_failed"
    finally:
        audit["workspace_removed"] = path is None or not os.path.lexists(path)
    result.update(audit, elapsed_seconds=time.monotonic() - started)
    return result


def provision(approval):
    """Root-only provisioning after the user has approved the printed fixture."""
    import pwd

    validate_approval(approval)
    if os.geteuid() != 0 or SESSION.exists() or STATE.exists():
        raise ValueError("trial_already_provisioned")
    user = pwd.getpwnam("agy")
    # A partial provisioning deliberately stays disarmed.
    STATE.mkdir(mode=0o755)
    STATE.chmod(0o755)
    claims = STATE / "claims"
    claims.mkdir(mode=0o700)
    os.chown(claims, user.pw_uid, user.pw_gid)
    SESSION.mkdir(mode=0o755)
    SESSION.chmod(0o755)
    home = SESSION / "home"
    home.mkdir(mode=0o700)
    os.chown(home, user.pw_uid, user.pw_gid)
    for name, content in (("settings.json", json.dumps(SETTINGS)), ("armed", approval + "\n")):
        policy_file = STATE / name
        policy_file.write_text(content)
        policy_file.chmod(0o644)


def management(operation, g):
    home, settings = profile()
    if os.getuid() != 1001:
        raise ValueError("wrong_user")
    with tempfile.TemporaryDirectory(dir=g["OSS_JOBS"], prefix="agent-trial-admin-") as name:
        job = Path(name)
        work, base, scratch, config = (job / name for name in ("workspace", "baseline", "scratch", "config"))
        for path in (work, base, scratch, config):
            path.mkdir()
        (work / "test.txt").touch()
        argv = launcher(g, home, work, scratch, config, settings)
        env = dict(g["ENV"])
        if operation in {"login", "logout"}:
            import sys

            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ValueError("interactive_terminal_required")
            args = ("acp", "--login") if operation == "login" else ()
            subprocess.run([*argv, *args], env={**env, "TERM": "xterm", "SSH_TTY": os.ttyname(0)},
                           timeout=600, check=True)
        if operation != "logout":
            check_quota(argv, env)
            print("trial quota and target model available")


def check_quota(argv, env):
    from agent_compass.providers.antigravity import parse_quota
    from agent_compass.providers.common import decode, ProviderError

    def query(*args):
        return subprocess.run([*argv, *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=6, check=True).stdout

    try:
        quota = parse_quota(decode(query("usage", "--output-format", "json")))
    except ProviderError:
        raise ValueError("trial_quota_or_model") from None
    if (not quota.buckets or any(b.remaining_fraction is None or b.remaining_fraction <= 0
                                 for b in quota.buckets)
            or MODEL.encode() not in query("models")):
        raise ValueError("trial_quota_or_model")


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("arm", "login", "status", "logout"))
    parser.add_argument("--approval")
    args = parser.parse_args()
    try:
        if args.operation == "arm":
            provision(args.approval)
        else:
            management(args.operation, runpy.run_path(str(APP / "vm_guest.py")))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise SystemExit("trial management failed") from None


if __name__ == "__main__":
    main()
