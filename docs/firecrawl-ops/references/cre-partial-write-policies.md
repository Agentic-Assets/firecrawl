[AGENTIC-7008](https://linear.app/agenticassets/issue/AGENTIC-7008)

# CRE partial write policies

The [ordinary ingest entrypoint](../../../scripts/firecrawl-ops/cre_collector/cre_ingest.py)
routes source-qualified partial artifacts to their existing guarded writers. Read the
admission and transaction together before changing how a source handles an offer.

| Path | Qualified insert and existing-row update | Children and holds |
| --- | --- | --- |
| Ordinary | Upsert by brokerage and external ID. Refresh admitted observed values, preserve many missing fields, and record supported value history. Source gates control inventory and lifecycle authority. | Refresh admitted collections, with explicit retention and additive child paths for sparse or partial evidence. Retirement requires separate complete-coverage checks. |
| [Matthews](../../../scripts/firecrawl-ops/cre_collector/matthews_partial/fill.py) | Fill explicitly allowed gaps on an exact active parent with current URL and index ownership. | Preserve all children. Hold missing or conflicting parents and individually rejected record writes. |
| [Foundry](../../../scripts/firecrawl-ops/cre_collector/foundry/sql.py) | Fill allowed gaps and append the current observation on a corroborated active parent. Require the official path, WordPress post ID, matching stored identity fields and transaction type. With `--admit-foundry-first-seen` (off by default), also insert a first sighting whose sale and lease views agree and whose title and location are present. | Preserve children and append new documents and images. Hold inactive parents, competing owners, historical conflicts and weak corroboration. Hold every first sighting while the flag is off; with it on, hold one that shares an address with a Foundry row that has no WordPress post ID (`possible_duplicate`), including one stored without a city or state. |
| [CBRE Deal Flow](../../../scripts/firecrawl-ops/cre_collector/source_fields/cbre_dealflow_shortfall_sql.py) | Insert a uniquely qualified canonical offer with available card and detail evidence, or fill permitted fields and retain raw observations on an exact existing offer. | Preserve children. Hold failed details and ambiguous native PV, URL or index ownership. Keep provisional cards in their separate inventory path. |
| [Avison](../../../scripts/firecrawl-ops/cre_collector/avison/sql.py) | Insert a qualified new identity or fill permitted fields on an exact active parent. Append source observations and keep corroboration requirements for location fills. | Append independently keyed children while preserving prior rows. Hold uncertain feed evidence, colliding aliases and incompatible historical ownership. |
| [NAI](../../../scripts/firecrawl-ops/cre_collector/nai_partial/partial.py) | Insert a qualified Infabode post with no canonical URL or lifecycle status, or fill eligible title and coordinate gaps and append post evidence. | Preserve children and verify the bound ID, URL alias, and preimage partition after locking. |
| [Franklin](../../../scripts/firecrawl-ops/cre_collector/cre_franklin_site_sql.py) | Insert a qualified site-only observation in its own namespace, or fill eligible title, status and location gaps and append the observation. | Preserve children. Hold conflicting owners and refuse a transaction if its locked hold membership differs. |
| [Lyon](../../../scripts/firecrawl-ops/cre_collector/cre_lyon_partial.py) | Insert a qualified search observation with no canonical URL, status or transaction type, or fill eligible title and location gaps and append search evidence. | Preserve children and verify the bound ID, URL, native identity and preimage partition after locking. |
| [Colliers SalesTracker](../../../scripts/firecrawl-ops/cre_collector/cre_colliers_partial.py) | Insert a qualified detail observation, or fill permitted facts and append raw detail history. Inserted status depends on the caller's activation setting. | Preserve children and source index. Hold identity conflicts and malformed prior evidence, and verify the locked partition. |

Foundry and Avison share [batch ownership and digest SQL](../../../scripts/firecrawl-ops/cre_collector/source_fields/partial_identity_sql.py).
After the existing advisory lock and the ordered source-index and parent locks,
it prepares comparable keys within the staged brokerage, joins keys of the
same type and deduplicates owner and offer pairs. Inactive and unidentified
owners can still conflict with an offer. Foundry supplies a WordPress key and
the official URL. Avison supplies its source-qualified URL aliases. A shared
address can corroborate other evidence only under a source's own policy.

Each writer retains its receipt schema, hold rules and independent verification.
Partial writes authorize no disappearance or missing-listing updates. A settled
source-local rollback can leave committed peer results valid. An unresolved
write requires the checkpoint runner's existing reconciliation path.
