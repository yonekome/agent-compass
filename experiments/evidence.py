"""Resolve cited IDs against a synthetic experiment packet without inference."""

import re

# ASCII boundaries allow Japanese punctuation or prose next to an ID.
_ID = r"[A-Z]+[0-9]+"
_CITATION = re.compile(rf"(?<![A-Za-z0-9_]){_ID}(?![A-Za-z0-9_])")
_RANGE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Z]+)([0-9]+)\s*[-–—〜～~]\s*"
    r"(?:\1)?([0-9]+)(?![A-Za-z0-9_])"
)
_LINE_ID = re.compile(rf"^({_ID})(?=\s)")


def cited_excerpts(packet: str, report: str) -> tuple[str, tuple[str, ...]]:
    """Return exact source lines in packet order and unresolved citations."""
    index = {}
    for line in packet.splitlines():
        match = _LINE_ID.match(line)
        if match:
            key = match[1]
            if key in index:
                raise ValueError(f"duplicate source ID: {key}")
            index[key] = line

    # B42 is a boot identifier in this fixture, not a line reference. A
    # recognized line-ID prefix can still identify a citation that is missing.
    prefixes = {key.rstrip("0123456789") for key in index}
    cited = {m[0] for m in _CITATION.finditer(report)
             if m[0].rstrip("0123456789") in prefixes}
    for match in _RANGE.finditer(report):
        prefix, first, last = match.groups()
        if prefix not in prefixes:
            continue
        lower, upper = int(first), int(last)
        if lower > upper:
            continue
        # Expand only entries in the packet; never allocate a numeric range.
        cited.update(key for key in index if key.rstrip("0123456789") == prefix
                     and lower <= int(key[len(prefix):]) <= upper)
    return "\n".join(line for key, line in index.items() if key in cited), tuple(sorted(cited - index.keys()))
