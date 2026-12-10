"""Prepare an explicit, evidence-linked handoff using caller-supplied extraction."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from .delegation import Status


@dataclass(frozen=True)
class Finding:
    name: str
    value: str = field(repr=False)
    evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    evidence_id: str
    text: str = field(repr=False)


Extractor = Callable[[str, Mapping[str, str]], Iterable[Finding]]


@dataclass(frozen=True)
class Handoff:
    work_id: str
    status: Status
    findings: tuple[Finding, ...]
    sources: tuple[Source, ...]
    missing_fields: tuple[str, ...]
    missing_evidence: tuple[str, ...]
    conflicting_fields: tuple[str, ...]
    conflicting_evidence: tuple[str, ...]
    unavailable_sections: tuple[str, ...]
    needs_review: tuple[str, ...]


def prepare_handoff(
    work_id: str, status: Status | str, report: str,
    extract: Extractor, sources: Iterable[Source], *,
    required: Iterable[str] = (), details: Mapping[str, str] | None = None,
    unavailable_sections: tuple[str, ...] = (),
) -> Handoff:
    """Normalize findings and preserve exact excerpts without affirming their meaning."""
    status = Status(status)
    grouped: dict[str, dict[str, dict[str, None]]] = {}
    if status != Status.FAILED:
        for item in extract(report, details if details is not None else {}):
            if item.name.strip() and item.value.strip():
                ids = grouped.setdefault(item.name, {}).setdefault(item.value, {})
                ids.update(dict.fromkeys(item.evidence_ids))

    conflicts = tuple(name for name, values in grouped.items() if len(values) > 1)
    findings = tuple(
        Finding(name, value, tuple(ids))
        for name, values in grouped.items() if len(values) == 1
        for value, ids in values.items()
    )
    cited = dict.fromkeys(
        key for values in grouped.values() for ids in values.values() for key in ids
    )
    index: dict[str, set[str]] = {}
    for source in sources:
        if source.evidence_id in cited and source.text.strip():
            index.setdefault(source.evidence_id, set()).add(source.text)

    return Handoff(
        work_id=work_id,
        status=status,
        findings=findings,
        sources=tuple(Source(key, next(iter(index[key])))
                      for key in cited if len(index.get(key, ())) == 1),
        missing_fields=tuple(name for name in dict.fromkeys(required) if name not in grouped),
        missing_evidence=tuple(key for key in cited if key not in index),
        conflicting_fields=conflicts,
        conflicting_evidence=tuple(key for key in cited if len(index.get(key, ())) > 1),
        unavailable_sections=unavailable_sections,
        # Matching IDs checks provenance, not whether the excerpt supports the finding.
        needs_review=tuple(grouped),
    )
