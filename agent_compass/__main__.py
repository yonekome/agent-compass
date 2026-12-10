"""Japanese Agent Compass CLI."""

import argparse
import asyncio
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
from datetime import timedelta, timezone
from decimal import Decimal, InvalidOperation

from .billing import BILLING_LABELS, BillingSettings, BillingState
from .failures import FAILURE_LABELS
from .providers import DELEGATE_LABELS
from .providers.antigravity import AntigravityProvider
from .providers.codex import CodexProvider
from .providers.common import Failure, utcnow
from .providers.copilot import CopilotProvider, delegation_status, installation
from .providers.copilot_quota import CopilotQuota
from .providers.opencode import OpenCodeProvider

FAILURES = {
    Failure.TIMEOUT: "タイムアウト",
    Failure.PROCESS: "CLIの起動失敗または異常終了",
    Failure.JSON: "JSON解析エラー",
    Failure.PROTOCOL: "応答形式エラーまたはプロバイダーエラー",
    Failure.LIMIT: "利用上限到達",
    Failure.UNKNOWN: "原因不明",
    Failure.UNAVAILABLE: "公開CLIから未取得",
    Failure.AUTH: "認証エラー",
    Failure.VM_UNAVAILABLE: "VMへ接続できません（停止・SSH認証・ホスト鍵を確認）",
}


QUOTA_CHOICES = ("all", "codex", *DELEGATE_LABELS)


def print_copilot_account(report):
    auth = {True: "認証済み", False: "未認証", None: "未取得"}[report.authenticated]
    print(f"  認証 {auth}")
    print(f"  アカウント {report.account or '未取得'}")
    print(f"  契約 {report.plan or '未取得'}")
    for label, value in (("月間上限", report.monthly_limit), ("消費量", report.used), ("残量", report.remaining)):
        display = f"{value:f} AIC" if value is not None else "未取得"
        print(f"  AIクレジット {label} {display}")
    bucket = report.buckets[0] if report.buckets else None
    remaining = bucket.remaining_fraction if bucket else None
    print(f"  残量割合 {quota_percent(remaining) if remaining is not None else '未取得'}")
    reset = status_timestamp(bucket.resets_at) if bucket else "未取得"
    print(f"  リセット時刻 {reset}")
    if report.reset_in:
        print(f"  リセットまで {report.reset_in}（CLI表示）")
    if report.failure:
        print(f"  利用枠 {FAILURES.get(report.failure, '未取得')}")
    state, failure = delegation_status(report, BillingSettings())
    print(f"  課金防止 {BILLING_LABELS[state]}")
    if state == BillingState.USER_CONFIRMED:
        print("    利用者の申告による確認（自動検証ではありません）")
    if failure is None:
        print("  実委託 有効（実行前に再確認）")
    else:
        print(f"  実委託 無効（{FAILURE_LABELS[failure]}）")


def print_report(report, now, max_age):
    freshness = "期限超過" if report.is_stale(now, max_age) else "有効"
    if report.failure is not None:
        freshness = "取得不可"
    print(f"{report.provider}  照会日時 {report.observed_at.isoformat()}  鮮度 {freshness}")
    if report.provider == "OpenCode":
        print(f"  実行ツール OpenCode CLI {getattr(report, 'cli_version', None) or '未取得'}")
        print(f"  Provider内モデル {getattr(report, 'model', 'opencode/deepseek-v4.1-flash-free')}")
    if isinstance(report, CopilotQuota):
        print_copilot_account(report)
        return
    print(f"  契約 {report.plan or '取得不可'}")
    if report.failure is not None:
        print(f"  残量 未取得（{FAILURES.get(report.failure, '照会エラー')}）")
    elif not report.buckets:
        print("  利用枠 未取得")
    for bucket in report.buckets:
        fraction = bucket.remaining_fraction
        percent = "未取得"
        if fraction is not None:
            percent = quota_percent(fraction)
        reset = bucket.resets_at.isoformat() if bucket.resets_at else "未取得"
        print(f"  {bucket.label}  残量 {percent}  リセット {reset}")


def quota_percent(fraction):
    # Move the decimal point without applying the Decimal context.
    sign, digits, exponent = fraction.as_tuple()
    return f"{Decimal((sign, digits, exponent + 2)):f}%"


async def fetch_quotas(provider):
    if provider == "copilot":
        return [await CopilotProvider().quota()]
    if provider == "opencode":
        return [await OpenCodeProvider().quota()]
    providers = {"codex": CodexProvider(), "antigravity": AntigravityProvider()}
    selected = providers.values() if provider == "all" else (providers[provider],)
    return await asyncio.gather(*(item.quota() for item in selected))


async def run(provider, max_age):
    reports = await fetch_quotas(provider)
    now = utcnow()
    for report in reports:
        print_report(report, now, max_age)
    return int(any(report.failure is not None for report in reports))


def record_quota_observations(path, reports):
    """Append successful CLI quota readings in the format consumed by route."""
    from .telemetry import Store, new_id

    successful = [report for report in reports if report.failure is None]
    if not successful:
        return
    readings = []
    for report in successful:
        reading = {
            "provider": report.provider,
            "observed_at": report.observed_at.isoformat(),
            "failure": None,
            "buckets": [{
                "label": bucket.label,
                "remaining_fraction": str(bucket.remaining_fraction)
                if bucket.remaining_fraction is not None else None,
                "resets_at": bucket.resets_at.isoformat() if bucket.resets_at else None,
            } for bucket in report.buckets],
        }
        if isinstance(report, CopilotQuota):
            state, failure = delegation_status(report, BillingSettings())
            reading.update(
                billing_state=state,
                eligibility_failure=failure,
                remaining_aic=str(report.remaining) if report.remaining is not None else None,
                reset_in=report.reset_in,
                authenticated=report.authenticated,
            )
        readings.append(reading)
    run_id = new_id()
    with closing(Store(path, existing=True)) as store:
        store.append(run_id, new_id(), None, None, "quota_observation", {
            "source": "provider_account_quota", "reports": readings,
        })


def status_timestamp(value):
    if value is None:
        return "未取得"
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def print_status_quota(report):
    print(report.provider)
    if report.provider == "OpenCode":
        print(f"  実行ツール OpenCode CLI {getattr(report, 'cli_version', None) or '未取得'}")
        print(f"  Provider内モデル {getattr(report, 'model', 'opencode/deepseek-v4.1-flash-free')}")
    if isinstance(report, CopilotQuota):
        print(f"  照会時刻 {status_timestamp(report.observed_at)}")
        print_copilot_account(report)
        return
    if report.failure is not None:
        print("  取得時刻 未取得")
        print(f"  照会時刻 {status_timestamp(report.observed_at)}")
        print("  利用枠 未取得")
        print(f"  {FAILURES.get(report.failure, '照会エラー')}")
        return
    print(f"  取得時刻 {status_timestamp(report.observed_at)}")
    if not report.buckets:
        print("  利用枠 未取得")
    for bucket in report.buckets:
        remaining = "未取得"
        if bucket.remaining_fraction is not None:
            remaining = f"{quota_percent(bucket.remaining_fraction)}（実測）"
        print(f"  {bucket.label}")
        print(f"    残量 {remaining}")
        print(f"    リセット {status_timestamp(bucket.resets_at)}")


def status_command(argv):
    from contextlib import closing

    from .config import ConfigError, add_project_argument, load_settings
    from .status import observations_from_reports, print_delegations, quota_overview, read_status_data, recent_delegations
    from .telemetry import Store, identifier

    parser = argparse.ArgumentParser(
        prog="agent-compass status", description="利用枠と保存済みの委託実績を表示"
    )
    parser.add_argument("--provider", choices=QUOTA_CHOICES,
                        default="all", help="利用枠の照会先（既定 all）")
    parser.add_argument("--db", type=Path, help="計測SQLite（読み取り専用）")
    parser.add_argument("--run", help="集計対象の実験ID（既定は全実験）")
    parser.add_argument("--connection", help="集計対象の接続ID（既定は全接続）")
    parser.add_argument("--delegate-provider", choices=DELEGATE_LABELS, help="委託実績の集計対象")
    parser.add_argument("--cached", action="store_true", help="保存済みの観測のみ表示。Providerに照会しない")
    parser.add_argument("--json", action="store_true", help="設定・利用枠・直近の実績をJSONで出力")
    add_project_argument(parser)
    args = parser.parse_args(argv)
    if args.cached and args.db is None:
        parser.error("--cached には --db で既存の計測DBを指定してください")
    try:
        settings = load_settings(args.config_project)
    except ConfigError as exc:
        parser.error(str(exc))
    if args.db is None and any(value is not None for value in (args.run, args.connection, args.delegate_provider)):
        parser.error("集計対象の指定には --db が必要です")
    try:
        for scope in (args.run, args.connection):
            if scope is not None:
                identifier(scope)
    except ValueError:
        parser.error("--run と --connection には32桁のUUIDを指定してください")

    rows = None
    observations = {}
    db_error = False
    if args.db is not None:
        try:
            with closing(Store(args.db, readonly=True)) as store:
                observations, rows = read_status_data(store, run=args.run, connection=args.connection,
                                                      provider=args.delegate_provider, cached=args.cached)
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"計測SQLiteを読み取れません: {exc}。--db のパスと読み取り権限を確認してください。", file=sys.stderr)
            db_error = True

    reports = [] if args.cached else asyncio.run(fetch_quotas(args.provider))
    if not args.cached:
        observations = observations_from_reports(reports)
    overview = quota_overview(observations, settings, utcnow())
    if args.provider != "all":
        overview = [entry for entry in overview if entry["provider"] == args.provider]
    recent = recent_delegations(rows)
    failed = int(db_error or any(report.failure is not None for report in reports))
    if args.json:
        print(json.dumps({"quota_source": "cached" if args.cached else "live",
                          "main_provider": settings.main_provider, "mode": settings.mode,
                          "providers": overview, "recent_delegations": recent if rows is not None else None},
                         ensure_ascii=False, indent=2))
        return failed
    print(f"設定  メインAI {settings.main_provider}  最適化モード {settings.mode}")
    print("Providerの状態（保存済み）" if args.cached else "Providerの状態（照会結果）")
    for entry in overview:
        flags = " / 委託は設定で無効" if entry["delegation_disabled"] else ""
        print(f"  {entry['label']}  {entry['state']}{flags}")
        if args.cached:
            for bucket in entry["buckets"]:
                value = bucket.get("remaining_fraction")
                balance = quota_percent(Decimal(value)) if value is not None else "未取得"
                reset = bucket.get("resets_at") or "未取得"
                print(f"    {bucket.get('label', '利用枠')}  残量 {balance}  リセット {reset}")
        if entry["state"] == "認証エラー":
            print("    対象のProvider CLIのログインを確認してください。")
        elif entry["state"] == "利用上限":
            print("    残量とリセット時刻を quota で確認できます。")
    print("直近の委託")
    for item in recent:
        outcome = {True: "成功", False: "失敗", None: "未取得"}[item["succeeded"]]
        detail = f"（{item['reason']}）" if item["reason"] else ""
        print(f"  {item['provider']}  {outcome}{detail}  {item['work_id']}")
    if not recent:
        print("  対象なし" if rows is not None else "  未取得（--db で計測DBを指定）")
    if args.cached:
        return failed
    print()
    print("利用枠（時刻はUTC）")
    for report in reports:
        print_status_quota(report)
    print()
    print_delegations(rows)
    return int(db_error or any(report.failure is not None for report in reports))


def rate_command(argv):
    from contextlib import closing

    from .quality import Assessment, QUALITY_LABELS, REVIEWER_LABELS
    from .telemetry import Store, identifier

    parser = argparse.ArgumentParser(prog="agent-compass rate", description="委託成果物の品質評価を登録")
    parser.add_argument("--db", type=Path, required=True, help="既存の計測SQLite")
    parser.add_argument("--work-id", required=True, help="委託の作業ID（32桁のUUID）")
    parser.add_argument("--rating", choices=QUALITY_LABELS, required=True,
                        help="、".join(f"{key}（{label}）" for key, label in QUALITY_LABELS.items()))
    parser.add_argument("--reviewer", choices=REVIEWER_LABELS, required=True,
                        help="main_ai（メインAI）または user（利用者）")
    parser.add_argument("--reason", help="評価理由（任意。計測SQLiteに保存）")
    parser.add_argument("--rework-count", type=int, help="手直し回数（任意）")
    args = parser.parse_args(argv)
    try:
        identifier(args.work_id)
    except ValueError:
        parser.error("--work-id には32桁のUUIDを指定してください")
    try:
        assessment = Assessment(args.rating, args.reviewer, args.reason, args.rework_count)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        with closing(Store(args.db, existing=True)) as store:
            saved = store.record_quality(args.work_id, assessment)
    except (OSError, sqlite3.Error, ValueError):
        print("計測SQLiteに品質評価を書き込めません", file=sys.stderr)
        return 1
    if not saved:
        print("指定した作業IDの委託履歴がありません", file=sys.stderr)
        return 1
    print(f"品質評価を登録しました {args.work_id} {QUALITY_LABELS[assessment.rating]}")
    return 0


def route_command(argv):
    from contextlib import closing

    from .router import Mode, PROVIDER_LABELS, Policy, TaskFacts, cached_observations, history_reference, recommend_providers
    from .config import ConfigError, add_project_argument, load_settings
    from .providers import DEFAULT_MAIN_PROVIDER
    from .telemetry import Store, WORK_KINDS

    parser = argparse.ArgumentParser(prog="agent-compass route", description="処理先を推奨（実行なし）")
    parser.add_argument("input", help="作業条件JSONのパス。- で標準入力")
    parser.add_argument("--db", type=Path, help="既存MCP計測SQLiteを読み取り専用で利用")
    parser.add_argument("--run", help="利用枠観測を取得する実験ID")
    parser.add_argument("--connection", help="利用枠観測を取得する接続ID")
    parser.add_argument("--mode", choices=list(Mode), help="今回の推薦だけ最適化モードを指定")
    parser.add_argument("--main-provider", choices=PROVIDER_LABELS, help="今回のメインAI")
    add_project_argument(parser)
    parser.add_argument("--reserve", type=Decimal, default=Decimal("0.10"), help="暫定温存しきい値（残量割合）")
    parser.add_argument("--max-age", type=int, default=300, help="利用枠の有効秒数")
    args = parser.parse_args(argv)
    if args.db is None and (args.run is not None or args.connection is not None):
        parser.error("--run と --connection には --db が必要です")
    try:
        settings = load_settings(args.config_project, main_provider=args.main_provider, mode=args.mode)
    except ConfigError as exc:
        parser.error(str(exc))
    try:
        raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        data = json.loads(raw, parse_float=Decimal)
        task = TaskFacts(**data["task"])
        reports = data.get("provider_quotas", {}).copy()
        if reports.keys() - PROVIDER_LABELS.keys():
            raise ValueError("不明なProviderです")
        main_provider = settings.main_provider
        if main_provider != DEFAULT_MAIN_PROVIDER and any(data.get(key) is not None
                for key in ("main_quota", "delegate_quota")):
            raise ValueError("メインAIの変更時は provider_quotas または --db を使用してください")
        for role, provider in (("main_quota", "codex"), ("delegate_quota", "antigravity")):
            if data.get(role) is not None:
                if provider in reports:
                    raise ValueError("利用枠が重複しています")
                reports[provider] = data[role]
                if provider == "antigravity" and task.delegate_safe is True:
                    reports[provider] = {"billing_state": BillingState.USER_CONFIRMED, **reports[provider]}
        history = {}
        if args.db:
            if reports and (args.run or args.connection):
                parser.error("JSON利用枠と、SQLite観測の範囲指定は同時に指定できません")
            with closing(Store(args.db, readonly=True)) as store:
                for provider in DELEGATE_LABELS:
                    history[provider] = history_reference(store.read(
                        kinds=WORK_KINDS, newest_first=True, limit=20, include_quality=True, provider=provider,
                    ))
                if not reports:
                    reports = cached_observations(store, run=args.run, connection=args.connection)
        if "antigravity_billing_state" in data and "antigravity" in reports:
            reports["antigravity"] = {
                **reports["antigravity"], "billing_state": data["antigravity_billing_state"],
            }
        result = recommend_providers(task, reports, now=utcnow(), history=history, analysis_available=True,
                                     main_provider=main_provider, disabled_delegates=settings.disabled_delegates,
                                     policy=Policy(args.reserve, timedelta(seconds=args.max_age), settings.mode))
    except (AttributeError, OSError, ValueError, TypeError, KeyError, InvalidOperation, OverflowError, sqlite3.Error):
        parser.error("作業条件または利用枠観測を読み取れません。入力JSONの task と --db のパスを確認してください。")
    print(json.dumps(asdict(result), ensure_ascii=False, indent=2, default=str))
    return 0


def route_mode_command(argv):
    from .router import Mode
    from .config import add_project_argument, load_settings, set_setting

    parser = argparse.ArgumentParser(prog="agent-compass route-mode", description="最適化モードの確認と保存")
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="現在のモードを表示")
    add_project_argument(show)
    set_mode = commands.add_parser("set", help="モードを保存")
    set_mode.add_argument("mode", choices=list(Mode))
    add_project_argument(set_mode)
    args = parser.parse_args(argv)
    try:
        if args.command == "set":
            set_setting(args.config_project, "mode", args.mode)
        print(load_settings(args.config_project).mode)
    except (OSError, ValueError):
        parser.error("最適化モードの設定を読み書きできません")
    return 0


def copilot_check(argv):
    parser = argparse.ArgumentParser(prog="agent-compass copilot-check", description="Copilot CLIのローカル確認")
    parser.parse_args(argv)
    installed, version = installation()
    print(f"GitHub Copilot CLI {'検出' if installed else 'PATH上に未検出'}")
    print(f"  バージョン {version or '未取得'}")
    report = asyncio.run(CopilotProvider().quota(version=version))
    print_copilot_account(report)
    return int(version is None or report.failure is not None)


def billing_command(argv):
    parser = argparse.ArgumentParser(prog="agent-compass billing", description="ローカルの課金防止確認を管理")
    parser.add_argument("action", choices=("show", "confirm", "paid", "revoke"),
                        help="確認状態を表示、課金防止を申告、追加課金ありを記録、または登録を解除")
    parser.add_argument("--provider", choices=("copilot",), required=True, help="記録対象のProvider")
    parser.add_argument("--account", help="confirm または paid の対象アカウント")
    args = parser.parse_args(argv)
    if (args.account is not None) != (args.action in ("confirm", "paid")):
        parser.error("confirm と paid には --account が必要です")
    settings = BillingSettings()
    try:
        if args.action == "revoke":
            settings.revoke(args.provider)
        elif args.action in ("confirm", "paid"):
            state = BillingState.USER_CONFIRMED if args.action == "confirm" else BillingState.PAID_ENABLED
            settings.save(args.provider, args.account, state)
        record = settings.read(args.provider)
    except (OSError, ValueError):
        print("課金防止設定を読み書きできません", file=sys.stderr)
        return 1
    print(f"Provider {DELEGATE_LABELS[args.provider]}")
    print(f"  登録アカウント {record.account if record else '未登録'}")
    print(f"  ローカル設定 {BILLING_LABELS[record.state if record else BillingState.UNVERIFIED]}")
    if record and record.state == BillingState.USER_CONFIRMED:
        print("    利用者の申告による確認（自動検証ではありません）")
    return 0


def main():
    if sys.argv[1:] == ["--version"]:
        from . import __version__
        print(f"Agent Compass {__version__}")
        return 0
    if sys.argv[1:2] == ["setup"]:
        from .setup import command
        return command(sys.argv[2:], fetch_quotas)
    if sys.argv[1:2] == ["tui"]:
        from .tui import command
        return command(sys.argv[2:], fetch_quotas, record_quota_observations)
    if sys.argv[1:2] == ["config"]:
        from .config import command
        return command(sys.argv[2:])
    if sys.argv[1:2] == ["deploy"]:
        from .deploy import command
        return command(sys.argv[2:])
    if sys.argv[1:2] == ["analyze"]:
        from .analyze import command
        return command(sys.argv[2:])
    if sys.argv[1:2] == ["billing"]:
        return billing_command(sys.argv[2:])
    if sys.argv[1:2] == ["copilot-check"]:
        return copilot_check(sys.argv[2:])
    if sys.argv[1:2] == ["direct"]:
        from .direct import command
        return command(sys.argv[2:])
    if sys.argv[1:2] == ["route-mode"]:
        return route_mode_command(sys.argv[2:])
    if sys.argv[1:2] == ["route"]:
        return route_command(sys.argv[2:])
    if sys.argv[1:2] == ["status"]:
        return status_command(sys.argv[2:])
    if sys.argv[1:2] == ["history"]:
        from .history import command
        return command(sys.argv[2:])
    if sys.argv[1:2] == ["rate"]:
        return rate_command(sys.argv[2:])
    if sys.argv[1:2] != ["quota"]:
        parser = argparse.ArgumentParser(prog="agent-compass", description="AIの利用枠と委託を管理",
                                         formatter_class=argparse.RawDescriptionHelpFormatter,
                                         epilog="""よく使う操作
  status       設定・Providerの状態・直近の委託を確認
  tui          ターミナルで利用枠・履歴・設定を閲覧
  quota        利用枠を照会し、必要に応じて観測を保存
  config       プロジェクト設定の確認・変更
  setup        初期設定のプレビューと適用
  history      保存済みの委託履歴を確認
  route        作業の処理先を推薦

委託と管理
  analyze      承認済みの資料を解析委託
  direct       承認済みの作業ツリーを直接編集
  rate         成果物の品質評価を登録
  billing      追加課金防止の確認設定を管理
  route-mode   最適化モードの確認・変更
  copilot-check  Copilot CLIのローカル状態を確認
  deploy       実行用固定コピーを管理

各コマンドの詳細は agent-compass コマンド --help で確認できます。""")
        parser.add_argument("command", nargs="?", help="実行するコマンド")
        args = parser.parse_args()
        if args.command is not None:
            parser.error("不明なコマンドです。agent-compass --help で一覧を確認してください。")
        parser.print_help()
        return 0
    parser = argparse.ArgumentParser(prog="agent-compass quota", description="利用枠・契約・リセット時刻を照会")
    parser.add_argument("--provider", choices=QUOTA_CHOICES,
                        default="all", help="照会先（既定 all）")
    parser.add_argument("--max-age", type=int, default=300, metavar="秒",
                        help="鮮度の有効期間（既定300秒）")
    parser.add_argument("--db", type=Path, help="成功した利用枠観測をRouter共有SQLiteへ保存")
    args = parser.parse_args(sys.argv[2:])
    if args.max_age < 1 or args.max_age > 86400:
        parser.error("--max-age は1〜86400秒で指定してください")
    reports = asyncio.run(fetch_quotas(args.provider))
    now = utcnow()
    for report in reports:
        print_report(report, now, timedelta(seconds=args.max_age))
    if args.db is not None:
        try:
            record_quota_observations(args.db, reports)
        except (OSError, sqlite3.Error, ValueError):
            print("計測SQLiteに利用枠観測を保存できません。--db のパスと書き込み権限を確認してください。", file=sys.stderr)
            return 1
    return int(any(report.failure is not None for report in reports))


if __name__ == "__main__":
    raise SystemExit(main())
