from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_compass.deploy import apply, plan, status


class DeploymentTests(unittest.TestCase):
    def fixture(self, root):
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        source = repo / "agent_compass"
        source.mkdir()
        (source / "__init__.py").write_text("VERSION = 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@invalid",
                        "commit", "-m", "one"], check=True, capture_output=True)
        commit1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        (source / "__init__.py").write_text("VERSION = 2\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@invalid",
                        "commit", "-m", "two"], check=True, capture_output=True)
        commit2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        project = root / "project"
        (project / ".codex").mkdir(parents=True)
        runtime = root / "old-copy"
        runtime.mkdir()
        (runtime / "agent_compass").mkdir()
        (runtime / "agent_compass/__init__.py").write_text("VERSION = 1\n")
        (runtime / ".agent-compass-version").write_text(commit1)
        config = project / ".codex/config.toml"
        config.write_text(f'''[mcp_servers.compass]\ncommand="python3"\nargs=["-m","agent_compass.mcp","--db","/stable/data.sqlite"]\nenv={{ PYTHONPATH="{runtime}" }}\nenabled_tools=["quota","metrics","route"]\n[mcp_servers.compass.tools.analyze]\napproval_mode="prompt"\n''')
        return repo, project, runtime, commit1, commit2, config

    def test_preview_apply_status_rollback_preserves_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, project, old, one, two, config = self.fixture(Path(folder))
            before = config.read_text()
            preview = plan(project, "compass", two, repo=repo, state_dir=Path(folder) / "copies")
            self.assertTrue(preview["apply_required"])
            self.assertEqual(preview["database"], "/stable/data.sqlite")
            self.assertEqual(config.read_text(), before)
            updated = apply(project, "compass", two, repo=repo, state_dir=Path(folder) / "copies")
            self.assertEqual(updated["current_version"], two)
            self.assertEqual(status(project, "compass")["version"], two)
            text = config.read_text()
            self.assertIn("/stable/data.sqlite", text)
            self.assertIn('enabled_tools=["quota","metrics","route"]', text)
            self.assertIn('approval_mode="prompt"', text)
            self.assertEqual(apply(project, "compass", two, repo=repo,
                                   state_dir=Path(folder) / "copies")["result"], "already_current")
            apply(project, "compass", one, repo=repo, state_dir=Path(folder) / "copies")
            self.assertEqual(status(project, "compass")["version"], one)
            self.assertTrue(old.exists())

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_explicit_profile_config_leaves_project_config_alone(self):
        repo, project, _, _, two, config = self.fixture(self.root)
        profile = self.root / "profile.toml"
        before = config.read_bytes()
        profile.write_bytes(before)
        apply(project, "compass", two, repo=repo, config_path=profile, state_dir=self.root / "copies")
        self.assertEqual(status(project, "compass", config_path=profile, repo=repo)["version"], two)
        self.assertEqual(config.read_bytes(), before)

    def test_markerless_copy_matches_content_without_directory_hint(self):
        repo, project, old, one, _, _ = self.fixture(self.root)
        (old / ".agent-compass-version").unlink()
        self.assertEqual(status(project, "compass", repo=repo)["version"], one)
        result = apply(project, "compass", one[:8], repo=repo, state_dir=self.root / "copies")
        self.assertEqual(result["result"], "already_current")
        self.assertFalse((self.root / "copies").exists())

    def test_name_and_marker_do_not_override_mismatching_content(self):
        repo, project, old, one, two, config = self.fixture(self.root)
        named = old.with_name(f"runtime-{one[:8]}")
        old.rename(named)
        config.write_text(config.read_text().replace(str(old), str(named)))
        (named / "agent_compass/__init__.py").write_text("modified\n")
        before = config.read_bytes()
        for marker_exists in (True, False):
            with self.subTest(marker_exists=marker_exists):
                if not marker_exists:
                    (named / ".agent-compass-version").unlink()
                self.assertEqual(status(project, "compass", repo=repo)["version"], "unknown")
                with self.assertRaisesRegex(ValueError, "unknown"):
                    apply(project, "compass", two, repo=repo, state_dir=self.root / "copies")
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse((self.root / "copies").exists())

    def test_migrate_legacy_env_table_and_preserve_other_matching_values(self):
        repo, project, old, one, two, config = self.fixture(self.root)
        (old / ".agent-compass-version").unlink()
        config.write_text(config.read_text().replace(f'env={{ PYTHONPATH="{old}" }}\n', '')
                          + f"\n[mcp_servers.compass.env]\nOTHER='{old}'\nPYTHONPATH='{old}'\n")
        copies = self.root / "copies"
        before = config.read_bytes()
        preview = plan(project, "compass", two, repo=repo, state_dir=copies)
        self.assertEqual((preview["current_version"], preview["target_version"]), (one, two))
        self.assertFalse(copies.exists())
        self.assertEqual(config.read_bytes(), before)
        apply(project, "compass", two, repo=repo, state_dir=copies)
        self.assertIn(f"OTHER='{old}'", config.read_text())
        self.assertEqual(status(project, "compass", repo=repo)["version"], two)

    def test_failed_config_replace_preserves_existing_bytes(self):
        repo, project, _, _, two, config = self.fixture(self.root)
        copies = self.root / "copies"
        before = config.read_bytes()
        from agent_compass.deploy import extract
        extract(repo, two, copies / two)
        with patch("agent_compass.deploy.os.replace", side_effect=OSError("simulated write failure")):
            with self.assertRaisesRegex(OSError, "simulated"):
                apply(project, "compass", two, repo=repo, state_dir=copies)
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(list(config.parent.iterdir()), [config])


if __name__ == "__main__":
    unittest.main()
