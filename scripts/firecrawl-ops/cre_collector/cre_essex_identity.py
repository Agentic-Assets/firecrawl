"""Exact Essex historical-identity predicate and read-only pre-seal probe."""

import hashlib
import json
import os
import re
from pathlib import Path

PRESEAL_IDENTITY_SCHEMA = "cre-essex-preseal-identity-v2"
PRESEAL_PARTNER_SCHEMA = "cre-essex-preseal-identity-v3"
PEER_PARTITION_SCHEMA = "cre-essex-peer-partition-v1"


def incoming_claims_sql():
    return """SELECT s.brokerage_id, s.external_id, s.source_url,
           s.title, s.address, s.city, s.state, s.transaction_type, s.description,
           ARRAY(SELECT DISTINCT CASE
                   WHEN jsonb_typeof(n.value) = 'object'
                    AND n.value->>'type' = 'wordpress_properties_post'
                    AND n.value->>'canonicalUrl' = s.source_url
                    AND n.value - ARRAY['type','id','canonicalUrl']::text[] = '{}'::jsonb
                   THEN n.value->>'id'
                   ELSE '__invalid_wordpress_page_claim__' END
                 FROM jsonb_path_query(s.raw_data, '$.**.essexWordpressPage') n(value)) AS native_ids
    FROM _src s
    WHERE jsonb_path_exists(s.raw_data, '$.**.sourceKey ? (@ == "essex-realty")')"""


def invalid_incoming_sql():
    return """SELECT s.brokerage_id FROM _essex_identity_claims s
    WHERE s.source_url IS NULL OR s.external_id IS NULL
       OR s.source_url !~ '^https://essexrealtygroup[.]com/properties/[^/?#]+/$'
       OR s.external_id IS DISTINCT FROM substr(
           s.source_url, length('https://essexrealtygroup.com/') + 1,
           length(s.source_url) - length('https://essexrealtygroup.com/') - 1)
       OR cardinality(s.native_ids) <> 1
       OR CASE WHEN s.native_ids[1] ~ '^[1-9][0-9]{0,15}$'
               THEN s.native_ids[1]::numeric > 9007199254740991
               ELSE true END"""


def historical_claims_sql():
    return """SELECT t.id, t.brokerage_id, t.external_id, t.source_url,
           t.status, t.deleted_at, t.title, t.address, t.city, t.state, t.transaction_type, t.description,
           (SELECT count(*) = 1 AND bool_and(
                     (i.source_key = 'essex-realty' AND i.url = t.source_url
                      AND i.observation_present IS TRUE AND i.soft_deleted IS FALSE) IS TRUE)
                   FROM credeals.cre_source_index i
                   WHERE i.brokerage_id = t.brokerage_id AND i.external_id = t.external_id) AS source_present,
           ARRAY(SELECT DISTINCT CASE
                   WHEN jsonb_typeof(n.value) = 'object'
                    AND n.value->>'type' = 'wordpress_properties_post'
                    AND n.value->>'canonicalUrl' = t.source_url
                    AND n.value - ARRAY['type','id','canonicalUrl']::text[] = '{}'::jsonb
                   THEN n.value->>'id'
                   ELSE '__invalid_wordpress_page_claim__' END
                 FROM jsonb_path_query(t.raw_data, '$.**.essexWordpressPage') n(value)
                 WHERE n.value <> 'null'::jsonb) AS native_ids
    FROM credeals.cre_listings t
    WHERE EXISTS (
      SELECT 1 FROM _essex_identity_claims s WHERE s.brokerage_id = t.brokerage_id
    )"""


def historical_conflicts_sql(*, include_partner_rows=False):
    partner = ", t.id AS historical_id" if include_partner_rows else ""
    return "SELECT s.brokerage_id, s.external_id" + partner + """
    FROM _essex_identity_claims s
    JOIN _essex_historical_identity_claims t ON t.brokerage_id = s.brokerage_id
    WHERE (t.source_url = s.source_url AND t.external_id IS DISTINCT FROM s.external_id)
       OR (t.external_id = s.external_id AND t.source_url IS DISTINCT FROM s.source_url)
       OR (s.native_ids[1] = ANY(t.native_ids)
           AND (t.source_url IS DISTINCT FROM s.source_url OR t.external_id IS DISTINCT FROM s.external_id))
       OR ((t.source_url = s.source_url OR t.external_id = s.external_id)
           AND cardinality(t.native_ids) > 0
           AND (cardinality(t.native_ids) <> 1
                OR CASE WHEN t.native_ids[1] ~ '^[1-9][0-9]{0,15}$'
                        THEN t.native_ids[1]::numeric > 9007199254740991
                        ELSE true END
                OR (t.native_ids[1] IS DISTINCT FROM s.native_ids[1] AND NOT (
                     t.status = 'active' AND t.deleted_at IS NULL AND t.source_present
                     AND s.title IS NOT NULL AND btrim(s.title) <> '' AND s.title = t.title
                     AND s.address IS NOT NULL AND btrim(s.address) <> '' AND s.address = t.address
                     AND s.city IS NOT NULL AND btrim(s.city) <> '' AND s.city = t.city
                     AND s.state IS NOT NULL AND btrim(s.state) <> '' AND s.state = t.state
                     AND s.transaction_type IS NOT NULL AND btrim(s.transaction_type) <> ''
                     AND s.transaction_type = t.transaction_type
                     AND s.description IS NOT NULL AND btrim(s.description) <> '' AND s.description = t.description
                   ) IS TRUE)))"""


def partner_witnesses_sql():
    """Bind each staged hold to its exact historic parent and stored footprint."""
    children = "\n".join(
        f"'{name}', (SELECT COALESCE(jsonb_agg(to_jsonb(c) ORDER BY to_jsonb(c)), '[]'::jsonb) "
        f"FROM credeals.cre_listing_{name} c WHERE c.listing_id=t.id),"
        for name in ("contacts", "documents", "images", "links", "media")
    )
    return f"""SELECT e.external_id AS incoming_external_id, t.id AS historical_id,
       t.external_id AS historical_external_id, t.source_url AS historical_url,
       encode(sha256(convert_to(jsonb_build_object(
         'listing', to_jsonb(t),
         {children}
         'source_index', (SELECT COALESCE(jsonb_agg(to_jsonb(i) ORDER BY to_jsonb(i)), '[]'::jsonb)
             FROM credeals.cre_source_index i
             WHERE i.brokerage_id=t.brokerage_id AND i.external_id=t.external_id)
       )::text, 'UTF8')), 'hex') AS footprint_sha256
    FROM _essex_conflicts e JOIN credeals.cre_listings t ON t.id=e.historical_id"""


def partner_witnesses_json_sql():
    return """COALESCE((SELECT jsonb_agg(to_jsonb(w) ORDER BY w.incoming_external_id COLLATE "C", w.historical_id)
                      FROM _essex_partner_witnesses w), '[]'::jsonb)"""


def validate_partner_witnesses(witnesses, held, conflicts):
    """Check exact pair cardinality and refuse weaker or reshuffled evidence."""
    fields = {"incoming_external_id", "historical_id", "historical_external_id", "historical_url", "footprint_sha256"}
    if not isinstance(witnesses, list) or len(witnesses) != conflicts:
        raise ValueError("Essex historical partner count differs")
    ordering = []
    for value in witnesses:
        if (not isinstance(value, dict) or set(value) != fields
                or not isinstance(value["historical_external_id"], str) or not value["historical_external_id"]
                or not isinstance(value["historical_url"], str) or not value["historical_url"]
                or not isinstance(value["historical_id"], str)
                or re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value["historical_id"]) is None
                or not isinstance(value["footprint_sha256"], str)
                or re.fullmatch(r"[a-f0-9]{64}", value["footprint_sha256"]) is None
                or not isinstance(value["incoming_external_id"], str) or value["incoming_external_id"] not in held):
            raise ValueError("Essex historical partner witness malformed")
        ordering.append((value["incoming_external_id"], value["historical_id"]))
    if ordering != sorted(set(ordering)) or {pair[0] for pair in ordering} != set(held):
        raise ValueError("Essex historical partner membership differs")
    return witnesses


def partners_overlap_peers(staged, held, witnesses):
    """Any intersecting historic path or key invalidates the write partition."""
    excluded_ids = set(held) | {value["historical_external_id"] for value in witnesses}
    excluded_urls = {row["source_url"] for row in staged if row["external_id"] in held}
    excluded_urls.update(value["historical_url"] for value in witnesses)
    return any((row["external_id"] in excluded_ids or row["source_url"] in excluded_urls)
               for row in staged if row["external_id"] not in held)


def stage_essex_identity(artifact):
    """Project the same identity-bearing rows as maintained ingest staging."""
    from cre_ingest import to_row

    if not isinstance(artifact, dict) or not isinstance(artifact.get("listings"), list) or not artifact["listings"]:
        raise ValueError("Essex artifact listings missing")
    brokers = {i: row for i, row in enumerate(artifact.get("brokers") or [])}
    finished = (artifact.get("runMeta") or {}).get("finishedAt")
    if not isinstance(finished, str) or not finished:
        raise ValueError("Essex artifact finish time missing")
    result, keys = [], set()
    for listing in artifact["listings"]:
        if not isinstance(listing, dict) or listing.get("sourceKey") != "essex-realty":
            raise ValueError("Essex artifact source differs")
        row = to_row(listing, brokers, finished)
        if not isinstance(row, dict) or row.get("slug") != "essex-realty":
            raise ValueError("Essex staging row missing")
        key = (row.get("slug"), row.get("external_id"))
        if key in keys:
            raise ValueError("duplicate Essex staging identity")
        keys.add(key)
        result.append({name: row[name] for name in ("slug", "external_id", "source_url", "raw_data", "title", "address", "city", "state", "transaction_type", "description")})
    return result


def validate_held_external_ids(held, conflicts, staged):
    """The historic join can report several pairs for one staged member."""
    if (type(conflicts) is not int or conflicts < 0 or not isinstance(held, list)
            or len(held) > min(len(staged), conflicts)
            or any(not isinstance(key, str) or key not in staged for key in held)
            or held != sorted(set(held)) or bool(held) != bool(conflicts)):
        raise ValueError("Essex historical conflict membership differs")
    return held


def classify_probe_result(rows, staged, *, include_partner_rows=False):
    counts = {"brokerages", "staged", "joined", "claims", "invalid", "conflicts"}
    extra = {"partner_witnesses"} if include_partner_rows else set()
    if (not staged or not isinstance(rows, list) or len(rows) != 1
            or not isinstance(rows[0], dict) or set(rows[0]) != counts | {"held_external_ids"} | extra):
        raise ValueError("Essex probe result shape differs")
    values = {}
    for name in counts:
        raw = rows[0][name]
        if not isinstance(raw, str) or not raw.isdecimal():
            raise ValueError("Essex probe count malformed")
        values[name] = int(raw)
    if (values["brokerages"] != 1 or any(values[name] != len(staged) for name in ("staged", "joined", "claims"))
            or values["invalid"] != 0):
        raise ValueError("Essex probe scope differs")
    try:
        held = json.loads(rows[0]["held_external_ids"])
    except (TypeError, ValueError) as exc:
        raise ValueError("Essex probe membership is malformed") from exc
    conflicts = values["conflicts"]
    validate_held_external_ids(held, conflicts, staged)
    if include_partner_rows:
        witnesses = validate_partner_witnesses(json.loads(rows[0]["partner_witnesses"]), held, conflicts)
        return conflicts, held, witnesses
    return conflicts, held


def projection_digest(rows):
    raw = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def bind_preseal_report(rows, report_raw, binding, coverage_sha256, *, expected_partition=None):
    """Bind historical holds and a non-writable peer projection to the original cohort.

    The caller owns the raw artifact and coverage snapshots. Reproof uses those
    same snapshots and the saved partition. The transaction's separate checks
    for incoming conflicts, changed history and write eligibility still apply.
    """
    def unique_fields(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Essex pre-seal report has a duplicate field")
            result[key] = value
        return result

    result = json.loads(report_raw, object_pairs_hook=unique_fields)
    expected = {"schema", "source", "artifact_sha256", "generation_id", "producer_sha",
                "database_target_sha256", "staged_count", "staged_sha256", "conflicts",
                "verdict", "held_external_ids"}
    schema = result.get("schema") if isinstance(result, dict) else None
    if schema == PRESEAL_PARTNER_SCHEMA:
        expected.add("partner_witnesses")
    staged_sha256 = projection_digest(rows)
    if (
        not isinstance(coverage_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", coverage_sha256) is None
        or not isinstance(result, dict) or set(result) != expected
        or schema not in {PRESEAL_IDENTITY_SCHEMA, PRESEAL_PARTNER_SCHEMA} or result["source"] != "essex-realty"
        or set(binding) != {"artifact_sha256", "generation_id", "producer_sha", "database_target_sha256"}
        or any(result[key] != value for key, value in binding.items())
        or not rows or type(result["staged_count"]) is not int or result["staged_count"] != len(rows)
        or result["staged_sha256"] != staged_sha256
        or type(result["conflicts"]) is not int or result["conflicts"] < 0
        or result["verdict"] != ("hold" if result["conflicts"] else "clear")
    ):
        raise ValueError("Essex pre-seal report binding differs")
    staged = {row["external_id"] for row in rows}
    if len(staged) != len(rows):
        raise ValueError("Essex stage has duplicate identities")
    held = validate_held_external_ids(result["held_external_ids"], result["conflicts"], staged)
    witnesses = (validate_partner_witnesses(result["partner_witnesses"], held, result["conflicts"])
                 if schema == PRESEAL_PARTNER_SCHEMA else [])
    partition = None
    if 0 < len(held) < len(rows) and not (witnesses and partners_overlap_peers(rows, held, witnesses)):
        held_ids = set(held)
        held_rows = [row for row in rows if row["external_id"] in held_ids]
        peer_rows = [row for row in rows if row["external_id"] not in held_ids]
        partition = {
            "schema": PEER_PARTITION_SCHEMA, "source": "essex-realty", **binding,
            "coverage_gate_sha256": coverage_sha256,
            "preseal_report_sha256": hashlib.sha256(report_raw).hexdigest(),
            "staged_count": len(rows), "staged_sha256": staged_sha256,
            "held_count": len(held_rows), "held_staged_sha256": projection_digest(held_rows),
            "peer_count": len(peer_rows), "peer_staged_sha256": projection_digest(peer_rows),
            "whole_source_coverage": False, "write_authorized": False,
            **({"partner_witness_sha256": projection_digest(witnesses)} if witnesses else {}),
        }
    if expected_partition is not None and (
        partition is None or projection_digest(partition) != projection_digest(expected_partition)
    ):
        raise ValueError("Essex sealed peer partition no longer matches")
    return result, held, partition


def positive_writer_claims(rows, report_raw, binding, coverage_sha256, partition):
    """Reprove a witnessed partition of the unchanged Essex stage."""
    report, held, observed = bind_preseal_report(
        rows, report_raw, binding, coverage_sha256, expected_partition=partition
    )
    if report["schema"] != PRESEAL_PARTNER_SCHEMA or observed is None:
        raise ValueError("Essex positive writer requires disjoint historical partner witnesses")
    return {"rows": rows, "held": held, "witnesses": report["partner_witnesses"], "partition": observed}


def positive_partition_sql(claims):
    """Recheck the sealed full stage and historic footprints, then keep only peers."""
    from cre_ingest import sql_lit

    rows, held, witnesses = (claims[k] for k in ("rows", "held", "witnesses"))
    ids = {r["external_id"] for r in rows}
    validate_held_external_ids(held, len(witnesses), ids)
    validate_partner_witnesses(witnesses, held, len(witnesses))
    if (not 0 < len(held) < len(rows) or len(ids) != len(rows)
            or partners_overlap_peers(rows, held, witnesses)
            or any(row["slug"] != "essex-realty" or row["transaction_type"] != "sale"
                   or not isinstance(row["raw_data"], dict) or "latestEssexPositiveObservation" in row["raw_data"]
                   for row in rows)):
        raise ValueError("Essex positive writer stage intersects protected identities")
    stage = sql_lit(json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    pairs = sql_lit(json.dumps(witnesses, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    held_ids = ", ".join(sql_lit(key) for key in held)
    stage_fields = ("source_url", "raw_data", "title", "address", "city", "state", "transaction_type", "description")
    match = "\n  AND ".join(f"s.{key} IS NOT DISTINCT FROM expected.{key}" for key in stage_fields)
    return f"""SET LOCAL TIME ZONE 'UTC';
CREATE TEMP TABLE _essex_conflicts ON COMMIT DROP AS
{historical_conflicts_sql(include_partner_rows=True)};
CREATE TEMP TABLE _essex_partner_witnesses ON COMMIT DROP AS
{partner_witnesses_sql()};
DO $$ BEGIN
 IF (SELECT count(*) FROM _src) <> {len(rows)}
 OR (SELECT count(*) FROM _src s JOIN jsonb_to_recordset({stage}::jsonb)
       AS expected(slug text, external_id text, source_url text, raw_data jsonb,
                   title text, address text, city text, state text, transaction_type text, description text)
       ON s.slug=expected.slug AND s.external_id=expected.external_id AND {match}) <> {len(rows)}
 OR {partner_witnesses_json_sql()} IS DISTINCT FROM {pairs}::jsonb
 THEN RAISE EXCEPTION 'Essex positive partition changed before mutation'; END IF;
END $$;
DELETE FROM _src WHERE slug='essex-realty' AND external_id IN ({held_ids});
UPDATE credeals.cre_scrape_jobs j
 SET status='partial', listings_saved=(SELECT count(*) FROM _src)
 FROM _jobmeta m WHERE m.slug='essex-realty' AND j.id=m.job_id;
"""


def positive_tail_sql():
    """Require the exact protected footprint to survive the entire transaction."""
    return f"""DO $$ BEGIN
 IF EXISTS (
   (SELECT * FROM _essex_partner_witnesses EXCEPT ({partner_witnesses_sql()}))
   UNION ALL
   (({partner_witnesses_sql()}) EXCEPT SELECT * FROM _essex_partner_witnesses)
 ) THEN RAISE EXCEPTION 'Essex positive partition changed a protected historical footprint'; END IF;
END $$;
"""


def positive_readback_sql(claims):
    """Read exactly the projected positives plus the original held footprints."""
    from cre_ingest import sql_lit

    rows, held, witnesses = (claims[key] for key in ("rows", "held", "witnesses"))
    expected = [row for row in rows if row["external_id"] not in held]
    peers = sql_lit(json.dumps(expected, ensure_ascii=False, separators=(",", ":")))
    protected = sql_lit(json.dumps(witnesses, ensure_ascii=False, separators=(",", ":")))
    return f"""SET LOCAL TIME ZONE 'UTC';
WITH expected AS (
 SELECT * FROM jsonb_to_recordset({peers}::jsonb)
   AS e(slug text, external_id text, source_url text, raw_data jsonb)
), _essex_conflicts AS (
 SELECT incoming_external_id AS external_id, historical_id FROM jsonb_to_recordset({protected}::jsonb)
   AS e(incoming_external_id text, historical_id uuid)
), _essex_partner_witnesses AS ({partner_witnesses_sql()}),
invalid AS (
 SELECT e.external_id FROM expected e
 LEFT JOIN credeals.cre_brokerages b ON b.slug=e.slug AND b.slug='essex-realty'
 LEFT JOIN credeals.cre_listings t ON t.brokerage_id=b.id AND t.external_id=e.external_id
 WHERE t.id IS NULL OR t.source_url IS DISTINCT FROM e.source_url
   OR (t.raw_data->>'latestEssexPositiveObservation')::jsonb IS DISTINCT FROM e.raw_data
)
SELECT (SELECT count(*) FROM expected) AS expected,
       COALESCE((SELECT jsonb_agg(external_id ORDER BY external_id COLLATE "C") FROM invalid), '[]'::jsonb) AS invalid,
       ({partner_witnesses_json_sql()}) = {protected}::jsonb AS protected_unchanged
"""


POSITIVE_SCOPE = "essex_verified_positive_peers_v1"
POSITIVE_SCHEMA = "essex-verified-positive-peers-v1"


def positive_candidate(manifest, source):
    from cre_current_inventory_admission import admission_configuration, configuration

    config = manifest["config"]
    return (source == "essex-realty" and config.get("pipeline") is True
            and config.get("page_cap") == 0 and config.get("max_items") == 0
            and config.get("additive") is True and config.get("status_activation") is False
            and config.get("mark_missing") is False and config.get("transactions") == ["sale", "lease"]
            and admission_configuration(config, source) == configuration(source)
            and (manifest["sources"][source].get("artifact") or {}).get("essex_positive_partial") is True)


def positive_source_context(run_dir, artifact, manifest):
    """Read the private source and gate receipts and bind them to this artifact."""
    from cre_code_handoff_git import read_file

    source = "essex-realty"
    checkpoint = manifest["sources"][source]
    info, record = checkpoint["artifact"], checkpoint["identity_preseal"]
    source_path, proof_path = Path(info["path"]), Path(record["path"])
    coverage_path = Path(record["coverage_gate"]["path"])
    if (artifact != run_dir / source_path
            or any(path.is_absolute() or ".." in path.parts for path in (source_path, proof_path, coverage_path))):
        raise ValueError("Essex positive evidence paths differ")
    raw, proof, coverage = (read_file(run_dir / path) for path in (source_path, proof_path, coverage_path))
    partition = record["peer_partition"]
    binding = {"artifact_sha256": info["sha256"], "generation_id": manifest["run_id"],
               "producer_sha": manifest["collector_git_sha"],
               "database_target_sha256": manifest["preflight"]["database_target"]["value"]}
    coverage_sha = hashlib.sha256(coverage).hexdigest()
    if (hashlib.sha256(raw).hexdigest() != info["sha256"] or len(raw) != info["bytes"]
            or hashlib.sha256(proof).hexdigest() != record["sha256"] or len(proof) != record["bytes"]
            or coverage_sha != partition["coverage_gate_sha256"]):
        raise ValueError("Essex positive evidence changed")
    claims = positive_writer_claims(stage_essex_identity(json.loads(raw)), proof, binding, coverage_sha, partition)
    return claims, json.loads(coverage)


def admit_positive(run_dir, artifact, manifest, report, *, current_code_sha, current_git_dirty, phase):
    """Keep current source evidence while qualifying only exact protected peers."""
    import copy

    from cre_current_inventory_admission import (
        DAUM_SUBSET_VERDICT,
        SCOPE,
        VERDICT,
        validate_report_scope,
    )
    from cre_essex_current_inventory import REASON, admit

    source = "essex-realty"
    if phase not in {"source", "aggregate"} or not positive_candidate(manifest, source):
        raise ValueError("Essex positive route lacks governed pipeline scope")
    claims, original = positive_source_context(run_dir, artifact, manifest)
    checkpoint = manifest["sources"][source]
    shadow = copy.deepcopy(manifest)
    shadow["sources"][source]["gate"] = checkpoint["identity_preseal"]["coverage_gate"]
    kwargs = {"current_code_sha": current_code_sha, "current_git_dirty": current_git_dirty, "phase": "aggregate"}
    original_binding = admit(artifact, shadow, original, **kwargs)
    validate_report_scope(report, manifest, source, artifact)
    partition = claims["partition"]
    binding = {
        **{key: partition[key] for key in ("artifact_sha256", "generation_id", "producer_sha",
                                           "database_target_sha256", "staged_count", "staged_sha256",
                                           "held_count", "partner_witness_sha256", "peer_staged_sha256",
                                           "preseal_report_sha256", "coverage_gate_sha256")},
        "schema": POSITIVE_SCHEMA, "scope": POSITIVE_SCOPE, "source_key": source,
        "base_inventory_sha256": projection_digest(original_binding),
        "emitted_count": partition["peer_count"], "whole_source_coverage": False,
    }
    gate = report["per_source"][source]
    checked = copy.deepcopy(report)
    checked_gate = checked["per_source"][source]
    if gate.get("verdict") == DAUM_SUBSET_VERDICT:
        if (gate.get("current_inventory_proof") != binding or gate.get("admission_scope") != POSITIVE_SCOPE
                or gate.get("mark_missing_safe") is not False):
            raise ValueError("Essex scoped gate proof changed")
        checked_gate.update(verdict=VERDICT, reason=REASON, admission_scope=SCOPE,
                            current_inventory_proof=original_binding)
    if admit(artifact, shadow, checked, **kwargs) != original_binding:
        raise ValueError("Essex aggregate coverage differs from original source gate")
    if phase == "aggregate" and checkpoint["gate"]["current_inventory_proof"] != binding:
        raise ValueError("Essex source and aggregate partitions differ")
    gate.update(verdict=DAUM_SUBSET_VERDICT, reason="verified Essex peers admitted additively around historic holds",
                raw_verdict=checked_gate["raw_verdict"], raw_reason=checked_gate["raw_reason"],
                admission_scope=POSITIVE_SCOPE, mark_missing_safe=False, current_inventory_proof=binding)
    summary = report["summary"]
    for key in ("hold_sources", "mark_missing_safe_sources", "mark_missing_safe_brokerages"):
        if isinstance(summary.get(key), list):
            summary[key] = [value for value in summary[key] if value != source]
    brokerage = (report.get("per_brokerage") or {}).get(source)
    if isinstance(brokerage, dict):
        brokerage["mark_missing_safe"] = False
    if isinstance(summary.get("verdict_counts"), dict):
        from collections import Counter

        summary["verdict_counts"] = dict(Counter(value.get("verdict") for value in report["per_source"].values()))
    report["scope"] = {"kind": POSITIVE_SCOPE, "transactions": ["sale", "lease"], "whole_source_coverage": False}
    manifest["scope"].update(kind="collector_registry_verified_subset", whole_source_coverage=False)
    return binding


def ingest_positive_context(artifact, envelope, *, code_sha, dirty, target_sha256, attempt_id):
    import copy

    manifest, binding = envelope["manifest"], envelope["binding"]
    checkpoint = manifest["sources"]["essex-realty"]
    run_dir = artifact.parent.parent
    if (artifact.parent.name != "sources" or run_dir.name != manifest["run_id"]
            or not isinstance(attempt_id, str) or re.fullmatch(r"[a-f0-9]{32}", attempt_id) is None
            or envelope["attempt_id"] != attempt_id or checkpoint["subset_ingest_attempt_id"] != attempt_id
            or binding["database_target_sha256"] != target_sha256
            or checkpoint["gate"]["current_inventory_proof"] != binding):
        raise ValueError("Essex target, generation or owned attempt changed")
    for phase in ("source", "aggregate"):
        report = copy.deepcopy(envelope[f"{phase}_report"])
        if admit_positive(run_dir, artifact, copy.deepcopy(manifest), report, current_code_sha=code_sha,
                          current_git_dirty=dirty, phase=phase) != binding:
            raise ValueError("Essex source/aggregate claims differ")
    claims, _ = positive_source_context(run_dir, artifact, manifest)
    return {**claims, "binding": binding, "attempt_id": attempt_id}


def read_positive_claims(args):
    """Require the real pipeline coordinator authority for the canonical writer."""
    from cre_checkpoint_refresh import git_identity
    from cre_ingest import _status_activation_enabled
    from cre_stop_guarded_tier import _read_at, _safe_stat
    from nai_partial.admission import _require_active_checkpoint

    other_claims = ("franklin_site_claims", "lyon_partial_claims", "colliers_partial_claims", "nai_post_claims",
                    "jll_partial_claims", "daum_verified_subset_claims", "pyramid_verified_subset_claims",
                    "matthews_targeted_claims", "newmark_page_attempt", "newmark_page_claims",
                    "checkpoint_buildout_partition", "checkpoint_interra_identity_holds",
                    "cushman_partial_claims", "dealflow_shortfall_claims", "avison_positive_claims",
                    "foundry_active_peers_claims")
    if (len(args.inputs) != 1 or args.mark_missing or _status_activation_enabled(args.activate_status)
            or not args.expected_db_target_sha256 or not args.checkpoint_ingest_attempt
            or not args.require_strict_freshness or any(getattr(args, key, None) for key in other_claims)):
        raise ValueError("Essex positive claims lack isolated guarded write scope")
    claims = Path(args.essex_positive_claims)
    directory = os.open(claims.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _safe_stat(directory, directory=True, private=True)
        raw, _ = _read_at(directory, claims.name, limit=64 * 1024 * 1024)
    finally:
        os.close(directory)
    envelope = json.loads(raw)
    inherited_fds = _require_active_checkpoint(args, raw, envelope, source_key="essex-realty", claims_key="essex_positive_claims")
    code_sha, dirty = git_identity()
    claims = ingest_positive_context(Path(args.inputs[0]), envelope, code_sha=code_sha, dirty=dirty,
                                     target_sha256=args.expected_db_target_sha256, attempt_id=args.checkpoint_ingest_attempt)
    return claims, inherited_fds


def run_positive_readback(artifact, claims, *, target_sha256, env_file):
    from cre_code_handoff_git import read_file
    from cre_ingest import database_target_fingerprint_from_url, find_psql, load_db_url
    from cre_validate import PIN_STRING_LITERALS, _run_psql_script, parse_tsv

    raw = read_file(artifact)
    binding = claims["binding"]
    if hashlib.sha256(raw).hexdigest() != binding["artifact_sha256"]:
        raise ValueError("Essex readback artifact changed")
    db_url, _ = load_db_url(env_file)
    if database_target_fingerprint_from_url(db_url).get("value") != target_sha256:
        raise ValueError("Essex readback target changed")
    query = ("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n" + PIN_STRING_LITERALS
             + "\n" + positive_readback_sql(claims) + ";\nROLLBACK;\n")
    result = _run_psql_script(find_psql(), db_url, query, timeout=45)
    parsed = parse_tsv(result.stdout) if result.returncode == 0 else []
    checked_url, _ = load_db_url(env_file)
    if (len(parsed) != 1 or set(parsed[0]) != {"expected", "invalid", "protected_unchanged"}
            or read_file(artifact) != raw or database_target_fingerprint_from_url(checked_url).get("value") != target_sha256):
        raise ValueError("Essex readback has invalid evidence")
    result = parsed[0]
    invalid = json.loads(result["invalid"])
    protected = result["protected_unchanged"] == "t"
    count = binding["emitted_count"]
    if (result["expected"] != str(count) or not isinstance(invalid, list)
            or result["protected_unchanged"] not in {"t", "f"}):
        raise ValueError("Essex readback has invalid membership")
    return {"binding": binding, "attempt_id": claims["attempt_id"],
            "expected": count, "invalid": invalid, "protected_unchanged": protected,
            "ok": not invalid and protected}


def positive_binding_matches(checkpoint, run_id):
    """Validate the strict result shape before assigning subset coverage credit."""
    try:
        gate, artifact = checkpoint["gate"], checkpoint["artifact"]
        binding = gate["current_inventory_proof"]
        record = checkpoint["identity_preseal"]
        partition = record["peer_partition"]
        emitted, held, staged = (binding[key] for key in ("emitted_count", "held_count", "staged_count"))
        return (
            artifact.get("essex_positive_partial") is True
            and gate.get("verdict") == "ok_additive_verified_subset"
            and gate.get("admission_scope") == POSITIVE_SCOPE and gate.get("mark_missing_safe") is False
            and binding.get("schema") == POSITIVE_SCHEMA and binding.get("scope") == POSITIVE_SCOPE
            and binding.get("source_key") == "essex-realty" and binding.get("whole_source_coverage") is False
            and all(isinstance(binding.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", binding[key]) for key in (
                "artifact_sha256", "database_target_sha256", "staged_sha256", "partner_witness_sha256",
                "peer_staged_sha256", "preseal_report_sha256", "coverage_gate_sha256", "base_inventory_sha256"))
            and binding["preseal_report_sha256"] == record["sha256"]
            and all(binding[key] == partition[key] for key in (
                "artifact_sha256", "generation_id", "producer_sha", "database_target_sha256", "staged_count",
                "staged_sha256", "held_count", "partner_witness_sha256", "peer_staged_sha256",
                "preseal_report_sha256", "coverage_gate_sha256"))
            and all(type(value) is int and value > 0 for value in (emitted, held, staged))
            and emitted == partition["peer_count"] and staged == emitted + held == artifact["staged_unique"]
            and binding["generation_id"] == run_id and binding["artifact_sha256"] == artifact["sha256"]
        )
    except (AttributeError, TypeError, KeyError, ValueError):
        return False


def positive_child(child):
    try:
        checkpoint = child["sources"]["essex-realty"]
        binding = checkpoint["gate"]["current_inventory_proof"]
        return (positive_candidate(child, "essex-realty") and positive_binding_matches(checkpoint, child["run_id"])
                and binding["producer_sha"] == child["collector_git_sha"]
                and binding["database_target_sha256"] == child["preflight"]["database_target"]["value"])
    except (AttributeError, TypeError, KeyError, ValueError):
        return False


def positive_readback_matches(checkpoint, run_id, observation):
    from reporting.partial_qualification import _exact_json_equal

    if not positive_binding_matches(checkpoint, run_id) or not isinstance(observation, dict):
        return False
    binding = checkpoint["gate"]["current_inventory_proof"]
    attempt = checkpoint.get("subset_ingest_attempt_id")
    return (observation.get("ok") is True and observation.get("invalid") == []
            and observation.get("protected_unchanged") is True
            and isinstance(attempt, str) and re.fullmatch(r"[a-f0-9]{32}", attempt) is not None
            and observation.get("attempt_id") == attempt
            and _exact_json_equal(observation.get("binding"), binding)
            and type(observation.get("expected")) is int and observation["expected"] == binding["emitted_count"])


def probe_sql(rows, *, include_partner_rows=False):
    """Use the transaction guard's exact predicates in a read-only query."""
    from cre_ingest import sql_lit

    encoded = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    witness_cte = f", _essex_partner_witnesses AS ({partner_witnesses_sql()})" if include_partner_rows else ""
    witness_output = f", {partner_witnesses_json_sql()} AS partner_witnesses" if include_partner_rows else ""
    return f"""SET LOCAL statement_timeout = '30s';
SET LOCAL TIME ZONE 'UTC';
WITH _stage AS (
  SELECT * FROM jsonb_to_recordset({sql_lit(encoded)}::jsonb)
    AS s(slug text, external_id text, source_url text, raw_data jsonb,
         title text, address text, city text, state text, transaction_type text, description text)
), _src AS (
  SELECT b.id AS brokerage_id, s.* FROM _stage s JOIN credeals.cre_brokerages b ON b.slug = s.slug
), _essex_identity_claims AS ({incoming_claims_sql()}),
_essex_historical_identity_claims AS MATERIALIZED ({historical_claims_sql()}),
_essex_conflicts AS ({historical_conflicts_sql(include_partner_rows=include_partner_rows)}){witness_cte}
SELECT (SELECT count(*) FROM credeals.cre_brokerages WHERE slug = 'essex-realty') AS brokerages,
       (SELECT count(*) FROM _stage) AS staged, (SELECT count(*) FROM _src) AS joined,
       (SELECT count(*) FROM _essex_identity_claims) AS claims,
       (SELECT count(*) FROM ({invalid_incoming_sql()}) AS invalid_claims) AS invalid,
       (SELECT count(*) FROM _essex_conflicts) AS conflicts,
       COALESCE((SELECT jsonb_agg(external_id ORDER BY external_id COLLATE "C")
                 FROM (SELECT DISTINCT external_id FROM _essex_conflicts) AS held),
                '[]'::jsonb) AS held_external_ids{witness_output}"""


def run_probe(artifact_path, artifact_sha256, generation, producer, target_sha256, env_file,
              *, include_partner_rows=False):
    """Run one source-bound, read-only proof; never convert errors into holds."""
    from cre_checkpoint_refresh import git_identity
    from cre_code_handoff_git import read_file
    from cre_ingest import database_target_fingerprint_from_url, find_psql, load_db_url
    from cre_validate import PIN_STRING_LITERALS, _run_psql_script, parse_tsv

    if not re.fullmatch(r"[0-9a-f]{64}", artifact_sha256 or "") or not re.fullmatch(
        r"[0-9a-f]{64}", target_sha256 or ""
    ) or not re.fullmatch(r"[0-9a-f]{40}", producer or "") or not generation:
        raise ValueError("Essex probe binding malformed")
    raw = read_file(artifact_path)
    if hashlib.sha256(raw).hexdigest() != artifact_sha256 or git_identity() != (producer, False):
        raise ValueError("Essex probe input identity changed")
    artifact = json.loads(raw)
    if (artifact.get("runMeta") or {}).get("freshness", {}).get("generationId") != generation:
        raise ValueError("Essex probe generation differs")
    rows = stage_essex_identity(artifact)
    db_url, _ = load_db_url(env_file)
    if database_target_fingerprint_from_url(db_url).get("value") != target_sha256:
        raise ValueError("Essex probe target differs")
    sql = ("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
           + PIN_STRING_LITERALS + "\n" + probe_sql(rows, include_partner_rows=include_partner_rows)
           + ";\nROLLBACK;\n")
    result = _run_psql_script(find_psql(), db_url, sql, timeout=45)
    if result.returncode != 0:
        raise RuntimeError("Essex read-only identity probe failed")
    conflicts, held, *witnesses = classify_probe_result(
        parse_tsv(result.stdout), {row["external_id"] for row in rows}, include_partner_rows=include_partner_rows
    )
    current_url, _ = load_db_url(env_file)
    if (database_target_fingerprint_from_url(current_url).get("value") != target_sha256
            or read_file(artifact_path) != raw or git_identity() != (producer, False)):
        raise ValueError("Essex probe input or target changed")
    return {"schema": PRESEAL_PARTNER_SCHEMA if include_partner_rows else PRESEAL_IDENTITY_SCHEMA,
            "source": "essex-realty",
            "artifact_sha256": artifact_sha256, "generation_id": generation, "producer_sha": producer,
            "database_target_sha256": target_sha256, "staged_count": len(rows),
            "staged_sha256": projection_digest(rows), "conflicts": conflicts, "held_external_ids": held,
            "verdict": "hold" if conflicts else "clear",
            **({"partner_witnesses": witnesses[0]} if include_partner_rows else {})}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("artifact", "artifact-sha256", "generation", "producer", "target-sha256", "out"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--env-file")
    parser.add_argument("--include-partner-rows", action="store_true")
    args = parser.parse_args(argv)
    result = run_probe(args.artifact, args.artifact_sha256, args.generation, args.producer,
                       args.target_sha256, args.env_file, include_partner_rows=args.include_partner_rows)
    fd = os.open(Path(args.out), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


if __name__ == "__main__":
    main()
