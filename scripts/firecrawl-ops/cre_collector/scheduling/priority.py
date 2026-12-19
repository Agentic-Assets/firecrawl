"""Fair ordering for a fresh scheduled generation after a settled deadline."""

from collections.abc import Mapping, Sequence
from statistics import median


def after_deadline(sources: Sequence[str], parent: Mapping, child: Mapping) -> list[str]:
    """Put unstarted and interrupted work first, retaining every configured source.

    Verified outcomes inform order only; the new generation must still run its
    own source gates and readbacks. Local failures remain eligible every cycle.
    """
    selected = list(sources)
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("source scope must be nonempty and unique")
    records = parent["sources"]
    child_records = child["sources"]
    if set(records) != set(child_records) or not set(selected) <= set(records):
        raise ValueError("source scope differs")

    def rank(source):
        state = records[source]["state"]
        attempts = child_records[source].get("attempts")
        if not isinstance(attempts, list):
            raise TypeError("source attempts missing")
        if state == "interrupted":
            return 0 if not attempts else 1
        if state == "failed_source":
            return 2
        if state == "qualified_partial_subset":
            return 3
        if state == "complete":
            return 4
        raise ValueError("source outcome is not terminal")

    return sorted(selected, key=rank)


def mixed_order(sources: Sequence[str], history: Sequence[Mapping[str, float]]) -> list[str]:
    """Move one long job forward, then serve short jobs. Unknown slots stay fixed."""
    samples = {s: [run[s] for run in history if s in run] for s in sources}
    estimates = {s: median(times) for s, times in samples.items() if times}
    if len(estimates) < 2:
        return list(sources)
    longest = max(estimates, key=estimates.get)
    remaining = sorted((s for s in estimates if s != longest), key=estimates.get)
    ranked = iter([longest, *remaining])
    return [next(ranked) if s in estimates else s for s in sources]


def collection_times(child: Mapping, exclusive: set[str]) -> dict[str, float]:
    """Only use finished, single-attempt collection on a fully verified feed."""
    from cre_performance_compare import source_stage_timing

    pipeline = child["pipeline"]
    durations = {}
    for source, row in child["sources"].items():
        result = pipeline["source_results"].get(source, {})
        if (source in exclusive or result.get("state") != "verified" or result.get("partial")
                or row.get("state") != "ingested" or len(row.get("attempts", [])) != 1):
            continue
        timing = source_stage_timing(pipeline["source_timings"].get(source))
        elapsed = timing["collection_wall_seconds"]
        if (elapsed and timing["source_elapsed_seconds"] is not None
                and elapsed <= timing["source_elapsed_seconds"]):
            durations[source] = elapsed
    return durations
