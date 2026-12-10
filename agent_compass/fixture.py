"""Execution environments for synthetic Antigravity delegation."""

from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from enum import StrEnum
import os
from pathlib import Path
import shutil
import sys
import tempfile

from .delegation import Model
from .providers.antigravity import (
    AntigravityProvider, AntigravitySession, AntigravitySingleShot, SINGLE_ARGS, STREAM_ARGS,
)
from .providers.common import Failure, JsonProcess, ProviderError
from .vm import VMClient, VMSession


FIXTURE_MODEL = Model("gemini-4-hydrogen-low", "low")


class Execution(StrEnum):
    ISOLATED = "isolated"
    NATIVE = "native"
    VM = "vm"


class Transport(StrEnum):
    NDJSON = "ndjson"
    JSON = "json"


@dataclass(frozen=True)
class Launch:
    quota_args: tuple[str, ...]
    stream_args: tuple[str, ...]
    single_args: tuple[str, ...]
    wrapped: bool = False
    cwd: Path | None = None
    env: dict[str, str] | None = None


@contextmanager
def isolated_launch(agy):
    worker = Path(__file__).resolve().parents[1] / "experiments" / "agy_stream.py"
    credential = Path.home() / ".gemini/antigravity-cli/antigravity-oauth-token"
    if not worker.is_file() or not credential.is_file():
        raise ProviderError(Failure.WORKSPACE)
    from runpy import run_path
    prepare = run_path(str(worker))["prepare"]
    with tempfile.TemporaryDirectory(prefix="agent-compass-fixture-") as directory:
        fixture, scratch = prepare(Path(directory))
        auth = scratch / ".gemini/antigravity-cli"
        auth.mkdir(parents=True)
        (auth / credential.name).symlink_to(credential)

        def command(mode):
            return (sys.executable, "-I", str(worker), "_worker", mode, str(fixture),
                    str(scratch), agy, str(credential))

        yield Launch(command("quota"), command("mcp"), command("single"), wrapped=True)


def native_environment():
    # Keep the regular CLI configuration lookup without forwarding arbitrary
    # provider keys, shell startup hooks, or caller-specific overrides.
    keys = {
        "HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
        "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    }
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env["NO_COLOR"] = "1"
    return env


@contextmanager
def native_launch(agy):
    env = native_environment()
    with tempfile.TemporaryDirectory(prefix="agent-compass-native-") as directory:
        fixture = Path(directory)
        (fixture / "sample").write_text("dummy\n", encoding="utf-8")
        yield Launch(
            (agy, "usage", "--output-format", "json"),
            (agy, *STREAM_ARGS, "--effort", FIXTURE_MODEL.effort),
            (agy, *SINGLE_ARGS), cwd=fixture, env=env,
        )


class FixtureFactory:
    def __init__(self, turns, *, execution=Execution.ISOLATED, allow_native=False, transport=Transport.NDJSON,
                 vm=None, allow_vm=False):
        self.transport = Transport(transport)
        self.execution = Execution(execution)
        if self.execution == Execution.NATIVE and not allow_native:
            raise ValueError("Native requires explicit fixture authorization")
        if self.execution == Execution.VM:
            if not allow_vm or vm is None or self.transport != Transport.JSON:
                raise ValueError("VM requires explicit fixture authorization and JSON transport")
            self.vm = VMClient(vm)
        else:
            self.vm = None
        self.remaining = turns

    async def check_quota(self, provider):
        report = await provider.quota()
        if report.failure is not None:
            raise ProviderError(report.failure)
        if any(bucket.remaining_fraction == 0 for bucket in report.buckets):
            raise ProviderError(Failure.LIMIT)
        if not report.buckets or any(bucket.remaining_fraction is None for bucket in report.buckets):
            raise ProviderError(Failure.UNKNOWN)

    @asynccontextmanager
    async def __call__(self, model, frames):
        if self.remaining < 1:
            raise ProviderError(Failure.WORKSPACE, reason=Failure.BUDGET_EXHAUSTED)
        if model != FIXTURE_MODEL or os.geteuid() == 0:
            raise ProviderError(Failure.WORKSPACE)
        if self.vm is not None:
            await self.check_quota(self.vm)
            yield BudgetedSession(self, VMSession(self.vm, frames))
            return
        agy = shutil.which("agy")
        if agy is None:
            raise ProviderError(Failure.WORKSPACE)
        environment = native_launch if self.execution == Execution.NATIVE else isolated_launch
        with environment(agy) as spec:
            await self.check_quota(AntigravityProvider(
                spec.quota_args, timeout=20, cwd=spec.cwd, env=spec.env,
            ))

            if self.transport == Transport.JSON:
                session = AntigravitySingleShot(
                    spec.single_args, wrapped=spec.wrapped, cwd=spec.cwd, env=spec.env, frames=frames,
                )
                yield BudgetedSession(self, session)
                return

            async def launch(meter):
                return await JsonProcess.start(spec.stream_args, cwd=spec.cwd, env=spec.env, frames=meter)

            async with AntigravitySession(_launcher=launch, frames=frames) as session:
                yield BudgetedSession(self, session)


class BudgetedSession:
    def __init__(self, factory, session):
        self.factory = factory
        self.session = session

    async def turn(self, prompt):
        if self.factory.remaining < 1:
            raise ProviderError(Failure.LIMIT, reason=Failure.BUDGET_EXHAUSTED)
        self.factory.remaining -= 1
        return await self.session.turn(prompt)
