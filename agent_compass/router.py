"""Conservative, deterministic recommendations. This module executes no work."""

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from .billing import BillingState
from .providers import DEFAULT_MAIN_PROVIDER, PROVIDER_LABELS, validate_main_provider
from .providers.common import Bucket, Failure, QuotaReport, reset_time
from .status import elapsed_reading, execution_succeeded


class Mode(StrEnum):
    SAVINGS = "savings"
    BALANCED = "balanced"
    QUALITY = "quality"
    SPEED = "speed"


MODE_REASONS = {
    Mode.SAVINGS: "節約重視では、メインAIの温存域を広げて委託を検討します。",
    Mode.BALANCED: "バランスでは、従来の温存しきい値と作業条件を使います。",
    Mode.QUALITY: "品質重視では、難易度を確認できる検証可能な作業に委託を絞ります。",
    Mode.SPEED: "速度重視では、準備・確認・手直しを含めた委託時間を考慮します。",
}


class Route(StrEnum):
    PYTHON = "Pythonによる処理"
    DIRECT = "メインAIによる直接実行"
    DELEGATE = "別AIへの完全委託候補"
    HANDOFF = "AI間の分業候補"
    HOLD = "実行保留"


TASK_CHOICES = {"size": ("small", "large"), "context": ("low", "high"),
                "handoff_burden": ("low", "high"), "difficulty": ("low", "medium", "high")}


@dataclass(frozen=True)
class TaskFacts:
    safe: bool | None = None
    mechanical: bool | None = None
    size: str | None = None
    context: str | None = None
    independent: bool | None = None
    verifiable: bool | None = None
    handoff_burden: str | None = None
    downstream_ai: bool | None = None
    delegate_available: bool | None = None
    delegate_safe: bool | None = None
    difficulty: str | None = None
    delegation_faster: bool | None = None
    analysis_only: bool | None = None

    def __post_init__(self):
        for key, value in asdict(self).items():
            if value is not None and (value not in TASK_CHOICES[key] if key in TASK_CHOICES else type(value) is not bool):
                raise ValueError(f"作業条件が不正です ({key})")


@dataclass(frozen=True)
class Policy:
    reserve: Decimal = Decimal("0.10")
    max_age: timedelta = timedelta(minutes=5)
    mode: Mode = Mode.BALANCED

    def __post_init__(self):
        object.__setattr__(self, "mode", Mode(self.mode))
        if not self.reserve.is_finite() or not 0 < self.reserve <= 1 or self.max_age <= timedelta(0):
            raise ValueError("利用枠の判断設定が不正です")


@dataclass(frozen=True)
class Recommendation:
    route: Route
    reasons: tuple[str, ...]
    references: dict
    missing: tuple[str, ...]
    limits: tuple[str, ...] = (
        "推奨のみを返します。実行、委託、利用枠リセットは行いません。",
        "利用枠はアカウント単位の観測です。作業の消費量・費用・節約率は予測しません。",
        "安全性、規模、検証可能性は入力時に確認した条件に依存します。",
    )
    provider: str | None = None
    exclusions: dict = field(default_factory=dict)
    uncertainty: tuple[str, ...] = ()
    mode: Mode = Mode.BALANCED
    main_provider: str = DEFAULT_MAIN_PROVIDER


LABELS = {
    "safe": "安全な実行環境", "mechanical": "機械処理だけで完了できるか",
    "size": "作業規模", "context": "既存文脈への依存度", "independent": "作業の独立性",
    "verifiable": "成果物の検証可能性", "handoff_burden": "引き渡し・再確認の負担",
    "downstream_ai": "後続のメインAI作業の有無", "delegate_available": "委託先の利用可否",
    "delegate_safe": "委託先の安全性・追加課金なく利用できること",
    "difficulty": "作業の難易度",
}


def quota_state(report: QuotaReport | None, now: datetime, policy: Policy):
    if report is None:
        return "未入力", None
    if report.failure is not None or not report.buckets:
        return "取得不可", None
    if report.observed_at > now or report.is_stale(now, policy.max_age):
        return "鮮度を確認できない", None
    if any(bucket.resets_at is not None and bucket.resets_at <= now for bucket in report.buckets):
        return "リセット後の再観測が必要", None
    values = [bucket.remaining_fraction for bucket in report.buckets]
    if any(value is None or not value.is_finite() or not 0 <= value <= 1 for value in values):
        return "一部の残量が取得不可", None
    remaining = min(values)
    if remaining == 0:
        return "枯渇", remaining
    return ("温存しきい値未満" if remaining < policy.reserve else "利用可能"), remaining


def recommend(task: TaskFacts, *, main: QuotaReport | None, delegate: QuotaReport | None,
              now: datetime, policy: Policy = Policy(), analysis_available=False) -> Recommendation:
    main_state, main_remaining = quota_state(main, now, policy)
    delegate_state, delegate_remaining = quota_state(delegate, now, policy)
    main_reserve = min(policy.reserve * 2, Decimal(1)) if policy.mode == Mode.SAVINGS else policy.reserve
    if main_state == "利用可能" and main_remaining < main_reserve:
        main_state = "温存しきい値未満"

    def reference(report, state, remaining):
        return {
            "provider": report.provider if report else None,
            "observed_at": report.observed_at.isoformat() if report else None,
            "state": state,
            "minimum_remaining_fraction": str(remaining) if remaining is not None else None,
            "windows": [{"label": b.label, "remaining_fraction": str(b.remaining_fraction)
                         if b.remaining_fraction is not None else None,
                         "resets_at": b.resets_at.isoformat() if b.resets_at else None}
                        for b in report.buckets] if report else [],
        }

    facts = asdict(task)
    refs = {"task": facts, "main_quota": reference(main, main_state, main_remaining),
            "delegate_quota": reference(delegate, delegate_state, delegate_remaining),
            "reserve_fraction": str(policy.reserve), "main_reserve_fraction": str(main_reserve),
            "max_age_seconds": policy.max_age.total_seconds()}

    def decision(route, *reasons, fields=(), quota_missing=()):
        return Recommendation(route, (*reasons, MODE_REASONS[policy.mode]), refs, tuple(
            LABELS[key] for key in fields if facts[key] is None
        ) + tuple(quota_missing), mode=policy.mode)

    if task.safe is False:
        return decision(Route.HOLD, "安全な実行環境の条件を満たしていません。")
    if task.safe is None or task.mechanical is None:
        return decision(Route.HOLD, "安全な実行環境と処理種別の確認が必要です。",
                        fields=("safe", "mechanical"))
    if task.mechanical:
        return decision(Route.PYTHON, "機械的な処理で完了できるため、AIの利用枠を消費しません。")
    if task.analysis_only and not analysis_available and main_remaining is not None:
        route = Route.DIRECT if main_remaining > 0 else Route.HOLD
        return decision(route, "解析専用の委託は現在利用できません。", f"メインAIの利用枠は{main_state}です。")
    if main_state == "利用可能":
        return decision(Route.DIRECT, "メインAIの利用枠に余裕があります。委託の往復を増やさず直接実行を優先します。")
    if main_remaining is None:
        return decision(Route.HOLD, f"メインAIの利用枠は{main_state}です。温存判断には利用枠の確認が必要です。",
                        quota_missing=("メインAIの有効な利用枠観測",))

    preferred_direct = (
        task.size == "small" or task.context == "high" or task.independent is False
        or task.verifiable is False or task.handoff_burden == "high" or task.difficulty == "high"
    )
    if preferred_direct:
        note = "規模、難易度、文脈依存、独立性・検証性、または引き渡し負担の条件から直接実行を優先します。"
        if main_remaining > 0:
            return decision(Route.DIRECT, note, f"メインAIの利用枠は{main_state}です。")
        return decision(Route.HOLD, note, "メインAIの利用枠が枯渇しています。")

    needed = ("size", "context", "independent", "verifiable", "handoff_burden",
              "downstream_ai", "delegate_available", "delegate_safe")
    if policy.mode == Mode.QUALITY:
        needed += ("difficulty",)
    eligible = all(facts[key] is not None for key in needed) and task.delegate_available and task.delegate_safe
    if not eligible or delegate_state != "利用可能":
        reason = "委託の安全性・利用可否・作業条件を満たしていません。" if not eligible else f"委託先の利用枠は{delegate_state}です。"
        missing = ("委託先の有効な利用枠観測",) if delegate_remaining is None else ()
        route = Route.DIRECT if main_remaining > 0 else Route.HOLD
        return decision(route, reason, f"メインAIの利用枠は{main_state}です。", fields=needed, quota_missing=missing)
    if policy.mode == Mode.SPEED and main_remaining > 0 and task.delegation_faster is not True:
        return decision(Route.DIRECT, "準備・確認・手直しを含めて委託が速いと確認できないため、直接実行を優先します。")
    if task.downstream_ai:
        if main_remaining == 0:
            return decision(Route.HOLD, "後続作業にメインAIが必要ですが、その利用枠が枯渇しています。")
        return decision(Route.HANDOFF, "独立部分を検証でき、引き渡し負担が低いため分業の候補です。",
                        "メインAIの残量で後続作業が完了するかは確認が必要です。")
    return decision(Route.DELEGATE, "独立した成果物を検証でき、後続のメインAI作業が不要なため完全委託の候補です。")


def quota_from_observation(data) -> QuotaReport:
    """Accept the existing MCP quota observation envelope for offline routing."""
    observed = reset_time(data["observed_at"])
    if observed is None:
        raise ValueError("利用枠の観測日時にはタイムゾーンが必要です")
    def fraction(value):
        if value is None:
            return None
        if type(value) not in (int, str, Decimal):
            raise ValueError("残量は0以上1以下の数値で指定してください")
        n = Decimal(value)
        if not n.is_finite() or not 0 <= n <= 1:
            raise ValueError("残量は0以上1以下の数値で指定してください")
        return n

    return QuotaReport(
        str(data["provider"]), observed, tuple(
            Bucket(str(item.get("label", "利用枠")), fraction(item.get("remaining_fraction")),
                   reset_time(item.get("resets_at")))
            for item in data.get("buckets", ())
        ), failure=Failure(data["failure"]) if data.get("failure") else None,
    )




def cached_observations(store, *, run=None, connection=None):
    rows = store.read(run, connection=connection, kinds=("quota_observation",), newest_first=True)
    if run and len({row["connection"] for row in rows}) > 1:
        raise ValueError("複数接続の観測がある場合は --connection を指定してください")
    reports = {}
    labels = {label: provider for provider, label in PROVIDER_LABELS.items()}
    for row in rows:
        for report in row["metrics"]["reports"]:
            if report["provider"] in labels:
                reports.setdefault(labels[report["provider"]], report)
    return reports


def recommend_providers(task, observations, *, now, policy=Policy(), history=None, analysis_available=False,
                        main_provider=DEFAULT_MAIN_PROVIDER, disabled_delegates=frozenset()):
    """Route from explicit or cached observations, without fetching quota or executing work."""
    validate_main_provider(main_provider)
    reports, evidence, exclusions = {}, {}, {}
    main_quota = None
    candidates = []
    for provider in PROVIDER_LABELS:
        observation = observations.get(provider)
        if provider == "opencode" and observation is None and provider != main_provider and provider not in disabled_delegates:
            continue
        report = quota_from_observation(observation) if observation is not None else None
        if report is not None and (report.failure == Failure.AUTH or observation.get("authenticated") is False):
            report = replace(report, failure=Failure.AUTH)
        reports[provider] = report
        if provider == main_provider:
            main_quota = report
        state, remaining = quota_state(report, now, policy)
        details = observation or {}
        billing = BillingState(details.get("billing_state", BillingState.UNVERIFIED))
        failure = details.get("eligibility_failure")
        if failure is not None:
            failure = Failure(failure)
        evidence[provider] = {
            "state": state, "billing_state": billing, "eligibility_failure": failure,
            "observed_at": report.observed_at.isoformat() if report else None,
            "windows": [{
                "label": bucket.label,
                "remaining_fraction": str(bucket.remaining_fraction) if bucket.remaining_fraction is not None else None,
                "resets_at": bucket.resets_at.isoformat() if bucket.resets_at else None,
            } for bucket in report.buckets] if report else [],
            "reset_in": details.get("reset_in"),
            "remaining_aic": details.get("remaining_aic") if provider == "copilot" else None,
            **({"execution_tool": "opencode", "provider_model": "opencode/deepseek-v4.1-flash-free",
                "quota_remaining": None, "quota_reset_at": None} if provider == "opencode" else {}),
            **({"cli_version": details.get("cli_version")} if provider == "opencode" else {}),
        }
        if provider == DEFAULT_MAIN_PROVIDER:
            if provider != main_provider:
                exclusions[provider] = ("Codexへの委託アダプターはありません。",)
            continue
        reasons = []
        confirmed = (BillingState.USER_CONFIRMED,) if provider == "copilot" else (
            BillingState.USER_CONFIRMED, BillingState.AUTOMATIC,
        )
        if billing not in confirmed:
            reasons.append(f"課金防止: {billing}")
        # A confirmed zero balance is valid main quota evidence, though it cannot
        # make that same provider an eligible delegate.
        exhausted_main = provider == main_provider and remaining == 0 and failure == Failure.LIMIT
        if failure is not None and not exhausted_main:
            reasons.append(f"実行条件: {failure}")
        if provider == "copilot":
            amount = details.get("remaining_aic")
            balance = Decimal(amount) if type(amount) in (str, int, Decimal) else None
            if balance is None or not balance.is_finite() or (balance <= 0 and not (exhausted_main and balance == 0)):
                reasons.append("正の月間 AIC 残量が未確認")
            if "eligibility_failure" not in details or details.get("authenticated") is False:
                reasons.append("アカウント照合を含む Copilot の実行条件が未確認")
        if provider == main_provider:
            exclusions[provider] = ("メインAI自身には委託できません。",)
            if report and report.provider != PROVIDER_LABELS[provider]:
                reasons.append("利用枠のProviderが一致していません。")
            if provider == "opencode":
                reasons.append("OpenCodeの有効な残量観測は未対応です。")
            if reasons:
                evidence[provider]["main_ineligibility"] = tuple(reasons)
                main_quota = None
            continue
        if provider in disabled_delegates:
            exclusions[provider] = ("プロジェクト設定で委託が無効です。",)
            continue
        if task.analysis_only and not analysis_available:
            exclusions[provider] = ("この実行入口では解析委託が有効になっていません。",)
            continue
        if state != "利用可能":
            reasons.insert(0, "認証異常" if report and report.failure == Failure.AUTH else f"利用枠: {state}")
        if reasons:
            exclusions[provider] = tuple(reasons)
        else:
            candidates.append(provider)

    # Preserve the existing delegate as the tie-breaker, without ranking quota or history.
    candidate = next(iter(candidates), None)
    result = recommend(task, main=main_quota, delegate=reports.get(candidate), now=now,
                       policy=policy, analysis_available=analysis_available)
    provider = (main_provider if result.route == Route.DIRECT else candidate
                if result.route in (Route.HANDOFF, Route.DELEGATE) else None)
    uncertainty = list(result.missing)
    if task.difficulty is None and result.route in (Route.HANDOFF, Route.DELEGATE):
        uncertainty.append("作業難易度は未確認です。")
    if len(candidates) > 1 and provider == candidate:
        uncertainty.append("複数の委託先が利用可能です。既存の既定順を使い、性能差は推定しません。")
    if provider and any(window["resets_at"] is None for window in evidence[provider]["windows"]):
        uncertainty.append("推薦先の一部の利用枠で正確なリセット時刻が未取得です。")
    uncertainty.append("履歴は観測実績です。性能差や節約効果の推定には使用しません。")
    reasons = result.reasons
    if provider is not None and provider == candidate:
        reasons += (f"{PROVIDER_LABELS[provider]} の利用枠と課金防止条件を確認しました。",)
    if result.route == Route.HOLD:
        reasons += evidence[main_provider].get("main_ineligibility", ())
    return replace(result, provider=provider, main_provider=main_provider, reasons=reasons, exclusions=exclusions,
                   uncertainty=tuple(uncertainty), references={
                       **result.references, "providers": evidence, "history": history or {},
                   })


def history_reference(rows):
    return [{
        "work_id": row["work_id"],
        "observed_at": row["observed_at"],
        "execution_succeeded": execution_succeeded(row),
        "elapsed": asdict(elapsed_reading(row["metrics"])),
        "rating": row["quality"].rating if row["quality"] else None,
        "rework_count": row["quality"].rework_count if row["quality"] else None,
    } for row in rows]
