"""Shape a synthetic collector artifact as a full-scope ``collect.ts`` snapshot.

Legacy ``cre_ingest.py --mark-missing`` reconciles a brokerage only when every
source key passes ``strict_full_source_scope()``: mode ``full``, transactions
``["sale", "lease"]``, no per-source cap, an explicit ``truncated`` flag and
per-pass count parity. Fixtures that test the other eligibility guards (errors,
truncation, the floor, folded coverage) use this helper so strict scope does
not refuse them for an unrelated artifact shape. An errored or truncated pass
is still refused by strict scope as well; test_ingest_mark_missing_scope.py
stubs strict scope to test the errors guard alone. Entries keep their own error,
truncation and counts; a sale entry with no lease entry gains an empty lease
pass, as ``--transaction=both`` writes for a source with no lease listings.
"""

from __future__ import annotations

import copy


def as_full_scope(artifact: dict) -> dict:
    out = copy.deepcopy(artifact)
    out["runMeta"] = {
        **(out.get("runMeta") or {}),
        "mode": "full",
        "transactions": ["sale", "lease"],
        "maxItemsPerSource": None,
    }
    entries = []
    for entry in out.get("sources") or []:
        entries.append({"supported": True, "truncated": False, **entry})
    passes = {(e.get("sourceKey"), e.get("transaction")) for e in entries}
    for entry in list(entries):
        key = entry.get("sourceKey")
        if entry.get("transaction") == "sale" and (key, "lease") not in passes:
            entries.append(
                {
                    "sourceKey": key,
                    "transaction": "lease",
                    "supported": True,
                    "truncated": False,
                    "listingsCollected": 0,
                }
            )
            passes.add((key, "lease"))
    out["sources"] = entries
    out["totalListings"] = len(out.get("listings") or [])
    return out
