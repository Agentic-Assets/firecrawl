import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from reporting import review_index


def private_artifact(path, data):
    raw = (
        (json.dumps(data, indent=2) + "\n").encode() if isinstance(data, dict) else data
    )
    path.write_bytes(raw)
    path.chmod(0o600)
    return raw


def test_index_exposes_only_known_sources_and_exact_evidence_coordinates(tmp_path):
    path = tmp_path / "private-path-with-secret.json"
    original = {
        "runMeta": {"mode": "partial", "apiUrl": "https://internal.invalid"},
        "listings": [{"name": "confidential listing title"}],
        "sources": [
            {"sourceKey": "raw-unregistered-secret", "transaction": "sale"},
            {
                "sourceKey": "essex-realty",
                "transaction": "sale",
                "error": "private provider failure text",
                "listingsCollected": 0,
                "totalAvailableOnSource": "not an integer",
                "requested": True,
                "truncated": True,
                "retainedObservations": [{"held": [{"token": "private-token"}]}],
            },
            {
                "sourceKey": "daum-commercial",
                "transaction": "lease",
                "listingsCollected": 1,
                "truncated": False,
                "currentInventoryProof": {
                    "heldInventoryObservations": [["private-held-id"]]
                },
            },
            {
                "sourceKey": "berger-commercial",
                "transaction": ["private-invalid-transaction"],
                "retainedObservations": [
                    {"evidence": {"sourceObservation": {"heldOccurrences": [7]}}}
                ],
            },
        ],
    }
    raw = private_artifact(path, original)
    report = review_index.review_index(path)
    assert report == {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "listingRowCount": 1,
        "unrecognizedSourceEntries": 1,
        "sources": [
            {
                "sourceKey": "essex-realty",
                "transaction": "sale",
                "errorPresent": True,
                "truncated": True,
                "reportedCounts": {"listingsCollected": 0},
                "evidenceArrayCount": 2,
                "evidence": [
                    {"pointer": "/sources/1/retainedObservations", "count": 1},
                    {"pointer": "/sources/1/retainedObservations/0/held", "count": 1},
                ],
            },
            {
                "sourceKey": "daum-commercial",
                "transaction": "lease",
                "errorPresent": False,
                "truncated": False,
                "reportedCounts": {"listingsCollected": 1},
                "evidenceArrayCount": 1,
                "evidence": [
                    {
                        "pointer": "/sources/2/currentInventoryProof/heldInventoryObservations",
                        "count": 1,
                    }
                ],
            },
            {
                "sourceKey": "berger-commercial",
                "transaction": None,
                "errorPresent": False,
                "truncated": None,
                "reportedCounts": {},
                "evidenceArrayCount": 2,
                "evidence": [
                    {"pointer": "/sources/3/retainedObservations", "count": 1},
                    {
                        "pointer": "/sources/3/retainedObservations/0/evidence/sourceObservation/heldOccurrences",
                        "count": 1,
                    },
                ],
            },
        ],
    }
    assert path.read_bytes() == raw


def test_pointer_output_is_bounded_and_still_counts_additional_groups(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(review_index, "MAX_POINTERS_PER_ENTRY", 2)
    path = tmp_path / "observation-part.json"
    private_artifact(
        path,
        {
            "runMeta": {"mode": "observe"},
            "listings": [],
            "sources": [
                {
                    "sourceKey": "cushman-wakefield",
                    "retainedObservations": [{"held": [1]}, {"held": [2, 3]}],
                },
            ],
        },
    )
    (source,) = review_index.review_index(path)["sources"]
    assert source["evidenceArrayCount"] == 3
    assert source["evidence"] == [
        {"pointer": "/sources/0/retainedObservations", "count": 2},
        {"pointer": "/sources/0/retainedObservations/0/held", "count": 1},
    ]


@pytest.mark.parametrize(
    "defect", ["public", "symlink", "hardlink", "fifo", "oversized"]
)
def test_rejects_nonprivate_aliased_nonregular_and_oversized_inputs(
    tmp_path, monkeypatch, defect
):
    path = tmp_path / "artifact.json"
    private_artifact(path, {"runMeta": {"mode": "full"}, "sources": [], "listings": []})
    if defect == "public":
        path.chmod(0o644)
    elif defect == "symlink":
        original = path.rename(tmp_path / "original.json")
        path.symlink_to(original)
    elif defect == "hardlink":
        os.link(path, tmp_path / "other.json")
    elif defect == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    else:
        monkeypatch.setattr(review_index, "MAX_ARTIFACT_BYTES", path.stat().st_size - 1)
    with pytest.raises(ValueError, match="owner-private regular artifact"):
        review_index.review_index(path)


def test_refuses_a_file_replaced_after_the_consistent_read(tmp_path, monkeypatch):
    path = tmp_path / "artifact.json"
    raw = private_artifact(
        path, {"runMeta": {"mode": "full"}, "sources": [], "listings": []}
    )
    read_consistent = review_index.read_consistent

    def changed(*args):
        observed = read_consistent(*args)
        replacement = tmp_path / "replacement.json"
        private_artifact(replacement, raw)
        replacement.replace(path)
        return observed

    monkeypatch.setattr(review_index, "read_consistent", changed)
    with pytest.raises(ValueError, match="changed during read"):
        review_index.review_index(path)


@pytest.mark.parametrize(
    "raw", [b"{}", b'{"sources":[],"sources":[]}', b'{"token":NaN}', b"\xff"]
)
def test_cli_refuses_invalid_artifacts_without_echoing_paths_or_contents(tmp_path, raw):
    path = tmp_path / "private-unprintable-path.json"
    private_artifact(path, raw)
    collector = Path(review_index.__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "reporting.review_index", str(path)],
        cwd=collector,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert (
        result.stderr
        == "Review index refused an unreadable, invalid, non-private, or oversized artifact.\n"
    )
