"""
Shadow-verification bookkeeping for the REST -> direct-Postgres migration.

When settings.PG_SHADOW_VERIFY is on, migrated call sites compute both the
REST result and the asyncpg result, then call `compare` here. This never
affects which result is actually used (the REST result always wins while
USE_DIRECT_PG is False) — it only logs mismatches and keeps a running
match/mismatch count per call site so a clean verification window can be
confirmed before flipping USE_DIRECT_PG on.
"""
from collections import defaultdict

_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"match": 0, "mismatch": 0})


def compare(site: str, rest_result, pg_result) -> bool:
    """Order-insensitive deep comparison for the list-of-dict / dict shapes
    every migrated query returns. Returns True on match."""
    matched = _normalize(rest_result) == _normalize(pg_result)
    _counts[site]["match" if matched else "mismatch"] += 1
    if not matched:
        print(
            f"[PGVerify] MISMATCH at {site}\n"
            f"  REST: {rest_result!r}\n"
            f"  PG:   {pg_result!r}"
        )
    return matched


def _normalize(value):
    if isinstance(value, list):
        try:
            return sorted((_normalize(v) for v in value), key=repr)
        except TypeError:
            return [_normalize(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in sorted(value.items())}
    return value


def summary() -> str:
    lines = ["[PGVerify] Summary:"]
    for site, c in sorted(_counts.items()):
        total = c["match"] + c["mismatch"]
        lines.append(f"  {site}: {c['match']}/{total} matched, {c['mismatch']} mismatched")
    return "\n".join(lines)
