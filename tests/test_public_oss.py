import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_compass import public_oss
from agent_compass.providers.common import ProviderError
from experiments import vm_guest

URL = "https://github.com/project/example.git"
COMMIT = "a" * 40


class PublicOSS(unittest.TestCase):
    def fetch(self, mode=b"100644", kind=b"blob"):
        outputs = [b"", b"", b"commit\n",
                   mode + b" " + kind + b" " + b"b" * 40 + b"\tsrc/a.c\0",
                   b"4", b"OSS\n"]
        run = Mock(side_effect=[subprocess.CompletedProcess([], 0, stdout=o) for o in outputs])
        with patch.object(public_oss.subprocess, "run", run):
            value = public_oss.fetch(URL, COMMIT, ["src/a.c"], "Review this file")
        return value, run

    def test_fetch_uses_anonymous_pinned_git_without_checkout(self):
        bundle, run = self.fetch()
        self.assertEqual(bundle["files"], [{"path": "src/a.c", "text": "OSS\n"}])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(COMMIT, commands[1])
        self.assertIn("http.followRedirects=false", commands[1])
        self.assertNotIn("checkout", sum(commands, []))
        env = run.call_args_list[1].kwargs["env"]
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertNotIn("SSH_AUTH_SOCK", env)

    def test_rejects_links_submodules_and_unpinned_sources(self):
        for mode, kind in ((b"120000", b"blob"), (b"160000", b"commit"), (b"040000", b"tree")):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.fetch(mode, kind)
        for url, commit, path in ((URL, "main", "a.c"), ("/local/repo", COMMIT, "a.c"),
                                  (URL, COMMIT, "../secret"), (URL, COMMIT, "x/./a.c")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                public_oss.validate_source(url, commit, [path])

    def test_approval_binds_full_contents_and_scope(self):
        bundle, _ = self.fetch()
        with tempfile.TemporaryDirectory() as directory:
            path, approval = [Path(directory) / name for name in ("bundle", "approval")]
            public_oss.write_private(path, json.dumps(bundle))
            public_oss.write_private(approval, public_oss.digest(bundle))
            self.assertEqual(public_oss.verified_bundle(path, approval), bundle)
            self.assertEqual(approval.stat().st_mode & 0o777, 0o600)
            for field, value in (("prompt", "changed"), ("commit", "c" * 40),
                                 ("url", URL + "/changed"), ("scope", "synthetic"),
                                 ("files", [{"path": "src/a.c", "text": "changed"}])):
                path.write_text(json.dumps({**bundle, field: value}))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    public_oss.verified_bundle(path, approval)
            with self.assertRaises(FileExistsError):
                public_oss.write_private(approval, hashlib.sha256(b"other").hexdigest())

    def test_guest_still_refuses_public_delivery(self):
        with self.assertRaises(ProviderError):
            vm_guest.parse_request(b'{"version":1,"scope":"public-oss","operation":"delegate"}')
        with self.assertRaises(ProviderError):
            vm_guest.guest_argv(Path("/tmp/input"), Path("/tmp/scratch"), "delegate", "x", oss_probe=True)
        args = vm_guest.guest_argv(Path("/tmp/input"), Path("/tmp/scratch"),
                                  "probe-oss-profile", "", oss_probe=True)
        self.assertIn(str(vm_guest.OSS_HOME), args)
        self.assertNotIn(vm_guest.AGY, args)

    def test_disconnect_lease_uses_readability_not_normal_deadline(self):
        child = Mock()
        child.poll.return_value = None
        with patch.object(vm_guest.select, "select", return_value=([vm_guest.sys.stdin], [], [])):
            with self.assertRaises(ProviderError) as error:
                vm_guest.wait_for_disconnect(child)
        self.assertEqual(error.exception.kind, vm_guest.Failure.PROCESS)

    def test_owner_is_checked_before_namespace_mapping(self):
        import stat
        from types import SimpleNamespace

        binary = Path("/opt/agent-compass-vm/oss/agy")

        def attributes(path):
            return SimpleNamespace(st_uid=0, st_mode=(
                stat.S_IFREG if path == binary else stat.S_IFDIR) | 0o755)

        with patch.object(Path, "lstat", autospec=True, side_effect=attributes) as ls:
            with patch.object(vm_guest.os, "access", return_value=False) as access:
                self.assertTrue(vm_guest.oss_binary_is_protected(binary))
                for mode, uid in ((stat.S_IFREG | 0o755, 65534),
                                  (stat.S_IFLNK | 0o755, 0), (stat.S_IFREG | 0o775, 0)):
                    ls.side_effect = lambda p: (
                        SimpleNamespace(st_uid=uid, st_mode=mode) if p == binary else attributes(p))
                    self.assertFalse(vm_guest.oss_binary_is_protected(binary))
                ls.side_effect = attributes
                access.side_effect = lambda p, _: p == binary.parent
                self.assertFalse(vm_guest.oss_binary_is_protected(binary))
        self.assertNotIn("st_uid", vm_guest.OSS_PROFILE)
        self.assertIn("os.W_OK", vm_guest.OSS_PROFILE)
        with patch.object(vm_guest, "oss_binary_is_protected", return_value=False):
            raw, code = vm_guest.execute("probe-oss-profile", "", {}, oss_probe=True)
        self.assertEqual((json.loads(raw), code), ({"oss_probe_error": "binary_outside"}, 1))
