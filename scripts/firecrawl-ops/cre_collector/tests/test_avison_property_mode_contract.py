"""Actual collector/property-mode contracts with all network I/O replaced."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import cre_checkpoint_refresh as refresh
import cre_partial_page_custody as custody
import pytest


COLLECTOR = Path(__file__).resolve().parents[1]
PRELOAD = r"""
import fs from 'node:fs';
import dns from 'node:dns/promises';
import https from 'node:https';
import {EventEmitter} from 'node:events';
import {syncBuiltinESMExports} from 'node:module';
const mode=process.env.AVISON_CONTRACT_CASE;
const calls=[];
globalThis.fetch=async(input,options)=>{
  const u=new URL(String(input));
  if(mode==='non-direct-drain' && u.pathname==='/v2/scrape'){
    const target=new URL(JSON.parse(options.body).url);
    const index=Number((target.hostname+target.pathname).match(/fixture-(?:sale|lease)-(\d)/)?.[1]);
    calls.push({native:target.hostname.endsWith('.sharplaunch.com'),index});
    if(index===1)await new Promise(resolve=>setTimeout(resolve,150));
    const html=index===0
      ? '<html><h1>Access denied</h1><p>captcha</p></html>'
      : '<html><main class="property-detail"><h1>Fixture Property</h1><p>Current property details.</p></main></html>';
    return new Response(JSON.stringify({success:true,data:{rawHtml:html,metadata:{statusCode:200,sourceURL:target.href}}}),
      {headers:{'content-type':'application/json'}});
  }
  if(u.hostname==='www.avisonyoung.us')return new Response(
    "<script>SharpLaunch.PSE.create('0123456789abcdef0123456789abcdef')</script>");
  if(u.hostname!=='pse-api.sharplaunch.com')throw Error('unexpected offline fetch');
  const items=u.searchParams.get('entity')==='website'
    ? ['sale','lease'].flatMap((tx,t)=>[0,1,2].map(i=>({
        id:9001+t*3+i,status:'active',state:'TX',city:'Austin',country:'US',
        address:'100 Fixture Street',name:'Fixture Property',transaction:[tx],
        url:`https://fixture-${tx}-${i}.sharplaunch.com/`,
        external_url:`https://www.avisonyoung.us/properties/fixture-${tx}-${i}`,
        zip:null, team_member_ids:[]})))
    : (mode==='explicit-strict'?[{id:1,name:'Synthetic Contact'}]:[]);
  if(mode==='identity-holds' && u.searchParams.get('entity')==='website'){
    items.push({id:'0123456789abcdef0123456789abcdef',status:'inactive',transaction:['lease'],
      url:'https://[broken.sharplaunch.com/',
      external_url:'https://www.avisonyoung.us/properties/fixture-sale-1?utm_medium=synthetic'});
    items.push({id:9005,status:'inactive',transaction:['sale'],name:'Older owner',
      url:'https://fixture-lease-1.sharplaunch.com:invalid/'});
  }
  return new Response(JSON.stringify({items}),{headers:{'content-type':'application/json'}});
};
dns.lookup=async()=>[{address:'93.184.216.34',family:4}];
https.request=(url,options,callback)=>{
  const req=new EventEmitter();req.setTimeout=()=>req;
  req.destroy=error=>{req.emit('error',error);return req;};
  req.end=()=>queueMicrotask(()=>{
    const native=url.hostname.endsWith('.sharplaunch.com');
    const index=Number((url.hostname+url.pathname).match(/fixture-(?:sale|lease)-(\d)/)?.[1]);
    calls.push({native,index});
    let status=native?200:404;
    let body='<html><main class="property-detail"><h1>Fixture Property</h1>'+
      '<p>Current property details.</p></main></html>';
    if(mode==='reverse-partial')status=native?404:200;
    if(mode==='one-good-404' && index===1)status=404;
    if(mode==='one-good-403' && index===1)status=403;
    if(mode==='identity-holds' && index===0){
      status=200;body='<html><main class="property-detail"><h1>Unrelated Building</h1></main></html>';
    }

    if(mode==='partial-503')status=native?200:503;
    if(mode==='both-404'||mode.startsWith('mixed-')){
      status=404;
      if(index===1&&mode==='mixed-schema'){
        status=200;body='<html><h1>Access denied</h1><p>captcha</p></html>';
      }
      if(index===1&&mode==='mixed-503'&&!native)status=503;
      if(index===1&&mode==='mixed-undefined'){
        req.emit('error',undefined);return;
      }
    }
    const res=new EventEmitter();res.statusCode=status;res.headers={};callback(res);
    res.emit('data',Buffer.from(status===200?body:'Not found'));res.emit('end');
  });return req;
};
syncBuiltinESMExports();
process.on('exit',()=>fs.writeFileSync(process.env.AVISON_CONTRACT_CALLS,
  JSON.stringify(calls),{flag:'wx',mode:0o600}));
"""


def command(preload, output):
    node = shutil.which("node")
    if node is None or not (COLLECTOR / "node_modules/tsx").exists():
        pytest.skip("actual collector contract requires existing Node/tsx dependencies")
    return [
        node,
        "--import",
        "tsx",
        "--import",
        str(preload),
        "collect.ts",
        "--source=avison-young",
        "--transaction=both",
        "--max-items=0",
        "--concurrency=2",
        f"--out={output}",
    ]


def prepare(tmp_path, case):
    preload = tmp_path / "offline.mjs"
    preload.write_text(PRELOAD)
    started = datetime.now(timezone.utc).isoformat()
    base = dict(os.environ, CRE_REQUIRE_FRESH_DETAILS="1")
    env, overrides = refresh.fresh_source_env(
        "avison-young", tmp_path, base=base, generation_started_at=started
    )
    assert "CRE_REQUIRE_FRESH_DETAILS" not in env
    assert overrides["CRE_REQUIRE_FRESH_DETAILS"] == "<unset>"
    assert env["CRE_REQUIRE_FRESH_PROPERTY_DETAILS"] == "1"
    assert env["AVISON_YOUNG_DETAIL_TRANSPORT"] == "direct"
    env.update(
        AVISON_CONTRACT_CASE=case, AVISON_CONTRACT_CALLS=str(tmp_path / "calls.json")
    )
    # Keep transient controls fast without changing their attempt budget.
    env["AVISON_YOUNG_DIRECT_DETAIL_RETRY_MS"] = "0"
    env.pop("AVISON_YOUNG_DETAIL_CONCURRENCY", None)
    if case.startswith("one-good-"):
        env["AVISON_YOUNG_DETAIL_CONCURRENCY"] = "1"
    if case == "explicit-strict":
        env["CRE_REQUIRE_FRESH_DETAILS"] = "1"
    return preload, started, env


def collect(tmp_path, case):
    preload, started, env = prepare(tmp_path, case)
    output = tmp_path / "artifact.json"
    result = subprocess.run(
        command(preload, output),
        cwd=COLLECTOR,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    (tmp_path / "collector.log").write_text(result.stdout + result.stderr)
    return result, output, started, json.loads((tmp_path / "calls.json").read_text())


@pytest.mark.parametrize("case", ["partial-404", "reverse-partial", "partial-503"])
def test_actual_default_property_mode_keeps_partial_alternate_and_degraded_team(
    tmp_path, case
):
    result, output, started, calls = collect(tmp_path, case)
    assert result.returncode == 0, result.stderr
    artifact = refresh.validate_source_artifact(
        output,
        "avison-young",
        started,
        expected_generation_id=tmp_path.name,
        expected_generation_started_at=started,
    )
    assert artifact["property_detail_freshness"] is True
    assert artifact["strict_freshness"] is False
    rows = json.loads(output.read_text())["listings"]
    assert len(rows) == 6
    for row in rows:
        assert row["preserveChildCollections"] is True
        assert row["detailObservedWithChildPreservation"] is True
        assert row["detailWarning"]
        assert not row.get("detailError")
        assert row["freshnessProvenance"]["cacheDisposition"] == "live"
    # Typed404 is already not retried in property mode; transient503 still is.
    assert len(calls) == (24 if case == "partial-503" else 12)
    broken = json.loads(output.read_text())
    broken["listings"][0].pop("detailObservedWithChildPreservation")
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps(broken))
    with pytest.raises(
        refresh.ArtifactValidationError, match="inconsistent child-preservation"
    ):
        refresh.validate_source_artifact(invalid, "avison-young", started)


def test_actual_default_all404_is_terminal_without_artifact(
    tmp_path,
):
    result, output, _started, calls = collect(tmp_path, "both-404")
    assert result.returncode == refresh.AVISON_YOUNG_TERMINAL_404_EXIT_CODE
    assert not output.exists()
    assert len(calls) == 12  # enumerate peers before deciding that all selected details are missing
    assert {call["index"] for call in calls} == {0, 1, 2}


@pytest.mark.parametrize("case,exit_code,retained", [
    ("mixed-schema", 74, False),
    ("mixed-503", 72, True),
    ("mixed-undefined", 73, False),
])
def test_actual_default_mixed_invalid_detail_is_not_terminal404(tmp_path, case, exit_code, retained):
    result, output, _started, _calls = collect(tmp_path, case)
    assert result.returncode == exit_code
    assert output.exists() is retained
    if retained:
        artifact = json.loads(output.read_text())
        assert artifact["runMeta"]["evidenceOnly"] is True
        assert artifact["listings"] == []


def test_actual_explicit_strict_all_urls_requirement_is_unchanged(tmp_path):
    result, output, _started, _calls = collect(tmp_path, "explicit-strict")
    assert result.returncode == refresh.AVISON_YOUNG_TERMINAL_404_EXIT_CODE
    assert not output.exists()


def test_actual_default_terminal_worker_and_coordinator_do_not_ingest_or_resume(
    tmp_path, monkeypatch
):
    preload, started, env = prepare(tmp_path, "both-404")
    for key in (
        "AVISON_CONTRACT_CASE",
        "AVISON_CONTRACT_CALLS",
        "AVISON_YOUNG_DIRECT_DETAIL_RETRY_MS",
    ):
        monkeypatch.setenv(key, env[key])
    monkeypatch.delenv("AVISON_YOUNG_DETAIL_CONCURRENCY", raising=False)
    output = tmp_path / "source.json"
    monkeypatch.setattr(
        refresh, "build_collect_argv", lambda *_a, **_k: command(preload, output)
    )
    rc = refresh.run_cohort_collection_worker(
        "avison-young",
        output,
        run_dir=tmp_path,
        attempt_log=tmp_path / "worker.log",
        attempt_number=1,
        generation_started_at=started,
        page_cap=400,
        concurrency=2,
        transactions=("sale", "lease"),
    )
    assert rc == refresh.COHORT_SETTLED_AVISON_TERMINAL_404_EXIT
    assert not output.exists()
    manifest = refresh.new_manifest(
        tmp_path,
        git_sha="synthetic",
        git_dirty=False,
        sources=("avison-young", "hanley"),
        page_cap=400,
        concurrency=2,
        pipeline=True,
    )
    manifest["sources"]["hanley"]["state"] = "verified"
    sibling = copy.deepcopy(manifest["sources"]["hanley"])
    attempt = {"number": 1, "started_at": started, "temporary_artifact": "source.json"}
    manifest["sources"]["avison-young"]["state"] = "collecting"
    manifest["sources"]["avison-young"]["attempts"].append(attempt)
    monkeypatch.setattr(
        refresh, "_require_completed_group_settlement", lambda _group: None
    )
    monkeypatch.setattr(
        refresh,
        "validate_source_artifact",
        lambda *_a, **_k: pytest.fail("terminal artifact validation attempted"),
    )

    class SettledProcess:
        returncode = rc

        def poll(self):
            return self.returncode

    item = refresh.CohortCollectionProcess(
        source="avison-young",
        process=SettledProcess(),
        log_handle=io.StringIO(),
        tmp_artifact=output,
        attempt=attempt,
        attempt_started_at=started,
        owned_group=object(),
    )
    assert refresh._finalize_cohort_collection(tmp_path, manifest, item) is False
    checkpoint = manifest["sources"]["avison-young"]
    assert checkpoint["state"] == "collect_failed"
    assert checkpoint["artifact"] is None
    assert checkpoint["terminal_collection_failure"]["http_status"] == 404
    assert manifest["sources"]["hanley"] == sibling
    assert not refresh._cohort_needs_collection(
        tmp_path, manifest, "avison-young", attempts_before=0, attempts_this_run=3
    )


@pytest.mark.parametrize("case,exit_code", [
    ("one-good-404", 72),
    ("one-good-403", 74),
])
def test_actual_failed_collector_preserves_validated_peers_in_private_custody(tmp_path, case, exit_code):
    preload, started, env = prepare(tmp_path, case)
    attempt = {"number": 1, "avison-young_partial": custody.prepare(tmp_path, 1, "avison-young")}
    env, _ = refresh.fresh_source_env("avison-young", tmp_path, base=env,
                                      generation_started_at=started, attempt_number=1)
    output = tmp_path / "artifact.json"
    result = subprocess.run(command(preload, output), cwd=COLLECTOR, env=env,
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == exit_code, result.stderr
    data = json.loads(output.read_text())
    assert data["runMeta"]["evidenceOnly"] is True
    assert data["runMeta"]["mode"] == "partial"
    if case == "one-good-404":
        assert {row["id"] for row in data["listings"]} == {"9001", "9003", "9004", "9006"}
        assert all(source["truncated"] for source in data["sources"])
    else:
        assert data["listings"] == []
        assert len(data["sources"]) == 1 and data["sources"][0].get("error")
    receipt = data["sources"][0]["partialCapture"]
    assert receipt["coverage"] == "unverified"
    assert receipt["outcome"] == ("source_returned" if case == "one-good-404" else "source_error")
    assert receipt["observationRecords"] >= 1
    captured_calls = json.loads((tmp_path / "calls.json").read_text())
    control = tmp_path / "without-spool"
    control.mkdir()
    control_result, control_output, _, control_calls = collect(control, case)
    assert control_result.returncode == exit_code
    assert control_output.exists() is (case == "one-good-404")
    assert captured_calls == control_calls
    rejected, _ = refresh.archive_rejected_with_evidence(
        output, tmp_path, {}, "avison-young", attempt)
    assert rejected and (tmp_path / rejected).is_file()
    assert attempt["avison-young_partial"]["state"] == "sealed_local"
    pages = (tmp_path / attempt["avison-young_partial"]["path"]).read_text().splitlines()
    records = [json.loads(page) for page in pages[1:]]
    outcomes = [record for record in records if record["kind"] == "detail_outcomes"]
    details = [record for record in records if record["kind"] == "validated_detail"]
    assert len(outcomes) == (2 if case == "one-good-404" else 1)
    assert len(outcomes) + len(details) == len(records)
    for entry in outcomes:
        items = entry["documents"]
        ids = {"sale": {"9001", "9002", "9003"}, "lease": {"9004", "9005", "9006"}}
        assert {item["id"] for item in items} == ids[entry["transaction"]]
        states = {item["id"]: item["state"] for item in items}
        assert states["9002" if entry["transaction"] == "sale" else "9005"] == (
            "required_detail_404" if case == "one-good-404" else "failed"
        )
        assert states["9003" if entry["transaction"] == "sale" else "9006"] == (
            "validated" if case == "one-good-404" else "unattempted"
        )
        assert set(states.values()) <= {"validated", "required_detail_404", "failed", "unattempted"}
        detail_ids = {str(record["documents"][0]["id"]) for record in details
                      if record["transaction"] == entry["transaction"]}
        assert {identity for identity, state in states.items() if state == "validated"} == detail_ids
    observed = [record["documents"][0] for record in details]
    assert all(row["sourceKey"] == "avison-young" for row in observed)
    assert all(row["freshnessProvenance"]["detailScope"] == "detail_page" for row in observed)
    assert all(str(row["id"]) in {"9001", "9003", "9004", "9006"} for row in observed)
    archived = tmp_path / rejected
    assert archived.stat().st_mode & 0o777 == 0o600
    resumed = {"number": 1, "finished_at": started, "rc": exit_code,
               "avison-young_partial": {"state": "pending", "path": attempt["avison-young_partial"]["path"]}}
    custody.reconcile(tmp_path, {"sources": {"avison-young": {"attempts": [resumed]}}}, "avison-young")
    assert resumed["avison-young_partial"]["state"] == "sealed_local"
    spool = tmp_path / attempt["avison-young_partial"]["path"]
    saved = spool.read_bytes()
    interrupted = {"number": 1, "finished_at": None, "rc": None,
                   "avison-young_partial": {"state": "pending", "path": attempt["avison-young_partial"]["path"]}}
    custody.reconcile(tmp_path, {"sources": {"avison-young": {"attempts": [interrupted]}}}, "avison-young")
    assert interrupted["avison-young_partial"]["state"] == "unverified"
    assert spool.read_bytes() == saved
    spool.write_bytes(saved + b"tamper")
    changed = {"number": 1, "avison-young_partial": {"state": "pending", "path": attempt["avison-young_partial"]["path"]}}
    custody.settle(tmp_path, changed, archived, "avison-young")
    assert changed["avison-young_partial"]["state"] == "unverified"
    with pytest.raises(refresh.ArtifactValidationError):
        refresh.validate_source_artifact(archived, "avison-young", started,
                                         expected_generation_id=tmp_path.name,
                                         expected_generation_started_at=started)


def test_all_missing_details_still_fail_and_publish_only_private_outcomes(tmp_path):
    preload, started, env = prepare(tmp_path, "both-404")
    env["AVISON_YOUNG_DETAIL_CONCURRENCY"] = "1"
    attempt = {"number": 1, "avison-young_partial": custody.prepare(tmp_path, 1, "avison-young")}
    env, _ = refresh.fresh_source_env("avison-young", tmp_path, base=env,
                                      generation_started_at=started, attempt_number=1)
    output = tmp_path / "artifact.json"
    result = subprocess.run(command(preload, output), cwd=COLLECTOR, env=env,
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == refresh.AVISON_YOUNG_TERMINAL_404_EXIT_CODE
    data = json.loads(output.read_text())
    assert data["runMeta"]["evidenceOnly"] is True
    assert data["listings"] == []
    assert all(source.get("error") for source in data["sources"])
    rejected, _ = refresh.archive_rejected_with_evidence(output, tmp_path, {}, "avison-young", attempt)
    assert rejected and attempt["avison-young_partial"]["state"] == "sealed_local"
    records = [json.loads(line) for line in
               (tmp_path / attempt["avison-young_partial"]["path"]).read_text().splitlines()[1:]]
    assert len(records) == 2
    assert all(record["kind"] == "detail_outcomes" for record in records)
    for record in records:
        assert [item["state"] for item in record["documents"]] == [
            "required_detail_404", "required_detail_404", "required_detail_404"
        ]


def test_nondirect_failed_worker_drains_delayed_peer_before_outcome_record(tmp_path):
    preload, started, env = prepare(tmp_path, "non-direct-drain")
    attempt = {"number": 1, "avison-young_partial": custody.prepare(tmp_path, 1, "avison-young")}
    env, _ = refresh.fresh_source_env("avison-young", tmp_path, base=env,
                                      generation_started_at=started, attempt_number=1)
    env["AVISON_YOUNG_DETAIL_TRANSPORT"] = "nondirect"
    env["AVISON_YOUNG_DETAIL_CONCURRENCY"] = "2"
    output = tmp_path / "artifact.json"
    result = subprocess.run(command(preload, output), cwd=COLLECTOR, env=env,
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 74
    data = json.loads(output.read_text())
    assert data["listings"] == [] and len(data["sources"]) == 1 and data["sources"][0].get("error")
    rejected, _ = refresh.archive_rejected_with_evidence(output, tmp_path, {}, "avison-young", attempt)
    assert rejected and attempt["avison-young_partial"]["state"] == "sealed_local"
    records = [json.loads(line) for line in
               (tmp_path / attempt["avison-young_partial"]["path"]).read_text().splitlines()[1:]]
    assert [record["transaction"] for record in records] == ["sale", "sale"]
    assert [record["kind"] for record in records] == ["validated_detail", "detail_outcomes"]
    assert [item["state"] for item in records[-1]["documents"]] == ["failed", "validated", "unattempted"]

def test_identity_holds_publish_private_all_owner_proof_without_optional_spool(tmp_path):
    result, output, started, calls = collect(tmp_path, "identity-holds")
    assert result.returncode == 72, result.stderr
    assert result.stdout == ""
    assert output.stat().st_mode & 0o777 == 0o600
    artifact = json.loads(output.read_text())
    assert artifact["runMeta"]["mode"] == "partial"
    assert artifact["runMeta"]["evidenceOnly"] is True
    assert {row["id"] for row in artifact["listings"]} == {"9003", "9006"}
    assert all(row["rawSharpLaunch"]["zip"] is None for row in artifact["listings"])
    assert all(row["freshnessProvenance"]["generationId"] == tmp_path.name for row in artifact["listings"])
    assert all(row["detailObservedAt"] for row in artifact["listings"])
    assert {call["index"] for call in calls} == {0, 2}
    for source in artifact["sources"]:
        assert source["truncated"] is True
        assert source.get("partialCapture") is None
        proof, = source["retainedObservations"]
        by_reason = {hold["reason"]: hold for hold in proof["held"]}
        assert set(by_reason) == {
            "required_detail_unverified", "conflicting_inventory_owner",
            "shared_detail_url" if source["transaction"] == "sale" else "duplicate_native_id",
        }
        hidden = json.loads(by_reason["conflicting_inventory_owner"]["feedObservation"]["sourceRowJson"])
        assert hidden["status"] == "inactive"
        if source["transaction"] == "sale":
            assert by_reason["conflicting_inventory_owner"]["id"] is None
            assert hidden["id"] == "[REDACTED_API_KEY]"
            assert hidden["url"] == "https://[broken.sharplaunch.com/"
        else:
            assert hidden["url"] == "https://fixture-lease-1.sharplaunch.com:invalid/"
        assert proof["generationId"] == tmp_path.name
        assert proof["inventoryRows"] == 8 and proof["selectedRows"] == 3
        assert len(proof["validatedIds"]) == len(proof["validatedOrdinals"]) == 1
        native, ordinal = proof["validatedIds"][0], proof["validatedOrdinals"][0]
        assert (native, ordinal) == (("9003", 2) if source["transaction"] == "sale" else ("9006", 5))
    assert "0123456789abcdef0123456789abcdef" not in output.read_text() + result.stderr
    with pytest.raises(refresh.ArtifactValidationError, match="runMeta.mode must be"):
        refresh.validate_source_artifact(output, "avison-young", started)
    writer = subprocess.run(
        ["python3", "cre_ingest.py", "--in", str(output)], cwd=COLLECTOR,
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert writer.returncode != 0 and "private source observations" in writer.stderr


@pytest.mark.parametrize("case", ["cross-pass", "same-position", "mismatched-position"])
def test_positive_projection_counts_each_held_source_position_once(tmp_path, case):
    from avison.partition import project

    result, artifact, started, _ = collect(tmp_path, "identity-holds")
    assert result.returncode == 72, result.stderr
    data = json.loads(artifact.read_bytes())
    manifest = {
        "run_id": tmp_path.name, "started_at": started, "collector_git_sha": "a" * 40,
        "collector_git_dirty": False, "config": {
            "sources": ["avison-young"], "transactions": ["sale", "lease"], "max_items": 0,
            "additive": True, "status_activation": False, "mark_missing": False,
        },
    }
    attempt = {
        "number": 1, "rc": 102, "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "rejected_artifact": "rejected/avison-young-attempt-1.json",
    }

    def derived():
        raw = json.dumps(data).encode()
        attempt["rejected_artifact_sha256"] = hashlib.sha256(raw).hexdigest()
        return project(raw, manifest, attempt)

    baseline = derived()
    assert {item["id"] for item in baseline["listings"]} == {"9003", "9006"}
    assert set(baseline["heldProviderIds"]) == {"9001", "9002", "9004", "9005"}
    sale = next(item for item in data["listings"] if item["transactionMode"] == "sale")
    sale_proof, = data["sources"][0]["retainedObservations"]
    lease_proof, = data["sources"][1]["retainedObservations"]
    if case == "cross-pass":
        original = lease_proof["held"][0]["feedObservation"]
        row = json.loads(original["sourceRowJson"])
        row["external_url"] = sale["url"]
        original["sourceRowJson"] = json.dumps(row)
    else:
        native, ordinal = sale_proof["validatedIds"][0], sale_proof["validatedOrdinals"][0]
        original = dict(sale["rawSharpLaunch"])
        if case == "mismatched-position":
            original["id"] = "8"
        observation = {
            **sale_proof["held"][0]["feedObservation"], "sourceRowJson": json.dumps(original),
        }
        sale_proof["held"].append({
            "id": native, "sourceOrdinal": ordinal, "state": "failed", "feedObservation": observation,
        })
    if case == "mismatched-position":
        with pytest.raises(ValueError, match="same source position"):
            derived()
        return
    projected = derived()
    assert {item["transactionMode"] for item in projected["listings"]} == {"lease"}
    assert projected["sourceHeldOccurrences"] == baseline["sourceHeldOccurrences"] + 1


@pytest.mark.parametrize("raw,worker", [(72, 102), (73, 101), (74, 100)])
def test_blocked_worker_receipts_are_source_bound_and_never_admitted(raw, worker):
    assert refresh.AVISON_YOUNG_RAW_BLOCKED_EXITS[raw] == worker
    assert refresh.cohort_exit_proves_settlement("avison-young", worker)
    assert not refresh.cohort_exit_proves_settlement("hanley", worker)
    checkpoint = {"terminal_collection_failure": {"code": refresh.AVISON_YOUNG_BLOCKED_CODES[worker]}}
    assert refresh.has_terminal_collection_failure("avison-young", checkpoint)
    assert not refresh.has_terminal_collection_failure("hanley", checkpoint)

@pytest.mark.parametrize("pipeline", [False, True])
def test_guarded_collection_archives_identity_holds_once_without_admitting(tmp_path, monkeypatch, pipeline):
    preload, started, env = prepare(tmp_path, "identity-holds")
    for key in ("AVISON_CONTRACT_CASE", "AVISON_CONTRACT_CALLS", "AVISON_YOUNG_DIRECT_DETAIL_RETRY_MS"):
        monkeypatch.setenv(key, env[key])
    manifest = refresh.new_manifest(
        tmp_path, git_sha="synthetic", git_dirty=False, sources=("avison-young", "hanley"),
        page_cap=400, concurrency=2, pipeline=pipeline,
    )
    manifest["sources"]["hanley"]["state"] = "verified"
    sibling = copy.deepcopy(manifest["sources"]["hanley"])
    monkeypatch.setattr(refresh, "build_collect_argv", lambda _source, output, **_kwargs: command(preload, output))
    if pipeline:
        output = tmp_path / "source.json"
        rc = refresh.run_cohort_collection_worker(
            "avison-young", output, run_dir=tmp_path, attempt_log=tmp_path / "worker.log",
            attempt_number=1, generation_started_at=started, page_cap=400,
            concurrency=2, transactions=("sale", "lease"),
        )
        assert rc == 102
        attempt = {"number": 1, "started_at": started, "temporary_artifact": "source.json"}
        manifest["sources"]["avison-young"]["state"] = "collecting"
        manifest["sources"]["avison-young"]["attempts"].append(attempt)
        monkeypatch.setattr(refresh, "_require_completed_group_settlement", lambda _group: None)
        class SettledProcess:
            returncode = rc

            def poll(self):
                return self.returncode

        item = refresh.CohortCollectionProcess(
            "avison-young", SettledProcess(), io.StringIO(), output, attempt, started, owned_group=object(),
        )
        assert refresh._finalize_cohort_collection(tmp_path, manifest, item) is False
    else:
        assert refresh.collect_source(
            tmp_path, manifest, "avison-young", transactions=("sale", "lease"),
            page_cap=400, concurrency=2, attempts_this_run=3,
        ) is None
    checkpoint = manifest["sources"]["avison-young"]
    assert checkpoint["state"] == "collect_failed"
    assert checkpoint["artifact"] is None
    assert len(checkpoint["attempts"]) == 1
    attempt = checkpoint["attempts"][0]
    assert attempt["terminal_failure"]["code"] == "AVISON_YOUNG_PRIVATE_PARTIAL"
    report = tmp_path / attempt["rejected_artifact"]
    assert report.stat().st_mode & 0o777 == 0o600
    assert refresh.sha256_file(report) == attempt["rejected_artifact_sha256"]
    assert json.loads(report.read_text())["totalListings"] == 2
    assert manifest["sources"]["hanley"] == sibling
