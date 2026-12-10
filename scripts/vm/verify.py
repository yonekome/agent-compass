"""Host-side operational smoke test. No inference operations."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_compass.providers.common import Failure, ProviderError
from agent_compass.vm import VMClient, VMConfig


async def verify(client):
    result, code = await client.request("probe-nested")
    if code != 0 or result != {"isolated": True}:
        raise RuntimeError("nested Bubblewrap probe failed")
    for operation, expected in (("probe-timeout", Failure.TIMEOUT), ("probe-exit", Failure.PROCESS)):
        try:
            await client.request(operation)
        except ProviderError as exc:
            if exc.kind != expected:
                raise
        else:
            raise RuntimeError(f"{operation} did not reject")
    # The only agy operation used here is the non-inference quota query.
    report = await client.quota()
    if report.failure or not report.buckets:
        raise RuntimeError("guest quota query failed")


def verify_ssh_denials(argv):
    for command in ([*argv[:-1], "/usr/bin/true"],
                    [*argv[:-2], "-s", argv[-2], "sftp"]):
        check = subprocess.run(command, input=b"", capture_output=True, timeout=15)
        if check.returncode == 0 and check.stdout.strip() != b'{"error": "workspace"}':
            raise RuntimeError("unexpected response to non-protocol SSH operation")


def main():
    directory = Path(sys.argv[1]).resolve()
    config = VMConfig(directory / "vm_delegate_ed25519", directory / "known_hosts")
    client = VMClient(config, timeout=30)
    asyncio.run(verify(client))
    verify_ssh_denials(client.argv)
    manage = Path(__file__).with_name("manage.sh")
    # Fixed audit only. Its output never includes command lines, paths or keys.
    audit = (
        "test -z \"$(find /tmp -maxdepth 1 -type d -user agy -name 'agent-compass-vm-*' -print -quit)\""
        " && ! pgrep -u agy -f 'agent-compass-timeout-(child|probe)' >/dev/null"
    )
    subprocess.run(["sh", str(manage), "ssh", audit], check=True, timeout=15,
                   env={**os.environ, "COMPASS_VM_DIR": str(directory)})
    print("VM non-inference integration checks passed")


if __name__ == "__main__":
    main()
