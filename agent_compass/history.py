"""Read and display the execution history saved by Agent Compass."""

import argparse
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import sys

from .delegation import Status
from .failures import FAILURE_LABELS
from .measurement import counter
from .providers import DEFAULT_DELEGATE, DELEGATE_LABELS
from .providers.common import reset_time
from .quality import QUALITY_LABELS, REVIEWER_LABELS
from .status import EVIDENCE_LABELS, elapsed_reading, execution_succeeded
from .telemetry import WORK_KINDS, Store, identifier

UNAVAILABLE = "未取得"
HISTORY_PROVIDERS = ("all", *DELEGATE_LABELS, "codex")
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
TOKEN_FIELDS = (
    ("uncached_input", "入力（非キャッシュ）"),
    ("cached_input", "入力（キャッシュ）"),
    ("output", "出力"),
    ("reasoning_output", "推論出力"),
)


def print_tokens(label, record, *, emit=print):
    readings = record.get("readings") if isinstance(record, dict) else None
    if not isinstance(readings, dict):
        emit(f"  {label} 未取得")
        return
    emit(f"  {label}")
    for name, title in TOKEN_FIELDS:
        reading = readings.get(name)
        display = UNAVAILABLE
        if isinstance(reading, dict):
            value = counter(reading.get("value"))
            evidence = reading.get("evidence")
            if value is not None and isinstance(evidence, str) and evidence in EVIDENCE_LABELS:
                display = f"{value:,}（{EVIDENCE_LABELS[evidence]}）"
        emit(f"    {title} {display}")


def print_record(row, *, emit=print):
    metrics = row["metrics"]
    native = row["kind"] in ("native_direct", "analysis")
    observed = reset_time(row["observed_at"])
    recorded_at = observed.strftime("%Y-%m-%d %H:%M:%S") if observed else UNAVAILABLE
    try:
        work_id = identifier(row["work_id"])
    except ValueError:
        work_id = UNAVAILABLE
    model = metrics.get("model")
    model = model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else UNAVAILABLE
    outcome = execution_succeeded(row)
    result = {True: "成功（実測）", False: "失敗（実測）", None: UNAVAILABLE}[outcome]
    elapsed = elapsed_reading(metrics)
    duration = UNAVAILABLE
    if elapsed.value is not None:
        duration = f"{elapsed.value:.2f}秒（{EVIDENCE_LABELS[elapsed.evidence]}）"
    changed = counter(metrics.get("changed_files"))
    files = f"{changed}件（実測）" if changed is not None else UNAVAILABLE

    emit(f"委託日時 {recorded_at}")
    emit(f"  作業ID {work_id}")
    provider = metrics.get("provider", DEFAULT_DELEGATE)
    label = DELEGATE_LABELS.get(provider, UNAVAILABLE) if isinstance(provider, str) else UNAVAILABLE
    emit(f"  Provider {label}")
    execution_tool = metrics.get("execution_tool")
    if execution_tool == "opencode":
        emit("  実行ツール OpenCode CLI")
        provider_model = metrics.get("provider_model")
        emit(f"  Provider内モデル {provider_model if isinstance(provider_model, str) else UNAVAILABLE}")
    emit(f"  モデル {model}")
    emit(f"  実行結果 {result}")
    quality = row.get("quality")
    emit(f"  成果物の品質 {QUALITY_LABELS[quality.rating if quality is not None else 'unrated']}")
    if quality is not None:
        emit(f"    評価者 {REVIEWER_LABELS[quality.reviewer]}")
        if quality.reason is not None:
            reason = "".join(char if char.isprintable() else ascii(char)[1:-1] for char in quality.reason)
            emit(f"    評価理由 {reason}")
        if quality.rework_count is not None:
            emit(f"    手直し回数 {quality.rework_count}回")
    emit(f"  実行時間 {duration}")
    emit(f"  変更ファイル数 {files}")
    failure = metrics.get("failure")
    if outcome is False or failure is not None or metrics.get("status") == Status.FAILED:
        reason = FAILURE_LABELS.get(failure, UNAVAILABLE) if isinstance(failure, str) else UNAVAILABLE
        emit(f"  失敗理由 {reason}")
    token_key = "tokens" if native else "delegate_tokens"
    if provider == "copilot":
        print_copilot_usage(metrics, emit=emit)
    elif provider == "opencode":
        print_opencode_usage(metrics, emit=emit)
    else:
        print_tokens(f"{label} トークン", metrics.get(token_key), emit=emit)
    if not native:
        print_tokens("Codex トークン（委託元）", metrics.get("caller_tokens"), emit=emit)


def print_copilot_usage(metrics, *, emit=print):
    tokens = metrics.get("tokens")
    models = tokens.get("models") if isinstance(tokens, dict) else None
    if isinstance(models, dict) and models:
        for model, readings in models.items():
            if not MODEL_NAME.fullmatch(model) or not isinstance(readings, dict):
                continue
            emit(f"  GitHub Copilot トークン（{model}）")
            for name, title in (*TOKEN_FIELDS, ("cache_write", "キャッシュ書き込み")):
                value = counter(readings.get(name))
                emit(f"    {title} " + (UNAVAILABLE if value is None else f"{value:,}（実測）"))
    else:
        emit("  GitHub Copilot トークン 未取得")
    amount = counter(metrics.get("nano_ai_units"))
    emit("  AIクレジット消費量 " + (UNAVAILABLE if amount is None else f"{amount:,} nano-AIU（実測）"))


def print_opencode_usage(metrics, *, emit=print):
    tokens = metrics.get("tokens")
    usage = tokens.get("usage") if isinstance(tokens, dict) else None
    if not isinstance(usage, dict):
        emit("  OpenCode トークン内訳 未取得")
        return
    emit("  OpenCode トークン内訳（OpenCode CLI）")
    cache = usage.get("cache") if isinstance(usage.get("cache"), dict) else {}
    values = {
        "uncached_input": usage.get("input"), "cached_input": cache.get("read"),
        "cache_write": cache.get("write"), "output": usage.get("output"),
        "reasoning_output": usage.get("reasoning"),
    }
    for name, title in (*TOKEN_FIELDS[:3], ("reasoning_output", "推論出力"), ("cache_write", "キャッシュ書き込み")):
        value = counter(values[name])
        emit(f"    {title} " + (UNAVAILABLE if value is None else f"{value:,}（実測）"))


def command(argv):
    parser = argparse.ArgumentParser(prog="agent-compass history", description="委託履歴を新しい順に表示")
    parser.add_argument("--db", type=Path, required=True, help="既存の計測SQLiteへのパス（読み取り専用）")
    parser.add_argument("--provider", choices=HISTORY_PROVIDERS, default="all",
                        help="委託先のProvider（既定 all）")
    parser.add_argument("--limit", type=int, default=20, metavar="件数", help="最大表示件数（既定20）")
    args = parser.parse_args(argv)
    if not 0 < args.limit < 2**63:
        parser.error("--limit にはSQLiteで扱える正の整数を指定してください")
    try:
        with closing(Store(args.db, readonly=True)) as store:
            rows = store.read(kinds=() if args.provider == "codex" else WORK_KINDS,
                              newest_first=True, limit=args.limit, include_quality=True,
                              provider=None if args.provider == "all" else args.provider)
        if any(not isinstance(row["metrics"], dict) for row in rows):
            raise ValueError("invalid metrics record")
    except (OSError, sqlite3.Error, ValueError):
        print("計測SQLiteを読み取れません", file=sys.stderr)
        return 1

    if not rows:
        print("該当する委託履歴はありません。")
        return 0
    print("委託履歴（記録時刻はUTC）")
    for row in rows:
        print()
        print_record(row)
    return 0
