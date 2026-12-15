import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { pathToFileURL } from "node:url";
import { SETTLED_PROVIDER_STOP_EXIT, PROVIDER_CLEANUP_UNKNOWN_EXIT } from "../../../lib/provider-outcome.js";

function run(source: string, failure: "delay" | "unsettled" | "shards" | "wall") {
  const dir = mkdtempSync(join(tmpdir(), "provider-hold-"));
  const out = join(dir, "evidence.json");
  const stub = join(dir, "simulate.mjs");
  try {
    writeFileSync(stub, `
      import {appendFileSync} from "node:fs";
      const log = ${JSON.stringify(join(dir, "attempts"))};
      const fail = ${JSON.stringify(failure)};
      const host = "https://www.foundrycommercial.com";
      const secondShard = Promise.withResolvers();
      globalThis.fetch = async input => {
        const url = new URL(input);
        appendFileSync(log, url.hostname + url.pathname + "\\n");
        if (fail === "wall") return new Response("<title>Just a moment...</title><h1>Verify you are human</h1>");
        if (url.hostname === "essexrealtygroup.com" || url.hostname === "buildout.com" || url.hostname.endsWith(".buildout.com")) {
          if (fail === "unsettled") return {ok:false, status:429,headers:new Headers(),body:{cancel:async()=>{throw new Error("failed")}}};
          return new Response(null,{status:503, headers:{"Retry-After":"3600"}});
        }
        if (url.origin !== host) throw new Error("unexpected provider");
        const page = url.pathname;
        if (fail === "shards") {
          if (page === "/sitemap.xml") return new Response("<sitemapindex>"+[1,2].map(i=>"<sitemap><loc>"+host+"/property-sitemap"+i+".xml</loc></sitemap>").join("")+"</sitemapindex>");
          if (page === "/property-sitemap1.xml") {
            await secondShard.promise;
            return new Response(null, { status:403 });
          }
          secondShard.resolve();
          await new Promise(resolve=>setTimeout(resolve, 30));
          return {ok:false, status:429,headers:new Headers(),body:{cancel:async()=>{throw new Error("failed")}}};
        }
        if (page === "/sitemap.xml") return new Response("<sitemapindex><sitemap><loc>"+host+"/property-sitemap.xml</loc></sitemap></sitemapindex>");
        if (page === "/property-sitemap.xml") return new Response("<urlset><url><loc>"+host+"/property/a/</loc></url></urlset>");
        if (page === "/properties/") {
          if (fail === "delay" && ${JSON.stringify(source === "foundry-commercial")}) {
            return new Response(null,{status:429,headers:{"Retry-After":"3600"}});
          }
          return new Response("<html>layout changed</html>",{headers:{"content-type":"text/html"}});
        }
        if (page !== "/property/a/") throw new Error("unexpected route");
        return new Response('<html><link rel="canonical" href="'+host+page+'"><link rel="shortlink" href="'+host+'/?p=123"><h1>Test Site</h1><ul class="property-notes"><li>For Sale</li></ul></html>',{headers:{"content-type":"text/html"}});
      };
    `);
    const result = spawnSync(process.execPath, ["--import", "tsx", "--import", pathToFileURL(stub).href, "collect.ts",
      "--source=" + source, "--transaction=both", "--max-items=1", "--out=" + out], {
      timeout: 20_000, encoding: "utf8", env: { PATH: process.env.PATH, TMPDIR: dir },
    });
    assert.ifError(result.error);
    assert.ok(result.status !== null, result.stderr);
    const data = JSON.parse(readFileSync(out, "utf8"));
    return { status: result.status, data, calls: readFileSync(join(dir, "attempts"), "utf8").trim().split("\n"),
      mode: statSync(out).mode & 0o777 };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

for (const source of ["essex-realty", "metro-commercial", "foundry-commercial", "lee-associates", "svn", "franklin-street"]) {
  test(`${source} stops only that feed when a provider wait exceeds the budget`, () => {
    const result = run(source, "delay");
    assert.equal(result.status, SETTLED_PROVIDER_STOP_EXIT);
    assert.equal(result.calls.filter(call => !call.startsWith("franklinst.com/")).length, source === "foundry-commercial" ? 3 : 1);
    assert.equal(result.data.runMeta.evidenceOnly, true);
    if (process.platform !== "win32") assert.equal(result.mode, 0o600);
  });
}

test("a held broker leaves its healthy peer running and a changed optional filter preserves explicit details", () => {
  const result = run("essex-realty,foundry-commercial", "delay");
  assert.equal(result.status, 0);
  assert.equal(result.data.sources.filter((row: any) => row.sourceKey === "essex-realty").length, 1);
  assert.deepEqual(result.data.listings.map((row: any) => row.sourceKey), ["foundry-commercial"]);
});

test("unsettled response cleanup retains the stronger stop and never dispatches a peer", () => {
  const result = run("essex-realty,foundry-commercial", "unsettled");
  assert.equal(result.status, PROVIDER_CLEANUP_UNKNOWN_EXIT);
  assert.equal(result.calls.length, 1);
});


for (const source of ["lee-associates", "svn", "franklin-street"]) {
  test(`${source} preserves the shared transport cleanup signal`, () => {
    const result = run(source, "unsettled");
    assert.equal(result.status, PROVIDER_CLEANUP_UNKNOWN_EXIT);
    assert.equal(result.calls.length, 1);
  });
}

test("a late unsettled sitemap overrides a settled refusal from the first shard", () => {
  const result = run("foundry-commercial", "shards");
  assert.equal(result.status, PROVIDER_CLEANUP_UNKNOWN_EXIT);
  assert.equal(result.calls.length, 3);
});

for (const source of ["foundry-commercial", "essex-realty"]) {
  test(`${source} defers after a successful HTTP response carrying an access wall`, () => {
    const result = run(source, "wall");
    assert.equal(result.status, SETTLED_PROVIDER_STOP_EXIT);
    assert.equal(result.calls.length, 1);
  });
}
