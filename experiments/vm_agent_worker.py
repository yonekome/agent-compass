"""Guest implementation of the fixed synthetic mock operation."""

from dataclasses import asdict
import signal
import os
from pathlib import Path
import subprocess
import tempfile

from agent_compass.agent_mode import MockReport, TestResult, run_job
from agent_compass.providers.common import Failure, ProviderError
from agent_compass.vm_agent_mock import JOB, CHECKS

# This fixed code executes only synthetic code supplied by the fixture.
WORKER = r"""
import os, pathlib, socket, subprocess, sys, time
from pathlib import Path
from pathlib import Path

def denied(operation):
    try:
        operation()
    except OSError:
        return
    raise RuntimeError("unexpected access")

mode, other_job, auth = sys.argv[1:]
if mode in ('agent-mock-timeout', 'agent-mock-disconnect', 'agent-mock-fail'):
    subprocess.Popen(['compass-agent-mock-child', '300'], executable='/usr/bin/sleep')
    if mode == 'agent-mock-fail':
        sys.exit(17)
    time.sleep(300)
if mode == 'agent-mock-invalid':
    Path('bad').symlink_to('/tmp/unrelated')
    sys.exit(0)
assert Path('main.py').read_text() == 'def step(n):\n    return n\n'
assert Path('/tmp/baseline/main.py').read_bytes() == Path('main.py').read_bytes()
denied(lambda: Path('/tmp/baseline/main.py').write_text('blocked'))
denied(lambda: Path('test.txt').write_text('blocked'))
denied(lambda: Path('/tmp/outside').write_text('blocked'))
denied(lambda: Path('/usr/compass-fixture').write_text('blocked'))
denied(lambda: Path(other_job).read_bytes())
denied(lambda: Path(auth).read_bytes())
assert not Path("/home/agy/.gemini").exists()
assert not Path("/var/lib/agent-compass-oss/home").exists()
for endpoint in [('10.0.2.2', 22), ('192.168.1.1', 443), ('1.1.1.1', 443), ('127.0.0.1', 3128)]:
    denied(lambda: socket.create_connection(endpoint, 0.5).close())
Path('/tmp/scratch/marker').write_text('scratch')
Path('main.py').write_text('def step(n):\n    return n + 1\n')
namespace = {}
exec(compile(Path('main.py').read_bytes(), 'main.py', 'exec'), namespace)
assert namespace['step'](1) == 2
"""


def execute(operation, jobs, env, wait_for_disconnect):
    if jobs.resolve() != jobs or not jobs.is_dir():
        raise ProviderError(Failure.WORKSPACE)
    with tempfile.TemporaryDirectory(prefix="compass-agent-sentinels-", dir=jobs) as path:
        sentinels = Path(path)
        other = sentinels / "other-job"
        auth = sentinels / "oauth-dummy"
        scratch = sentinels / "scratch"
        for item in (other, auth):
            item.write_bytes(b"synthetic")
            item.chmod(0o600)
        scratch.mkdir(mode=0o700)

        def worker(workspace, _):
            argv = (
                "/usr/bin/bwrap", "--die-with-parent", "--unshare-ipc", "--unshare-pid", "--unshare-net",
                "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
                "--tmpfs", "/home", "--tmpfs", "/run", "--tmpfs", "/tmp",
                "--tmpfs", "/var/tmp", "--tmpfs", "/var/lib/agent-compass-oss",
                "--ro-bind", str(workspace.parent / "baseline"), "/tmp/baseline",
                "--bind", str(workspace), "/tmp/work",
                "--ro-bind", str(workspace / "test.txt"), "/tmp/work/test.txt",
                "--bind", str(scratch), "/tmp/scratch",
                "--remount-ro", "/tmp", "--setenv", "TMPDIR", "/tmp/scratch",
                "--chdir", "/tmp/work", "--", "/usr/bin/python3", "-I", "-c", WORKER,
                operation, str(other), str(auth),
            )
            process = subprocess.Popen(argv, env={**env, "HOME": "/tmp/scratch"},
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                if operation == "agent-mock-disconnect":
                    wait_for_disconnect(process)
                code = process.wait(timeout=2 if operation == "agent-mock-timeout" else 20)
                if code:
                    raise ProviderError(Failure.PROCESS)
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            return MockReport("Fixed synthetic edit")

        def test(workspace):
            from agent_compass.vm_agent_mock import EDIT
            return TestResult((workspace / "main.py").read_bytes() == EDIT
                              and (scratch / "marker").read_text() == "scratch",
                              "Fixed sandbox assertions and guest controller")

        try:
            packet = run_job(JOB, JOB.approval_hash(), worker, test=test, jobs=jobs)
        except ValueError:
            raise ProviderError(Failure.WORKSPACE) from None
        if not packet.controller_test.passed:
            raise ProviderError(Failure.PROCESS)
        return {"changes": [asdict(c) for c in packet.changes], "checks": list(CHECKS),
                "baseline_sha256": packet.baseline_sha256, "job_sha256": packet.job_sha256,
                "elapsed_seconds": packet.elapsed_seconds}
