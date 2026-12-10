import importlib.util
import io
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1] / "scripts/vm"
SPEC = importlib.util.spec_from_file_location("egress_proxy", ROOT / "egress/proxy.py")
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)


class ProxyTests(unittest.TestCase):
    def test_requires_exact_host_and_reviewed_public_ipv4(self):
        self.assertEqual(proxy.load_allowlist(b"# comment\na.example 8.8.4.4\n"),
                         {"a.example": "8.8.4.4"})
        for entry in (b"", b"*.example 8.8.4.4", b"a.example 10.0.0.1",
                      b"a.example 127.0.0.1", b"a.example 100.64.0.2",
                      b"a.example 224.0.0.1", b"8.8.4.4 8.8.4.4",
                      b"a.example ::1", b"a.example 8.8.4.4\na.example 8.8.8.8"):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                proxy.load_allowlist(entry)

    def test_only_https_connect_and_consistent_authority(self):
        allowed = {"a.example": "8.8.4.4"}
        self.assertEqual(proxy.connect_host(b"CONNECT a.example:443 HTTP/1.1\r\nHost: a.example:443",
                                            allowed), "a.example")
        for header in (b"GET a.example:443 HTTP/1.1", b"CONNECT a.example:80 HTTP/1.1",
                       b"CONNECT sub.a.example:443 HTTP/1.1", b"CONNECT 8.8.4.4:443 HTTP/1.1",
                       b"CONNECT a.example:443 HTTP/1.1\r\nHost: b.example:443",
                       b"CONNECT a.example:443 HTTP/1.1\r\nContent-Length: 100"):
            with self.subTest(header=header), self.assertRaises(ValueError):
                proxy.connect_host(header, allowed)

    def hello(self, name):
        source, sink = ssl.MemoryBIO(), ssl.MemoryBIO()
        context = ssl.create_default_context()
        if name is None:
            context.check_hostname = False
        client = context.wrap_bio(source, sink, server_hostname=name)
        with self.assertRaises(ssl.SSLWantReadError):
            client.do_handshake()
        return sink.read()

    def test_fragmented_clienthello_and_missing_name(self):
        original = self.hello("a.example")
        body = original[5:]

        def record(data):
            return original[:3] + len(data).to_bytes(2, "big") + data

        fragmented = record(body[:30]) + record(body[30:])
        client = Mock()
        client.recv.side_effect = io.BytesIO(fragmented).read
        self.assertEqual(proxy.Reader(client).client_hello(), (fragmented, "a.example"))
        absent = self.hello(None)
        client.recv.side_effect = io.BytesIO(absent).read
        self.assertEqual(proxy.Reader(client).client_hello(), (absent, None))
        client.recv.side_effect = io.BytesIO(fragmented[:-1]).read
        with self.assertRaises(ValueError):
            proxy.Reader(client).client_hello()

    def test_proxy_rejects_ech(self):
        body = self.hello("a.example")[9:]
        _, offset = proxy.vector(body, 34, 1)
        _, offset = proxy.vector(body, offset, 2)
        _, offset = proxy.vector(body, offset, 1)
        extensions, _ = proxy.vector(body, offset, 2)
        altered = extensions + b"\xfe\x0d\x00\x01\x00"
        with self.assertRaises(ValueError):
            proxy.server_name(body[:offset] + len(altered).to_bytes(2, "big") + altered)

    def test_mismatched_tls_name_never_connects_upstream(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "allowlist"
            config.write_bytes(b"a.example 8.8.4.4\n")
            client = Mock()
            request = b"CONNECT a.example:443 HTTP/1.1\r\n\r\n" + self.hello("b.example")
            client.recv.side_effect = io.BytesIO(request).read
            server = Mock()
            server.allowed = proxy.load_allowlist(config.read_bytes())
            server.config_hash = proxy.hashlib.sha256(config.read_bytes()).digest()
            with patch.object(proxy, "CONFIG", config), patch.object(proxy.socket, "socket") as dial:
                proxy.Handler(client, None, server)
                dial.assert_not_called()

    def test_manifest_checks_live_firewall_files_and_proxy_state(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            app, etc, units = (base / name for name in ("app", "config", "units"))
            (app / "egress").mkdir(parents=True)
            (etc / "egress").mkdir(parents=True)
            units.mkdir()
            for directory in (app, etc, units, app / "egress", etc / "egress"):
                directory.chmod(0o755)
            for file in (app / "egress/proxy.py", etc / "egress/allowlist", etc / "egress/output.nft",
                         units / "compass-egress-proxy.service", units / "compass-egress-nft.service"):
                file.write_text("fixture")
                file.chmod(0o644)
            (etc / "egress/allowlist").write_text("a.example 8.8.4.4\n")
            check = app / "egress-check"
            check.write_text((ROOT / "guest-egress-check.sh").read_text()
                             .replace("/etc/agent-compass-vm", str(etc))
                             .replace("/opt/agent-compass-vm", str(app))
                             .replace("/etc/systemd/system", str(units))
                             .replace("/usr/sbin:/usr/bin:/sbin:/bin", f"{base}:/usr/bin:/bin")
                             .replace("0:600|0:644|0:700|0:755", "|".join(
                                 f"{os.getuid()}:{mode}" for mode in (600, 644, 700, 755))))
            commands = {
                "id": 'case "$2" in agy) echo 1001;; compass-proxy) echo 1002;; *) echo 0;; esac',
                "nft": f"cat {base}/live",
                "ip": f"cat {base}/route",
                "systemctl": f'''case "$3" in
                    FragmentPath) echo "{units}/$5";;
                    DropInPaths) exit 0;;
                    NeedDaemonReload) echo no;;
                    StatusText) cat "{base}/loaded";;
                    *) test ! -f "{base}/stopped";;
                esac''',
            }
            for name, code in commands.items():
                script = base / name
                script.write_text("#!/bin/sh\n" + code)
                script.chmod(0o700)
            check.chmod(0o755)
            (base / "live").write_text("rules\n")
            loaded_hash = proxy.hashlib.sha256((etc / "egress/allowlist").read_bytes()).hexdigest()
            (base / "loaded").write_text(f"allowlist-sha256 {loaded_hash}\n")
            (base / "route").write_text("8.8.4.4 via 10.0.2.2 dev ens3 src 10.0.2.15 uid 0 cache\n")

            def run(*args):
                return subprocess.run([str(check), *args], capture_output=True, timeout=5)

            approved = etc / "approved-egress.manifest"
            self.assertNotEqual(run().returncode, 0)
            report = run("report")
            self.assertEqual(report.returncode, 0, report.stderr)
            self.assertFalse(approved.exists())
            approved.write_bytes(report.stdout)
            approved.chmod(0o600)
            self.assertEqual(run().returncode, 0)
            for target in (base / "live", base / "route", base / "loaded", etc / "egress/allowlist", app / "egress/proxy.py",
                           units / "compass-egress-proxy.service"):
                original = target.read_bytes()
                target.write_bytes(b"changed")
                self.assertNotEqual(run().returncode, 0)
                target.write_bytes(original)
            (base / "stopped").touch()
            self.assertNotEqual(run().returncode, 0)
