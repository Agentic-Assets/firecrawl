
import assert from "node:assert/strict";
import test from "node:test";
import {existsSync,mkdtempSync,readFileSync,writeFileSync,rmSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {spawnSync} from "node:child_process";
import {fileURLToPath} from "node:url";

const root=fileURLToPath(new URL("../../../",import.meta.url));
const preload=String.raw`
import fs from 'node:fs';
const mode=process.env.MAIN_OFFLINE_MODE;
const ids=Array.from({length:mode.startsWith('many-')?20:3},(_,index)=>'usa'+(10001+index));
const urls=ids.map((id,index)=>'https://www.colliers.com/en/properties/'+(index===1?'retail’s-listing/':'synthetic/')+id);
const calls={scrape:0,batch:0,detail:0,waits:[],stopOnRateLimit:[]};
const real=globalThis.setTimeout;
globalThis.setTimeout=(fn,ms,...args)=>{if(mode==="sitemap-timeout" && ms>=120000)return real(fn,1,...args);if([2500,5000,15000,30000].includes(ms)){calls.waits.push(ms);return real(fn,0,...args);}return real(fn,ms,...args);};
globalThis.fetch=async(input,options)=>{
 const url=String(input);
 if(url.endsWith('/v2/scrape')){
  const target=JSON.parse(options.body).url;
  if(new URL(target).href===new URL(urls[1]).href){
   calls.detail++;
   const statusCode=mode==="shortfall-ambiguous-200"?200:mode==="shortfall-denied"?403:404;
   const finalUrl=new URL(mode==="shortfall-redirect"?urls[2]:urls[1]).href;
   const metadata={statusCode,sourceURL:urls[1],url:finalUrl,title:"Property Not Found | Colliers"};
   return new Response(JSON.stringify({success:true,data:{rawHtml:"<main>Property Not Found</main>",markdown:"Property Not Found",metadata}}));
  }
  calls.scrape++;
  if(mode==="sitemap-denied")return new Response(JSON.stringify({success:true,data:{metadata:{statusCode:403}}}));
  if(mode==="sitemap-wall")return new Response(JSON.stringify({success:true,data:{metadata:{statusCode:200},rawHtml:"<title>Access Denied</title>"}}));
  if(mode==="sitemap-timeout")return new Promise(()=>{});
  if(mode==="sitemap-api-limit")return new Response(JSON.stringify({success:false,error:"rate limited"}),{status:429});
  if(mode==="sitemap-target-limit")return new Response(JSON.stringify({success:true,data:{metadata:{statusCode:429}}}));
  const rawHtml=mode==='discovery-failure'?'not a sitemap':'<urlset>'+urls.map(url=>'<url><loc>'+url+'</loc></url>').join('')+'</urlset>';
  return new Response(JSON.stringify({success:true,data:{rawHtml}}));
 }
 if(url.endsWith('/browser-batch-fetch')){
  calls.batch++;
  calls.stopOnRateLimit.push(JSON.parse(options.body).stopOnRateLimit ?? null);
  if(mode==='inner-rate-limit')return new Response(JSON.stringify({bootstrapStatus:200,terminal:{status:429,requestIndex:0}}));
  if(mode==='legacy-inner-rate-limit')return new Response(JSON.stringify({bootstrapStatus:200,responses:[{status:429,body:'PRIVATE_PROVIDER_DETAIL'}]}));
  if(mode==='invalid-inner-rate-limit')return new Response(JSON.stringify({bootstrapStatus:200,terminal:{status:429,requestIndex:1}}));
  if(mode==='bootstrap-failure')return new Response(JSON.stringify({error:'Bootstrap returned HTTP503',bootstrapStatus:503}),{status:502});
  if(mode==='bootstrap-rate-limit')return new Response(JSON.stringify({error:'Bootstrap returned HTTP 429',bootstrapStatus:429,diagnostic:'PRIVATE_PROVIDER_DETAIL'}),{status:502});
  const results=ids.map((id,i)=>({clickUri:urls[i],raw:{propertyz32xid:id.toUpperCase(),propertyz32xtitle:'Synthetic '+id,forz32xsale:i===1?'0':'1',forz32xlease:i===0?'0':'1',propertyz32xstatus:'Available'}}));
  if(mode.startsWith("path-conflict")){
   const origin=mode==="path-conflict-foreign"?"https://foreign.example":"https://cmimport.colliers.com";
   const tail=mode==="path-conflict-separate-id"?ids[2]:ids[1];
   results[1].clickUri=origin+"/en/properties/retail’s-current-offering/"+tail;
   if(mode==="path-conflict-duplicate")results[2]=results[1];
  }
  if(mode.startsWith("shortfall")){
   const request=JSON.parse(options.body).requests[0];
   const query=new URLSearchParams(request.body);
   if(query.get("numberOfResults")==="1"){
    const singleton=mode==="shortfall-singleton-present"?[results[1]]:[];
    return new Response(JSON.stringify({bootstrapStatus:200,responses:[{status:200,body:JSON.stringify({totalCount:singleton.length,results:singleton})}]}));
   }
   results.splice(1,1);
  }
  if(mode==="many-path-conflicts"){
   for(const [index, result] of results.entries()){
    if(index>=3)result.clickUri="https://cmimport.colliers.com/en/properties/moved/"+ids[index];
   }
  }
  if(mode==="many-missing-properties")results.splice(3);
  if(mode==="many-missing-all")results.splice(0);
  const totalCount=mode==="shortfall-count-disagreement"?3:results.length;
  return new Response(JSON.stringify({bootstrapStatus:200,responses:[{status:200,body:JSON.stringify({totalCount,results})}]}));
 }
 throw Error('Unexpected offline endpoint');
};
process.on('exit',()=>fs.writeFileSync(process.env.MAIN_OFFLINE_CALLS,JSON.stringify(calls),{flag:'wx'}));
`;

function run(mode:string) {
 const dir=mkdtempSync(join(tmpdir(),"cre-main-acquisition-"));
 try {
  const loader=join(dir,"fake.mts"),output=join(dir,"artifact.json"),calls=join(dir,"calls.json");
  writeFileSync(loader,preload);
  const env=Object.fromEntries(["PATH","HOME","LANG"].filter(k=>process.env[k]).map(k=>[k,process.env[k]!]));
  Object.assign(env,{COLLIERS_MAIN_COVEO_ENABLE:"1",CRE_REFRESH_GENERATION:"offline-main",CRE_REFRESH_STARTED_AT:new Date().toISOString(),CRE_REQUIRE_FRESH_DETAILS:"1",MAIN_OFFLINE_MODE:mode,MAIN_OFFLINE_CALLS:calls});
  const child=spawnSync(process.execPath,["--import","tsx","--import",loader,"collect.ts","--source","colliers-main","--transaction","both","--max-items","0","--out",output],{cwd:root,env,encoding:"utf8",timeout:15000});
  assert.equal(child.error,undefined);
  return {status:child.status,stderr:child.stderr,calls:JSON.parse(readFileSync(calls,"utf8")),artifact:existsSync(output)?JSON.parse(readFileSync(output,"utf8")):null};
 } finally {rmSync(dir,{recursive:true,force:true});}
}

test("actual Main collector shares an exhausted bootstrap failure across both transactions",()=>{
 const x=run("bootstrap-failure");
 assert.equal(x.status,1,x.stderr);
 assert.equal(x.calls.scrape,1);
 assert.equal(x.calls.batch,3);
 assert.deepEqual(x.calls.waits,[15000,30000]);
 assert.match(x.stderr,/colliers-main\/sale FAILED/);
 assert.match(x.stderr,/colliers-main\/lease FAILED/);
});
test("actual Main collector stops at an outer 502 bootstrap rate limit",()=>{
 const x=run("bootstrap-rate-limit");
 assert.equal(x.status,88,x.stderr);
 assert.equal(x.calls.scrape,1);
 assert.equal(x.calls.batch,1);
 assert.equal(x.calls.detail,0);
 assert.deepEqual(x.calls.waits,[]);
 assert.equal(x.artifact,null);
 assert.doesNotMatch(x.stderr,/collecting colliers-main\/lease|PRIVATE_PROVIDER_DETAIL/);
 const marker=x.stderr.split("\n").find(line=>line.startsWith('{"event"'));
 assert.ok(marker);
 assert.deepEqual(JSON.parse(marker),{
  event:"colliers_main_terminal_rate_limit",code:"COLLIERS_MAIN_HTTP_429",http_status:429,stage:"bootstrap",
 });
});
for (const mode of ["inner-rate-limit", "legacy-inner-rate-limit"]) {
 test(`actual Main collector dispatches once and reports inner 429 for ${mode}`,()=>{
  const x=run(mode);
  assert.equal(x.status,88,x.stderr);
  assert.equal(x.calls.detail,0);
  assert.deepEqual(x.calls.stopOnRateLimit,[true]);
  assert.deepEqual(x.calls.waits,[]);
  assert.equal(x.artifact,null);
  assert.doesNotMatch(x.stderr,/collecting colliers-main\/lease|PRIVATE_PROVIDER_DETAIL/);
  const marker=x.stderr.split("\n").find(line=>line.startsWith('{"event"'));
  assert.ok(marker);
  assert.deepEqual(JSON.parse(marker),{
   event:"colliers_main_terminal_rate_limit",code:"COLLIERS_MAIN_HTTP_429",http_status:429,stage:"inner",
  });
 });
}

test("actual Main collector rejects an inner 429 terminal receipt outside the requested group",()=>{
 const x=run("invalid-inner-rate-limit");
 assert.equal(x.status,1,x.stderr);
 assert.equal(x.calls.batch,1);
 assert.equal(x.artifact,null);
 assert.doesNotMatch(x.stderr,/COLLIERS_MAIN_HTTP_429/);
});

test("actual Main collector shares failed discovery before any batch starts",()=>{
 const x=run("discovery-failure");
 assert.equal(x.status,1,x.stderr);
 assert.equal(x.calls.scrape,3);
 assert.equal(x.calls.batch,0);
 assert.deepEqual(x.calls.waits,[2500,5000]);
});
test("actual Main collector shares complete inventory with unchanged transaction filters",()=>{
 for(let process=0;process<2;process++){
  const x=run("success");
  assert.equal(x.status,0,x.stderr);
  assert.equal(x.calls.scrape,1);
  assert.equal(x.calls.batch,1);
  assert.deepEqual(x.artifact.sources.map((s:any)=>[s.transaction,s.listingsCollected,s.totalAvailableOnSource,s.truncated]),[["sale",2,3,false],["lease",2,3,false]]);
  assert.deepEqual(x.artifact.listings.map((r:any)=>[r.id,r.transactionMode]),[["usa10001","sale"],["usa10003","sale"],["usa10002","lease"],["usa10003","lease"]]);
 }
});

test("actual Main collector retains the exact 404 member and refreshes reconciled peers",()=>{
 const x=run("shortfall-confirmed-404");
 assert.equal(x.status,0,x.stderr);
 assert.equal(x.calls.detail,1);
 assert.equal(x.calls.batch,2);
 assert.deepEqual(x.artifact.listings.map((r:any)=>[r.id,r.transactionMode]),[["usa10001","sale"],["usa10003","sale"],["usa10003","lease"]]);
 for(const entry of x.artifact.sources){
  assert.equal(entry.totalAvailableOnSource,3);
  assert.equal(entry.truncated,false);
  const [held]=entry.retainedObservations;
  assert.equal(entry.retainedObservations.length,1);
  assert.equal(held.schema,"colliers-main-unavailable-v1");
  assert.equal(held.id,"usa10002");
  assert.equal(held.url,"https://www.colliers.com/en/properties/retail’s-listing/usa10002");
  assert.equal(held.finalUrl,"https://www.colliers.com/en/properties/retail%E2%80%99s-listing/usa10002");
  assert.match(held.responseBodySha256,/^[a-f0-9]{64}$/);
  assert.equal(held.httpStatus,404);
  assert.equal(held.coveoExactQueryCount,0);
  assert.ok(held.inventoryObservedAt<=held.detailObservedAt);
 }
});

for(const [mode, detail] of [
 ["shortfall-ambiguous-200",1],
 ["shortfall-redirect",1],
 ["shortfall-denied",1],
 ["shortfall-singleton-present",0],
 ["shortfall-count-disagreement",0],
] as const){
 test(`actual Main collector fails closed for ${mode}`,()=>{
  const x=run(mode);
  assert.equal(x.status,1,x.stderr);
  assert.equal(x.calls.detail,detail);
  assert.equal(x.artifact,null);
  assert.match(x.stderr,/colliers-main\/sale FAILED/);
  assert.match(x.stderr,/colliers-main\/lease FAILED/);
 });
}

test("actual Main collector holds an exact native ID whose official Coveo path differs",()=>{
 const x=run("path-conflict");
 assert.equal(x.status,0,x.stderr);
 assert.equal(x.calls.detail,0);
 assert.equal(x.calls.batch,1);
 assert.deepEqual(x.artifact.listings.map((r:any)=>[r.id,r.transactionMode]),[["usa10001","sale"],["usa10003","sale"],["usa10003","lease"]]);
 for(const source of x.artifact.sources){
  assert.equal(source.totalAvailableOnSource,3);
  assert.equal(source.truncated,false);
  const [held]=source.retainedObservations;
  assert.equal(source.retainedObservations.length,1);
  assert.equal(held.schema,"colliers-main-path-conflict-v1");
  assert.equal(held.id,"usa10002");
  assert.equal(held.url,"https://www.colliers.com/en/properties/retail’s-listing/usa10002");
  assert.equal(held.coveoUrl,"https://cmimport.colliers.com/en/properties/retail’s-current-offering/usa10002");
  assert.match(held.coveoRecordSha256,/^[a-f0-9]{64}$/);
  assert.ok(held.inventoryObservedAt<=held.detailObservedAt);
 }
 assert.deepEqual(x.artifact.sources[0].retainedObservations,x.artifact.sources[1].retainedObservations);
});

test("actual Main collector keeps verified peers with seventeen path conflicts and no extra requests",()=>{
 const x=run("many-path-conflicts");
 assert.equal(x.status,0,x.stderr);
 assert.equal(x.calls.detail,0);
 assert.equal(x.calls.batch,1);
 assert.deepEqual(x.artifact.listings.map((r:any)=>[r.id,r.transactionMode]),[["usa10001","sale"],["usa10003","sale"],["usa10002","lease"],["usa10003","lease"]]);
 const heldIds=Array.from({length:17},(_,index)=>"usa"+(10004+index));
 for(const source of x.artifact.sources){
  assert.equal(source.totalAvailableOnSource,20);
  assert.equal(source.truncated,false);
  assert.deepEqual(source.retainedObservations.map((r:any)=>r.id),heldIds);
  assert.ok(source.retainedObservations.every((r:any)=>r.schema==="colliers-main-path-conflict-v1"));
 }
});

test("actual Main collector holds seventeen unconfirmed index omissions without extra requests",()=>{
 const x=run("many-missing-properties");
 assert.equal(x.status,0,x.stderr);
 assert.equal(x.calls.detail,0);
 assert.equal(x.calls.batch,1);
 assert.deepEqual(x.artifact.listings.map((r:any)=>[r.id,r.transactionMode]),[["usa10001","sale"],["usa10003","sale"],["usa10002","lease"],["usa10003","lease"]]);
 const held=x.artifact.sources[0].retainedObservations;
 assert.deepEqual(held,x.artifact.sources[1].retainedObservations);
 assert.deepEqual(held.map((row:any)=>row.id),Array.from({length:17},(_,i)=>`usa${10004+i}`));
 for(const row of held){
  assert.equal(row.schema,"colliers-main-unconfirmed-index-omission-v1");
  assert.ok(row.url.endsWith(`/${row.id}`));
  assert.ok(row.inventoryObservedAt<=row.indexObservedAt);
  assert.deepEqual([row.batchIndex,row.batchRequested,row.batchReturned],[0,20,3]);
  assert.equal(row.httpStatus,undefined);
 }
 assert.ok(x.artifact.sources.every((row:any)=>row.totalAvailableOnSource===20&&!row.truncated));
});

test("actual Main collector still refuses an empty property index response",()=>{
 const x=run("many-missing-all");
 assert.equal(x.status,1,x.stderr);
 assert.equal(x.calls.detail,0);
 assert.equal(x.calls.batch,1);
 assert.equal(x.artifact,null);
 assert.match(x.stderr,/property batch count mismatch: requested 20, provider total 0/);
});

for(const [mode,reason] of [
 ["path-conflict-duplicate",/duplicate/],
 ["path-conflict-separate-id",/click identity does not match sitemap/],
 ["path-conflict-foreign",/click identity does not match sitemap/],
] as const){
 test(`actual Main collector refuses ${mode}`,()=>{
  const x=run(mode);
  assert.equal(x.status,1,x.stderr);
  assert.equal(x.calls.detail,0);
  assert.equal(x.calls.batch,1);
  assert.equal(x.artifact,null);
  assert.match(x.stderr,reason);
 });
}

test("Main retains the exact shared rejection while a fresh generation or max can acquire again",()=>{
 const dir=mkdtempSync(join(tmpdir(),"cre-main-rejection-"));
 try {
  const loader=join(dir,"fake.mts"),calls=join(dir,"calls.json");
  writeFileSync(loader,preload);
  const env=Object.fromEntries(["PATH","HOME","LANG"].filter(k=>process.env[k]).map(k=>[k,process.env[k]!]));
  Object.assign(env,{COLLIERS_MAIN_COVEO_ENABLE:"1",CRE_REFRESH_GENERATION:"offline-main-one",CRE_REFRESH_STARTED_AT:new Date().toISOString(),CRE_REQUIRE_FRESH_DETAILS:"1",MAIN_OFFLINE_MODE:"bootstrap-failure",MAIN_OFFLINE_CALLS:calls});
  const script = `
    import assert from 'node:assert/strict';
    import {colliersMainEnrichAll} from './sources/colliers-main.ts';
    const first=colliersMainEnrichAll(Infinity);
    const second=colliersMainEnrichAll(Infinity);
    assert.equal(first,second);
    const outcomes=await Promise.allSettled([first,second]);
    assert.equal(outcomes[0].status,'rejected');
    assert.equal(outcomes[1].status,'rejected');
    assert.equal(outcomes[0].reason,outcomes[1].reason);
    await assert.rejects(colliersMainEnrichAll(Infinity),e=>e===outcomes[0].reason);
    process.env.CRE_REFRESH_GENERATION='offline-main-two';
    const fresh=colliersMainEnrichAll(Infinity);
    assert.notEqual(fresh,first);
    await assert.rejects(fresh,e=>e!==outcomes[0].reason);
    await assert.rejects(colliersMainEnrichAll(1));
  `;
  const child=spawnSync(process.execPath,["--import","tsx","--import",loader,"--input-type=module","-e",script],{cwd:root,env,encoding:"utf8",timeout:15000});
  assert.equal(child.error,undefined);
  assert.equal(child.status,0,child.stderr);
  const observed=JSON.parse(readFileSync(calls,"utf8"));
  assert.equal(observed.scrape,3);
  assert.equal(observed.batch,9);
 } finally {rmSync(dir,{recursive:true,force:true});}
});


for (const mode of ["sitemap-api-limit", "sitemap-target-limit"]) {
 test(`Main acquisition stops immediately on ${mode}`, () => {
  const x=run(mode);
  assert.equal(x.status,88,x.stderr);
  assert.equal(x.calls.scrape,1);
  assert.equal(x.calls.batch,0);
  assert.deepEqual(x.calls.waits,[]);
  assert.equal(x.artifact,null);
  assert.match(x.stderr,/"stage":"sitemap"/);
  assert.doesNotMatch(x.stderr,/collecting colliers-main\/lease/);
 });
}

for (const [mode,code] of [["sitemap-denied",104],["sitemap-wall",104],["sitemap-timeout",105]] as const) {
 test(`Main acquisition reports ${mode} once across both transactions`, () => {
  const x=run(mode);
  assert.equal(x.status,code,x.stderr);
  assert.equal(x.calls.scrape,1);
  assert.equal(x.calls.batch,0);
  assert.deepEqual(x.calls.waits,[]);
  assert.doesNotMatch(x.stderr,/collecting colliers-main\/lease|terminal_bootstrap_denial/);
  assert.ok(!x.artifact || x.artifact.runMeta.evidenceOnly);
 });
}
