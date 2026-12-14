// Issue credentials to a NEW local directory only. The gateway receives hashes.
import { mkdirSync, writeFileSync } from "node:fs";
import { randomBytes, createHash } from "node:crypto";
import { operations, validatedJob } from "./contract.mjs";

const [directory, expires, ...hosts] = process.argv.slice(2);
const until = Date.parse(expires);
if (!directory || !hosts.length || !(until > Date.now()))
  throw new Error(
    "Expected new directory, expiry in ISO-8601 and approved HTTPS hostnames",
  );
for (const host of hosts)
  validatedJob({ operation: "scrape", url: "https://" + host }, [host]);
mkdirSync(directory, { mode: 0o700 });
const config = {};
for (const name of [
  "codex",
  "claude",
  "equire-preview",
  "corbis-preview",
  "pilot",
  "runner",
]) {
  const token = randomBytes(32).toString("hex");
  writeFileSync(directory + "/" + name, token + "\n", {
    mode: 0o600,
    flag: "wx",
  });
  const digest = createHash("sha256").update(token).digest("hex");
  config[digest] =
    name === "runner"
      ? { name, role: "worker", until }
      : { name, role: "client", hosts, operations, until };
}
writeFileSync(
  directory + "/gateway.json",
  JSON.stringify({ ACCESS: JSON.stringify(config) }),
  { mode: 0o600, flag: "wx" },
);
