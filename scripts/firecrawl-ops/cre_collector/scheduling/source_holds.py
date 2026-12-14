"""Check source-local refusals before allowing healthy peers to continue."""

from collections.abc import Mapping
from pathlib import Path

import cre_checkpoint_refresh as refresh
from scheduling.source_dependencies import requires_scraping_stack, stack_receipt

REFUSAL_ERRORS = {
    refresh.DAUM_ALL_HELD_SETTLED_EXIT: "DAUM serial hold or settlement evidence invalid",
    refresh.PYRAMID_GUARD_SETTLED_EXIT: "source guard rollback or settlement evidence invalid",
    refresh.STACK_UNAVAILABLE_SETTLED_EXIT: "scraping stack refusal or settlement evidence invalid",
}


def _unavailable(preflight: Mapping, sources: list[str]) -> bool:
    rc = preflight.get("healthcheck_rc")
    return (
        type(rc) is int
        and rc == 1
        and preflight.get("scraping_stack") == stack_receipt(sources, rc)
    )


def settled_dependency_hold(child: Mapping, source: str) -> bool:
    """Never reclassify general infrastructure failures or uncertain writes."""
    try:
        scope = child["config"]["sources"]
        row = child["sources"][source]
        pipeline = child["pipeline"]
        return (
            isinstance(scope, list)
            and source in scope
            and requires_scraping_stack(source)
            and _unavailable(child["preflight"], scope)
            and row.get("state") == "collect_infrastructure_failed"
            and row["collection_preflight"].get("dependency") == "scraping_stack"
            and row["collection_preflight"].get("ok") is False
            and row.get("attempts") == []
            and row.get("ingest") is None
            and row.get("artifact") is None
            and pipeline["source_results"][source].get("state") == "failed"
            and pipeline.get("status") != "reconciliation_required"
            and not pipeline.get("commit_outcome_unknown")
            and not pipeline.get("cursor_recovery_outcome_unknown")
        )
    except (KeyError, TypeError, AttributeError):
        return False


def _before_collection(child: Mapping, source: str, preflight: Mapping) -> bool:
    """Only a fresh singleton that stopped before validation can use this exit."""
    return (
        requires_scraping_stack(source)
        and child.get("error") == "Firecrawl unavailable before collection"
        and _unavailable(preflight, [source])
        and "validation_rc" not in preflight
        and child.get("sources")
        == {
            source: {
                "state": "pending",
                "attempts": [],
                "artifact": None,
                "gate": None,
                "dry_run": None,
                "ingest": None,
                "readback": None,
            }
        }
        and all(
            child.get(k) is None
            for k in ("resource_stop", "pipeline", "aggregate_gate", "validation")
        )
    )


def verified_serial_refusal(
    rc: int,
    source: str,
    run_dir: Path,
    child: Mapping,
    target: Mapping | None,
    *,
    fresh: bool,
) -> bool:
    """Requires a settled process group and an identity-checked child manifest."""
    preflight = child.get("preflight")
    if (
        child.get("status") != "failed"
        or not isinstance(preflight, Mapping)
        or not target
        or preflight.get("database_target") != target
    ):
        return False
    if rc == refresh.STACK_UNAVAILABLE_SETTLED_EXIT:
        return fresh and _before_collection(child, source, preflight)
    if rc == refresh.DAUM_ALL_HELD_SETTLED_EXIT:
        from daum.serial_hold import verified

        return source == "daum-commercial" and verified(run_dir, child)
    if rc != refresh.PYRAMID_GUARD_SETTLED_EXIT or child.get("serial_guard_holds") != [
        source
    ]:
        return False
    from cre_pyramid_rollback_result import verified_rollback
    from recovery.atomic_ingest_rollback import verified_rollback as verify_atomic

    return (
        source in {"pyramid-brokerage", "transwestern", "jll"}
        and verified_rollback(run_dir, child, source)
    ) or verify_atomic(run_dir, child, source)
