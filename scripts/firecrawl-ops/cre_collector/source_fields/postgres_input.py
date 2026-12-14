"""Recognize text that PostgreSQL UTF-8 text and JSONB cannot represent."""

import json
import re

_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def has_invalid_text(value):
    """Check decoded text without interpreting a literal backslash escape."""
    return _INVALID_TEXT.search(value) is not None


def replace_invalid_text(value):
    """Keep readable diagnostic text without encoding invalid characters."""
    return _INVALID_TEXT.sub("\ufffd", value)


def has_invalid_json_text(value):
    """Check keys and string values without changing source evidence."""
    if isinstance(value, str):
        return has_invalid_text(value)
    if isinstance(value, dict):
        return any(
            has_invalid_json_text(key) or has_invalid_json_text(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(has_invalid_json_text(item) for item in value)
    return False


# These columns are optional and use COALESCE-keep or a merge of extra-facts.
# Keep ids, URLs, titles, locations, children and freshness/control inputs exact.
_PROSE_COLUMNS = {
    "description": "description",
    "markdown": "markdown",
    "zoning": "zoning",
    "market": "market",
    "submarket": "submarket",
    "property_subtype": "propertySubtype",
    "tenant_name": "tenantName",
    "guarantor": "guarantor",
    "power_service": "powerService",
}
_RAW_PROSE = (*_PROSE_COLUMNS.values(), "note")
_STAGE_TEXT_ARRAYS = ("highlights", "amenities")


# Raw-data JSONPath selectors can see these members through arbitrary objects.
_RAW_RECURSIVE_CONTROL = frozenset(
    {
        "cbreDealflowShortfallObservations",
        "colliersMain",
        "daumPostId",
        "daumUnknownTenure",
        "detailError",
        "detailObservedWithChildPreservation",
        "detailObservedWithContactPreservation",
        "detailUnavailable",
        "essexWordpressPage",
        "freshnessProvenance",
        "id",
        "lyonStahlPostId",
        "preserveChildCollections",
        "preserveContactCollections",
        "preserveExistingMarkdown",
        "sourceKey",
        "wordpressRecord",
    }
)


def _project_raw_facts(value):
    """Keep JSON structure and valid keys in the optional raw facts bag."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in _RAW_RECURSIVE_CONTROL:
                if has_invalid_json_text(item):
                    raise ValueError(
                        "unrepresentable PostgreSQL text in raw fact control"
                    )
                result[key] = item
            elif not isinstance(key, str) or not has_invalid_text(key):
                result[key] = _project_raw_facts(item)
            elif isinstance(item, (dict, list, tuple)):
                # Recursive SQL guards can see through object keys. Do not
                # drop an unknown subtree that may carry a guard.
                raise ValueError("unrepresentable key in staged raw fact subtree")
        return result
    if isinstance(value, list):
        return [_project_raw_facts(item) for item in value]
    if isinstance(value, str) and has_invalid_text(value):
        # Preserve the string type and all the source characters in an
        # escaped representation. No malformed key is ever renamed.
        return json.dumps(value, ensure_ascii=True)
    return value


def project_raw_display_fields(raw):
    """Project optional prose and string arrays, leaving raw evidence on disk."""
    if not isinstance(raw, dict):
        return raw
    projected = raw
    for field in (
        *_RAW_PROSE,
        *_STAGE_TEXT_ARRAYS,
        "extraFacts",
        "primary",
        "secondary_pass",
    ):
        if field not in raw:
            continue
        original = raw[field]
        if field in ("primary", "secondary_pass"):
            value = project_raw_display_fields(original)
        elif field in _RAW_PROSE:
            value = (
                replace_invalid_text(original)
                if isinstance(original, str)
                else original
            )
        elif (
            field == "extraFacts"
            and isinstance(original, dict)
            and has_invalid_json_text(original)
        ):
            value = _project_raw_facts(original)
        elif (
            field in _STAGE_TEXT_ARRAYS
            and isinstance(original, list)
            and all(isinstance(item, str) for item in original)
        ):
            # In raw evidence keep the array positions and every valid string.
            value = [replace_invalid_text(item) for item in original]
        else:
            continue
        if value != original:
            if projected is raw:
                projected = dict(raw)
            projected[field] = value
    # SharpLaunch's original feed prose is also carried in the raw listing.
    # Its IDs, URLs, and every other native field stay outside this projection.
    native = raw.get("rawSharpLaunch")
    if raw.get("sourceKey") == "avison-young" and isinstance(native, dict):
        native_prose = {
            field: replace_invalid_text(value)
            for field in ("description", "meta_description")
            if isinstance(value := native.get(field), str) and has_invalid_text(value)
        }
        if native_prose:
            projected = {**projected, "rawSharpLaunch": {**native, **native_prose}}
    return projected


def normalized_display_changes(row):
    """Return only the normalized optional fields PostgreSQL would reject."""
    changes = {}
    for field in _PROSE_COLUMNS:
        value = row.get(field)
        if isinstance(value, str) and has_invalid_text(value):
            changes[field] = None
    for field in _STAGE_TEXT_ARRAYS:
        value = row.get(field)
        if isinstance(value, list) and has_invalid_json_text(value):
            # The upsert replaces the whole array. Keep a prior complete array.
            changes[field] = None
    facts = row.get("extra_facts")
    if isinstance(facts, dict) and has_invalid_json_text(facts):
        # A top-level fact is replaced as a unit by the JSONB merge. Omit
        # malformed facts so valid nested values already stored survive.
        changes["extra_facts"] = {
            key: item
            for key, item in facts.items()
            if not has_invalid_json_text(key) and not has_invalid_json_text(item)
        } or None
    return changes


def project_stage_display_fields(row):
    """Prepare a staged copy, leaving the observed input untouched."""
    projected = {**row, **normalized_display_changes(row)}
    if "raw_data" in row:
        projected["raw_data"] = project_raw_display_fields(row["raw_data"])
    return projected
