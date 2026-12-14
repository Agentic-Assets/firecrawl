import assert from "node:assert/strict";
import { statSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { test } from "node:test";

const preload = `import fs from "node:fs";
import { registerHooks } from "node:module";
const calls=[];
globalThis.fetch=async (url, options) => {
 if (!String(url).startsWith("https://services.kidder.com/")) throw new Error("unexpected offline request");
 const offset=JSON.parse(options.body).startIndex;
 calls.push(offset);
 const later=process.env.KIDDER_LATER==="1";
 if(later && offset===0) return new Response(JSON.stringify({totalResultCount:200,results:[{listing_key:"known"}]}));
 if(process.env.KIDDER_CAPTURE_RACE==="1"){
  if(offset===50) return new Response(JSON.stringify({totalResultCount:200,results:[{listing_key:"second"}]}));
  await new Promise(resolve=>setTimeout(resolve,50));
 }
 if(process.env.KIDDER_UNKNOWN==="1" && (!later || offset===100)){
  return {ok:false,status:403,body:{cancel:()=>Promise.reject(new Error("unsettled"))}};
 }
 return new Response("denied",{status:Number(process.env.KIDDER_STATUS)});
};
const stub="data:text/javascript,"+encodeURIComponent(` + JSON.stringify('export async function srcNewmark(){return {company:"Synthetic",sourceUrl:"https://example.test",method:"stub",totalAvailable:1,listings:[{id:"peer",url:"https://example.test/peer"}]}}') + `);
registerHooks({resolve(s,c,next){if(c.parentURL?.endsWith("/collect.ts") && s==="./sources/newmark.js") return {url:stub,shortCircuit:true};return next(s,c)}});
process.on("exit",()=>fs.writeFileSync(process.env.KIDDER_CALLS,JSON.stringify(calls),{flag:"wx",mode:0o600}));`;

function run(status: number, { mixed = false, unknown = false, strict = true, later = false, captureRace = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "kidder-terminal-"));
  try {
    const hook = join(dir, "hook.mjs"), output = join(dir, "artifact.json"), calls = join(dir, "calls.json");
    writeFileSync(hook, preload);
    if (captureRace) mkdirSync(join(dir, "capture"), {mode: 0o700});
    const result = spawnSync(process.execPath, ["--import", "tsx", "--import", hook, "collect.ts",
      `--source=${mixed ? "kidder-mathews,newmark" : "kidder-mathews"}`,
      "--transaction=both", "--max-items=0", "--concurrency=2", `--out=${output}`], {
      cwd: process.cwd(), encoding: "utf8", timeout: 20000,
      env: { ...process.env, CRE_REQUIRE_FRESH_DETAILS: strict ? "1" : "0", CRE_REFRESH_GENERATION: "fixture-run",
        ...(captureRace ? { KIDDER_CAPTURE_RACE: "1", CRE_NATIVE_JSON_FEED_CAPTURE_DIR: join(dir, "capture"),
          CRE_NATIVE_JSON_FEED_CAPTURE_SOURCE_KEY: "kidder-mathews", CRE_NATIVE_JSON_FEED_CAPTURE_SINGLE_WRITER: "1",
          CRE_NATIVE_JSON_FEED_CAPTURE_MAX_PAGES: "1" } : {}),
        KIDDER_STATUS: String(status), KIDDER_UNKNOWN: unknown ? "1" : "0", KIDDER_LATER: later ? "1" : "0", KIDDER_CALLS: calls },
    });
    const requested = JSON.parse(readFileSync(calls, "utf8"));
    if (later && process.platform !== "win32") assert.equal(statSync(output).mode & 0o777, 0o600);
    const artifact = later || (mixed && result.status === 0) ? JSON.parse(readFileSync(output, "utf8")) : null;
    return { result, requested, artifact };
  } finally { rmSync(dir, { recursive: true, force: true }); }
}

for (const strict of [true, false]) {
  const mode = strict ? "strict" : "paginated";
  for (const [status, expected] of [[401, 92], [403, 93], [429, 94]]) {
    test(`${mode} settled ${status} stops retries and the second transaction`, () => {
      const { result, requested } = run(status, { strict });
      assert.equal(result.status, expected, result.stderr);
      assert.deepEqual(requested, [0]);
      assert.doesNotMatch(result.stderr, /collecting kidder-mathews\/lease/);
    });
  }

  test(`${mode} settled denial retains an independently successful peer`, () => {
    const { result, requested, artifact } = run(403, { mixed: true, strict });
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(requested, [0]);
    assert.ok(artifact.sources.some((s: any) => s.sourceKey === "kidder-mathews" && s.error === "inventory HTTP 403"));
    assert.ok(artifact.listings.some((s: any) => s.sourceKey === "newmark" && s.id === "peer"));
  });

  test(`${mode} unsettled response cleanup gets a distinct exit and stops dispatch`, () => {
    const { result, requested } = run(403, { unknown: true, strict });
    assert.equal(result.status, 95, result.stderr);
    assert.deepEqual(requested, [0]);
    assert.doesNotMatch(result.stderr, /collecting kidder-mathews\/lease/);
  });
}

for (const unknown of [false, true]) {
  test(`paginated denial drains active pages without dispatching a later page, cleanup unknown=${unknown}`, () => {
    const { result, requested, artifact } = run(403, { strict: false, later: true, unknown });
    assert.equal(artifact.runMeta.evidenceOnly, true);
    assert.equal(artifact.listings.length, 0);
    assert.equal(artifact.sources[0].retainedObservations[0].heldOccurrences[0].raw.listing_key, "known");
    assert.equal(result.status, unknown ? 95 : 93, result.stderr);
    assert.deepEqual(requested, [0, 50, 100]);
    assert.doesNotMatch(result.stderr, /collecting kidder-mathews\/lease/);
  });
}

test("later Kidder denial retains private pages alongside a successful peer", () => {
  const { result, artifact } = run(403, { strict: false, later: true, mixed: true });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(artifact.sources[0].retainedObservations[0].startIndex, 0);
  assert.ok(artifact.listings.some((row: any) => row.sourceKey === "newmark"));
  assert.ok(artifact.listings.every((row: any) => row.sourceKey !== "kidder-mathews"));
});

test("a late denial survives a failed sibling capture", () => {
  const { result, requested, artifact } = run(403, { strict: false, later: true, captureRace: true });
  assert.equal(result.status, 93, result.stderr);
  assert.deepEqual(requested, [0, 50, 100]);
  assert.equal(artifact.runMeta.evidenceOnly, true);
  assert.equal(artifact.runMeta.terminalCaptureFailure, true);
});
