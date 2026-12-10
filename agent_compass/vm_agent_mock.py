"""Fixed synthetic VM fixture and host verification. Contains no AI invocation."""

from dataclasses import asdict
from decimal import Decimal
import base64

from .agent_mode import Job, MockReport, ReviewPacket, TestResult, changes_between, manifest
from .providers.common import Failure, ProviderError

OPERATIONS = frozenset({"agent-mock", "agent-mock-fail", "agent-mock-timeout",
                        "agent-mock-invalid", "agent-mock-disconnect"})
BASE = b"def step(n):\n    return n\n"
EDIT = b"def step(n):\n    return n + 1\n"
JOB = Job("Fix the synthetic increment", (("main.py", BASE), ("test.txt", b"step(1) = 2\n")),
          ("main.py",), "1" * 32)
CHECKS = ("baseline", "outside_write", "other_job", "authentication", "network", "test")


def request_fields(approval):
    if approval != JOB.approval_hash():
        raise ValueError("fixture approval mismatch")
    return {"approval": approval, "files": [
        {"name": name, "base64": base64.b64encode(data).decode("ascii")}
        for name, data in JOB.files
    ]}


def validate_request(fields):
    if fields != request_fields(JOB.approval_hash()):
        raise ProviderError(Failure.WORKSPACE)


def verified_packet(result, approval):
    request_fields(approval)
    before = dict(JOB.files)
    expected = changes_between(before, {**before, "main.py": EDIT}, JOB.editable)
    if (result.get("changes") != [asdict(change) for change in expected]
            or result.get("checks") != list(CHECKS)
            or result.get("baseline_sha256") != manifest(before)
            or result.get("job_sha256") != approval):
        raise ValueError("VM fixture result mismatch")
    elapsed = result.get("elapsed_seconds")
    if type(elapsed) not in (int, float, Decimal) or not 0 <= elapsed <= 30:
        raise ValueError("invalid VM fixture duration")
    return ReviewPacket(JOB.purpose, JOB.target_id, manifest(before), approval, expected,
                        MockReport("Fixed synthetic edit"),
                        TestResult(True, "Fixed guest mock; diff independently recomputed by host"),
                        float(elapsed), ("Antigravity tool boundaries were not exercised.",))
