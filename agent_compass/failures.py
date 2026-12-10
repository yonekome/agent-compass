"""Stable, content-free failure codes for persisted work metrics."""

from .providers.common import Failure

EMPTY_RESPONSE = "empty_response"
INVALID_REPORT = "invalid_report"
INTERRUPTED = "interrupted"

FAILURE_LABELS = {
    Failure.TIMEOUT: "タイムアウト",
    Failure.PROCESS: "CLIの起動失敗または異常終了",
    Failure.JSON: "JSON解析エラー",
    Failure.PROTOCOL: "応答形式エラー",
    Failure.LIMIT: "利用上限到達",
    Failure.WORKSPACE: "作業環境エラー",
    Failure.CLOSED: "セッション終了済み",
    Failure.VM_UNAVAILABLE: "VMへ接続できません",
    Failure.BUDGET_EXHAUSTED: "ローカル試行上限到達",
    Failure.UNKNOWN: "原因不明",
    Failure.AUTH: "認証エラー",
    Failure.PAID_ENABLED: "追加課金が有効",
    Failure.BILLING_UNVERIFIED: "追加課金を防止できる条件が未確認",
    Failure.FREE_MODEL_UNVERIFIED: "指定モデルの無料提供を確認できません",
    Failure.UNAVAILABLE: "未取得",
    EMPTY_RESPONSE: "応答本文なし",
    INVALID_REPORT: "報告形式エラー",
    "changes_unavailable": "変更を確認できません",
    "head_changed": "Git HEADが変更されました",
    "index_changed": "Gitインデックスが変更されました",
    INTERRUPTED: "実行が中断されました",
    "scope_violation": "許可範囲外の変更",
}


def failure_code(reason):
    """Persist only known codes when a failure has been identified."""
    if isinstance(reason, str) and reason in FAILURE_LABELS:
        return str(reason)
    return Failure.UNKNOWN.value
