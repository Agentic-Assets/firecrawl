import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { pathToFileURL } from "node:url";
import { SETTLED_PROVIDER_STOP_EXIT, PROVIDER_CLEANUP_UNKNOWN_EXIT } from "../../../lib/provider-outcome.js";

function run(source: string, failure: "delay" | "unsettled" | "malformed") {
  const dir = mkdtempSync(join(tmpdir(), "provider-hold-"));
  const out = join(dir, "evidence.json");
  const stub = join(dir, "simulate.mjs");
  try {
    writeFileSync(stub, `
      import {appendFileSync} from "node:fs";
      const log = ${JSON.stringify(join(dir, "attempts"))};
      const fail = ${JSON.stringify(failure)};
      const host = "https://www.foundrycommercial.com";
      globalThis.fetch = async input => {
        const url = new URL(input);
        appendFileSync(log, url.hostname + url.pathname + "\\n");
        if (url.hostname === "essexrealtygroup.com" || url.hostname === "buildout.com" || url.hostname.endsWith(".buildout.com")) {
          if (fail === "unsettled") return {ok:false, status:429,headers:new Headers(),body:{cancel:async()=>{throw new Error("failed")}}};
          return new Response(null,{status:503, headers:{"Retry-After":"3600"}});
        }
        if (url.origin !== host) throw new Error("unexpected provider");
        const page = url.pathname;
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

for (const source of ["essex-realty", "metro-commercial", "foundry-commercial"]) {
  test(`${source} stops only that feed when a provider wait exceeds the budget`, () => {
    const result = run(source, "delay");
    assert.equal(result.status, SETTLED_PROVIDER_STOP_EXIT);
    assert.equal(result.calls.length, source === "foundry-commercial" ? 3 : 1);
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
