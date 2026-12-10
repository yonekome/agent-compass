"""Preview and apply a local first-run setup for an installed package."""

import argparse
import asyncio
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
import tomllib

from .config import CHOICES, load_settings, set_setting
from .providers import DELEGATE_LABELS, PROVIDER_LABELS
from .telemetry import Store


CLIS = {"codex": "codex", "antigravity": "agy", "copilot": "copilot", "opencode": "opencode"}
SERVER = "agent_compass"


def default_database(project):
    configured = Path(os.environ.get("XDG_STATE_HOME", ""))
    base = configured if configured.is_absolute() else Path.home() / ".local/state"
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    return base / "agent-compass" / "projects" / key / "measurements.sqlite"


def delegate_selection(raw):
    names = [] if raw == "none" else raw.split(",")
    if len(names) != len(set(names)) or set(names) - DELEGATE_LABELS.keys():
        raise argparse.ArgumentTypeError("antigravity,copilot,opencode から重複なく選ぶか、none を指定してください。")
    return names


def snapshot(path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("MCP設定のシンボリックリンクは編集できません。")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def mcp_section(database, project):
    # Keep the installed interpreter and a deploy-compatible package reference.
    package_root = Path(__file__).resolve().parents[1]
    args = ["-P", "-B", "-m", "agent_compass.mcp", "--db", str(database), "--config-project", str(project)]
    return (
        f"[mcp_servers.{SERVER}]\n"
        f"command = {json.dumps(sys.executable, ensure_ascii=False)}\n"
        f"args = {json.dumps(args, ensure_ascii=False)}\n"
        'enabled_tools = ["quota", "metrics", "route"]\n\n'
        f"[mcp_servers.{SERVER}.env]\n"
        f"PYTHONPATH = {json.dumps(str(package_root), ensure_ascii=False)}\n"
    )


def settings_changes(settings, main, mode, delegates):
    requested = {"main-provider": main, "mode": mode}
    if delegates is not None:
        requested.update({f"delegate.{key}": "enabled" if key in delegates else "disabled"
                          for key in DELEGATE_LABELS})
    return {key: {"before": entry.value, "source": entry.source, "after": requested[key]}
            for key, entry in settings.entries.items()
            if requested.get(key) is not None and
            (entry.value != requested[key] or entry.source != "project")}


def build_plan(project, *, database=None, main=None, mode=None, delegates=None, mcp=False):
    settings = load_settings(project)
    config = settings.project / ".codex/config.toml"
    original = snapshot(config) if mcp else None
    section = None
    if mcp:
        parsed = tomllib.loads(original.decode("utf-8")) if original else {}
        servers = parsed.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("既存のMCP設定を読み取れません。mcp_servers を確認してください。")
        existing = servers.get(SERVER)
        if existing is not None:
            args = existing.get("args") if isinstance(existing, dict) else None
            if (not isinstance(args, list) or not all(isinstance(arg, str) for arg in args)
                    or args.count("--db") != 1 or args.index("--db") + 1 >= len(args)):
                raise ValueError("既存のMCP登録から計測DBを確認できません。既存設定を確認してください。")
            registered = settings.project / args[args.index("--db") + 1]
            if database is not None and database.resolve() != registered.resolve():
                raise ValueError("既存MCP登録と --db の計測DBが異なります。既存のDBを指定してください。")
            database = registered
    database = (database or default_database(settings.project)).absolute()
    if database.is_symlink() or database.resolve() == config.resolve():
        raise ValueError("計測DBにはMCP設定とは別の通常ファイルを指定してください。")
    if mcp and existing is None:
        section = mcp_section(database, settings.project)
        # Check that appending doesn't change the meaning of any existing TOML.
        combined = (original or b"") + (b"\n\n" if original else b"") + section.encode()
        expected = tomllib.loads(combined.decode())
        expected["mcp_servers"].pop(SERVER)
        if "mcp_servers" not in parsed:
            expected.pop("mcp_servers")
        if expected != parsed:
            raise ValueError("既存のMCP設定を保持できません。")
    if database.exists():
        with closing(Store(database, readonly=True)) as store:
            store.read(limit=0)
    plan = {
        "project": str(settings.project),
        "settings": {key: entry.value for key, entry in settings.entries.items()},
        "changes": settings_changes(settings, main, mode, delegates),
        "database": str(database),
        "create_database": not database.exists(),
        "mcp_config": str(config) if mcp else None,
        "mcp_section": section,
        "mcp_existing": mcp and section is None,
    }
    evidence = json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()
    if original is not None:
        evidence += b"\0" + hashlib.sha256(original).digest()
    plan["review_sha256"] = hashlib.sha256(evidence).hexdigest()
    return plan, original


def append_mcp(path, original, section):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write((original or b"") + (b"\n\n" if original else b"") + section.encode())
    try:
        if snapshot(path) != original:
            raise ValueError("MCP設定が変更されました。プレビューを取り直してください。")
        if original is None:
            # Publishing the temp file as a hard link fails if another setup
            # created the target in the meantime.
            os.link(temp, path)
        else:
            temp.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def apply_plan(plan, original):
    project, database = Path(plan["project"]), Path(plan["database"])
    with closing(Store(database, existing=not plan["create_database"])):
        pass
    for key, change in plan["changes"].items():
        set_setting(project, key, change["after"])
    if plan["mcp_section"]:
        append_mcp(Path(plan["mcp_config"]), original, plan["mcp_section"])


async def provider_status(check_auth, fetch):
    paths = {key: shutil.which(executable) for key, executable in CLIS.items()}

    async def check(key, path):
        if path is None:
            return key, "未検出"
        if not check_auth or key == "opencode":
            return key, "検出 / 認証は未確認"
        try:
            report, = await fetch(key)
        except (OSError, ValueError):
            return key, "検出 / 認証を確認できません"
        if report.failure == "auth" or getattr(report, "authenticated", None) is False:
            return key, "検出 / 認証エラー"
        if getattr(report, "authenticated", None) is True:
            return key, "検出 / 認証済み"
        if report.failure is None:
            return key, "検出 / 利用枠の照会に成功"
        return key, "検出 / 認証は未確認"

    return dict(await asyncio.gather(*(check(key, path) for key, path in paths.items())))


def command(argv, fetch):
    parser = argparse.ArgumentParser(prog="agent-compass setup", description="初期設定をプレビューし、承認後に適用")
    parser.add_argument("--project", type=Path, help="対象プロジェクト（既定は現在のプロジェクト）")
    parser.add_argument("--db", type=Path, help="引き継ぐ既存DB、または新規DBのパス")
    parser.add_argument("--main-provider", choices=CHOICES["main-provider"], help="メインAI")
    parser.add_argument("--mode", choices=CHOICES["mode"], help="最適化モード")
    parser.add_argument("--delegates", type=delegate_selection, help="利用する委託先をカンマで区切る。none で全無効")
    parser.add_argument("--mcp", action="store_true", help="Codex向けプロジェクトMCP登録を追加")
    parser.add_argument("--check-auth", action="store_true", help="検出したCLIの利用枠照会で認証状態を確認")
    parser.add_argument("--apply", action="store_true", help="承認したプレビューを適用")
    parser.add_argument("--approve", metavar="SHA256", help="適用するプレビューのハッシュ")
    args = parser.parse_args(argv)
    if args.apply != bool(args.approve):
        parser.error("--apply と --approve は一緒に指定してください。")
    try:
        plan, original = build_plan(args.project, database=args.db, main=args.main_provider,
                                    mode=args.mode, delegates=args.delegates, mcp=args.mcp)
        if args.apply:
            if not args.approve.isascii() or not hmac.compare_digest(args.approve, plan["review_sha256"]):
                parser.error("プレビューが一致しません。同じ引数でプレビューを取り直してください。")
            apply_plan(plan, original)
            print("初期設定を適用しました。")
        else:
            print("初期設定のプレビュー")
        print(f"プロジェクト: {plan['project']}")
        print(f"計測DB: {plan['database']} ({'新規' if plan['create_database'] else '既存を維持'})")
        for key, value in plan["settings"].items():
            change = plan["changes"].get(key)
            print(f"  {key}: {value}" + (f" → {change['after']}" if change else ""))
        if plan["mcp_section"]:
            print(f"MCP設定への追記: {plan['mcp_config']}\n{plan['mcp_section']}", end="")
        elif plan["mcp_existing"]:
            print(f"MCP設定: {plan['mcp_config']} (既存登録を維持)")
        for key, status in asyncio.run(provider_status(args.check_auth, fetch)).items():
            print(f"  {PROVIDER_LABELS[key]}: {status}")
        if not args.apply:
            print(f"承認ハッシュ: {plan['review_sha256']}")
            print("適用するには同じ引数に --apply --approve SHA256 を追加してください。")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(f"初期設定を完了できません: {exc}")
    return 0
