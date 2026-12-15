"""Source-local consistency proof for staged Transwestern image roles.

This does not authorize deletion or prove source freshness. Callers must bind
the artifact/code and compare the actual retained-parent preimage separately.
"""

import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

_PROPERTY_IMAGE = re.compile(
    r"https://(?:images\.transwestern\.com/f[0-9]+/)?"
    r"s3\.amazonaws\.com/transwestern-property/Images/"
    r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})_([st])\.jpg"
)


def _url(value):
    # Lazy import keeps a future ingest hook free of a module-import cycle.
    from cre_ingest import http_url_or_none

    if not isinstance(value, str) or http_url_or_none(value) != value:
        raise ValueError("invalid Transwestern role URL")
    return value


def _leaves(value):
    pending = [value]
    while pending:
        leaf = pending.pop()
        if not isinstance(leaf, dict):
            raise ValueError("invalid Transwestern raw payload")
        if "sourceKey" in leaf:
            if leaf["sourceKey"] != "transwestern":
                raise ValueError("foreign Transwestern role source")
            yield leaf
        elif set(leaf) == {"primary", "secondary_pass"}:
            pending.extend([leaf["secondary_pass"], leaf["primary"]])
        else:
            raise ValueError("invalid Transwestern duplicate-pass wrapper")


def _template(url):
    parsed = urlsplit(url)
    path = parsed.path
    if parsed.hostname == "images.transwestern.com":
        path = re.sub(r"^/f[0-9]+/transwestern\.com(?=/assets/images/)", "", path)
    elif parsed.hostname != "transwestern.com":
        return False
    return re.fullmatch(
        r"/assets/images/(?:tw_gl\.png|connect-image\.png|transwestern-mapmarker\.png|mail-3\.png"
        r"|comment-icon-1\.png|comment-icon-green\.png)",
        path,
    ) is not None


def _leaf_proof(leaf, row):
    if (
        not isinstance(leaf.get("id"), str)
        or leaf["id"].strip() != row["external_id"]
        or leaf.get("url") != row["source_url"]
        or leaf.get("canonicalUrl") != row["canonical_url"]
        or leaf.get("transwesternPhotoRoleVersion") != "v1"
        or leaf.get("detailError") is not None
    ):
        raise ValueError("Transwestern role identity/version/detail mismatch")
    try:
        observed = datetime.fromisoformat(leaf["detailObservedAt"].replace("Z", "+00:00"))
        if observed.tzinfo is None:
            raise ValueError("missing timezone")
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError("Transwestern role detail observation missing") from exc
    provenance = leaf.get("freshnessProvenance")
    if (
        not isinstance(provenance, dict)
        or provenance.get("method") != "transwestern_detail_page"
        or provenance.get("cacheDisposition") not in ("live", "generation_cache")
    ):
        raise ValueError("Transwestern role detail provenance missing")
    photos = leaf.get("photos", [])
    if not isinstance(photos, list):
        raise ValueError("invalid Transwestern leaf photos")
    photos = [_url(url) for url in photos]
    evidence = leaf.get("transwesternExcludedPhotoEvidence")
    entries = []
    if evidence is not None:
        if (
            not isinstance(evidence, dict)
            or set(evidence) != {"schema", "entries"}
            or evidence["schema"] != "transwestern-photo-role-v1"
            or not isinstance(evidence["entries"], list)
        ):
            raise ValueError("invalid Transwestern exclusion schema")
        for entry in evidence["entries"]:
            if not isinstance(entry, dict) or set(entry) != {"url", "role", "basis"}:
                raise ValueError("invalid Transwestern exclusion entry")
            url = _url(entry["url"])
            pair = (entry["role"], entry["basis"])
            if pair == ("template_resource", "existing_source_template_policy"):
                valid = _template(url)
            elif pair == ("broker_portrait", "parsed_contact_avatar"):
                contacts = leaf.get("contactsDetailed", [])
                valid = isinstance(contacts, list) and any(
                    isinstance(contact, dict)
                    and contact.get("avatarUrl") == url
                    and any(isinstance(contact.get(key), str) and contact[key].strip()
                            for key in ("name", "profileUrl", "email", "phone"))
                    for contact in contacts
                )
            else:
                valid = False
            if not valid or url in photos:
                raise ValueError("unproved or retained Transwestern exclusion")
            entries.append(dict(entry))
    primary = leaf.get("transwesternPrimaryPhotoEvidence")
    if primary is not None:
        if (
            not isinstance(primary, dict)
            or set(primary) != {"url", "basis"}
            or primary["basis"] not in ("provider_feed", "property_gallery", "property_detail_rendition")
            or not photos
            or primary["url"] != photos[0]
        ):
            raise ValueError("invalid Transwestern primary witness")
        if primary["basis"] != "property_gallery":
            feed = leaf.get("rawTranswesternFeed")
            feed_image = feed.get("PropertyImage") if isinstance(feed, dict) else None
            if not isinstance(feed_image, str):
                raise ValueError("Transwestern primary feed reference mismatch")
            feed_url = _url(urljoin("https://transwestern.com", " ".join(feed_image.split())))
            if primary["basis"] == "provider_feed":
                if feed_url != primary["url"]:
                    raise ValueError("Transwestern primary feed reference mismatch")
            else:
                thumbnail = _PROPERTY_IMAGE.fullmatch(feed_url)
                detail = _PROPERTY_IMAGE.fullmatch(primary["url"])
                if not thumbnail or not detail or (thumbnail[2], detail[2]) != ("s", "t") or thumbnail[1] != detail[1]:
                    raise ValueError("Transwestern primary rendition does not match the thumbnail asset")
        primary = dict(primary)
    return photos, entries, primary


def _shared_detail_binding(leaf, transaction):
    provenance = leaf["freshnessProvenance"]
    generation = provenance.get("generationId")
    facts = leaf.get("transwesternBuildingFacts")
    body = facts.get("bodySha256") if isinstance(facts, dict) else None
    feed = leaf.get("rawTranswesternFeed")
    fields = ("PageUrl", "BuildingName", "FullAddress", "City", "State", "ZipCode")
    identity = tuple(feed.get(field) for field in fields) if isinstance(feed, dict) else ()
    if (
        leaf.get("transactionMode") != transaction
        or leaf.get("transactionType") != "Sale/Lease"
        or leaf.get("transwesternBucket") != "Sale or Lease"
        or provenance.get("detailScope") != "detail_page"
        or not isinstance(generation, str)
        or not generation.strip()
        or not isinstance(body, str)
        or not re.fullmatch(r"[a-f0-9]{64}", body)
        or facts.get("sourceUrl") != leaf["url"]
        or facts.get("observedAt") != leaf["detailObservedAt"]
        or leaf["id"] == "-"
        or not identity
        or any(not isinstance(value, str) or not value.strip() for value in identity)
        or identity[0] != leaf["id"]
    ):
        raise ValueError("invalid Transwestern shared detail binding")
    return generation, leaf["detailObservedAt"], body, identity


def role_proof(row):
    """Validate all owned raw passes and return only final staged role evidence."""
    if (
        not isinstance(row, dict)
        or row.get("slug") != "transwestern"
        or not isinstance(row.get("external_id"), str)
        or not row["external_id"]
        or row["external_id"].strip() != row["external_id"]
    ):
        raise ValueError("invalid canonical Transwestern staged identity")
    for field in ("source_url", "canonical_url"):
        parsed = urlsplit(_url(row.get(field)))
        if (
            parsed.hostname not in {"transwestern.com", "www.transwestern.com"}
            or not parsed.path.startswith("/property/")
            or not parsed.path[len("/property/"):].strip("/")
        ):
            raise ValueError("foreign Transwestern detail URL scope")
    images = row.get("images")
    if not isinstance(images, list) or any(
        not isinstance(image, dict) or type(image.get("isPrimary")) is not bool
        for image in images
    ):
        raise ValueError("invalid Transwestern staged images")
    retained = {_url(image.get("url")) for image in images}
    primaries = [image["url"] for image in images if image["isPrimary"]]
    if len(primaries) != (1 if images else 0):
        raise ValueError("ambiguous Transwestern staged primary")
    leaf_photos = set()
    excluded = {}
    selected = None
    live_detail = []
    shared_detail = []
    for leaf in _leaves(row.get("raw_data")):
        photos, entries, primary = _leaf_proof(leaf, row)
        if leaf["freshnessProvenance"]["cacheDisposition"] == "generation_cache":
            shared_detail.append(leaf)
        else:
            live_detail.append(leaf)
        leaf_photos.update(photos)
        if primary and primaries == [primary["url"]] and selected is None:
            selected = primary
        for entry in entries:
            if entry["url"] in retained:
                continue
            prior = excluded.get(entry["url"])
            if prior is not None and prior != entry:
                raise ValueError("conflicting Transwestern exclusion roles")
            excluded[entry["url"]] = entry
    if shared_detail and (
        len(shared_detail) != 1
        or len(live_detail) != 1
        or _shared_detail_binding(shared_detail[0], "lease") != _shared_detail_binding(live_detail[0], "sale")
    ):
        raise ValueError("Transwestern shared detail lacks an exact live sale observation")
    if retained != leaf_photos:
        raise ValueError("Transwestern staged/leaf photo membership differs")
    return {"excluded": list(excluded.values()), "primary": selected}
