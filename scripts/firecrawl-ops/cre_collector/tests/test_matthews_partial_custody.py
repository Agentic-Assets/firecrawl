import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cre_checkpoint_refresh as refresh
import cre_partial_page_custody as custody
from matthews_partial import checkpoint, worker
from tests.test_matthews_partial_checkpoint import artifact


def sealed_claims(root, ids, target):
    data = artifact()
    observations = data["sources"][0]["retainedObservations"]
    completed = observations.pop()
    for identity in ids:
        item = copy.deepcopy(completed)
        url = f"https://www.matthews.com/properties/{identity}"
        item["observation"].update(id=identity, url=url, canonicalUrl=url)
        observations.append(item)
    original = root / "rejected" / "matthews.json"
    original.parent.mkdir(parents=True)
    raw = json.dumps(data).encode()
    original.write_bytes(raw)
    original.chmod(0o600)
    attempt = {"number": 1, "rc": 1, "started_at": "2026-11-06T23:59:00Z", "finished_at": "2026-11-07T00:02:00Z",
               "rejected_artifact": "rejected/matthews.json", "rejected_artifact_sha256": hashlib.sha256(raw).hexdigest()}
    source = {"attempts": [attempt]}
    manifest = {"run_id": "fixture", "started_at": "2026-11-06T23:58:00Z", "collector_git_sha": "a"*40,
                "collector_git_dirty": False, "preflight": {"database_target": {"algorithm": "sha256", "value": target}},
                "scope": {}, "sources": {"matthews": source},
                "config": {"transactions": ["sale", "lease"], "max_items": 0, "additive": True,
                           "mark_missing": False, "status_activation": False, "sources": ["matthews"]}}
    def git():
        return manifest["collector_git_sha"], False
    candidate = checkpoint.prepare_candidate(root, manifest, attempt, git_identity=git)
    attempt["matthews_partial_candidate"] = {**candidate, "state": "sealed_unadmitted"}
    source["artifact"] = {"sha256": candidate["gate_sha256"], "matthews_partial": True}
    path = root / candidate["gate_path"]
    report = {"generated_for_artifact": str(path), "per_source": {"matthews": {
        "current_active": len(ids), "verdict": "hold", "reason": "source pass error: matthews_partial_incomplete",
        "mark_missing_safe": False}}, "summary": {"mode": "live", "torow_errors": 0, "baseline_updated": False,
        "baseline_update_sources": [], "hold_sources": ["matthews"]}}
    aggregate = copy.deepcopy(report)
    proof = checkpoint.admit_gate(path, root, manifest, report, git_identity=git, target_sha256=target, phase="source")
    source["gate"] = {"current_inventory_proof": proof}
    checkpoint.admit_gate(path, root, manifest, aggregate, git_identity=git, target_sha256=target, phase="aggregate")
    return path, {"manifest": manifest, "source_report": report, "aggregate_report": aggregate,
                  "binding": proof, "attempt_id": "d"*32}


class MatthewsPartialCustodyTests(unittest.TestCase):
    def test_gate_file_swaps_rejected_before_the_next_phase_or_use(self):
        for phase in ("source", "aggregate"):
            for path_key in ("original_path", "path", "gate_path"):
                with self.subTest(phase=phase, file=path_key), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve() / "fixture"
                    path, envelope = sealed_claims(root, ["example"], "b"*64)
                    source = envelope["manifest"]["sources"]["matthews"]
                    affected = root / source["attempts"][0]["matthews_partial_candidate"][path_key]
                    admit = checkpoint._admit_report

                    def swap(artifact, manifest, report, current, proof, *, phase=phase, affected=affected, admit=admit):
                        admit(artifact, manifest, report, current, proof)
                        if current == phase:
                            affected.write_bytes(affected.read_bytes() + b" ")

                    with patch.object(checkpoint, "_admit_report", side_effect=swap) as mocked:
                        with self.assertRaisesRegex(ValueError, "evidence changed"):
                            worker.context(path, envelope, code_sha="a"*40, dirty=False,
                                           target_sha256="b"*64, attempt_id="d"*32)
                        self.assertEqual(mocked.call_count, 1 if phase == "source" else 2)

    def test_checkpoint_path_and_settled_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = custody.prepare(root, 1, "matthews")
            attempt = {"number": 1, "matthews_partial": state}
            path = root / state["path"]
            header = {"schema": "matthews-partial-pages/v1", "sourceKey": "matthews",
                      "generation": root.name, "attempt": 1}
            payload = (json.dumps(header) + "\n" + json.dumps({"kind": "matthews_detail_outcome"}) + "\n").encode()
            path.write_bytes(payload)
            path.chmod(0o600)
            receipt = {"state": "sealed", "coverage": "unverified", "outcome": "source_error",
                       "sourceKey": "matthews", "generationId": root.name, "attempt": 1,
                       "path": state["path"], "observationRecords": 1, "bytes": len(payload),
                       "sha256": hashlib.sha256(payload).hexdigest()}
            main = root / "main.json"
            main.write_text(json.dumps({"sources": [{"sourceKey": "matthews", "error": "partial",
                                                     "partialCapture": receipt}]}))
            main.chmod(0o600)
            custody.settle(root, attempt, main, "matthews")
            self.assertEqual(state["state"], "sealed_local")
            self.assertEqual(state["coverage"], "unverified")
            custody.prepare(root, 2, "matthews")
            env, _ = refresh.fresh_source_env("matthews", root, attempt_number=2)
            self.assertEqual(env["CRE_MATTHEWS_PARTIAL_PATH"], str(custody.expected_path(root, 2, "matthews")))

    def test_interrupted_attempt_remains_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = custody.prepare(root, 1, "matthews")
            path = root / state["path"]
            path.write_text("partial\n")
            path.chmod(0o600)
            attempt = {"number": 1, "matthews_partial": state, "finished_at": None, "rc": None}
            custody.reconcile(root, {"sources": {"matthews": {"attempts": [attempt]}}}, "matthews")
            self.assertEqual(state["state"], "unverified")
            self.assertTrue(path.exists())
