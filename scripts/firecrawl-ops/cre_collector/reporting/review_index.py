"""Index a private collector JSON artifact for offline review."""

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

from buildout_observation_io import read_consistent

SOURCE_POLICY = Path(__file__).resolve().parents[1] / "data" / "cre-source-policy.json"
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
MAX_POINTERS_PER_ENTRY = 128
HOLD_ARRAYS = (
    "held",
    "heldOccurrences",
    "heldInventoryObservations",
    "heldDetailObservations",
)
REPORTED_COUNTS = (
    "listingsCollected",
    "totalAvailableOnSource",
    "requested",
    "attempted",
    "returned",
    "failed",
    "notAttempted",
)


def _private_identity(path):
    info = path.lstat()
    if (
        os.name != "posix"
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or not 0 < info.st_size <= MAX_ARTIFACT_BYTES
    ):
        raise ValueError(
            "expected an owner-private regular artifact within the size limit"
        )
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_artifact(path):
    before = _private_identity(path)
    raw = read_consistent(path, before[2])
    if _private_identity(path) != before or len(raw) != before[2]:
        raise ValueError("artifact changed during read")
    return raw


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON member")
    return value


def _invalid_constant(_value):
    raise ValueError("invalid JSON number")


def _arrays_at(value, path, keys):
    if isinstance(value, dict):
        for key in keys:
            array = value.get(key)
            if isinstance(array, list) and array:
                yield {"pointer": f"{path}/{key}", "count": len(array)}


def _evidence_arrays(source, path):
    yield from _arrays_at(
        source,
        path,
        ("retainedObservations", "jllInvestorHeldObservations", *HOLD_ARRAYS),
    )
    yield from _arrays_at(
        source.get("currentInventoryProof"),
        f"{path}/currentInventoryProof",
        HOLD_ARRAYS,
    )
    retained = source.get("retainedObservations")
    if isinstance(retained, list):
        for index, observation in enumerate(retained):
            item_path = f"{path}/retainedObservations/{index}"
            yield from _arrays_at(observation, item_path, HOLD_ARRAYS)
            evidence = (
                observation.get("evidence") if isinstance(observation, dict) else None
            )
            if isinstance(evidence, dict):
                yield from _arrays_at(
                    evidence.get("sourceObservation"),
                    f"{item_path}/evidence/sourceObservation",
                    HOLD_ARRAYS,
                )


def review_index(path):
    """Read exact local artifact bytes and return only reviewer-facing coordinates."""
    raw = _read_artifact(path)
    artifact = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
    )
    meta = artifact.get("runMeta") if isinstance(artifact, dict) else None
    if (
        not isinstance(meta, dict)
        or meta.get("mode") not in ("full", "monitor", "partial", "observe", "enrich")
        or not isinstance(artifact.get("sources"), list)
        or not isinstance(artifact.get("listings"), list)
    ):
        raise ValueError("expected a standalone collector JSON artifact")
    known_sources = json.loads(SOURCE_POLICY.read_text(encoding="utf-8"))
    entries = []
    unrecognized = 0
    for index, source in enumerate(artifact["sources"]):
        key = source.get("sourceKey") if isinstance(source, dict) else None
        if not isinstance(key, str) or key not in known_sources:
            unrecognized += 1
            continue
        transaction = source.get("transaction")
        pointers = []
        array_count = 0
        for evidence in _evidence_arrays(source, f"/sources/{index}"):
            array_count += 1
            if len(pointers) < MAX_POINTERS_PER_ENTRY:
                pointers.append(evidence)
        entries.append(
            {
                "sourceKey": key,
                "transaction": transaction
                if transaction in ("sale", "lease")
                else None,
                "errorPresent": source.get("error") is not None,
                "truncated": source.get("truncated")
                if type(source.get("truncated")) is bool
                else None,
                "reportedCounts": {
                    name: value
                    for name in REPORTED_COUNTS
                    if type(value := source.get(name)) is int
                    and 0 <= value <= 9_007_199_254_740_991
                },
                "evidenceArrayCount": array_count,
                "evidence": pointers,
            }
        )
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "listingRowCount": len(artifact["listings"]),
        "unrecognizedSourceEntries": unrecognized,
        "sources": entries,
    }


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    usage = "Usage: python3 -m reporting.review_index ARTIFACT"
    if args in (["-h"], ["--help"]):
        print(usage)
        return 0
    if len(args) != 1:
        print(usage, file=sys.stderr)
        return 2
    try:
        report = review_index(Path(args[0]))
    except (OSError, RuntimeError, ValueError):
        print(
            "Review index refused an unreadable, invalid, non-private, or oversized artifact.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
