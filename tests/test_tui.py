from contextlib import closing
from datetime import timedelta
from decimal import Decimal
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_compass.config import load_settings
from agent_compass.providers.common import Bucket, QuotaReport, utcnow
from agent_compass.quality import Assessment
from agent_compass.telemetry import Store, new_id
from agent_compass.tui import Dashboard, command, quota_bar, quota_window_label, run_screen, supports_blocks, tab_spans, terminal_styles, wrap_cells, wrap_spans


class TUITests(unittest.TestCase):
    def setUp(self):
        self.project = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.project / "config")))
        self.db = self.project / "measurements.sqlite"
        self.fetch = AsyncMock()
        self.save = Mock()
        run, connection, work = new_id(), new_id(), new_id()
        now = utcnow().isoformat()
        with closing(Store(self.db)) as store:
            store.append(run, connection, None, None, "quota_observation", {"reports": [{
                "provider": "Codex", "observed_at": now,
                "buckets": [{"label": "週間", "remaining_fraction": "0.8", "resets_at": now}],
            }]})
            store.append(run, connection, None, work, "analysis", {
                "provider": "opencode", "model": "opencode/free-model", "failure": None,
                "elapsed_seconds": 2.5, "cost": 0, "tokens": {"usage": {"input": 14, "output": 6}},
            })
            store.record_quality(work, Assessment("no_changes", "user"))

    def test_four_screens_use_cache_without_external_calls(self):
        dashboard = Dashboard(self.project, self.db, self.fetch, self.save)
        expected = (
            ("ホーム", "Codex", "バランス", "80.00%", "直近の委託"),
            ("利用枠", "最終観測", "リセット", "未取得"),
            ("委託履歴", "opencode/free-model", "修正不要", "2.50秒", "14（実測）", "費用 0"),
            ("設定", "最適化モード", "OpenCodeへの委託"),
        )
        for tab, words in enumerate(expected):
            dashboard.select_tab(tab)
            rendered = "\n".join(dashboard.lines())
            for word in words:
                self.assertIn(word, rendered)
        self.fetch.assert_not_awaited()
        self.save.assert_not_called()

    def test_changes_use_shared_config_and_explicit_refresh_uses_quota_callbacks(self):
        dashboard = Dashboard(self.project, self.db, self.fetch, self.save)
        dashboard.select_tab(3)
        for setting in (0, 1, 4):
            dashboard.setting = setting
            dashboard.change_setting()
        settings = load_settings(self.project)
        self.assertEqual((settings.main_provider, settings.mode), ("antigravity", "quality"))
        self.assertEqual(settings.disabled_delegates, {"opencode"})
        self.fetch.assert_not_awaited()
        report = QuotaReport("Codex", utcnow(), (Bucket("週", Decimal(".25"), None),))
        self.fetch.return_value = [report]
        dashboard.select_tab(1)
        dashboard.refresh()
        self.fetch.assert_awaited_once_with("codex")
        self.save.assert_called_once_with(self.db, [report])
        self.assertIn("25.00%", "\n".join(dashboard.lines()))

    def test_keyboard_navigation_on_narrow_monochrome_terminal(self):
        dashboard = Dashboard(self.project, self.db, self.fetch, self.save)
        window = Mock()
        window.getmaxyx.side_effect = [(9, 22)] * 3 + [(9, 17)] * 4
        # 'r' on Home must not query. Use Enter only on Settings.
        window.getch.side_effect = [ord("r"), ord("2"), 11, ord("3"), ord("4"), 10, ord("q")]
        terminal = SimpleNamespace(A_BOLD=1, A_REVERSE=2, error=RuntimeError, curs_set=Mock(),
                                   has_colors=lambda: False, KEY_LEFT=2, KEY_RIGHT=3,
                                   KEY_UP=4, KEY_DOWN=5, KEY_ENTER=6, KEY_PPAGE=7, KEY_NPAGE=8, KEY_RESIZE=11)
        run_screen(window, terminal, dashboard)
        labels = [call.args[2] for call in window.addstr.call_args_list]
        for tab in ("ホーム", "利用枠", "委託履歴", "設定"):
            self.assertIn(f"▸ {tab}", labels)
        self.assertEqual(load_settings(self.project).main_provider, "antigravity")
        self.assertTrue(any(line.startswith("q 終了") for line in labels))
        self.assertEqual(list(wrap_cells("利用枠", 3)), ["利", "用", "枠"])
        self.fetch.assert_not_awaited()
        self.save.assert_not_called()

    def test_project_and_freshness_labels_and_missing_quota(self):
        dashboard = Dashboard(self.project, self.db, self.fetch, self.save)
        old = (utcnow() - timedelta(minutes=6)).isoformat()
        dashboard.cached["codex"]["observed_at"] = old
        dashboard.cached["antigravity"] = {
            "provider": "Antigravity", "observed_at": None,
            "buckets": [{"label": "週間", "remaining_fraction": None}],
        }
        home = "\n".join(dashboard.lines())
        self.assertIn(f"プロジェクト {self.project.name}", home)
        self.assertNotIn(str(self.project), home)
        self.assertIn("古い観測", home)
        self.assertNotIn("警告: 古い観測", home)
        self.assertIn("警告: 鮮度不明", home)
        self.assertEqual(quota_bar(None), ("[------]", "未取得"))
        self.assertEqual(quota_bar("1"), ("[######]", "100.00%"))
        self.assertEqual(quota_bar("NaN"), quota_bar(None))
        dashboard.select_tab(3)
        self.assertIn(str(self.project), "\n".join(dashboard.lines()))

    def test_bar_width_fallback_and_window_names(self):
        self.assertEqual(quota_bar("0.5", 4, blocks=True), ("[██░░]", "50.00%"))
        self.assertEqual(quota_bar("0.999999", 8), ("[#######.]", "99.99%"))
        self.assertEqual(quota_bar("1", 3, blocks=True), ("[███]", "100.00%"))
        self.assertEqual(quota_window_label("週間 1"), "週間利用枠（1）")
        self.assertEqual(quota_window_label("5時間"), "5時間")
        curses = SimpleNamespace(newpad=Mock(), error=RuntimeError)
        curses.newpad.return_value.getyx.return_value = (0, 2)
        with patch.dict(os.environ, TERM="xterm-256color"):
            self.assertTrue(supports_blocks(SimpleNamespace(encoding="utf-8"), curses))
            self.assertFalse(supports_blocks(SimpleNamespace(encoding="ascii"), curses))
        with patch.dict(os.environ, TERM="vt100"):
            self.assertFalse(supports_blocks(SimpleNamespace(encoding="utf-8"), curses))

    def test_palette_uses_default_background_and_falls_back_to_reverse(self):
        for colors in (0, 8, 256):
            with self.subTest(colors=colors):
                terminal = SimpleNamespace(
                    A_BOLD=1, A_REVERSE=2, error=RuntimeError,
                    has_colors=lambda: colors > 0, COLORS=colors, COLOR_PAIRS=9,
                    COLOR_GREEN=2, COLOR_CYAN=6, COLOR_MAGENTA=5, COLOR_YELLOW=3, COLOR_RED=1,
                    use_default_colors=Mock(), init_pair=Mock(), color_pair=lambda pair: pair << 8,
                )
                palette = terminal_styles(terminal)
                self.assertEqual(palette["selected"], 3)
                if colors:
                    self.assertTrue(all(call.args[2] == -1 for call in terminal.init_pair.call_args_list))
                    self.assertIn((3, 153 if colors == 256 else 6, -1),
                                  [call.args for call in terminal.init_pair.call_args_list])
                    self.assertNotEqual(palette["codex"], palette["copilot"])
                    terminal.use_default_colors.side_effect = RuntimeError
                    terminal.init_pair.reset_mock()
                    fallback = terminal_styles(terminal)
                    self.assertEqual(fallback["opencode"], 1)
                    terminal.init_pair.assert_not_called()
                else:
                    terminal.init_pair.assert_not_called()
                    self.assertEqual(palette["opencode"], 1)
        spans, = list(wrap_spans(tab_spans(3, 16), 16))
        self.assertEqual([text.strip() for _, text, role in spans if role == "selected"], ["4"])

    def test_narrow_screen_scrolls_and_keeps_footer_in_place(self):
        dashboard = Dashboard(self.project, self.db, self.fetch, self.save)
        window = Mock()
        window.getmaxyx.return_value = (8, 17)
        terminal = SimpleNamespace(A_BOLD=1, A_REVERSE=2, error=RuntimeError, curs_set=Mock(),
                                   has_colors=lambda: False, KEY_LEFT=2, KEY_RIGHT=3,
                                   KEY_UP=4, KEY_DOWN=5, KEY_ENTER=6, KEY_PPAGE=7, KEY_NPAGE=8, KEY_RESIZE=11)
        window.getch.side_effect = [ord("3"), terminal.KEY_NPAGE, terminal.KEY_DOWN, ord("q")]
        run_screen(window, terminal, dashboard)
        self.assertGreater(dashboard.scroll, 0)
        footers = [call.args for call in window.addstr.call_args_list if call.args[2].startswith("q 終了")]
        self.assertEqual([args[0] for args in footers], [7] * 4)
        for call in window.addstr.call_args_list:
            _, column, text, _ = call.args
            self.assertEqual(list(wrap_cells(text, 16 - column)), [text])
        self.fetch.assert_not_awaited()

    def test_without_tty_returns_helpful_error(self):
        with patch("sys.stdin", io.StringIO()), patch("sys.stderr", io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as rejected:
                command([], self.fetch, self.save)
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn("対話端末", errors.getvalue())
        self.fetch.assert_not_awaited()
