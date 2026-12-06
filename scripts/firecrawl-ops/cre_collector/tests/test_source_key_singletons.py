"""Singleton attribution optimization; old SQL oracle is frozen independently."""

import hashlib
import json
import re
from pathlib import Path

import cre_ingest as ingest
import cre_validate as validate
import pytest

ORACLE = Path(__file__).parent / "fixtures/source_key_sql_before_singletons.sql"
ORACLE_SHA256 = "1fb36cd434c81b66b13a77be22970ca76b9d9554533c8bf78477a1dd16bb9b52"


def single_decode(oracle_sql, alias="l"):
    """The oracle with raw_data decoded once per row (AGENTIC-6390).

    The only textual change allowed in the slow path: candidates read one
    OFFSET 0 projection instead of detoasting the column six times. The native
    contract (run_source_key_postgres_contract.py) proves the outputs equal.
    """
    decoded = oracle_sql.replace(
        "       FROM (VALUES\n",
        f"       FROM (SELECT {alias}.raw_data #> '{{}}'::text[] AS raw_data OFFSET 0) AS sk_decoded\n"
        "       CROSS JOIN LATERAL (VALUES\n",
        1,
    )
    return re.sub(rf"\((\d), {alias}\.raw_data", r"(\1, sk_decoded.raw_data", decoded)


def singleton_clause(sql):
    return next(line for line in sql.splitlines() if line.endswith("THEN b.slug"))


@pytest.fixture
def historic_source_mapping(monkeypatch):
    mapping = dict(ingest.SOURCE_TO_BROKERAGE)
    del mapping["mcgraw-commercial"]
    monkeypatch.setattr(ingest, "SOURCE_TO_BROKERAGE", mapping)


def test_old_oracle_is_frozen_and_slow_path_stays_exact(historic_source_mapping):
    assert hashlib.sha256(ORACLE.read_bytes()).hexdigest() == ORACLE_SHA256
    sql = ingest.source_key_sql()
    fast_line = singleton_clause(sql)
    assert sql.replace(fast_line + "\n", "").strip() == single_decode(ORACLE.read_text()).strip()


def test_all_current_singletons_have_exact_legacy_slug_fallback():
    singleton_slugs = {
        slug for slug, keys in ingest.SOURCE_KEYS_BY_SLUG.items() if len(keys) == 1
    }
    assert len(ingest.SOURCE_TO_BROKERAGE) == 52
    assert len(singleton_slugs) == 46
    assert "mcgraw-commercial" in singleton_slugs
    clause = singleton_clause(ingest.source_key_sql())
    for slug in singleton_slugs:
        assert ingest.SOURCE_KEYS_BY_SLUG[slug] == {slug}
        assert f"'{slug}'" in clause
        assert ingest.source_key_from_values({}, slug, "fixture-id") == slug
    for slug in ("cbre", "jll", "colliers"):
        assert f"'{slug}'" not in clause


@pytest.mark.parametrize("keys", [{"svn", "future"}, {"different"}, set()])
def test_non_singleton_or_non_fallback_mapping_never_enters_fast_path(
    monkeypatch, keys
):
    mapping = dict(ingest.SOURCE_KEYS_BY_SLUG)
    mapping["svn"] = keys
    monkeypatch.setattr(ingest, "SOURCE_KEYS_BY_SLUG", mapping)
    assert "'svn'" not in singleton_clause(ingest.source_key_sql())


def test_aliases_are_preserved_in_both_paths():
    sql = ingest.source_key_sql("staged", "brokerage")
    assert "THEN brokerage.slug" in sql
    assert "staged.raw_data" in sql
    assert "staged.external_id" in sql
    assert "l.raw_data" not in sql
    assert "b.slug" not in sql


def test_only_query_attribution_changes_and_profiles_still_share_sql():
    preflight = validate.queries_for_profile("checkpoint-preflight")
    full = validate.queries_for_profile("full")
    assert len(preflight) == 8
    assert all(sql == full[name] for name, sql in preflight.items())
    assert ingest.source_key_sql("decoded", raw_data_decoded=True) in preflight["source_counts"]
    for name in ("duplicates", "child_counts", "quality_by_source"):
        assert ingest.source_key_sql() in preflight[name]


def test_empty_singleton_set_keeps_valid_original_sql(monkeypatch, historic_source_mapping):
    monkeypatch.setattr(ingest, "SOURCE_KEYS_BY_SLUG", {})
    assert ingest.source_key_sql().strip() == single_decode(ORACLE.read_text()).strip()


def test_slow_path_detoasts_raw_data_once_per_row():
    sql = ingest.source_key_sql("staged", "brokerage")
    assert sql.count("staged.raw_data") == 1
    assert sql.count("sk_decoded.raw_data") == len(ingest.SOURCE_KEY_JSON_PATHS)
    assert "AS raw_data OFFSET 0) AS sk_decoded" in sql


@pytest.mark.parametrize("slug", ["cbre", "jll", "colliers"])
def test_historical_folded_admission_stays_slow_even_if_mapping_becomes_singleton(
    monkeypatch, slug
):
    mapping = dict(ingest.SOURCE_KEYS_BY_SLUG)
    mapping[slug] = {slug}
    monkeypatch.setattr(ingest, "SOURCE_KEYS_BY_SLUG", mapping)
    assert f"'{slug}'" not in singleton_clause(ingest.source_key_sql())


def test_native_oracle_queries_bind_all_current_query_families():
    import runpy

    runner = runpy.run_path(
        str(Path(__file__).parent / "run_source_key_postgres_contract.py")
    )
    arms = runner["queries"]()
    assert set(arms) == {
        "source_counts", "duplicates", "child_counts", "quality_by_source"
    }
    for name, pair in arms.items():
        assert pair["new"] == validate.QUERIES[name].rstrip().removesuffix(";")
        assert pair["old"] != pair["new"]


def test_native_oracle_queries_cannot_silently_compare_current_sql_with_itself(
    monkeypatch,
):
    import runpy

    runner = runpy.run_path(
        str(Path(__file__).parent / "run_source_key_postgres_contract.py")
    )
    with monkeypatch.context() as context:
        context.setitem(validate.QUERIES, "duplicates", "SELECT 1;")
        with pytest.raises(RuntimeError, match="not bound"):
            runner["queries"]()


def test_source_counts_json_root_control_is_frozen_and_compares_distinct_arms(
    tmp_path,
):
    import runpy

    runner = runpy.run_path(
        str(Path(__file__).parent / "run_source_key_postgres_contract.py")
    )
    control_path = (
        Path(__file__).parent
        / "fixtures"
        / "source_counts_before_decoded_source_key.json"
    )
    arms = runner["queries"](control_path)["source_counts"]
    control_sql = "".join(json.loads(control_path.read_text()))
    assert arms["old"] == control_sql.strip().removesuffix(";")
    current_sql = validate.QUERIES["source_counts"].strip().removesuffix(";")
    assert arms["new"] == runner["historical_source_counts_scope"](current_sql)
    assert "'mcgraw-commercial'" not in arms["new"]
    assert arms["old"] != arms["new"]

    invalid_control = tmp_path / "mutable-control.json"
    invalid_control.write_text(json.dumps(["SELECT 1;\n"]))
    with pytest.raises(RuntimeError, match="control hash mismatch"):
        runner["queries"](invalid_control)
