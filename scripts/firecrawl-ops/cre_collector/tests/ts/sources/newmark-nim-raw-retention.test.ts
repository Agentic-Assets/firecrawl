import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { prune } from "../../../lib/util.js";
import { mapNewmarkNimListing } from "../../../sources/newmark.js";
import { captureNewmarkNimRaw, preserveNewmarkNimRaw } from "../../../sources/pure/newmark-nim-raw-retention.js";

const row = {id:"provider-id",slug:"synthetic-listing",properties:[{countryCode:"US"}],
  unknown:{n:null,f:false,z:0,s:"",o:{},a:[],positions:[null,false,0,"",{},[],{nested:null}]}};
const clock="2026-10-30T00:00:00Z";

test("mapping and outer collector retain parsed source and bind all provenance", () => {
  const source=structuredClone(row); const listing=mapNewmarkNimListing(source,"sale",clock,false)!;
  assert.deepEqual(listing.rawNewmarkNimRecord,row);
  assert.equal(listing.newmarkNimRawRetention.providerId,"provider-id");
  assert.equal(listing.newmarkNimRawRetention.binding,"id_and_url");
  source.unknown.positions[0]="changed";
  const outer=preserveNewmarkNimRaw(prune({sourceKey:"newmark",transactionMode:"sale",...listing}),listing.rawNewmarkNimRecord,listing.newmarkNimRawRetention);
  assert.deepEqual(outer.rawNewmarkNimRecord.unknown.positions,[null,false,0,"",{},[],{nested:null}]);
  for (const mutation of [{sourceKey:"srs"},{transactionMode:"lease"},{id:"other"},{url:"https://example.test/other"},
    {inventoryObservedAt:"other"},{freshnessProvenance:{...outer.freshnessProvenance,cacheDisposition:"generation_cache"}},
    {freshnessProvenance:{...outer.freshnessProvenance,method:"other"}}]) {
    const changed=preserveNewmarkNimRaw({...outer,...mutation},outer.rawNewmarkNimRecord,outer.newmarkNimRawRetention);
    assert.equal(changed.rawNewmarkNimRecord,undefined); assert.equal(changed.newmarkNimRawRetention.reason,"binding_mismatch");
  }
  const wrongRecord={...outer.rawNewmarkNimRecord,id:"other"};
  assert.equal(preserveNewmarkNimRaw({...outer},wrongRecord,outer.newmarkNimRawRetention).newmarkNimRawRetention.reason,"binding_mismatch");
  for (const marker of [{...outer.newmarkNimRawRetention,providerId:"other"},
    {...outer.newmarkNimRawRetention,binding:"unbound"}]) {
    assert.equal(preserveNewmarkNimRaw({...outer},outer.rawNewmarkNimRecord,marker).newmarkNimRawRetention.reason,"binding_mismatch");
  }
  const numericProvider = mapNewmarkNimListing({...row,id:42},"sale",clock,false)!;
  assert.equal(numericProvider.newmarkNimRawRetention.providerId,null);
  assert.equal(numericProvider.rawNewmarkNimRecord.id,42);
  const legacy={id:"old"}; assert.equal(preserveNewmarkNimRaw(legacy,undefined,undefined),legacy);
});

test("invalid or oversized raw values are omitted without dropping the listing", () => {
  const sparse:any[]=new Array(1); (sparse as any).extra=true;
  const cycle:any={};cycle.self=cycle;
  const getter=Object.defineProperty({},"x",{enumerable:true,get(){throw Error("accessed");}});
  for(const invalid of [sparse,cycle,getter,{v:-0},{v:undefined},{v:"x".repeat(1_000_001)}]) {
    const {raw,marker}=captureNewmarkNimRaw(invalid,"sale","id","https://www.nmrk.com/properties/id","provider",clock,"live");
    const listing={id:"id",url:"https://www.nmrk.com/properties/id",inventoryObservedAt:clock,freshnessProvenance:{detailScope:"authoritative_inventory_feed",method:"newmark_nim_public_inventory",cacheDisposition:"live"}};
    const result=preserveNewmarkNimRaw(listing,raw,marker);
    assert.equal(result.id,"id");assert.equal((result as any).rawNewmarkNimRecord,undefined);
    assert.equal((result as any).newmarkNimRawRetention.reason,"invalid_or_over_limit");
  }
});

test("normal and monitor CLI require private exclusive output before acquisition", () => {
  const dir=mkdtempSync(join(tmpdir(),"newmark-retention-"));
  try {
    const preload=join(dir,"fetch.mjs"),called=join(dir,"called"),out=join(dir,"out.json");
    writeFileSync(preload,`import {writeFileSync} from 'node:fs';globalThis.fetch=async(url)=>{writeFileSync(${JSON.stringify(called)},'called');if(!String(url).startsWith('https://api-public.nim.nmrk.com/'))throw Error('unexpected network blocked');return new Response(JSON.stringify(${JSON.stringify({total:1,data:[row]})}),{status:200});};`,{mode:0o600});
    const env={PATH:process.env.PATH};
    const argv=["--import","tsx","--import",preload,"collect.ts","--source=newmark","--transaction=sale"];
    for(const monitor of [false,true]) {
      const result=spawnSync(process.execPath,[...argv,...(monitor?["--monitor"]:[])],{encoding:"utf8",env});
      assert.notEqual(result.status,0);assert.equal(result.stdout,"");assert.equal(existsSync(called),false);
    }
    const run=(path:string)=>spawnSync(process.execPath,[...argv,`--out=${path}`],{encoding:"utf8",env});
    const success=run(out);assert.equal(success.status,0,success.stderr);assert.equal(success.stdout,"");
    assert.equal(statSync(out).mode&0o777,0o600);
    const artifact=JSON.parse(readFileSync(out,"utf8"));assert.equal(artifact.listings.length,1);
    assert.deepEqual(artifact.listings[0].rawNewmarkNimRecord,row);
    assert.equal(artifact.listings[0].newmarkNimRawRetention.transactionMode,"sale");
    const original=readFileSync(out,"utf8");assert.notEqual(run(out).status,0);assert.equal(readFileSync(out,"utf8"),original);
    const link=join(dir,"link.json");symlinkSync(out,link);assert.notEqual(run(link).status,0);assert.equal(readFileSync(out,"utf8"),original);
  } finally {rmSync(dir,{recursive:true,force:true});}
});

test("a staging website holds its row privately while valid Newmark peers are retained", () => {
  const dir = mkdtempSync(join(tmpdir(), "newmark-nim-identity-hold-"));
  try {
    const preload = join(dir, "fetch.mjs");
    const held = {
      ...row,
      id: "held-provider-id",
      slug: "unverified-staging-slug",
      externalWebsiteUrl: "https://staging.rcm1.com/handler/modern.aspx?pv=synthetic",
    };
    const rows = Array.from({ length: 12 }, (_, i) => ({ ...held, id: `held-${i}` }));
    writeFileSync(preload, `globalThis.fetch = async (url, init) => {
      if (new URL(url).hostname !== "api-public.nim.nmrk.com" || init?.method !== "POST") {
        throw Error("unexpected network blocked");
      }
      return new Response(JSON.stringify(${JSON.stringify({ total: rows.length + 1, data: [...rows, row] })}), { status: 200 });
    };`, { mode: 0o600 });
    const started = new Date(Date.now() - 1000).toISOString();
    const env = {
      PATH: process.env.PATH,
      CRE_REQUIRE_FRESH_DETAILS: "1",
      CRE_REFRESH_GENERATION: "newmark-nim-test",
      CRE_REFRESH_STARTED_AT: started,
    };
    for (const mode of ["full", "monitor"]) {
      const out = join(dir, `${mode}.json`);
      const child = spawnSync(process.execPath, ["--import", "tsx", "--import", preload,
        "collect.ts", "--source=newmark", "--transaction=sale", `--out=${out}`,
        ...(mode === "monitor" ? ["--monitor"] : [])], { encoding: "utf8", env });
      assert.equal(child.status, 0, child.stderr);
      assert.equal(child.stdout, "");
      assert.equal(child.stderr.includes(held.externalWebsiteUrl), false);
      assert.equal(statSync(out).mode & 0o777, 0o600);
      const artifact = JSON.parse(readFileSync(out, "utf8"));
      assert.equal(artifact.runMeta.evidenceOnly, true);
      assert.equal(artifact.runMeta.evidencePurpose, "newmark_nim_identity_holds");
      assert.equal(artifact.sources[0].truncated, true);
      assert.equal(artifact.sources[0].totalAvailableOnSource, null);
      const [observation] = artifact.sources[0].retainedObservations;
      assert.equal(observation.schema, "newmark-nim-held-identity-v1");
      assert.equal(observation.transaction, "sale");
      assert.equal(observation.heldCount, rows.length);
      assert.deepEqual(observation.heldRecords, rows.map(rawRecord => ({ providerId: rawRecord.id, rawRecord })));
      assert.deepEqual(artifact.listings.map((listing: any) => listing.id), [row.slug]);
      assert.deepEqual(artifact.listings[0].rawNewmarkNimRecord, row);
      if (mode === "full") {
        const guard = spawnSync("python3", ["-c", `
import json, sys
from pathlib import Path
from cre_artifact_scope import require_canonical_artifact
from cre_checkpoint_refresh import ArtifactValidationError, validate_source_artifact

path = Path(sys.argv[1])
artifact = json.loads(path.read_text())
try:
    require_canonical_artifact(artifact)
except ValueError as error:
    assert 'not a canonical inventory artifact' in str(error)
else:
    raise AssertionError('ingest guard accepted evidence-only Newmark artifact')
try:
    validate_source_artifact(path, 'newmark', sys.argv[2], require_strict_freshness=True,
        expected_generation_id='newmark-nim-test', expected_generation_started_at=sys.argv[2],
        expected_transactions=('sale',))
except ArtifactValidationError as error:
    assert 'newmark/sale reported truncated=true' in str(error), str(error)
else:
    raise AssertionError('strict checkpoint accepted the held Newmark pass')
`, out, started], { encoding: "utf8", env });
        assert.equal(guard.status, 0, guard.stderr);
      }
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("an invalid Newmark website holds only that identity without copying unsafe credentials", async t => {
  const { srcNewmark } = await import("../../../sources/newmark.js");
  const invalid = { ...row, id: "bad", externalWebsiteUrl: "https://user:secret@www.nmrk.com/properties/bad" };
  const staging = { ...row, id: "staging", externalWebsiteUrl: "https://staging.rcm1.com/test" };
  const request = t.mock.method(globalThis, "fetch", async () => Response.json({ total: 3, data: [invalid, row, staging] }));
  const result = await srcNewmark("sale", 10, false);
  assert.equal(request.mock.callCount(), 1);
  assert.equal(result.truncated, true);
  assert.equal(result.totalAvailable, null);
  assert.deepEqual(result.listings.map(listing => listing.id), [row.slug]);
  assert.equal(result.retainedObservations?.length, 2);
  assert.deepEqual((result.retainedObservations?.[1] as any).heldRecords, [{ providerId: "bad", occurrence: 0 }]);
  assert.ok(!JSON.stringify(result).includes("secret"));
});

test("a corroborated Buildout migration preserves both provider records and emits one canonical sale", async t => {
  const { srcNewmark } = await import("../../../sources/newmark.js");
  const property = { countryCode: "US", country: "US", address: "1 Main St", city: "Miami",
    stateAbbreviation: "FL", zip: "33101", latitude: 25.7, longitude: -80.2, sizeSf: 3200 };
  const current = {
    id: "new", name: "Example", externalSourceSystem: "ideal-buildout",
    secureDocumentsUrl: "https://buildout.com/docs/documents/123", mainImageUrl: "https://example.org/new.jpg",
    slug: "example", externalWebsiteUrl: "https://www.nmrk.com/properties/example",
    properties: [property], status: 2, propertyListingType: 2, isPortfolio: false,
    createdOn: "2025-01-01T00:00:00Z", modifiedOn: "2025-04-01T00:00:00Z",
  };
  const prior = { ...current, id: "old", slug: "example-1", externalSourceSystem: "buildout", mainImageUrl: "https://example.org/prior.jpg",
    properties: [{ ...property, country: "United States" }], modifiedOn: "2025-02-01T00:00:00Z" };
  let data: unknown[] = [prior, current];
  t.mock.method(globalThis, "fetch", async () => Response.json({ total: data.length, data }));
  const before = process.env.CRE_REQUIRE_FRESH_DETAILS;
  t.after(() => {
    if (before === undefined) delete process.env.CRE_REQUIRE_FRESH_DETAILS;
    else process.env.CRE_REQUIRE_FRESH_DETAILS = before;
  });
  process.env.CRE_REQUIRE_FRESH_DETAILS = "1";
  assert.equal((await srcNewmark("sale", 10, false)).listings.length, 0);
  for (const pair of [[prior, current], [current, prior]]) {
    data = pair;
    const result = await srcNewmark("sale", Infinity, false);
    assert.equal(result.truncated, false);
    assert.equal(result.totalAvailable, 1);
    assert.deepEqual(result.listings[0].photos, [current.mainImageUrl, prior.mainImageUrl]);
    assert.equal((result.listings[0] as any).newmarkMirrorProviderId, "old");
    assert.deepEqual((result.listings[0] as any).rawNewmarkNimRecord, current);
    assert.deepEqual((result.retainedObservations?.[0] as any).aliases[0].rawRecord, prior);
  }
  for (const changed of [{ name: "Different" }, { createdOn: null }, { modifiedOn: current.modifiedOn },
    { priceSummary: "Other" }, { slug: "other" }, { externalSourceSystem: "unknown" }, { secureDocumentsUrl: null },
    { properties: [{ ...prior.properties[0], sizeSf: 0 }] }]) {
    data = [current, { ...prior, ...changed }];
    const result = await srcNewmark("sale", Infinity, false);
    assert.equal(result.truncated, true);
    assert.equal(result.listings.length, 0);
  }
  data = [prior, current, { ...prior, id: "third" }];
  const triple = await srcNewmark("sale", Infinity, false);
  assert.equal(triple.listings.length, 0);
  assert.equal((triple.retainedObservations?.[0] as any).heldCount, 3);
});

test("Newmark holds both canonical URL owners before applying the sample cap", async t => {
  const { srcNewmark } = await import("../../../sources/newmark.js");
  const data = [row, { ...row, id: "peer", slug: "safe" }, { ...row, id: "second" }];
  t.mock.method(globalThis, "fetch", async () => Response.json({ total: data.length, data }));
  const result = await srcNewmark("sale", 1, false);
  assert.deepEqual(result.listings.map(listing => listing.id), ["safe"]);
  assert.equal(result.truncated, true);
  assert.equal(result.totalAvailable, null);
  const held = result.retainedObservations?.[0] as any;
  assert.equal(held.reason, "duplicate_canonical_identity");
  assert.deepEqual(held.heldRecords.map((r: any) => r.rawRecord.id), ["provider-id", "second"]);
});

test("missing US website and slug cannot silently disappear in the non-strict sample", async t => {
  const { srcNewmark } = await import("../../../sources/newmark.js");
  const data = [row, { ...row, id: "missing", slug: null },
    { ...row, properties: [{ countryCode: "CA" }], id: "foreign", externalWebsiteUrl: "bad" }];
  t.mock.method(globalThis, "fetch", async () => Response.json({ total: data.length, data }));
  const result = await srcNewmark("lease", 10, false);
  assert.equal(result.truncated, true);
  assert.deepEqual(result.listings.map(listing => listing.id), [row.slug]);
  assert.deepEqual((result.retainedObservations?.[0] as any).heldRecords, [{ providerId: "missing", occurrence: 1 }]);
});
