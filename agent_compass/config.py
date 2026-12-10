"""Project-scoped user preferences, independent of the measurement database."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

from .providers import DEFAULT_MAIN_PROVIDER, DELEGATE_LABELS, PROVIDER_LABELS
from .router import Mode
from .router_settings import mode_path, save_mode, write_setting


CHOICES = {
    "main-provider": tuple(PROVIDER_LABELS),
    "mode": tuple(mode.value for mode in Mode),
    **{f"delegate.{provider}": ("enabled", "disabled") for provider in DELEGATE_LABELS},
}
DEFAULTS = {"main-provider": DEFAULT_MAIN_PROVIDER, "mode": Mode.BALANCED.value,
            **{f"delegate.{provider}": "enabled" for provider in DELEGATE_LABELS}}


class ConfigError(ValueError):
    pass


class DisabledDelegateError(ConfigError):
    pass


def project_root(project=None):
    if project is not None:
        root = project.resolve()
        if not root.is_dir():
            raise ConfigError("設定対象のプロジェクトディレクトリが見つかりません。")
        return root
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if any((candidate / marker).exists() for marker in (".git", ".repo", ".codex/config.toml")):
            return candidate
    return cwd


@dataclass(frozen=True)
class Setting:
    value: str
    source: str
    path: Path | None = None


@dataclass(frozen=True)
class Settings:
    project: Path
    entries: dict[str, Setting]

    @property
    def main_provider(self):
        return self.entries["main-provider"].value

    @property
    def mode(self):
        return Mode(self.entries["mode"].value)

    @property
    def disabled_delegates(self):
        return frozenset(provider for provider in DELEGATE_LABELS
                         if self.entries[f"delegate.{provider}"].value == "disabled")


def require_enabled(provider, disabled):
    if provider in disabled:
        raise DisabledDelegateError(f"{DELEGATE_LABELS[provider]}への委託はプロジェクト設定で無効です。")


def setting_path(project, key):
    if key not in CHOICES:
        raise ConfigError("未対応の設定項目です。")
    digest = hashlib.sha256(os.fsencode(project)).hexdigest()
    filename = "router-mode" if key == "mode" else key
    return mode_path().parent / "projects" / digest / filename


def validate(key, value):
    if key not in CHOICES or value not in CHOICES[key]:
        choices = " / ".join(CHOICES.get(key, ()))
        raise ConfigError(f"設定項目 {key} の値が不正です。指定可能な値: {choices}")
    return value


def load_settings(project=None, *, main_provider=None, mode=None):
    root = project_root(project)
    overrides = {"main-provider": main_provider, "mode": mode}
    entries = {}
    for key, default in DEFAULTS.items():
        path = setting_path(root, key)
        paths = [(path, "project")]
        if key == "mode":
            paths.append((mode_path(), "legacy"))
        entry = Setting(default, "default")
        for candidate, source in paths:
            try:
                value = candidate.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError):
                raise ConfigError(f"設定項目 {key} を読み取れません: {candidate}") from None
            try:
                entry = Setting(validate(key, value), source, candidate)
            except ConfigError as exc:
                raise ConfigError(f"{exc} ({candidate})") from None
            break
        if overrides.get(key) is not None:
            entry = Setting(validate(key, overrides[key]), "argument")
        entries[key] = entry
    return Settings(root, entries)


def set_setting(project, key, value):
    value = validate(key, value)
    path = setting_path(project_root(project), key)
    if key == "mode":
        save_mode(value, path)
    else:
        write_setting(path, value)


def reset_setting(project, key):
    path = setting_path(project_root(project), key)
    if key == "mode":
        # An explicit default also masks a legacy shared mode.
        save_mode(DEFAULTS[key], path)
    else:
        path.unlink(missing_ok=True)


def add_project_argument(parser):
    parser.add_argument("--config-project", type=Path, help="設定対象のプロジェクトルート")


def command(argv):
    parser = argparse.ArgumentParser(prog="agent-compass config", description="プロジェクトの利用設定を管理")
    actions = parser.add_subparsers(dest="command", required=True)
    show = actions.add_parser("show", help="有効な値と設定元を表示")
    show.add_argument("--json", action="store_true", help="JSONで表示")
    show.add_argument("--main-provider", choices=PROVIDER_LABELS)
    show.add_argument("--mode", choices=list(Mode))
    set_cmd = actions.add_parser("set", help="設定を保存")
    set_cmd.add_argument("key", choices=CHOICES)
    set_cmd.add_argument("value")
    reset = actions.add_parser("reset", help="設定項目を既定値に戻す")
    reset.add_argument("key", choices=CHOICES)
    for action in actions.choices.values():
        add_project_argument(action)
    args = parser.parse_args(argv)
    try:
        if args.command == "set":
            set_setting(args.config_project, args.key, args.value)
            print(f"{args.key} を {args.value} に設定しました。")
        elif args.command == "reset":
            reset_setting(args.config_project, args.key)
            print(f"{args.key} を既定値に戻しました。")
        else:
            settings = load_settings(args.config_project, main_provider=args.main_provider, mode=args.mode)
            if args.json:
                print(json.dumps({"project": str(settings.project), "settings": {
                    key: {"value": entry.value, "source": entry.source,
                          "path": str(entry.path) if entry.path else None}
                    for key, entry in settings.entries.items()
                }}, ensure_ascii=False, indent=2))
            else:
                labels = {"project": "プロジェクト設定", "legacy": "従来のモード設定",
                          "default": "既定値", "argument": "起動引数"}
                print(f"設定対象: {settings.project}")
                for key, entry in settings.entries.items():
                    location = f" {entry.path}" if entry.path else ""
                    print(f"{key}: {entry.value} ({labels[entry.source]}{location})")
    except (OSError, ConfigError) as exc:
        parser.error(str(exc))
    return 0
