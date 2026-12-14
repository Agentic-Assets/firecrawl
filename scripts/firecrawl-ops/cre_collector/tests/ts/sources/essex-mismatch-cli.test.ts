import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

for (const mode of ["file", "stdout", "mixed", "private"] as const) test(`Essex mismatch preserves private evidence: ${mode}`, () => {
  const root = fileURLToPath(new URL("../../../", import.meta.url));
  const dir = mkdtempSync(join(tmpdir(), "essex-mismatch-"));
  const output = join(dir, "artifact.json");
  const preload = join(dir, "preload.mjs");
  const host = "https://essexrealtygroup.com/properties/";
  const card = (slug: string, status: string) => `<a href="${host}${slug}/" class="property-card"><div class="property-card__label label">${status}</div><span class="property-info__address--address-1">${slug} Street</span></a>`;
  const current = `<a class="allposts">ALL [2]</a>${card("present", "ON MARKET")}${card("archive-only", "UNDER CONTRACT")}`;
  const closed = `<a class="allposts">ALL [1]</a>${card("closed", "CLOSED")}`;
  const sitemap = `<urlset><url><loc>${host}present/</loc></url><url><loc>${host}closed/</loc></url><url><loc>${host}sitemap-only/</loc></url></urlset>`;
  const detail = `<html><head><link rel="canonical" href="${host}present/"></head><body class="single-properties postid-123">
    <div class="property-detail-wrapper"><div class="property-info__label label">ON MARKET - MULTIFAMILY</div>
    <div class="property-info__address--address-1">PRIVATE_ESSEX_LINKED_PEER</div></div>
    <script>var currentPropertyId = 123;</script></body></html>`;
  const responses = [[`${host}present/`, detail], [host, current], [`${host}?sale_deal_status_id=3`, closed], [`${host.replace(/properties\/$/, "")}properties-sitemap.xml`, sitemap]];
  const interra = { success: true, has_next_page: false, posts: [{ ID: 2, post_title: "Healthy Interra", post_content: "<p>Fixture.</p>", permalink: "https://interrarealty.com/listing/property-2/", meta: { listing_status: "available", listing_address: "123 Main St", listing_city: "Chicago, IL 60622", key_details: "0" } }] };
  writeFileSync(preload, `import net from 'node:net'; import tls from 'node:tls'; import http from 'node:http'; import https from 'node:https';
    const deny=()=>{throw Error('NETWORK_DENIED')}; net.Socket.prototype.connect=deny; tls.connect=deny; http.request=deny; https.request=deny;
    const original=globalThis.setTimeout; globalThis.setTimeout=(fn,ms,...args)=>original(fn,ms>=9000&&ms<=10000?1:ms,...args);
    const pages=new Map(${JSON.stringify(responses)}); globalThis.fetch=async input=>{const url=String(input); if(url.includes('interrarealty.com/wp-json/')) return Response.json(${JSON.stringify(interra)}); if(url.includes('franklinst.com/properties/for-')) return new Response('<html>PRIVATE_FRANKLIN</html>',{headers:{'content-type':'text/html'}}); if(url.includes('a234450b432b2b2bebc1ace7e6f692e4489bde70')||url.includes('2f82fcd26667c4b0126d0084938ffa265f05fa4a')) return new Response('{}'); if(!pages.has(url)) throw Error('UNEXPECTED_REQUEST'); return new Response(pages.get(url),{headers:{'content-type':'text/html'}})};`);
  let privatePath: string | undefined;
  try {
    const source = mode === "mixed" ? "essex-realty,interra-realty" : mode === "private" ? "essex-realty,franklin-street" : "essex-realty";
    const child = spawnSync(process.execPath, ["--import", "tsx", "--import", pathToFileURL(preload).href, "collect.ts", `--source=${source}`, "--transaction=both", ...(mode === "file" ? [`--out=${output}`] : [])], { cwd: root, encoding: "utf8", timeout: 30000, maxBuffer: 1024 * 1024, env: { ...process.env, BUILDOUT_PAGE_JITTER_MS: "0", CRE_SCRAPE_MAX_ATTEMPTS: "1" } });
    assert.ifError(child.error);
    if (mode === "mixed") assert.equal(child.status, 0, child.stderr);
    else assert.notEqual(child.status, 0);
    assert.doesNotMatch(child.stderr, /NETWORK_DENIED|UNEXPECTED_REQUEST/);
    if (mode === "private") {
      assert.equal(child.stdout, "");
      assert.match(child.stderr, /require a private --out file/);
      return;
    }
    if (mode !== "file") {
      const match = /Essex private evidence artifact: (.+)/.exec(child.stderr);
      assert.ok(match, child.stderr);
      privatePath = match[1].trim();
      const projection = JSON.parse(child.stdout);
      assert.equal(projection.runMeta.evidenceOnly, true);
      assert.doesNotMatch(child.stdout, /archive-only|sitemap-only|PRIVATE_ESSEX_LINKED_PEER/);
      if (mode === "mixed") assert.ok(projection.listings.some((row: any) => row.name === "Healthy Interra"));
    }
    const artifact = JSON.parse(readFileSync(privatePath ?? output, "utf8"));
    if (mode !== "mixed") {
      assert.equal(artifact.runMeta.evidenceOnly, true);
      assert.deepEqual(artifact.listings, []);
    } else assert.ok(artifact.listings.some((row: any) => row.name === "Healthy Interra"));
    const sale = artifact.sources.find((entry: any) => entry.transaction === "sale");
    assert.match(sale.error, /reconciliation failed/);
    const observation = sale.retainedObservations[0];
    assert.equal(observation.coverage, "partial_unknown");
    assert.deepEqual(observation.responseText, { current, closed, sitemap });
    assert.deepEqual(observation.archiveOnly, [`${host}archive-only/`]);
    assert.deepEqual(observation.sitemapOnly, [`${host}sitemap-only/`]);
    const peerEvidence = sale.retainedObservations[1];
    assert.equal(peerEvidence.coverage, "partial_unknown");
    assert.equal(peerEvidence.selected, 1);
    assert.deepEqual(peerEvidence.held, []);
    assert.deepEqual(peerEvidence.candidates.map((row: any) => row.id), ["properties/present"]);
    assert.equal(peerEvidence.candidates[0].salePriceUsd, undefined);
    assert.equal(sale.currentInventoryProof, undefined);
    assert.equal(artifact.listings.some((row: any) => row.sourceKey === "essex-realty"), false);
    if (process.platform !== "win32") assert.equal(statSync(privatePath ?? output).mode & 0o077, 0);
  } finally { if (privatePath) rmSync(dirname(privatePath), { recursive: true, force: true }); rmSync(dir, { recursive: true, force: true }); }
});

for (const mode of ["second-mismatch", "drift", "overlap", "first-fetch-failure", "second-fetch-failure", "sitemap-fetch-failure", "parse-failure", "second-parse-failure"] as const) test(`Essex retains every observed pass on ${mode}`, () => {
  const root = fileURLToPath(new URL("../../../", import.meta.url));
  const dir = mkdtempSync(join(tmpdir(), "essex-passes-"));
  const output = join(dir, "artifact.json"), preload = join(dir, "preload.mjs");
  const host = "https://essexrealtygroup.com/properties/";
  const card = (name: string, state: string, slug = "one") => `<a class="property-card" href="${host}${slug}/"><div class="property-card__label label">${state}</div><span class="property-info__address--address-1">${name}</span></a>`;
  const current = `<a class="allposts">ALL [1]</a>${card("Original", "ON MARKET")}`;
  const changed = `<a class="allposts">ALL [1]</a>${card("Changed", "ON MARKET")}`;
  const closed = `<a class="allposts">ALL [1]</a>${card("Closed", "CLOSED", mode === "overlap" ? "one" : "two")}`;
  const sitemap = `<urlset><url><loc>${host}one/</loc></url>${mode === "overlap" ? "" : `<url><loc>${host}two/</loc></url>`}</urlset>`;
  const other = `<urlset><url><loc>${host}other/</loc></url><url><loc>${host}two/</loc></url></urlset>`;
  writeFileSync(preload, `import net from 'node:net'; import tls from 'node:tls'; import http from 'node:http'; import https from 'node:https';
    const deny=()=>{throw Error('NETWORK_DENIED')}; net.Socket.prototype.connect=deny; tls.connect=deny; http.request=deny; https.request=deny;
    const original=globalThis.setTimeout; globalThis.setTimeout=(fn,ms,...args)=>original(fn,ms>=9000&&ms<=10000?1:ms,...args);
    let currentReads=0,closedReads=0,sitemapReads=0; globalThis.fetch=async input=>{const url=String(input); let body;
      if(url===${JSON.stringify(host)}) {currentReads++; body=${JSON.stringify(mode)}==='drift'&&currentReads===2?${JSON.stringify(changed)}:${JSON.stringify(current)};}
      else if(url===${JSON.stringify(`${host}?sale_deal_status_id=3`)}) {closedReads++; if((${JSON.stringify(mode)}==='first-fetch-failure'&&closedReads===1)||(${JSON.stringify(mode)}==='second-fetch-failure'&&closedReads===2)) throw Error('settled fixture failure'); body=${JSON.stringify(closed)};}
      else if(url==='https://essexrealtygroup.com/properties-sitemap.xml') {sitemapReads++; if(${JSON.stringify(mode)}==='sitemap-fetch-failure') throw Error('settled fixture failure'); body=${JSON.stringify(mode)}==='parse-failure'||(${JSON.stringify(mode)}==='second-parse-failure'&&sitemapReads===2)?'<urlset></urlset>':${JSON.stringify(mode)}==='second-mismatch'&&sitemapReads===2?${JSON.stringify(other)}:${JSON.stringify(sitemap)};}
      else throw Error('UNEXPECTED_REQUEST'); return new Response(body,{headers:{'content-type':'text/html'}});};`);
  try {
    const child = spawnSync(process.execPath, ["--import", "tsx", "--import", pathToFileURL(preload).href, "collect.ts", "--source=essex-realty", "--transaction=both", `--out=${output}`], { cwd: root, encoding: "utf8", timeout: 30000, maxBuffer: 1024 * 1024, env: { ...process.env, CRE_REQUIRE_FRESH_DETAILS: "1", CRE_REFRESH_GENERATION: "essex-fixture", CRE_REFRESH_STARTED_AT: new Date().toISOString() } });
    assert.ifError(child.error);
    assert.notEqual(child.status, 0);
    assert.doesNotMatch(child.stderr, /NETWORK_DENIED|UNEXPECTED_REQUEST/);
    assert.equal(child.stdout, "");
    const artifact = JSON.parse(readFileSync(output, "utf8"));
    assert.equal(artifact.runMeta.evidenceOnly, true);
    assert.deepEqual(artifact.listings, []);
    const sale = artifact.sources.find((entry: any) => entry.transaction === "sale");
    const observations = sale.retainedObservations;
    assert.equal(observations.length, ["overlap", "first-fetch-failure", "sitemap-fetch-failure", "parse-failure"].includes(mode) ? 1 : 2);
    if (["first-fetch-failure", "second-fetch-failure", "sitemap-fetch-failure", "parse-failure", "second-parse-failure"].includes(mode)) {
      const partial = observations[observations.length - 1];
      assert.equal(partial.kind, "incomplete_pass");
      assert.equal(partial.coverage, "partial_unknown");
      assert.equal(partial.responses.length, mode.includes("parse-failure") ? 3 : mode === "sitemap-fetch-failure" ? 2 : 1);
      assert.equal(partial.responses[0].endpoint, host);
      assert.equal(partial.responses[0].responseText, current);
      assert.ok(partial.responses[0].observedAt);
      assert.match(partial.responses[0].responseTextSha256, /^[0-9a-f]{64}$/);
      if (mode.includes("parse-failure")) assert.equal(partial.responses[2].responseText, "<urlset></urlset>");
      if (mode.startsWith("second-")) assert.equal(observations[0].responseText.current, current);
      if (process.platform !== "win32") assert.equal(statSync(output).mode & 0o077, 0);
      return;
    }
    for (const observation of observations) {
      assert.equal(observation.coverage, "partial_unknown");
      assert.ok(observation.pass.current.observedAt);
      assert.match(observation.pass.current.responseTextSha256, /^[0-9a-f]{64}$/);
      assert.equal(observation.responseText.closed, closed);
    }
    assert.equal(observations[0].responseText.current, current);
    assert.equal(observations[0].responseText.sitemap, sitemap);
    if (mode === "drift") assert.equal(observations[1].responseText.current, changed);
    if (mode === "second-mismatch") assert.equal(observations[1].responseText.sitemap, other);
    if (mode === "overlap") assert.deepEqual(observations[0].lifecycleOverlap, [`${host}one/`]);
    if (process.platform !== "win32") assert.equal(statSync(output).mode & 0o077, 0);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});
