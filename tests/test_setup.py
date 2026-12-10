import asyncio
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_compass.config import load_settings
from agent_compass.providers.common import Failure
from agent_compass.setup import apply_plan, build_plan, command, provider_status
from agent_compass.telemetry import Store


class SetupTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = root / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(root / "config"),
                                     XDG_STATE_HOME=str(root / "state")))
        self.db = root / "existing.sqlite"
        self.config = self.project / ".codex/config.toml"

    def test_fresh_preview_apply_and_existing_other_server(self):
        self.config.parent.mkdir()
        old = b'# Keep this configuration\n[mcp_servers.other]\ncommand = "other"\n'
        self.config.write_bytes(old)
        plan, original = build_plan(self.project, main="copilot", mode="savings",
                                    delegates=["antigravity"], mcp=True)
        self.assertEqual(self.config.read_bytes(), old)
        self.assertFalse(Path(plan["database"]).exists())
        self.assertEqual(load_settings(self.project).main_provider, "codex")
        apply_plan(plan, original)
        self.assertTrue(self.config.read_bytes().startswith(old))
        settings = load_settings(self.project)
        self.assertEqual(settings.main_provider, "copilot")
        self.assertEqual(settings.mode, "savings")
        self.assertEqual(settings.disabled_delegates, {"copilot", "opencode"})
        entry = tomllib.loads(self.config.read_text())["mcp_servers"]["agent_compass"]
        self.assertEqual(entry["enabled_tools"], ["quota", "metrics", "route"])
        self.assertIn(str(self.project), entry["args"])
        with closing(Store(Path(plan["database"]), readonly=True)) as store:
            self.assertEqual(store.read(), [])

    def test_existing_database_and_mcp_registration_are_preserved(self):
        with closing(Store(self.db)) as store:
            store.append("1"*32, "2"*32, None, None, "quota_observation", {"reports": []})
        original_db = self.db.read_bytes()
        self.config.parent.mkdir()
        self.config.write_text(f'[mcp_servers.agent_compass]\nargs = ["--db", "{self.db}"]\n'
                               'enabled_tools = ["quota", "analyze"]\n'
                               '[mcp_servers.agent_compass.tools.analyze]\napproval_mode = "prompt"\n')
        previous = self.config.read_bytes()
        plan, original = build_plan(self.project, mcp=True, mode="savings")
        self.assertTrue(plan["mcp_existing"])
        self.assertEqual(plan["database"], str(self.db))
        apply_plan(plan, original)
        self.assertEqual(self.config.read_bytes(), previous)
        self.assertEqual(self.db.read_bytes(), original_db)
        with self.assertRaisesRegex(ValueError, "計測DBが異なります"):
            build_plan(self.project, mcp=True, database=self.db.with_suffix(".other"))

    def test_approval_rejects_changed_existing_configuration_before_writing(self):
        fetch = AsyncMock()
        plan, _ = build_plan(self.project, mcp=True, mode="savings")
        self.config.parent.mkdir()
        self.config.write_text("# Changed after preview\n")
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            with self.assertRaises(SystemExit) as rejected:
                command(["--project", str(self.project), "--mcp", "--mode", "savings",
                         "--apply", "--approve", plan["review_sha256"]], fetch)
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn("プレビューが一致しません", errors.getvalue())
        self.assertFalse(Path(plan["database"]).exists())
        fetch.assert_not_awaited()

    def test_auth_check_is_explicit_and_exposes_no_identity(self):
        fetch = AsyncMock(return_value=[Mock(authenticated=False, failure=Failure.AUTH, account="private")])
        with patch("agent_compass.setup.shutil.which",
                   side_effect=lambda name: "/mock/" + name if name in ("copilot", "opencode") else None):
            local = asyncio.run(provider_status(False, fetch))
            self.assertIn("未確認", local["copilot"])
            fetch.assert_not_awaited()
            checked = asyncio.run(provider_status(True, fetch))
        fetch.assert_awaited_once_with("copilot")
        self.assertEqual(checked["copilot"], "検出 / 認証エラー")
        self.assertIn("未確認", checked["opencode"])
        self.assertNotIn("private", str(checked))
