import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

from agent_compass import analyze, direct
from agent_compass.__main__ import route_command, route_mode_command
from agent_compass.config import ConfigError, command, load_settings, reset_setting, set_setting, setting_path
from agent_compass.mcp import Server
from agent_compass.providers.common import utcnow
from agent_compass.router import Route
from agent_compass.router_settings import save_mode
from agent_compass.telemetry import Store


REQUEST = {"provider": "antigravity", "instruction": "inspect", "materials": {"log": "fixture"}}
TASK = dict(safe=True, mechanical=False, size="large", context="low", independent=True,
            verifiable=True, handoff_burden="low", downstream_ai=False, delegate_available=True,
            delegate_safe=True)


def observation(provider, fraction):
    return {"provider": provider, "observed_at": utcnow().isoformat(),
            "billing_state": "user_confirmed", "buckets": [{"remaining_fraction": fraction}]}


class ConfigTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.a, self.b, self.db = (folder / name for name in ("a", "b", "db"))
        self.a.mkdir()
        self.b.mkdir()
        env = patch.dict(os.environ, XDG_CONFIG_HOME=str(folder / "config"))
        env.start()
        self.addCleanup(env.stop)

    def test_persistence_precedence_reset_and_legacy_mode(self):
        save_mode("savings")
        location = ["--config-project", str(self.a)]
        output = io.StringIO()
        with patch("sys.stdout", output):
            command(["set", "main-provider", "copilot", *location])
            route_mode_command(["set", "quality", *location])
        output = io.StringIO()
        with patch("sys.stdout", output):
            command(["show", "--json", "--main-provider", "opencode", *location])
        entries = json.loads(output.getvalue())["settings"]
        self.assertEqual((entries["main-provider"]["value"], entries["main-provider"]["source"]),
                         ("opencode", "argument"))
        self.assertEqual((entries["mode"]["value"], entries["mode"]["source"]), ("quality", "project"))
        self.assertEqual(load_settings(self.a).main_provider, "copilot")
        self.assertEqual(load_settings(self.b).main_provider, "codex")
        self.assertEqual(load_settings(self.b).entries["mode"].source, "legacy")
        self.assertEqual(load_settings(self.b).mode, "savings")
        reset_setting(self.a, "main-provider")
        reset_setting(self.a, "mode")
        self.assertEqual((load_settings(self.a).main_provider, load_settings(self.a).mode), ("codex", "balanced"))
        self.assertEqual(load_settings(self.b).mode, "savings")

    def test_same_db_different_delegation_policy(self):
        store = Store(self.db)
        self.addCleanup(store.close)
        run, connection = "1" * 32, "2" * 32
        store.append(run, connection, None, None, "quota_observation", {
            "reports": [observation("Codex", ".01"), observation("Antigravity", ".9")],
        })
        set_setting(self.a, "delegate.antigravity", "disabled")
        for project, expected in ((self.a, Route.DIRECT), (self.b, Route.DELEGATE)):
            raw = json.dumps({"task": TASK, "antigravity_billing_state": "user_confirmed"})
            output = io.StringIO()
            with patch("sys.stdin", io.StringIO(raw)), patch("sys.stdout", output):
                route_command(["-", "--db", str(self.db), "--config-project", str(project)])
            result = json.loads(output.getvalue())
            self.assertEqual(result["route"], expected)
            if project == self.a:
                self.assertIn("無効", result["exclusions"]["antigravity"][0])
        reset_setting(self.a, "delegate.antigravity")
        self.assertFalse(load_settings(self.a).disabled_delegates)

    def test_review_rechecks_policy_after_terminal_approval(self):
        def approve(_review):
            set_setting(self.a, "delegate.antigravity", "disabled")
            return True

        with (
            patch("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(REQUEST).encode()))),
            patch("sys.stderr", io.StringIO()) as errors,
            patch("agent_compass.analyze.confirm_on_terminal", side_effect=approve),
            patch("agent_compass.analyze.run_analysis") as run,
        ):
            with self.assertRaises(SystemExit) as err:
                analyze.command(["review", "--db", str(self.db), "--config-project", str(self.a)])
            self.assertEqual(err.exception.code, 2)
            self.assertIn("無効", errors.getvalue())
            run.assert_not_called()

    def test_invalid_values_and_cli_execution_block(self):
        with self.assertRaises(ConfigError):
            set_setting(self.a, "delegate.antigravity", "yes")
        set_setting(self.a, "delegate.antigravity", "disabled")
        for invalid in (False, True):
            if invalid:
                setting_path(self.a, "delegate.antigravity").write_text("typo")
                with self.assertRaises(ConfigError):
                    load_settings(self.a, main_provider="codex")
            with (
                patch("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(REQUEST).encode()))),
                patch("sys.stderr", io.StringIO()) as errors,
                patch("agent_compass.analyze.run_analysis") as run,
            ):
                with self.assertRaises(SystemExit) as err:
                    analyze.command(["run", "--db", str(self.db), "--approve", "invalid",
                                     "--config-project", str(self.a)])
                self.assertEqual(err.exception.code, 2)
                self.assertIn("不正" if invalid else "無効", errors.getvalue())
                run.assert_not_called()
            with patch("agent_compass.direct.run_edit") as edit, patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    direct.command(["--project", str(self.a), "--db", str(self.db),
                                    "--allow-project-edit", "inspect"])
                edit.assert_not_called()
        self.assertFalse(self.db.exists())


class MCPConfigTests(IsolatedAsyncioTestCase):
    async def test_mcp_reloads_disabled_provider_and_keeps_explicit_override(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, XDG_CONFIG_HOME=folder):
            project = Path(folder)
            set_setting(project, "main-provider", "copilot")
            set_setting(project, "mode", "quality")

            def loader():
                return load_settings(project, main_provider="codex", mode="savings")

            server = Server(Mock(), Mock(), main_provider=loader().main_provider, settings_loader=loader,
                            allow_analysis=True, direct_project=project)
            review, _, _ = await server.call("analyze", REQUEST)
            set_setting(project, "delegate.antigravity", "disabled")
            for tool, args in (
                ("analyze", {**REQUEST, "approved": review["review_sha256"]}),
                ("direct_edit", {"instruction": "edit", "provider": "antigravity"}),
                ("session", {"action": "open"}),
            ):
                with self.assertRaisesRegex(ConfigError, "無効"):
                    await server.call(tool, args)
            self.assertEqual(server.direct_remaining, 1)
            with patch("agent_compass.mcp.cached_observations", return_value={
                "codex": observation("Codex", ".01"), "antigravity": observation("Antigravity", ".9"),
            }):
                result, _, _ = await server.call("route", {"task": TASK})
            self.assertEqual(result["mode"], "savings")
            self.assertIn("無効", result["exclusions"]["antigravity"][0])
