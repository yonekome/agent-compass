"""Keyboard-driven views over Agent Compass settings and saved measurements."""

import argparse
import asyncio
from contextlib import closing
from decimal import Decimal, InvalidOperation
import math
import os
import re
from pathlib import Path
import sqlite3
import sys
import unicodedata

from .config import CHOICES, add_project_argument, load_settings, set_setting
from .history import print_record
from .providers import PROVIDER_LABELS
from .providers.common import reset_time, utcnow
from .router import Policy
from .status import observations_from_reports, quota_overview, read_status_data, recent_delegations
from .telemetry import Store


TABS = ("ホーム", "利用枠", "委託履歴", "設定")
PROVIDERS = tuple(PROVIDER_LABELS)
SETTING_LABELS = {
    "main-provider": "メインAI", "mode": "最適化モード",
    **{f"delegate.{key}": f"{label}への委託" for key, label in PROVIDER_LABELS.items() if key != "codex"},
}
STATE_LABELS = {"enabled": "有効", "disabled": "無効"}
OUTCOME_LABELS = {True: "成功", False: "失敗", None: "未取得"}


MODE_LABELS = {"savings": "節約重視", "balanced": "バランス", "quality": "品質重視", "speed": "速度重視"}
OUTCOME_STYLES = {True: "success", False: "failure", None: "warning"}
PALETTE = {
    # 256-color index, then the corresponding basic terminal color.
    "accent": (151, "GREEN"),
    "codex": (115, "GREEN"),
    "antigravity": (153, "CYAN"),
    "copilot": (183, "MAGENTA"),
    "opencode": (216, "YELLOW"),
    "success": (114, "GREEN"),
    "failure": (210, "RED"),
    "warning": (222, "YELLOW"),
}


def quota_label(entry, now):
    state = entry["state"]
    if state == "鮮度を確認できない":
        observed = reset_time(entry["observed_at"])
        if observed is not None and now - observed >= Policy().max_age:
            return "古い観測", "warning"
        return "警告: 鮮度不明", "warning"
    if state == "リセット後の再観測が必要":
        return "警告: 再取得が必要", "warning"
    if state == "温存しきい値未満":
        return "警告: 残量少", "warning"
    if state in ("認証エラー", "利用不可"):
        return state, "failure"
    if state == "利用上限":
        return state, "warning"
    if state.startswith("未取得"):
        return "未取得", ""
    return state, "success"


def quota_bar(raw, length=6, *, blocks=False):
    try:
        value = Decimal(raw) if raw is not None else None
    except (InvalidOperation, TypeError, ValueError):
        value = None
    if value is None or not value.is_finite() or not 0 <= value <= 1:
        return "[" + "-" * length + "]", "未取得"
    filled = min(int(value * length + Decimal("0.5")), length if value == 1 else length - 1)
    full, empty = ("█", "░") if blocks else ("#", ".")
    percent = f"{value * 100:.2f}"
    if value < 1 and percent == "100.00":
        percent = "99.99"
    return "[" + full * filled + empty * (length - filled) + "]", percent + "%"


def quota_window_label(label):
    match = re.fullmatch(r"(日間|週間|月間)(?: ([0-9]+))?", label) if isinstance(label, str) else None
    if match:
        period, index = match.groups()
        return f"{period}利用枠" + (f"（{index}）" if index else "")
    return label


def supports_blocks(window, curses):
    term = os.environ.get("TERM", "").lower()
    if term.startswith(("dumb", "vt", "ansi")) or not term:
        return False
    try:
        "█░".encode(window.encoding)
        probe = curses.newpad(1, 8)
        probe.addstr("█░")
        return probe.getyx() == (0, 2)
    except (AttributeError, LookupError, TypeError, UnicodeError, curses.error):
        return False


class Dashboard:
    def __init__(self, project, database, fetch, save):
        self.settings = load_settings(project)
        self.database = database
        self.fetch = fetch
        self.save = save
        self.tab = 0
        self.provider = 0
        self.setting = 0
        self.reveal_selection = False
        self.scroll = 0
        self.cached = {}
        self.live = {}
        self.history = []
        self.message = ""
        self.load_cache()

    def load_cache(self):
        if self.database is None:
            self.message = "履歴を表示するには --db で計測DBを指定してください。"
            return
        try:
            with closing(Store(self.database, readonly=True)) as store:
                self.cached, self.history = read_status_data(store, limit=20)
        except (OSError, ValueError, sqlite3.Error):
            self.message = "計測DBを読み取れません。--db のパスと権限を確認してください。"

    def select_tab(self, index):
        self.tab = index % len(TABS)
        self.reveal_selection = self.tab == 3
        self.scroll = 0

    def change_setting(self):
        key = tuple(CHOICES)[self.setting]
        try:
            current = load_settings(self.settings.project)
            choices = CHOICES[key]
            value = choices[(choices.index(current.entries[key].value) + 1) % len(choices)]
            set_setting(current.project, key, value)
            self.settings = load_settings(current.project)
            self.message = f"{SETTING_LABELS[key]}を保存しました。"
            if key == "main-provider":
                self.message += " 起動中のMCPには再起動後に反映されます。"
        except (OSError, ValueError) as exc:
            self.message = f"設定を保存できません。{exc}"

    def refresh(self):
        key = PROVIDERS[self.provider]
        try:
            reports = asyncio.run(self.fetch(key))
            self.live.update(observations_from_reports(reports))
        except (OSError, ValueError):
            self.message = f"{PROVIDER_LABELS[key]}を照会できません。Provider CLIの状態を確認してください。"
            return
        self.message = f"{PROVIDER_LABELS[key]}の照会結果を表示しました。"
        if self.database is not None:
            try:
                self.save(self.database, reports)
                self.load_cache()
            except (OSError, ValueError, sqlite3.Error):
                self.message = "照会結果を保存できません。--db のパスと書き込み権限を確認してください。"

    def lines(self):
        for row in self.rows():
            yield "".join(text for text, _ in row)

    def rows(self, bar_length=6, *, blocks=False):
        yield (("▸ " + TABS[self.tab], "accent"),)
        if self.tab == 2:
            for line in self.history_lines():
                style = ""
                if line.startswith("委託日時"):
                    style = "accent"
                elif line.startswith("  実行結果 "):
                    outcome = line.removeprefix("  実行結果 ")
                    style = "success" if outcome.startswith("成功") else (
                        "failure" if outcome.startswith("失敗") else "warning")
                elif line.startswith("  Provider "):
                    style = next((key for key, label in PROVIDER_LABELS.items()
                                  if line == "  Provider " + label), "")
                yield ((line, style),)
        elif self.tab == 3:
            for line in self.setting_lines():
                yield ((line, "selected" if line.startswith("> ") else ""),)
        else:
            yield from self.quota_rows(bar_length, blocks=blocks)

    def quota_rows(self, bar_length, *, blocks):
        if self.tab == 0:
            project = self.settings.project
            yield ((f"プロジェクト {project.name or project.anchor}", ""),)
            main = self.settings.main_provider
            yield (("メインAI ", ""), (PROVIDER_LABELS[main], main))
            yield ((f"最適化モード {MODE_LABELS[self.settings.mode]}", ""),)
            yield (("", ""),)
            yield (("▸ Providerと利用枠", "accent"),)
        now = utcnow()
        observations = self.cached | self.live
        # Older saved observations may have no usable timestamp. Keep the data
        # visible but don't treat it as a fresh quota report.
        unknown = {key for key, item in observations.items()
                   if not item.get("failure") and reset_time(item.get("observed_at")) is None}
        normalized = {key: {**item, "failure": "unavailable"} if key in unknown else item
                      for key, item in observations.items()}
        for index, entry in enumerate(quota_overview(normalized, self.settings, now)):
            selected = self.tab == 1 and index == self.provider
            disabled = " / 委託無効" if entry["delegation_disabled"] else ""
            provider = entry["provider"]
            label, severity = quota_label(entry, now)
            if provider in unknown:
                label, severity = "警告: 鮮度不明", "warning"
            yield ((("> " if selected else "  ") + entry["label"], provider),
                   ("  " + label, severity), (disabled, ""))
            if self.tab == 1:
                source = "今回" if provider in self.live else "保存済み"
                observed = entry["observed_at"]
                stamp = f"{observed} ({source})" if observed else "未取得"
                yield ((f"  最終観測 {stamp}", ""),)
                if entry["reason"] and provider not in unknown:
                    yield ((f"  {entry['reason']}", ""),)
            for bucket in entry["buckets"]:
                bar, percent = quota_bar(bucket.get("remaining_fraction"), bar_length, blocks=blocks)
                label = quota_window_label(bucket.get("label", "利用枠"))
                yield ((bar, provider),
                       (f" {percent} {label}", ""))
                if self.tab == 1:
                    yield ((f"  リセット {bucket.get('resets_at') or '未取得'}", ""),)
            if self.tab == 1:
                yield (("", ""),)
        if self.tab == 0:
            yield (("", ""),)
            yield (("▸ 直近の委託", "accent"),)
            if not self.history:
                yield (("  記録なし", ""),)
            for row in recent_delegations(self.history):
                key = row["provider"]
                provider = PROVIDER_LABELS.get(key, "未取得")
                outcome = row["succeeded"]
                detail = f"（{row['reason']}）" if row["reason"] else ""
                yield ((f"  {provider}", key), ("  " + OUTCOME_LABELS[outcome], OUTCOME_STYLES[outcome]),
                       (detail, ""))

    def history_lines(self):
        yield "直近20件 / 記録時刻はUTC"
        if not self.history:
            yield "表示できる委託履歴がありません。"
        for row in self.history:
            yield ""
            lines = []
            print_record(row, emit=lines.append)
            yield from lines
            cost = row["metrics"].get("cost")
            if type(cost) in (int, float) and 0 <= cost < math.inf:
                yield f"  費用 {cost}（Providerの報告値）"
            else:
                yield "  費用 未取得"

    def setting_lines(self):
        for index, (key, label) in enumerate(SETTING_LABELS.items()):
            value = self.settings.entries[key].value
            labels = MODE_LABELS if key == "mode" else STATE_LABELS | PROVIDER_LABELS
            yield f"{'> ' if index == self.setting else '  '}{label}  {labels[value]}"
        yield ""
        yield f"プロジェクトの場所 {self.settings.project}"


def wrap_spans(spans, width):
    """Wrap styled rows and give each span a starting terminal column."""
    line = []
    used = 0
    for text, style in spans:
        start = used
        chars = []
        for char in text:
            if not char.isprintable():
                char = " "
            size = 0 if unicodedata.combining(char) else (
                2 if unicodedata.east_asian_width(char) in "WF" else 1)
            if size > width:
                continue
            if used + size > width:
                if chars:
                    line.append((start, "".join(chars), style))
                yield line
                line, chars, used, start = [], [], 0, 0
            if size == 0 and used == 0:
                continue
            chars.append(char)
            used += size
        if chars:
            line.append((start, "".join(chars), style))
    yield line


def wrap_cells(text, width):
    for line in wrap_spans(((text, ""),), width):
        yield "".join(part for _, part, _ in line)


def terminal_styles(curses):
    styles = {role: curses.A_BOLD for role in PALETTE}
    styles["selected"] = curses.A_REVERSE | curses.A_BOLD
    if not curses.has_colors() or curses.COLORS < 8:
        return styles
    try:
        curses.use_default_colors()
    except curses.error:
        return styles
    for pair, (role, (rich, basic)) in enumerate(PALETTE.items(), 1):
        if pair >= curses.COLOR_PAIRS:
            break
        try:
            foreground = rich if curses.COLORS >= 256 else getattr(curses, "COLOR_" + basic)
            curses.init_pair(pair, foreground, -1)
            styles[role] |= curses.color_pair(pair)
        except curses.error:
            continue
    return styles


def tab_spans(active, columns):
    if columns >= 39:
        labels = ("1 ホーム", "2 利用枠", "3 履歴", "4 設定")
    elif columns >= 28:
        labels = ("1ホーム", "2枠", "3履歴", "4設定")
    else:
        labels = ("1", "2", "3", "4")
    return tuple((f" {label} ", "selected" if i == active else "") for i, label in enumerate(labels))


def footer(view, columns):
    actions = ("↑↓ 移動", "←→ 選択 / r 更新", "↑↓ 移動", "↑↓ 選択 / Enter 保存")
    if columns < 30:
        actions = ("↑↓", "r 更新", "↑↓", "Enter 保存")
        return f"q 終了  {actions[view.tab]}"
    return f"q 終了  {actions[view.tab]}  1–4 画面"


def run_screen(window, curses, view, ascii_bars=False):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    styles = terminal_styles(curses)
    blocks = not ascii_bars and supports_blocks(window, curses)

    while True:
        window.erase()
        height, width = window.getmaxyx()
        columns = max(1, width - 1)
        top = 3 if height >= 10 else 2
        bottom = 3 if height >= 13 else 2
        page = max(0, height - top - bottom)

        def draw(y, spans):
            if not 0 <= y < height:
                return
            for x, text, role in spans:
                try:
                    window.addstr(y, x, text, styles.get(role, 0))
                except curses.error:
                    pass

        def draw_text(y, text, role=""):
            draw(y, next(wrap_spans(((text, role),), columns)))

        draw_text(0, "Agent Compass", "accent")
        draw(1, next(wrap_spans(tab_spans(view.tab, columns), columns)))
        if top == 3:
            draw_text(2, "─" * columns)
        bar_length = min(18, max(2, (columns - 10) // 2 + 2), max(2, columns - 10))
        body = [line for row in view.rows(bar_length, blocks=blocks) for line in wrap_spans(row, columns)]
        if view.reveal_selection and page:
            selected = next((i for i, line in enumerate(body)
                             if line and line[0][1].startswith("> ")), 0)
            if selected < view.scroll or selected >= view.scroll + page:
                view.scroll = max(0, selected - page + 1)
            view.reveal_selection = False
        view.scroll = min(max(0, view.scroll), max(0, len(body) - max(1, page)))
        for y, line in enumerate(body[view.scroll:view.scroll + page], top):
            draw(y, line)
        if bottom == 3:
            range_text = f" {view.scroll + 1}–{min(view.scroll + page, len(body))}/{len(body)} " if page else ""
            draw_text(height - 3, range_text + "─" * columns)
        draw_text(height - 2, view.message)
        draw_text(height - 1, footer(view, columns))
        window.refresh()

        key = window.getch()
        if key in (ord("q"), 27, -1):
            return
        if key == curses.KEY_RESIZE:
            view.reveal_selection = view.tab in (1, 3)
        elif ord("1") <= key <= ord("4"):
            view.select_tab(key - ord("1"))
        elif key == 9:
            view.select_tab(view.tab + 1)
        elif view.tab == 1 and key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            view.provider = (view.provider + (1 if key == curses.KEY_RIGHT else -1)) % len(PROVIDERS)
            view.reveal_selection = True
        elif view.tab == 1 and key == ord("r"):
            draw_text(height - 2, "利用枠を照会中…", "accent")
            window.refresh()
            view.refresh()
        elif view.tab == 3 and key in (curses.KEY_UP, curses.KEY_DOWN):
            view.setting = (view.setting + (1 if key == curses.KEY_DOWN else -1)) % len(CHOICES)
            view.reveal_selection = True
        elif view.tab == 3 and key in (10, 13, curses.KEY_ENTER):
            view.change_setting()
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            view.scroll += 1 if key == curses.KEY_DOWN else -1
        elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
            view.scroll += page if key == curses.KEY_NPAGE else -page


def command(argv, fetch, save):
    parser = argparse.ArgumentParser(prog="agent-compass tui", description="利用枠・履歴・設定を端末で確認")
    parser.add_argument("--db", type=Path, help="既存の計測DB。起動時は保存済みデータを表示")
    add_project_argument(parser)
    parser.add_argument("--ascii-bars", action="store_true", help="利用枠バーをASCIIで表示")
    args = parser.parse_args(argv)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("対話端末が必要です。端末を割り当てるか、status --cached --db PATH を使用してください。")
    try:
        import curses
    except ImportError:
        parser.error("Pythonのcursesが利用できません。status、history、configを使用してください。")
    try:
        view = Dashboard(args.config_project, args.db, fetch, save)
        curses.wrapper(run_screen, curses, view, args.ascii_bars)
    except KeyboardInterrupt:
        return 130
    except (curses.error, OSError, ValueError) as exc:
        parser.error(f"TUIを起動できません。端末のTERMと設定を確認してください。{exc}")
    return 0
