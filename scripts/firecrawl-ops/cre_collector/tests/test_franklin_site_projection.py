import hashlib
import json
import os

import pytest

from cre_franklin_site_projection import project


def artifact(transaction="sale", offer_type="FOR_SALE"):
    html = (f'<article data-listing-card="true" data-listing-id="12345678-1234-5123-8123-123456789abc" '
            f'data-offer-type="{offer_type}"><a href="/properties/for-{transaction}/a">A</a></article>')
    attrs = {"data-listing-card": "true", "data-listing-id": "12345678-1234-5123-8123-123456789abc", "data-offer-type": offer_type}
    page = {"schema": "franklin-street-page-observation-v1", "coverage": "partial_unknown", "transaction": transaction,
            "sourceUrl": f"https://franklinst.com/properties/for-{transaction}/", "observedAt": "2026-11-04T12:00:01Z",
            "decodedHtmlSha256": hashlib.sha256(html.encode()).hexdigest(), "cards": [{"attributes": attrs, "html": html}],
            "decodedHtml": html, "httpStatus": 200, "contentType": "text/html"}
    return {"runMeta": {"mode": "full", "startedAt": "2026-11-04T12:00:00Z", "finishedAt": "2026-11-04T12:00:02Z",
                        "freshness": {"generationId": "run-1"}},
            "sources": [{"sourceKey": "franklin-street", "transaction": transaction, "error": "failed",
                         "retainedObservations": [page]}],
            "listings": [], "brokers": [], "totalListings": 0}


def test_projection_bridges_exact_private_bytes():
    raw = json.dumps(artifact()).encode()
    result = project(raw, "run-1", {"PATH": os.environ["PATH"]})
    assert result["artifact_sha256"] == hashlib.sha256(raw).hexdigest()
    assert len(result["projection"]["listings"]) == 1
    assert result["projection"]["listings"][0]["franklinSiteGenerationId"] == "run-1"


def test_projection_stages_explicit_sublease_with_retained_source_offer():
    from cre_franklin_site_sql import stage

    raw = json.dumps(artifact("lease", "SUBLEASE")).encode()
    projection = project(raw, "run-1", {"PATH": os.environ["PATH"]})["projection"]
    assert projection["coverage"] == "partial_unknown"
    assert projection["held"] == []
    staged = stage(projection["listings"])
    assert staged[0]["external_id"] == "franklin-site:lease:12345678-1234-5123-8123-123456789abc"
    assert staged[0]["transaction_type"] == "lease"
    assert staged[0]["observation"]["card"]["attributes"]["data-offer-type"] == "SUBLEASE"


def test_projection_rejects_changed_hash_and_invalid_generation():
    value = artifact()
    value["sources"][0]["retainedObservations"][0]["decodedHtmlSha256"] = "0" * 64
    result = project(json.dumps(value).encode(), "run-1", {"PATH": os.environ["PATH"]})["projection"]
    assert result["listings"] == [] and result["held"][0]["card"]["reason"] == "page_validation_refused"
    with pytest.raises(ValueError):
        project(b"{}", "../bad", {"PATH": os.environ["PATH"]})

def test_two_maximum_pages_survive_aggregate_artifact_limit():
    value = artifact()
    first = value["sources"][0]["retainedObservations"][0]
    suffix = "x" * (8 * 1024 * 1024 - len(first["decodedHtml"].encode()))
    first["decodedHtml"] += suffix
    first["decodedHtmlSha256"] = hashlib.sha256(first["decodedHtml"].encode()).hexdigest()
    second = json.loads(json.dumps(first))
    old_html = second["cards"][0]["html"]
    new_html = old_html.replace('data-offer-type="FOR_SALE"', 'data-offer-type="FOR_LEASE"').replace(
        "/properties/for-sale/a", "/properties/for-lease/a")
    second["decodedHtml"] = new_html + "x" * (8 * 1024 * 1024 - len(new_html.encode()))
    second["decodedHtmlSha256"] = hashlib.sha256(second["decodedHtml"].encode()).hexdigest()
    second["transaction"] = "lease"
    second["sourceUrl"] = "https://franklinst.com/properties/for-lease/"
    second["cards"][0]["html"] = new_html
    second["cards"][0]["attributes"]["data-offer-type"] = "FOR_LEASE"
    value["sources"].append({"sourceKey": "franklin-street", "transaction": "lease", "error": "failed",
                             "retainedObservations": [second]})
    raw = json.dumps(value).encode()
    assert len(raw) > 16 * 1024 * 1024
    output = project(raw, "run-1", {"PATH": os.environ["PATH"]})["projection"]
    assert len(output["listings"]) == 2
    assert len(output["identityUncertainty"]["reusedSiteIds"]) == 1
    assert output["listings"][0]["franklinSiteObservation"]["card"] == first["cards"][0]


def test_maximum_page_and_large_buildout_peer_remain_in_mixed_projection():
    value = artifact()
    page = value["sources"][0]["retainedObservations"][0]
    page["decodedHtml"] += "x" * (8 * 1024 * 1024 - len(page["decodedHtml"].encode()))
    page["decodedHtmlSha256"] = hashlib.sha256(page["decodedHtml"].encode()).hexdigest()
    peer = {"sourceKey": "franklin-street", "transactionMode": "lease", "id": "123", "rawBuildout": "y" * (65 * 1024 * 1024)}
    value["sources"].append({"sourceKey": "franklin-street", "transaction": "lease", "supported": True,
                             "truncated": False, "listingsCollected": 1})
    value["listings"] = [peer]
    value["totalListings"] = 1
    raw = json.dumps(value).encode()
    assert len(raw) > 64 * 1024 * 1024
    output = project(raw, "run-1", {"PATH": os.environ["PATH"]})["projection"]
    assert output["buildout"]["listings"] == [peer]
    assert output["buildout"]["pendingListings"] == 1
    assert output["buildout"]["disposition"] == "private_pending_admission"
    assert len(output["listings"]) == 1



def test_oversized_transaction_holds_its_cards_and_keeps_valid_peer(monkeypatch):
    import cre_franklin_site_projection as projection

    value = artifact()
    page = value["sources"][0]["retainedObservations"][0]
    other = json.loads(json.dumps(page))
    other["transaction"] = "lease"
    other["sourceUrl"] = "https://franklinst.com/properties/for-lease/"
    other["decodedHtml"] = other["decodedHtml"].replace("FOR_SALE", "FOR_LEASE").replace("/for-sale/", "/for-lease/")
    other["decodedHtmlSha256"] = hashlib.sha256(other["decodedHtml"].encode()).hexdigest()
    other["cards"][0]["html"] = other["decodedHtml"]
    other["cards"][0]["attributes"]["data-offer-type"] = "FOR_LEASE"
    page["decodedHtml"] += "x" * 10000
    page["decodedHtmlSha256"] = hashlib.sha256(page["decodedHtml"].encode()).hexdigest()
    value["sources"].append({"sourceKey": "franklin-street", "transaction": "lease", "error": "failed",
                             "retainedObservations": [other]})
    monkeypatch.setattr(projection, "MAX_BRIDGE_BYTES", 5000)
    result = project(json.dumps(value).encode(), "run-1", {"PATH": os.environ["PATH"]})["projection"]
    assert [row["transactionMode"] for row in result["listings"]] == ["lease"]
    assert result["held"][0]["transaction"] == "sale"
    assert result["held"][0]["card"]["reason"] == "projection_input_bound"
    assert result["held"][0]["card"]["card"] == page["cards"][0]



def test_invalid_page_holds_raw_cards_while_valid_transaction_continues():
    value = artifact()
    bad = value["sources"][0]["retainedObservations"][0]
    other = json.loads(json.dumps(bad))
    other["transaction"] = "lease"
    other["sourceUrl"] = "https://franklinst.com/properties/for-lease/"
    other["decodedHtml"] = other["decodedHtml"].replace("FOR_SALE", "FOR_LEASE").replace("/for-sale/", "/for-lease/")
    other["decodedHtmlSha256"] = hashlib.sha256(other["decodedHtml"].encode()).hexdigest()
    other["cards"][0]["html"] = other["decodedHtml"]
    other["cards"][0]["attributes"]["data-offer-type"] = "FOR_LEASE"
    bad["decodedHtmlSha256"] = "0" * 64
    value["sources"].append({"sourceKey": "franklin-street", "transaction": "lease", "error": "failed",
                             "retainedObservations": [other]})
    raw = json.dumps(value).encode()
    result = project(raw, "run-1", {"PATH": os.environ["PATH"]})
    assert result["artifact_sha256"] == hashlib.sha256(raw).hexdigest()
    assert [row["transactionMode"] for row in result["projection"]["listings"]] == ["lease"]
    held = result["projection"]["held"]
    assert held[0]["transaction"] == "sale" and held[0]["card"]["reason"] == "page_validation_refused"
    assert held[0]["card"]["card"] == bad["cards"][0]


def test_unknown_worker_settlement_fences_all_pages(monkeypatch):
    import cre_franklin_site_projection as projection
    from source_evidence.document_process import DocumentProcessCleanupUnknown

    def refuse(*args, **kwargs):
        raise DocumentProcessCleanupUnknown("psql outcome unknown: nonzero_exit")

    monkeypatch.setattr(projection, "run", refuse)
    with pytest.raises(DocumentProcessCleanupUnknown):
        project(json.dumps(artifact()).encode(), "run-1", {"PATH": os.environ["PATH"]})
