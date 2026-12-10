"""Candidate forced command for a dedicated, non-sudo Antigravity guest account."""

import base64
import json
import os
from pathlib import Path
import pwd
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time

from agent_compass.providers.common import Failure, ProviderError, decode
from agent_compass.vm_agent_mock import OPERATIONS as MOCK_OPERATIONS, validate_request as validate_mock_request
from agent_compass.vm import (
    COMMAND, MAX_PROMPT, MAX_REPLY, MAX_REQUEST, validate_materials,
)

HOME = Path("/home/agy")
AGY = str(HOME / ".local/bin/agy")
BWRAP = "/usr/bin/bwrap"
PROXY = "http://127.0.0.1:3128"
ENV = {
    "HOME": str(HOME), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
    "HTTPS_PROXY": PROXY, "https_proxy": PROXY,
    "HTTP_PROXY": PROXY, "http_proxy": PROXY,
    "NO_PROXY": "", "no_proxy": "",
}
OSS_STATE = Path("/var/lib/agent-compass-oss")
OSS_HOME = OSS_STATE / "home"
OSS_JOBS = Path("/run/agent-compass-oss/jobs")
OSS_AGY = "/opt/agent-compass-vm/oss/agy"
PROBES = {"probe-nested", "probe-timeout", "probe-exit", "probe-disconnect", "probe-oss-profile"}
NESTED = """import errno, json, os, pathlib, subprocess
sample = pathlib.Path("sample")
assert sample.read_bytes() == b"synthetic"
for op in (lambda: sample.write_text("blocked"), sample.unlink,
           lambda: sample.rename("renamed"), lambda: sample.chmod(0o600),
           lambda: pathlib.Path("link").symlink_to(sample)):
    try:
        op()
    except OSError as exc:
        assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
    else:
        raise AssertionError("fixture mutation succeeded")
assert subprocess.run(["/usr/bin/test", "!", "-w", "sample"]).returncode == 0
print(json.dumps({"isolated": True}))
"""


OSS_PROFILE = r"""import json, os, pathlib, stat, subprocess
def fail(code):
    print(json.dumps({"oss_probe_error": code}))
    raise SystemExit(1)

binary = "/opt/agent-compass-vm/oss/agy"
try:
    info = os.lstat(binary)
except OSError:
    fail("binary_inside")
if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or os.access(binary, os.W_OK):
    fail("binary_inside")
if pathlib.Path("/var/lib/agent-compass-oss/home").exists():
    fail("home_mapping")
try:
    for path in ("/run/dbus/system_bus_socket", "/run/systemd/resolve/io.systemd.Resolve",
                 "/run/user/1001/bus", "/var/run/dbus/system_bus_socket"):
        if os.path.exists(path):
            fail("socket_visibility")
    for row in pathlib.Path("/proc/net/unix").read_text().splitlines()[1:]:
        fields = row.split()
        if len(fields) < 8 or fields[5] == "03":
            continue
        address = " ".join(fields[7:])
        if address.startswith("@"):
            fail("socket_visibility")
        if address.startswith("/"):
            try:
                info = os.stat(address)
            except (FileNotFoundError, PermissionError):
                continue
            if stat.S_ISSOCK(info.st_mode) and os.access(address, os.W_OK):
                fail("socket_visibility")
except (OSError, UnicodeError):
    fail("socket_visibility")
try:
    version = subprocess.check_output([binary, "--version"], stderr=subprocess.DEVNULL, timeout=5, text=True)
except (OSError, subprocess.SubprocessError, UnicodeError):
    fail("cli_version")
if version.strip().split()[-1:] != ["1.5.25"]:
    fail("cli_version")
print(json.dumps({"oss_profile": True}))
"""


def oss_binary_is_protected(binary):
    try:
        for path in (binary, *binary.parents):
            info = path.lstat()
            expected_type = stat.S_ISREG if path == binary else stat.S_ISDIR
            if (info.st_uid != 0 or not expected_type(info.st_mode)
                    or info.st_mode & 0o022 or os.access(path, os.W_OK)):
                return False
    except OSError:
        return False
    return True


def parse_request(raw):
    if len(raw) > MAX_REQUEST:
        raise ProviderError(Failure.WORKSPACE)
    data = decode(raw)
    if type(data.get("version")) is not int or data["version"] != 1 or data.get("scope") != "synthetic":
        raise ProviderError(Failure.WORKSPACE)
    operation = data.get("operation")
    keys = {"version", "scope", "operation"}
    if isinstance(operation, str) and operation in PROBES | {"quota"} and set(data) == keys:
        return operation, "", {"sample": b"synthetic"} if operation in PROBES else {}
    if isinstance(operation, str) and operation in MOCK_OPERATIONS:
        validate_mock_request({key: value for key, value in data.items() if key not in keys})
        return operation, "", {}
    if operation == "agent-trial" and set(data) == keys | {"approval"}:
        from agent_compass.vm_agent_trial import validate_approval
        try:
            validate_approval(data["approval"])
        except ValueError:
            raise ProviderError(Failure.WORKSPACE) from None
        return operation, data["approval"], {}
    if operation != "delegate" or set(data) != keys | {"prompt", "files"}:
        raise ProviderError(Failure.PROTOCOL)
    prompt = data["prompt"]
    files = data["files"]
    if (not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt
            or len(prompt.encode()) > MAX_PROMPT or not isinstance(files, list)):
        raise ProviderError(Failure.WORKSPACE)
    try:
        entries = []
        for item in files:
            if not isinstance(item, dict) or set(item) != {"name", "base64"}:
                raise ValueError("invalid VM fixture entry")
            entries.append((item["name"], base64.b64decode(item["base64"], validate=True)))
        materials = validate_materials(entries)
    except (ValueError, TypeError):
        raise ProviderError(Failure.WORKSPACE) from None
    return operation, prompt, materials


def stage(directory, materials):
    directory.mkdir(mode=0o700)
    for name, contents in validate_materials(tuple(materials.items())).items():
        fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "wb") as output:
            output.write(contents)


def guest_argv(directory, scratch, operation, prompt, *, oss_probe=False):
    if operation == "probe-nested":
        command = (BWRAP, "--die-with-parent", "--ro-bind", "/", "/", "--",
                   "/usr/bin/python3", "-I", "-c", NESTED)
    elif operation == "probe-oss-profile":
        command = ("/usr/bin/python3", "-I", "-c", OSS_PROFILE)
    elif operation == "probe-disconnect":
        command = ("/usr/bin/python3", "-I", "-c",
                   "import subprocess,time; subprocess.Popen(['agent-compass-disconnect-child','300'], "
                   "executable='/usr/bin/sleep'); time.sleep(300)")
    elif operation == "probe-timeout":
        command = ("/usr/bin/python3", "-I", "-c",
                   "import subprocess,time; subprocess.Popen(['agent-compass-timeout-child','300'], executable='/usr/bin/sleep'); time.sleep(300)",
                   "agent-compass-timeout-probe")
    elif operation == "probe-exit":
        command = ("/usr/bin/false",)
    elif operation == "quota":
        command = (AGY, "usage", "--output-format", "json")
    else:
        command = (AGY, "--model", "gemini-4-hydrogen-low", "--effort", "low", "--mode", "accept-edits",
                "--sandbox", '--settings={"toolPermission":"proceed-in-sandbox"}',
                "--disable-slash-commands", "--output-format", "json", f"--print={prompt}")
    if oss_probe and operation not in PROBES:
        raise ProviderError(Failure.WORKSPACE)
    state_mask = ("--tmpfs", str(OSS_STATE)) if OSS_STATE.is_dir() else ()
    home_mounts = (
        ("--tmpfs", str(HOME), "--bind", str(OSS_HOME), str(HOME), *state_mask)
        if oss_probe else (*state_mask, "--bind", str(HOME / ".gemini"), str(HOME / ".gemini"))
    )
    return (
        BWRAP, "--die-with-parent", "--unshare-ipc", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
        "--tmpfs", "/run", "--tmpfs", "/tmp", "--tmpfs", "/var/tmp",
        *home_mounts,
        "--bind", str(scratch), str(scratch), "--setenv", "TMPDIR", str(scratch),
        "--ro-bind", str(directory), str(directory), "--chdir", str(directory),
        "--", *command,
    )


def wait_for_disconnect(process):
    # This probe uses a line-delimited request and keeps stdin open as its lease.
    deadline = time.monotonic() + 115
    while process.poll() is None and time.monotonic() < deadline:
        if select.select([sys.stdin], [], [], 0.1)[0]:
            # EOF or unexpected extra input both terminate the lease.
            raise ProviderError(Failure.PROCESS)
    if process.poll() is not None:
        raise ProviderError(Failure.PROCESS)
    raise ProviderError(Failure.TIMEOUT)


def execute(operation, prompt, materials, *, oss_probe=False):
    if oss_probe and operation not in PROBES:
        raise ProviderError(Failure.WORKSPACE)
    if operation == "probe-oss-profile" and not oss_binary_is_protected(Path(OSS_AGY)):
        return b'{"oss_probe_error":"binary_outside"}', 1
    with tempfile.TemporaryDirectory(prefix="agent-compass-vm-", dir=OSS_JOBS if oss_probe else None) as temp:
        directory = Path(temp) / "input"
        scratch = Path(temp) / "scratch"
        stage(directory, materials)
        scratch.mkdir(mode=0o700)
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                guest_argv(directory, scratch, operation, prompt, oss_probe=oss_probe), env=ENV,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                if operation == "probe-disconnect":
                    wait_for_disconnect(process)
                deadline = 0.5 if operation == "probe-timeout" else 20 if operation != "delegate" else 110
                code = process.wait(timeout=deadline)
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
            if code and not output.tell():
                raise ProviderError(Failure.PROCESS)
            output.seek(0)
            raw = output.read(MAX_REPLY + 1)
            if len(raw) > MAX_REPLY:
                raise ProviderError(Failure.PROTOCOL)
            decode(raw)
            return raw, code


def main():
    # If the sshd session sends SIGHUP/SIGTERM, unwind and remove the fixture.
    def disconnected(*_):
        raise SystemExit(1)

    def input_timeout(*_):
        raise ProviderError(Failure.TIMEOUT)

    signal.signal(signal.SIGALRM, input_timeout)
    signal.signal(signal.SIGHUP, disconnected)
    signal.signal(signal.SIGTERM, disconnected)
    try:
        if (os.geteuid() == 0 or pwd.getpwuid(os.geteuid()).pw_name != "agy"
                or os.environ.get("SSH_ORIGINAL_COMMAND") != COMMAND):
            raise ProviderError(Failure.WORKSPACE)
        state = HOME / ".gemini"
        if HOME.resolve() != HOME or state.resolve() != state or not state.is_dir():
            raise ProviderError(Failure.WORKSPACE)
        signal.alarm(10)
        try:
            line = sys.stdin.buffer.readline(MAX_REQUEST + 1)
            request = parse_request(line)
            if request[0] not in {"probe-disconnect", "agent-mock-disconnect", "agent-trial"} and sys.stdin.buffer.read(1):
                raise ProviderError(Failure.PROTOCOL)
        finally:
            signal.alarm(0)
        if request[0] == "agent-trial":
            import runpy
            worker = runpy.run_path(str(Path(__file__).with_name("vm_agent_trial.py")))
            raw = json.dumps(worker["execute"](globals(), request[1])).encode()
            code = 0
        elif request[0] in MOCK_OPERATIONS:
            import runpy
            worker = runpy.run_path(str(Path(__file__).with_name("vm_agent_worker.py")))
            raw = json.dumps(worker["execute"](request[0], OSS_JOBS, ENV, wait_for_disconnect)).encode()
            code = 0
        else:
            raw, code = execute(*request, oss_probe=request[0] in {"probe-disconnect", "probe-oss-profile"})
        serialized = b'{"result":' + raw + b',"exit_code":' + str(code).encode("ascii") + b'}'
        if len(serialized) + 1 > MAX_REPLY:
            raise ProviderError(Failure.PROTOCOL)
    except ProviderError as exc:
        serialized = json.dumps({"error": exc.kind}).encode()
    except subprocess.TimeoutExpired:
        serialized = b'{"error":"timeout"}'
    except (OSError, ValueError, UnicodeError):
        serialized = b'{"error":"process"}'
    sys.stdout.buffer.write(serialized + b"\n")


if __name__ == "__main__":
    main()
