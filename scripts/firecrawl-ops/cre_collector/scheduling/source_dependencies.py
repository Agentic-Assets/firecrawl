"""Conservative scraping-stack admission for the existing source runner.

Only adapters whose inventory AND detail paths use direct HTTP are admitted.
Buildout fallback, JLL mixed paths and unreviewed sources still require the stack.
This controls collection readiness only, never source coverage or write admission.
"""

from collections.abc import Mapping, Sequence

# Verified against sources/{essex-realty,foundry-commercial,matthews,
# matthews-transport,cbre-dealflow}.ts. Deal Flow's harvestDetail is pure parsing.
DIRECT_HTTP_SOURCES = frozenset(
    {
        "essex-realty",
        "foundry-commercial",
        "matthews",
        "cbre-dealflow",
    }
)
DEPENDENCY_POLICY = "direct-http-v1"


def requires_scraping_stack(source: str) -> bool:
    return source not in DIRECT_HTTP_SOURCES


def scope_requires_scraping_stack(sources: Sequence[str]) -> bool:
    return not sources or any(requires_scraping_stack(source) for source in sources)


def stack_receipt(sources: Sequence[str], rc: int | None) -> dict:
    """One wire format for preflight, certification and source hold verification."""
    return {
        "policy": DEPENDENCY_POLICY,
        "status": {None: "not_required", 0: "ready"}.get(rc, "unavailable"),
        "required_sources": [key for key in sources if requires_scraping_stack(key)],
    }


def scraping_stack_evidence_valid(preflight: Mapping, sources: Sequence[str]) -> bool:
    """Accept legacy success or a scoped, successful new receipt."""
    rc = preflight.get("healthcheck_rc")
    if type(rc) is int and rc == 0:
        if "scraping_stack" not in preflight:
            return True
    elif (
        "healthcheck_rc" not in preflight
        or rc is not None
        or scope_requires_scraping_stack(sources)
    ):
        return False
    return preflight.get("scraping_stack") == stack_receipt(sources, rc)
