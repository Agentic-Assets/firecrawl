import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, symlink } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

test("runner claims work through the systemd current release symlink", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "runner-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const current = join(dir, "current");
  await symlink(fileURLToPath(new URL("../", import.meta.url)), current, "dir");
  let claims = 0;
  const server = createServer((req, res) => {
    assert.equal(req.url, "/v1/claim");
    claims++;
    res.writeHead(401).end();
  });
  t.after(() => server.close());
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const child = spawn(
    process.execPath,
    [join(current, "worker.mjs"), "--once"],
    {
      env: {
        SHARED_URL: "http://127.0.0.1:" + server.address().port,
        SHARED_TOKEN: "a".repeat(64),
        SHARED_HOSTS: "example.com",
        ENGINE_URL: "http://127.0.0.1:35303",
      },
    },
  );
  const [code] = await once(child, "close");
  assert.equal(claims, 1);
  assert.equal(code, 77);
});
