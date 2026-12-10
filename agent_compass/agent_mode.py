"""Local synthetic Agent Mode. Only a caller-supplied, trusted mock runs here."""

from dataclasses import asdict, dataclass
from difflib import unified_diff
from enum import StrEnum
import hashlib
import hmac
from io import StringIO
import os
from pathlib import Path
import stat
import tempfile
import time

from .measurement import Reading, UNAVAILABLE, Usage, measured
from .public_oss import approval_digest, safe_text
from .telemetry import identifier, new_id, token_record
from .vm import MAX_FILES, MAX_MATERIAL, MAX_PROMPT, validate_materials

MAX_DIFF = 128 * 1024
MAX_NOTE = 4096


def text_bytes(data):
    text = data.decode("utf-8")
    if text.strip():
        safe_text(text, MAX_MATERIAL)
    elif any(c not in " \t\n" for c in text):
        raise ValueError("invalid text material")
    return text


def manifest(files):
    return approval_digest(b"compass-agent-baseline-v1\0", {
        name: hashlib.sha256(data).hexdigest() for name, data in files.items()
    })


@dataclass(frozen=True)
class Job:
    purpose: str
    files: tuple[tuple[str, bytes], ...]
    editable: tuple[str, ...]
    target_id: str

    def checked_files(self):
        identifier(self.target_id)
        if (not isinstance(self.files, tuple) or not isinstance(self.editable, tuple)
                or any(not isinstance(entry, tuple) or len(entry) != 2 for entry in self.files)):
            raise ValueError("expected immutable job inputs")
        safe_text(self.purpose, MAX_PROMPT)
        files = validate_materials(self.files)
        if not self.editable or len(set(self.editable)) != len(self.editable) or set(self.editable) - files.keys():
            raise ValueError("invalid editable scope")
        for data in files.values():
            text_bytes(data)
        return files

    def approval_hash(self):
        return approval_digest(b"compass-agent-synthetic-job-v1\0", {
            "purpose": self.purpose, "baseline": manifest(self.checked_files()),
            "editable": sorted(self.editable), "target_id": self.target_id,
        })


@dataclass(frozen=True)
class MockReport:
    """Worker claims, retained separately from controller observations."""
    reason: str
    tests: str | None = None
    usage: Usage | None = None


@dataclass(frozen=True)
class TestResult:
    """A finding returned by the controller-owned test callback."""
    passed: bool
    source: str


@dataclass(frozen=True)
class Change:
    path: str
    before_sha256: str
    after_sha256: str
    diff: str


@dataclass(frozen=True)
class ReviewPacket:
    purpose: str
    target_id: str
    baseline_sha256: str
    job_sha256: str
    changes: tuple[Change, ...]
    worker: MockReport
    controller_test: TestResult | None
    elapsed_seconds: float
    unchecked: tuple[str, ...]

    def diff_hash(self):
        return approval_digest(b"compass-agent-diff-v1\0", [asdict(c) for c in self.changes])

    def artifact_hash(self):
        return approval_digest(b"compass-agent-review-packet-v1\0", asdict(self))


class Decision(StrEnum):
    APPROVE = "approved"
    REQUEST_CHANGES = "changes_requested"
    REJECT = "rejected"


@dataclass(frozen=True)
class Review:
    decision: Decision
    target_id: str
    baseline_sha256: str
    diff_sha256: str
    artifact_sha256: str


def record_review(packet, decision, *, metrics=None, elapsed=UNAVAILABLE):
    decision = Decision(decision)
    if decision == Decision.APPROVE and packet.controller_test and not packet.controller_test.passed:
        raise ValueError("controller test failed")
    review = Review(decision, packet.target_id, packet.baseline_sha256,
                    packet.diff_hash(), packet.artifact_hash())
    if metrics:
        metrics.record("review", elapsed, outcome=decision)
    return review


def validate_review(review, packet, current_target):
    """Check the current target snapshot and approval binding without applying."""
    if (review != record_review(packet, Decision.APPROVE)
            or packet.job_sha256 != current_target.approval_hash()
            or review.baseline_sha256 != manifest(current_target.checked_files())):
        raise ValueError("review, artifact or target mismatch")


def snapshot(directory, mode):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open(directory, flags)
    try:
        files = {}
        total = 0
        with os.scandir(fd) as entries:
            for entry in entries:
                if (len(files) >= MAX_FILES or not entry.is_file(follow_symlinks=False)):
                    raise ValueError("invalid workspace entry")
                handle = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(handle, "rb") as source:
                    info = os.fstat(source.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or stat.S_IMODE(info.st_mode) != mode):
                        raise ValueError("invalid file type, links or mode")
                    if info.st_size > MAX_MATERIAL - total:
                        raise ValueError("workspace size limit")
                    data = source.read(MAX_MATERIAL - total + 1)
                total += len(data)
                if total > MAX_MATERIAL:
                    raise ValueError("workspace size limit")
                text_bytes(data)
                files[entry.name] = data
        return validate_materials(tuple(files.items()))
    finally:
        os.close(fd)


def changes_between(before, after, editable):
    if after.keys() - before.keys():
        raise ValueError("file addition is outside initial scope")
    if before.keys() - after.keys():
        raise ValueError("file deletion is outside initial scope")
    changes = []
    total = 0
    for name in sorted(before):
        old, new = before[name], after[name]
        if old == new:
            continue
        if name not in editable:
            raise ValueError("change outside approved scope")
        pieces = []
        # Keep newline differences visible in a conventional unified diff.
        for line in unified_diff(list(StringIO(old.decode())), list(StringIO(new.decode())),
                                 f"a/{name}", f"b/{name}"):
            piece = line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
            total += len(piece.encode())
            if total > MAX_DIFF:
                raise ValueError("diff size limit")
            pieces.append(piece)
        changes.append(Change(name, hashlib.sha256(old).hexdigest(),
                              hashlib.sha256(new).hexdigest(), "".join(pieces)))
    return tuple(changes)


class JobMetrics:
    """Append only structured measurements; job content never reaches SQLite."""

    def __init__(self, store, run, connection):
        self.store = store
        self.run = identifier(run)
        self.connection = identifier(connection)
        self.work = new_id()

    def record(self, phase, elapsed=UNAVAILABLE, *, outcome=None, usage=None):
        if phase not in {"routing", "preparation", "execution", "review", "rework"}:
            raise ValueError("invalid phase")
        if outcome is not None and outcome not in {
            "passed", "failed", "approved", "changes_requested", "rejected",
        }:
            raise ValueError("invalid outcome")
        if not isinstance(elapsed, Reading) or (usage is not None and not isinstance(usage, Usage)):
            raise ValueError("invalid measurement")
        self.store.append(self.run, self.connection, None, self.work, "synthetic_agent_" + phase, {
            "elapsed_seconds": asdict(elapsed), "outcome": outcome,
            "worker_tokens": token_record(usage, "mock report"),
        })


def run_job(job, approval, mock, *, test=None, metrics=None, jobs=None):
    """Run one trusted Python mock, gather evidence and delete staging on exit."""
    started = time.monotonic()
    if not hmac.compare_digest(job.approval_hash(), approval):
        raise ValueError("job approval mismatch")
    before = job.checked_files()
    baseline_hash = manifest(before)
    with tempfile.TemporaryDirectory(prefix="compass-agent-", dir=jobs) as temp:
        baseline, workspace = Path(temp) / "baseline", Path(temp) / "workspace"
        baseline.mkdir(mode=0o700)
        workspace.mkdir(mode=0o700)
        for name, data in before.items():
            for directory, mode in ((baseline, 0o400), (workspace, 0o600)):
                path = directory / name
                path.write_bytes(data)
                path.chmod(mode)
        baseline.chmod(0o500)
        if metrics:
            metrics.record("preparation", measured(time.monotonic() - started))
        started = time.monotonic()
        try:
            worker = mock(workspace, job.purpose)
            if not isinstance(worker, MockReport):
                raise ValueError("invalid mock report")
            safe_text(worker.reason, MAX_NOTE)
            if worker.tests is not None:
                safe_text(worker.tests, MAX_NOTE)
            if worker.usage is not None and not isinstance(worker.usage, Usage):
                raise ValueError("invalid mock usage")
            changes = changes_between(before, snapshot(workspace, 0o600), job.editable)
            result = test(workspace) if test else None
            if result is not None:
                if not isinstance(result, TestResult) or type(result.passed) is not bool:
                    raise ValueError("invalid test result")
                safe_text(result.source, MAX_NOTE)
                if changes != changes_between(before, snapshot(workspace, 0o600), job.editable):
                    raise ValueError("workspace changed during controller test")
            if snapshot(baseline, 0o400) != before:
                raise ValueError("baseline changed")
        except Exception:
            if metrics:
                metrics.record("execution", measured(time.monotonic() - started), outcome="failed")
            raise
        finally:
            # Only restore access on the original directory, never follow a mock-created link.
            try:
                fd = os.open(baseline, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
            except OSError:
                pass
            else:
                try:
                    os.fchmod(fd, 0o700)
                finally:
                    os.close(fd)
        elapsed = time.monotonic() - started
        if metrics:
            metrics.record("execution", measured(elapsed), outcome="failed" if result and not result.passed else "passed",
                           usage=worker.usage)
        unchecked = ("プロジェクト全体との整合性と変更の妥当性はレビュー対象です。",)
        if result is None:
            unchecked += ("コントローラー側のテストは未実施です。",)
        return ReviewPacket(job.purpose, job.target_id, baseline_hash, approval,
                            changes, worker, result, elapsed, unchecked)
