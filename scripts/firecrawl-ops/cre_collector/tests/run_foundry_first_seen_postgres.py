"""Foundry first-seen admission: every rule against a socket-only PostgreSQL target.

The checkpoint gate, owner and readback path is proved separately by
run_foundry_active_peers_e2e_postgres.py. All listings here are made up.
"""

import copy
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT), str(HERE)]

from cre_ingest import sql_lit
from foundry.admission import check_result
from foundry.partition import SCHEMA, SOURCE
from foundry.sql import build_sql, preview_sql, readback_sql
from run_foundry_active_peers_e2e_postgres import bootstrap, capture, psql
from run_franklin_partial_e2e_postgres import disposable_cluster

BASE = capture(Path("foundry-first-seen"), datetime(2026, 12, 24, tzinfo=UTC))


def offer(key, post_id, *modes, **changes):
    """One made-up page observed by each named pass."""
    rows = []
    for mode in modes:
        row = copy.deepcopy(BASE["listings"][0])
        url = f"https://www.foundrycommercial.com/property/{key}/"
        row.update(id="property/" + key, foundryPostId=str(post_id), name=key + " building",
                   street=f"{post_id} Sample Street", url=url, canonicalUrl=url, transactionMode=mode,
                   transactionType=mode.title(), postalCode="28202", latitude=35.2271, longitude=-80.8431,
                   buildingSizeSqft=12500, extraFacts={"providerStatus": "Available"},
                   brochures=[{"name": "Brochure", "url": f"https://files.test/{key}.pdf"}],
                   photos=[f"https://files.test/{key}-1.jpg", f"https://files.test/{key}-2.jpg"])
        row.update({"salePriceUsd": 2500000} if mode == "sale" else {"leaseRateText": "$20.00/SF NNN"})
        row.update(changes)
        rows.append(row)
    return rows


def report(socket, sql):
    (line,) = [line for line in psql(socket, sql) if line]
    return json.loads(line)


class Run:
    def __init__(self, socket, *offers, admit=True):
        self.socket, self.attempt = socket, uuid.uuid4().hex
        self.data = {"schema": SCHEMA, "sourceArtifactSha256": "a" * 64, "runMeta": BASE["runMeta"],
                     "listings": [row for rows in offers for row in rows]}
        self.binding = {"generation_id": "foundry-first-seen", "artifact_sha256": uuid.uuid4().hex * 2, "held_count": 0}
        if admit:
            self.binding["admit_first_seen"] = True

    def preview(self):
        return report(self.socket, preview_sql(self.data, self.binding, self.attempt))

    def write(self):
        psql(self.socket, build_sql(self.data, self.binding, self.attempt))
        return self

    def receipt(self):
        return report(self.socket, readback_sql(self.binding, self.attempt))

    def result(self):
        return check_result(self.data, self.binding, self.receipt())


def reset(socket):
    psql(socket, "TRUNCATE credeals.cre_listings, credeals.cre_source_index, credeals.cre_scrape_jobs CASCADE;")


def store(socket, key, *, slug=SOURCE, status="active", street, raw=None, deleted=False, title="Stored building", city="Charlotte", state="NC"):
    raw = {"sourceKey": SOURCE, "id": "property/" + key} if raw is None else raw
    places = ",".join("NULL" if value is None else sql_lit(value) for value in (street, city, state))
    psql(socket, f"""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,deleted_at,title,address,city,state,transaction_type,raw_data)
SELECT id,{sql_lit("property/" + key)},{sql_lit(f"https://www.foundrycommercial.com/property/{key}/")},{sql_lit(status)},
       {"now()" if deleted else "NULL"},{sql_lit(title)},{places},'sale',{sql_lit(json.dumps(raw))}::jsonb
FROM credeals.cre_brokerages WHERE slug={sql_lit(slug)};""")


def listings(socket):
    return psql(socket, "SELECT md5(string_agg(to_jsonb(l)::text,',' ORDER BY id)) FROM credeals.cre_listings l")


def count(socket):
    return int(psql(socket, "SELECT count(*) FROM credeals.cre_listings")[0])


def refused(action):
    try:
        action()
    except (RuntimeError, ValueError):
        return
    raise AssertionError("expected a refusal")


def new_listings_are_added_once_and_topped_up_later(socket):
    offers = [offer("new-sale", 101, "sale"), offer("new-lease", 102, "lease"), offer("new-both", 103, "sale", "lease")]
    first = Run(socket, *offers)
    assert first.preview()["would_add"][2] == {
        "external_id": "property/new-sale", "source_url": "https://www.foundrycommercial.com/property/new-sale/",
        "title": "new-sale building", "address": "101 Sample Street", "city": "Charlotte", "state": "NC",
        "transaction_type": "sale"}
    assert count(socket) == 0, "a preview must not write"
    result = first.write().result()
    assert (result["added_count"], result["topped_up_count"], result["database_held_count"]) == (3, 0, 0)
    assert (result["sale_count"], result["lease_count"], result["both_count"]) == (2, 2, 1)
    stored = psql(socket, """
SELECT l.external_id,l.status,l.transaction_type,l.title,l.address,l.city,l.state,l.zip,l.property_type,l.size_sf::int,
       l.sale_price_usd::int,l.lease_rate_min::int,l.lat,l.lng,l.cbsa_code,l.canonical_key IS NOT NULL,l.scraped_at IS NOT NULL,
       l.extra_facts->>'providerStatus',l.description,
       (SELECT count(*) FROM credeals.cre_listing_documents d WHERE d.listing_id=l.id),
       (SELECT count(*) FROM credeals.cre_listing_images i WHERE i.listing_id=l.id)
FROM credeals.cre_listings l ORDER BY l.external_id""")
    shared = "Charlotte|NC|28202|office|12500"
    tail = "35.2271|-80.8431|16740|t|t|Available|Current source description|1|2"
    assert stored == [
        f"property/new-both|active|sale_or_lease|new-both building|103 Sample Street|{shared}|2500000|20|{tail}",
        f"property/new-lease|active|lease|new-lease building|102 Sample Street|{shared}||20|{tail}",
        f"property/new-sale|active|sale|new-sale building|101 Sample Street|{shared}|2500000||{tail}",
    ], stored
    evidence = psql(socket, """SELECT COALESCE(raw_data->>'sourceKey',raw_data#>>'{primary,sourceKey}'),
      COALESCE(raw_data->>'url',raw_data#>>'{primary,url}')=source_url,
      raw_data#>>'{foundryActivePeerObservations,0,foundryPostId}' FROM credeals.cre_listings ORDER BY external_id""")
    assert evidence == [f"{SOURCE}|t|{post}" for post in (103, 102, 101)], evidence
    primary = """SELECT l.external_id,i.url FROM credeals.cre_listing_images i JOIN credeals.cre_listings l ON l.id=i.listing_id
      WHERE i.is_primary ORDER BY l.external_id"""
    covers = [f"property/{key}|https://files.test/{key}-1.jpg" for key in ("new-both", "new-lease", "new-sale")]
    assert psql(socket, primary) == covers, "an added listing needs its one main image"
    ids = psql(socket, "SELECT id FROM credeals.cre_listings ORDER BY id")
    again = Run(socket, *offers)
    assert again.preview()["would_top_up"] == 3
    result = again.write().result()
    assert (result["added_count"], result["topped_up_count"]) == (0, 3), result
    assert psql(socket, "SELECT id FROM credeals.cre_listings ORDER BY id") == ids
    assert psql(socket, "SELECT count(*) FROM credeals.cre_listing_documents") == ["3"]
    for row in offers[0]:
        row["photos"] = ["https://files.test/later.jpg", *row["photos"]]
    Run(socket, *offers).write()
    assert psql(socket, primary) == covers, "a top-up must not replace the main image"


def each_uncertain_new_listing_is_held_for_its_own_reason(socket):
    known = {"sourceKey": SOURCE, "id": "property/known", "foundryPostId": "900"}
    store(socket, "old-active", street="201 Sample Street")
    store(socket, "old-inactive", street="202  SAMPLE street.", status="inactive")
    store(socket, "old-deleted", street="203 Sample Street", deleted=True)
    store(socket, "old-no-city", street="215 Sample Street", city=None)
    store(socket, "old-no-state", street="216 Sample Street", state=" ")
    store(socket, "old-no-address", street=None)
    store(socket, "other-city", street="217 Sample Street", city="Raleigh")
    store(socket, "other-state", street="218 Sample Street", state="SC")
    store(socket, "known", street="204 Sample Street", raw=known)
    store(socket, "history", street="205 Sample Street",
          raw={"foundryActivePeerObservations": [{"foundryPostId": "901"}]})
    store(socket, "other-broker", street="206 Sample Street", slug="hanley")
    store(socket, "renamed", street="7 Elsewhere Road", raw={**known, "foundryPostId": "207"})
    store(socket, "gone", street="8 Elsewhere Road", status="off_market")
    store(socket, "removed", street="9 Elsewhere Road", deleted=True)
    psql(socket, f"""INSERT INTO credeals.cre_source_index (brokerage_id,external_id,source_key,url,soft_deleted)
SELECT id,'property/index-retired','{SOURCE}','https://www.foundrycommercial.com/property/index-retired/',true
FROM credeals.cre_brokerages WHERE slug='{SOURCE}'""")
    disagree = offer("disagree", 208, "sale", "lease")
    disagree[1]["street"] = "999 Different Street"
    before = psql(socket, "SELECT to_jsonb(l)::text FROM credeals.cre_listings l ORDER BY id")
    run = Run(
        socket, offer("dup-active", 201, "sale"), offer("dup-inactive", 202, "sale"), offer("dup-deleted", 203, "lease"),
        offer("suite-known", 204, "sale"), offer("suite-history", 205, "sale"), offer("own-broker", 206, "sale"),
        offer("same-post", 207, "sale"), disagree, offer("no-address", 209, "sale", street=""),
        offer("gone", 210, "sale"), offer("removed", 211, "sale"), offer("index-retired", 212, "sale"),
        offer("suite-one", 213, "sale", street="50 Shared Street"), offer("suite-two", 214, "sale", street="50 Shared Street"),
        offer("dup-no-city", 215, "sale"), offer("dup-no-state", 216, "sale"),
        offer("new-city", 217, "sale"), offer("new-state", 218, "sale"),
    )
    held = {
        "dup-active": "possible_duplicate", "dup-inactive": "possible_duplicate", "dup-deleted": "possible_duplicate",
        "dup-no-city": "possible_duplicate", "dup-no-state": "possible_duplicate",
        "same-post": "competing_owner", "index-retired": "competing_owner",
        "disagree": "insufficient_corroboration", "no-address": "insufficient_corroboration",
        "gone": "not_currently_active", "removed": "not_currently_active",
    }
    added = {"suite-known", "suite-history", "own-broker", "suite-one", "suite-two", "new-city", "new-state"}
    preview = run.preview()
    result = run.write().result()
    receipt = run.receipt()["receipt"]
    actual = {item["external_id"].removeprefix("property/"): item["reason"] for item in receipt["held"]}
    assert actual == held, actual
    assert {item["external_id"].removeprefix("property/") for item in receipt["written"]} == added
    assert preview["held"] == receipt["held"], "the preview must report the same holds"
    assert [item["external_id"] for item in preview["would_add"]] == [item["external_id"] for item in receipt["written"]]
    assert (preview["staged"], preview["would_top_up"]) == (18, 0)
    assert result["added_count"] + result["topped_up_count"] + result["database_held_count"] == 18
    after = psql(socket, "SELECT to_jsonb(l)::text FROM credeals.cre_listings l ORDER BY id")
    assert set(before) <= set(after) and len(after) == len(before) + len(added), "a stored listing changed"


def interrupted_write_saves_nothing_and_reruns_once(socket):
    run = Run(socket, offer("interrupted", 301, "sale"))
    psql(socket, """CREATE FUNCTION public.stop_receipt() RETURNS trigger LANGUAGE plpgsql AS
$$ BEGIN RAISE EXCEPTION 'made-up interruption'; END $$;
CREATE TRIGGER stop_receipt BEFORE INSERT ON credeals.cre_scrape_jobs FOR EACH ROW EXECUTE FUNCTION public.stop_receipt();""")
    refused(run.write)
    psql(socket, "DROP TRIGGER stop_receipt ON credeals.cre_scrape_jobs; DROP FUNCTION public.stop_receipt();")
    assert count(socket) == 0
    assert psql(socket, "SELECT count(*) FROM credeals.cre_listing_images") == ["0"]
    assert run.write().result()["added_count"] == 1
    assert count(socket) == 1


def change_before_readback_is_loud(socket):
    run = Run(socket, offer("changed", 401, "sale")).write()
    psql(socket, "UPDATE credeals.cre_listings SET title='separate change'")
    refused(run.result)


def switched_off_holds_every_first_sighting(socket):
    store(socket, "old", street="501 Sample Street")
    before = listings(socket)
    run = Run(socket, offer("off-new", 502, "sale"), offer("off-duplicate", 501, "lease"), admit=False).write()
    receipt = run.receipt()["receipt"]
    assert receipt == {
        "sourceKey": SOURCE, "generationId": "foundry-first-seen", "artifactSha256": run.binding["artifact_sha256"],
        "written": [], "held": [{"external_id": f"property/{key}", "reason": "first_seen"} for key in ("off-duplicate", "off-new")],
    }
    result = run.result()
    assert result["first_seen_count"] == 2 and "added_count" not in result
    assert listings(socket) == before


CASES = (
    new_listings_are_added_once_and_topped_up_later,
    each_uncertain_new_listing_is_held_for_its_own_reason,
    interrupted_write_saves_nothing_and_reruns_once,
    change_before_readback_is_loud,
    switched_off_holds_every_first_sighting,
)


def main():
    with disposable_cluster() as socket:
        bootstrap(socket)
        for case in CASES:
            reset(socket)
            case(socket)
            print("passed:", case.__name__.replace("_", " "))


if __name__ == "__main__":
    main()
