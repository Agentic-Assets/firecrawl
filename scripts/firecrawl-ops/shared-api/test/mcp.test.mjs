import { spawn } from "node:child_process";
import { createServer } from "node:http";
import assert from "node:assert/strict";
import test from "node:test";
import { once } from "node:events";
import { fileURLToPath } from "node:url";

test("stdio calls submit asynchronously and can reuse a key or read status", async (t) => {
  const token = "a".repeat(64),
    id = crypto.randomUUID();
  const server = createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer " + token);
    if (req.method === "GET") {
      assert.equal(req.url, "/v1/jobs/" + id);
      return res.end(
        JSON.stringify({ id, state: "done", result: { markdown: "ok" } }),
      );
    }
    let body = "";
    for await (const chunk of req) body += chunk;
    assert.equal(JSON.parse(body).key, "same-request-key");
    res.end(JSON.stringify({ id }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const child = spawn(
    process.execPath,
    [fileURLToPath(new URL("../mcp.mjs", import.meta.url))],
    {
      env: {
        SHARED_URL: "http://127.0.0.1:" + server.address().port,
        SHARED_TOKEN: token,
      },
    },
  );
  let output = "";
  child.stdout.on("data", (data) => (output += data));
  const scrape = {
    method: "tools/call",
    params: {
      name: "scrape",
      arguments: { url: "https://example.com", key: "same-request-key" },
    },
  };
  const messages = [
    { method: "initialize" },
    { method: "tools/list" },
    scrape,
    { method: "ping" },
    scrape,
    { method: "tools/call", params: { name: "status", arguments: { id } } },
  ];
  child.stdin.end(
    messages
      .map((msg, i) => JSON.stringify({ jsonrpc: "2.0", id: i, ...msg }))
      .join("\n") + "\n",
  );
  const [code] = await once(child, "close");
  assert.equal(code, 0);
  const replies = output
    .trim()
    .split("\n")
    .map((line) => JSON.parse(line).result);
  assert.equal(replies.length, messages.length);
  assert.equal(replies[1].tools.length, 4);
  assert.equal(JSON.parse(replies[2].content[0].text).id, id);
  assert.deepEqual(replies[3], {});
  assert.deepEqual(replies[2], replies[4]);
  assert.equal(JSON.parse(replies[5].content[0].text).result.markdown, "ok");
});
