"""Summarize persisted execution metrics for the human-readable CLI."""

from statistics import mean

from .measurement import Evidence, Reading, UNAVAILABLE, measured

EVIDENCE_LABELS = {Evidence.MEASURED: "実測", Evidence.ESTIMATED: "推定"}


def execution_succeeded(row):
    metrics = row["metrics"]
    if row["kind"] in ("native_direct", "analysis"):
        if "failure" in metrics:
            return metrics["failure"] is None
    elif "delegate_result" in metrics:
        # Status describes the report. A reply can itself report failure or
        # request escalation, even when the provider returned it successfully.
        return metrics["delegate_result"] is not None
    return None


def elapsed_reading(metrics):
    value = metrics.get("elapsed_seconds")
    evidence = metrics.get("elapsed_evidence", Evidence.MEASURED)
    if (type(value) in (int, float) and 0 <= value < float("inf")
            and isinstance(evidence, str) and evidence in EVIDENCE_LABELS):
        return Reading(value, evidence)
    return UNAVAILABLE


def print_delegations(rows):
    print("委託実績")
    quality_available = rows is not None
    if rows is None:
        print("  委託回数 未取得")
        rows = []
    else:
        print(f"  委託回数 {len(rows)}件（実測）")

    outcomes = [execution_succeeded(row) for row in rows]
    known = sum(outcome is not None for outcome in outcomes)
    succeeded = outcomes.count(True)
    success = f"{succeeded / known:.1%}（実測）" if known else "未取得"
    print(f"  実行成功率 {success}")
    if known:
        print(f"    成功 {succeeded} / 判定可能 {known}件")
    if len(rows) > known:
        print(f"    判定未取得 {len(rows) - known}件")

    durations = [reading for row in rows
                 if (reading := elapsed_reading(row["metrics"])).value is not None]
    average = UNAVAILABLE
    if durations:
        value = mean(item.value for item in durations)
        if any(item.evidence == Evidence.ESTIMATED for item in durations):
            average = Reading(value, Evidence.ESTIMATED)
        else:
            average = measured(value)
    elapsed = "未取得"
    if average.value is not None:
        elapsed = f"{average.value:.2f}秒（{EVIDENCE_LABELS[average.evidence]}）"
    print(f"  平均実行時間 {elapsed}")
    if durations:
        print(f"    集計対象 {len(durations)} / {len(rows)}件")
    print_quality_summary(rows, quality_available)
    print("  利用枠の節約効果 未評価")


def print_quality_summary(rows, available):
    ratings = [assessment.rating for row in rows if (assessment := row.get("quality")) is not None
               and assessment.rating != "unrated"]
    evaluated = len(ratings)
    print("  成果物の品質" if evaluated else "  成果物の品質 未評価")
    evaluated_count = f"{evaluated}件" if available else "未取得"
    unrated_count = f"{len(rows) - evaluated}件" if available else "未取得"
    print(f"    評価件数 {evaluated_count}")
    print(f"    未評価件数 {unrated_count}")
    for label, count in (("成果物採用率", evaluated - ratings.count("rejected")),
                         ("修正不要率", ratings.count("no_changes"))):
        rate = f"{count / evaluated:.1%}（{count} / 評価済み {evaluated}件）" if evaluated else "未評価"
        print(f"    {label} {rate}")


def observations_from_reports(reports):
    from .providers import PROVIDER_LABELS

    keys = {label: key for key, label in PROVIDER_LABELS.items()}
    return {keys[report.provider]: {
        "provider": report.provider, "observed_at": report.observed_at.isoformat(),
        "failure": report.failure, "authenticated": getattr(report, "authenticated", None),
        "buckets": [{"label": bucket.label, "remaining_fraction": str(bucket.remaining_fraction)
                     if bucket.remaining_fraction is not None else None,
                     "resets_at": bucket.resets_at.isoformat() if bucket.resets_at else None}
                    for bucket in report.buckets],
    } for report in reports}


def read_status_data(store, *, run=None, connection=None, provider=None, limit=None, cached=True):
    from .router import cached_observations
    from .telemetry import WORK_KINDS

    rows = store.read(run, connection=connection, kinds=WORK_KINDS, newest_first=True,
                      limit=limit, include_quality=True, provider=provider)
    observations = cached_observations(store, run=run, connection=connection) if cached else {}
    return observations, rows


def quota_overview(observations, settings, now):
    """Build a summary from normalized observations without fetching quota."""
    from .failures import FAILURE_LABELS
    from .providers import PROVIDER_LABELS
    from .router import Policy, quota_from_observation, quota_state

    rows = []
    for key, label in PROVIDER_LABELS.items():
        obs = observations.get(key)
        failure = obs.get("failure") if obs else None
        if failure == "auth" or (obs and obs.get("authenticated") is False):
            state = "認証エラー"
        elif failure == "limit":
            state = "利用上限"
        elif not obs or failure == "unavailable":
            state = "未取得"
        elif failure:
            state = "利用不可"
        else:
            state, remaining = quota_state(quota_from_observation(obs), now, Policy())
            if state == "枯渇":
                state = "利用上限"
            elif remaining is None and state not in ("鮮度を確認できない", "リセット後の再観測が必要"):
                state = f"未取得（{state}）"
        rows.append({
            "provider": key, "label": label, "state": state, "failure": failure,
            "reason": FAILURE_LABELS.get(failure), "observed_at": obs.get("observed_at") if obs else None,
            "buckets": obs.get("buckets", []) if obs else [],
            "delegation_disabled": key in settings.disabled_delegates,
        })
    return rows


def recent_delegations(rows, limit=3):
    from .failures import FAILURE_LABELS

    recent = []
    for row in sorted(rows or (), key=lambda item: item.get("observed_at", ""), reverse=True)[:limit]:
        metrics = row["metrics"]
        success = execution_succeeded(row)
        failure = metrics.get("failure")
        recent.append({"work_id": row["work_id"], "observed_at": row["observed_at"],
                       "provider": metrics.get("provider", "antigravity"), "succeeded": success,
                       "failure": failure, "reason": FAILURE_LABELS.get(failure),
                       "elapsed_seconds": elapsed_reading(metrics).value})
    return recent
