import asyncio
import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_compass.fixture import Execution, FIXTURE_MODEL, FixtureFactory, Transport
from agent_compass.providers.common import Failure, ProviderError, QuotaReport
from agent_compass.telemetry import Frames
from agent_compass.vm import COMMAND, VMClient, VMConfig, VMSession
from experiments.vm_guest import guest_argv, parse_request, stage


VM = VMConfig(Path("/synthetic/fixture-key"), Path("/synthetic/known_hosts"))


class VMTest(unittest.IsolatedAsyncioTestCase):
    def test_explicit_configuration_and_fixed_ssh_command(self):
        with self.assertRaises(ValueError):
            FixtureFactory(1, execution=Execution.VM, vm=VM)
        with self.assertRaises(ValueError):
            FixtureFactory(1, execution=Execution.VM, vm=VM, allow_vm=True)
        factory = FixtureFactory(1, execution=Execution.VM, vm=VM, allow_vm=True,
                                 transport=Transport.JSON)
        argv = factory.vm.argv
        self.assertEqual(argv[-2:], ("agy@127.0.0.1", COMMAND))
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("IdentityAgent=none", argv)
        self.assertIn("ClearAllForwardings=yes", argv)
        self.assertNotIn("vmadmin", " ".join(argv))
        self.assertEqual(FixtureFactory(1).execution, Execution.ISOLATED)

    async def test_request_transfers_material_on_stdin_and_keeps_token_precision(self):
        reply = b'{"result":{"status":"SUCCESS","response":"", "conversation_id":"demo", "duration_seconds":1.125,"usage":{"input_tokens":20,"output_tokens":9}},"exit_code":0}'
        process = Mock(returncode=0, communicate=AsyncMock(return_value=(reply, b"")))
        frames = Frames()
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as spawn:
            turn = await VMSession(VMClient(VM), frames, (("input.txt", b"dummy"),)).turn("fixture prompt")
        self.assertEqual(turn.response, "")  # Existing delegation marks this as failed, retaining usage.
        self.assertEqual(turn.delta.output.value, 9)
        self.assertEqual(turn.delta.duration_seconds.value, 1.125)
        request, = process.communicate.await_args.args
        self.assertEqual(frames.sent_bytes, len(request))
        self.assertEqual(frames.received_bytes, len(reply))
        self.assertEqual(json.loads(request)["files"], [{"name": "input.txt", "base64": "ZHVtbXk="}])
        self.assertNotIn("fixture prompt", spawn.await_args.args)
        self.assertEqual(spawn.await_args.args[-1], COMMAND)

    async def test_connection_failure_bad_response_and_timeout_never_retry(self):
        for code, reply, failure in (
            (255, b"", Failure.VM_UNAVAILABLE),
            (1, b"", Failure.PROCESS),
            (0, b"bad JSON", Failure.JSON),
            (0, b'{"error":"timeout"}', Failure.TIMEOUT),
        ):
            with self.subTest(code=code, reply=reply):
                process = Mock(returncode=code, communicate=AsyncMock(return_value=(reply, None)))
                with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as spawn:
                    with self.assertRaises(ProviderError) as error:
                        await VMClient(VM).request("quota")
                    self.assertEqual(error.exception.kind, failure)
                    spawn.assert_awaited_once()

        stopped = asyncio.Event()

        async def wait(_):
            await stopped.wait()
            return b"", None

        process = Mock(pid=19876, communicate=wait)
        with (
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as spawn,
            patch("agent_compass.vm.os.killpg", side_effect=lambda *_: stopped.set()) as kill,
        ):
            with self.assertRaises(ProviderError) as error:
                await VMClient(VM, timeout=0.01).request("quota")
            self.assertEqual(error.exception.kind, Failure.TIMEOUT)
            spawn.assert_awaited_once()
            kill.assert_called_once()

    async def test_unreachable_vm_does_not_fall_back_to_host(self):
        factory = FixtureFactory(1, execution=Execution.VM, vm=VM, allow_vm=True,
                                 transport=Transport.JSON)
        report = QuotaReport("Antigravity", datetime.now(timezone.utc), failure=Failure.VM_UNAVAILABLE)
        with (
            patch("agent_compass.fixture.os.geteuid", return_value=1000),
            patch.object(factory.vm, "quota", new=AsyncMock(return_value=report)),
            patch("agent_compass.fixture.native_launch") as native,
            patch("agent_compass.fixture.isolated_launch") as isolated,
        ):
            with self.assertRaises(ProviderError) as error:
                async with factory(FIXTURE_MODEL, Frames()):
                    self.fail("failed VM must not start a session")
            self.assertEqual(error.exception.kind, Failure.VM_UNAVAILABLE)
            native.assert_not_called()
            isolated.assert_not_called()


class GuestProtocolTests(unittest.TestCase):
    def test_only_synthetic_fixed_operations_and_flat_filenames(self):
        def request(name, scope="synthetic", operation="delegate"):
            return json.dumps({"version": 1, "scope": scope, "operation": operation, "prompt": "dummy",
                               "files": [{"name": name, "base64": base64.b64encode(b"x").decode()}]}).encode()

        self.assertEqual(parse_request(request("a.txt")), ("delegate", "dummy", {"a.txt": b"x"}))
        for payload in (request("../private"), request("/tmp/x"), request("a/b"),
                        request("a.txt", "project"), request("a.txt", operation="shell")):
            with self.assertRaises(ProviderError):
                parse_request(payload)

    def test_fresh_files_and_readonly_mount_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fixture = root / "input"
            stage(fixture, {"sample": b"synthetic"})
            sample = fixture / "sample"
            self.assertFalse(sample.is_symlink())
            self.assertEqual(sample.stat().st_mode & 0o777, 0o400)
            argv = guest_argv(fixture, root / "scratch", "delegate", "-n; not shell")
            self.assertIn("--sandbox", argv)
            self.assertIn(("--ro-bind", str(fixture), str(fixture)),
                          tuple(zip(argv, argv[1:], argv[2:])))
            self.assertEqual(argv[-1], "--print=-n; not shell")
            alias = root / "alias"
            alias.symlink_to(fixture, target_is_directory=True)
            with self.assertRaises(FileExistsError):
                stage(alias, {"other": b"untouched"})
            self.assertEqual(list(fixture.iterdir()), [sample])


class VMDeploymentTests(unittest.IsolatedAsyncioTestCase):
    def test_probe_commands_cannot_carry_arbitrary_arguments(self):
        for operation in ("probe-nested", "probe-timeout", "probe-exit"):
            message = {"version": 1, "scope": "synthetic", "operation": operation}
            self.assertEqual(parse_request(json.dumps(message).encode()),
                             (operation, "", {"sample": b"synthetic"}))
            message["prompt"] = "/bin/sh"
            with self.assertRaises(ProviderError):
                parse_request(json.dumps(message).encode())
        args = guest_argv(Path("/tmp/input"), Path("/tmp/scratch"), "probe-nested", "")
        self.assertEqual(args.count("/usr/bin/bwrap"), 2)
        self.assertNotIn("/home/agy/.local/bin/agy", args)

    async def test_integration_probe_has_no_inference_operation(self):
        from scripts.vm.verify import verify
        from agent_compass.providers.common import Bucket
        from decimal import Decimal

        client = Mock()
        client.request = AsyncMock(side_effect=(
            ({"isolated": True}, 0), ProviderError(Failure.TIMEOUT), ProviderError(Failure.PROCESS),
        ))
        client.quota = AsyncMock(return_value=QuotaReport(
            "Antigravity", datetime.now(timezone.utc), (Bucket("weekly", Decimal(".5"), None),),
        ))
        await verify(client)
        self.assertEqual([call.args[0] for call in client.request.await_args_list],
                         ["probe-nested", "probe-timeout", "probe-exit"])
        client.quota.assert_awaited_once()

    def test_firewall_gate_rejects_missing_and_different_rules(self):
        import subprocess

        path = Path(__file__).resolve().parents[1] / "scripts/vm/guest-key-gate.sh"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            gate = root / "gate"
            gate.write_text(path.read_text().replace("/opt/agent-compass-vm", str(root))
                            .replace("/etc/agent-compass-vm", str(root)))
            check = root / "egress-check"
            check.write_text('#!/bin/sh\ntest "$(cat reviewed)" = rules\n')
            check.chmod(0o700)
            (root / "delegate.authorized").write_text("synthetic key\n")

            def run():
                return subprocess.run(["sh", str(gate)], cwd=root, capture_output=True,
                                      text=True, timeout=5)

            self.assertNotEqual(run().returncode, 0)
            (root / "reviewed").write_text("incorrect\n")
            self.assertNotEqual(run().returncode, 0)
            (root / "reviewed").write_text("rules\n")
            self.assertEqual(run().stdout, "synthetic key\n")
