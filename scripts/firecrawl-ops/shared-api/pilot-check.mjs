// End-to-end pilot proof. Keys are read only from a private directory, never arguments.
import { readFileSync } from "node:fs";
import { strict as assert } from "node:assert";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { once } from "node:events";
import { fileURLToPath } from "node:url";
import { limits as L } from "./limits.mjs";
import { connect, pause } from "./client.mjs";
import { engine, step } from "./worker.mjs";

const endpoint = process.env.SHARED_URL;
const token = (name) =>
  readFileSync(process.env.KEY_DIR + "/" + name, "utf8").trim();
const client = (name) => connect({ endpoint, token: token(name) });
const pilot = client("pilot");
const runner = process.env.LIVE_RUNNER === "1" ? null : client("runner");
const execute =
  runner && engine(process.env.ENGINE_URL, process.env.SHARED_HOSTS.split(","));
// In supervised mode another job can be ahead of the probe, including a delayed retry.
// Set LIVE_RUNNER=1 for a deployed service so this process never claims any work.
async function finish(app, id) {
  const deadline = Date.now() + L.clientWaitMs;
  do {
    const report = await app.status(id);
    if (report.state === "done") return;
    if (report.state === "failed")
      throw new Error("probe failed: " + report.result?.error);
    if (!runner || !(await step(runner, execute))) await pause(L.pollMs);
  } while (Date.now() < deadline);
  throw new Error("probe pending: " + id);
}
const bad = connect({ endpoint, token: "0".repeat(64) });
await assert.rejects(bad.status(crypto.randomUUID()), /gateway_401/);
await assert.rejects(pilot.request("/v1/claim", {}), /gateway_404/);
await assert.rejects(
  pilot.submit("browser", "https://example.com/"),
  /gateway_400/,
);
const key = crypto.randomUUID();
const { id } = await pilot.submit("scrape", "https://example.com/", key);
assert.equal(
  (await pilot.submit("scrape", "https://example.com/", key)).id,
  id,
);
await assert.rejects(client("codex").status(id), /gateway_404/);
await finish(pilot, id);
assert.match(
  (await pilot.status(id)).result.markdown,
  /documentation examples/i,
);
console.log("Access, idempotency, isolation and public scrape passed");

for (const name of ["codex", "claude"]) {
  const child = process.env.CLIENT_DIR
    ? spawn(process.env.CLIENT_DIR + "/agent.sh", [name], {
        env: { PATH: process.env.PATH },
      })
    : spawn(
        process.execPath,
        [fileURLToPath(new URL("./mcp.mjs", import.meta.url))],
        { env: { SHARED_URL: endpoint, SHARED_TOKEN: token(name) } },
      );
  const output = createInterface({ input: child.stdout })[
    Symbol.asyncIterator
  ]();
  let seq = 0;
  async function rpc(method, params) {
    child.stdin.write(
      JSON.stringify({ jsonrpc: "2.0", id: ++seq, method, params }) + "\n",
    );
    const reply = JSON.parse((await output.next()).value);
    assert.equal(reply.id, seq);
    assert.ok(reply.result);
    return reply.result;
  }
  try {
    await rpc("initialize", {
      protocolVersion: "2025-06-18",
      capabilities: {},
      clientInfo: { name, version: "test" },
    });
    child.stdin.write(
      JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) +
        "\n",
    );
    assert.equal((await rpc("tools/list")).tools.length, 4);
    const job = JSON.parse(
      (
        await rpc("tools/call", {
          name: "scrape",
          arguments: { url: "https://example.com/" },
        })
      ).content[0].text,
    );
    assert.ok(job.id);
    await finish(client(name), job.id);
    const result = JSON.parse(
      (await rpc("tools/call", { name: "status", arguments: { id: job.id } }))
        .content[0].text,
    );
    assert.equal(result.state, "done");
    assert.match(result.result.markdown, /documentation examples/i);
    console.log(name + " identity passed through real stdio adapter");
  } finally {
    child.stdin.end();
    await once(child, "exit");
  }
}
for (const [name, operation] of [
  ["equire-preview", "map"],
  ["corbis-preview", "crawl"],
]) {
  const app = client(name);
  const { id } = await app.submit(
    operation,
    "https://www.iana.org/domains/reserved",
  );
  await finish(app, id);
  const report = await app.status(id);
  assert.equal(report.state, "done");
  const count = (report.result.links ?? report.result.pages).length;
  assert.ok(count > 0);
  console.log(
    name + " identity, server-side client, " + operation + ", items " + count,
  );
}
