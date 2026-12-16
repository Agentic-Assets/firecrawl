"""Stable-card SQL proof using only the caller's owned disposable database."""

import copy
import json


def verify_stable_children(sql, generated, row, schema, checks):
    """Execute the full V3 transaction and verify retained and appended data."""
    from cre_current_inventory_admission import DAUM_STABLE_POLICY
    from cre_daum_current_inventory import _sha

    db = "daum_stable_children"
    sql("CREATE DATABASE " + db + ";")
    sql(schema, db)
    sql(generated([row(index) for index in range(103)]), db)
    # 89 repeats across pages, 90 is absent, and 100 has an empty detail title.
    # Both the excluded inventory and held detail must remain untouched.
    protected_keys = (
        "('property/Synthetic-89','property/Synthetic-90','property/Synthetic-100')"
    )
    sql(
        "DELETE FROM credeals.cre_source_index WHERE external_id='property/Synthetic-1'; "
        "DELETE FROM credeals.cre_listings WHERE external_id='property/Synthetic-1'; "
        "UPDATE credeals.cre_listing_images SET is_primary=true WHERE listing_id="
        "(SELECT id FROM credeals.cre_listings WHERE external_id='property/Synthetic-0'); "
        "UPDATE credeals.cre_listing_contacts SET title='Prior title',phone=NULL,is_primary=true "
        "WHERE listing_id=(SELECT id FROM credeals.cre_listings "
        "WHERE external_id='property/Synthetic-0');",
        db,
    )
    tables = sql(
        "SELECT tablename FROM pg_tables WHERE schemaname='credeals' ORDER BY tablename;",
        db,
    ).stdout.splitlines()
    child_tables = (
        "cre_listing_images",
        "cre_listing_contacts",
        "cre_listing_documents",
        "cre_listing_media",
        "cre_listing_links",
    )

    def children(table, key="property/Synthetic-0"):
        return json.loads(
            sql(
                "SELECT coalesce(jsonb_agg(to_jsonb(c) ORDER BY c.id)::text,'[]') "
                "FROM credeals." + table + " c JOIN credeals.cre_listings l "
                "ON l.id=c.listing_id WHERE l.external_id='" + key + "';",
                db,
            ).stdout
        )

    def protected():
        result = {
            table: sql(
                "SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY t.id)::text,'[]') "
                "FROM credeals."
                + table
                + " t WHERE external_id IN "
                + protected_keys
                + ";",
                db,
            ).stdout
            for table in ("cre_listings", "cre_source_index")
        }
        for table in child_tables:
            result[table] = sql(
                "SELECT coalesce(jsonb_agg(to_jsonb(c) ORDER BY c.id)::text,'[]') "
                "FROM credeals." + table + " c JOIN credeals.cre_listings l "
                "ON l.id=c.listing_id WHERE l.external_id IN " + protected_keys + ";",
                db,
            ).stdout
        return result

    def table_hashes(selected=tables):
        parts = [
            "SELECT '" + table + "' name,md5(coalesce(jsonb_agg(to_jsonb(t) "
            "ORDER BY to_jsonb(t)::text)::text,'[]')) hash FROM credeals."
            + table
            + " t"
            for table in selected
        ]
        return sql(
            "SELECT jsonb_object_agg(name,hash)::text FROM ("
            + " UNION ALL ".join(parts)
            + ")s;",
            db,
        ).stdout

    lifecycle_sql = (
        "SELECT jsonb_agg(jsonb_build_array(l.external_id,l.status,l.deleted_at,"
        "si.soft_deleted,si.observation_present,si.presence_generation,si.presence_changed_at) "
        "ORDER BY l.external_id)::text FROM credeals.cre_listings l "
        "JOIN credeals.cre_source_index si USING(brokerage_id,external_id) "
        "WHERE l.external_id<>'property/Synthetic-1';"
    )
    members = sorted(
        [
            {
                "native_id": str(50000 + index),
                "external_id": f"property/Synthetic-{index}",
                "source_url": f"https://daumcommercial.com/property/Synthetic-{index}/",
                "emitted": index != 100,
            }
            for index in range(103)
            if index not in {89, 90}
        ],
        key=lambda member: member["source_url"],
    )
    title_observations = [["50100", 1, "empty"]]
    claims = {
        "schema": "daum-verified-subset-v2",
        "attempt_id": "b" * 32,
        "subset_policy": DAUM_STABLE_POLICY,
        "titleObservations": title_observations,
        "binding": {
            "scope": "daum_verified_subset_v2",
            "subset_policy": DAUM_STABLE_POLICY,
            "inventory_count": 101,
            "emitted_count": 100,
            "held_count": 1,
            "reported_slots": 103,
            "inventory_excluded_count": 1,
            "whole_lease_coverage": "unknown",
            "title_observations_sha256": _sha(title_observations),
        },
        "members": members,
    }
    incoming = [
        row(index, fresh=True) for index in range(103) if index not in {89, 90, 100}
    ]
    existing = next(
        item for item in incoming if item["external_id"] == "property/Synthetic-0"
    )
    existing["contacts"] = [
        {
            "name": "Conflicting current name",
            "email": "fixture@example.invalid",
            "title": "Conflicting current title",
            "phone": "555-0101",
            "isPrimary": True,
        },
        {
            "name": "New observed contact",
            "email": "new@example.invalid",
            "isPrimary": True,
        },
    ]
    existing["raw_data"]["contactsDetailed"] = copy.deepcopy(existing["contacts"])
    # These flags must not accidentally provide the additive-child behavior.
    for item in incoming:
        item["raw_data"].pop("preserveChildCollections", None)
        item["raw_data"].pop("daumUnknownTenure", None)
        for image in item["images"]:
            image["isPrimary"] = True
        assert item["images"] and item["documents"] and item["media"] and item["links"]
    old_children = {table: children(table) for table in child_tables}
    assert all(old_children.values())
    protected_before = protected()
    lifecycle_before = sql(lifecycle_sql, db).stdout
    unchanged_tables = {
        "cre_listing_events",
        "cre_listing_om_facts",
        "cre_source_baseline",
    }
    unchanged_before = table_hashes(sorted(unchanged_tables))
    transaction = generated(incoming, claims)
    assert "\nCOMMIT;\n" in transaction
    sql(transaction, db)
    assert protected() == protected_before
    assert sql(lifecycle_sql, db).stdout == lifecycle_before
    assert table_hashes(sorted(unchanged_tables)) == unchanged_before
    for table in child_tables:
        after = children(table)
        assert len(after) == len(old_children[table]) + 1, (table, after)
        for old in old_children[table]:
            retained = next(item for item in after if item["id"] == old["id"])
            if table == "cre_listing_contacts":
                assert retained == {**old, "phone": "555-0101"}
            else:
                assert retained == old, (table, old, retained)
    images = children("cre_listing_images")
    assert sum(image["is_primary"] is True for image in images) == 1
    assert (
        next(image for image in images if image["is_primary"])["url"]
        == "https://example.test/photo.jpg"
    )
    contacts = children("cre_listing_contacts")
    assert sum(contact["is_primary"] is True for contact in contacts) == 1
    assert (
        next(
            contact for contact in contacts if contact["email"] == "new@example.invalid"
        )["is_primary"]
        is False
    )
    for table in child_tables:
        fresh = children(table, "property/Synthetic-1")
        assert len(fresh) == 1, (table, fresh)
        if table in {"cre_listing_images", "cre_listing_contacts"}:
            assert fresh[0]["is_primary"] is False
    after_children = {table: children(table) for table in child_tables}
    sql(transaction, db)
    assert {table: children(table) for table in child_tables} == after_children
    assert protected() == protected_before
    assert table_hashes(sorted(unchanged_tables)) == unchanged_before
    # A lifecycle change after classification must abort the complete write.
    sql(
        "UPDATE credeals.cre_listings SET status='inactive' WHERE external_id='property/Synthetic-2';",
        db,
    )
    before_refusal = table_hashes()
    refused = sql(transaction, db, check=False)
    assert refused.returncode != 0 and "DAUM" in refused.stderr, refused.stderr
    assert table_hashes() == before_refusal
    checks.append(
        {
            "case": "stable_v3_children",
            "complete_generated_transaction": True,
            "five_child_sets_retained_and_added": True,
            "contact_conflicts_preserved": True,
            "primary_roles_preserved": True,
            "new_target_inserted": True,
            "held_and_excluded_unchanged": True,
            "lifecycle_baseline_om_events_unchanged": True,
            "repeat_children_idempotent": True,
            "stale_lifecycle_full_rollback": True,
        }
    )
    sql("DROP DATABASE " + db + ";")
    sql("CHECKPOINT;")
