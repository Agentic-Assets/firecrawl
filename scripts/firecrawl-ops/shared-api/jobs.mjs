import { limits as L } from "./limits.mjs";
import { validatedJob, sourceUrl } from "./contract.mjs";

export function init(sql) {
  sql(`CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, client TEXT NOT NULL, dedupe TEXT NOT NULL,
    payload TEXT NOT NULL, created INTEGER NOT NULL, state TEXT NOT NULL,
    lease TEXT, ready INTEGER NOT NULL, attempts INTEGER DEFAULT 0,
    result TEXT, UNIQUE(client, dedupe))`);
  sql("CREATE INDEX IF NOT EXISTS ready_jobs ON jobs(state,ready)");
  sql("CREATE INDEX IF NOT EXISTS client_jobs ON jobs(client,created)");
  sql(
    "CREATE TABLE IF NOT EXISTS daily (client TEXT PRIMARY KEY, day INTEGER, used INTEGER)",
  );
}

export function expire(sql, now) {
  sql("DELETE FROM jobs WHERE created <= ?", now - L.retentionMs);
  sql("DELETE FROM daily WHERE day < ?", Math.floor(now / 86400000));
}

function reply(status, data) {
  return Response.json(data, {
    status,
    headers: {
      "cache-control": "no-store",
      Link: `<${sourceUrl}>; rel="source"`,
    },
  });
}

// Invoked synchronously in one transaction. Only authenticated identity reaches this layer.
export function handle(sql, actor, method, path, data, now = Date.now()) {
  expire(sql, now);
  const worker = actor.role === "worker";
  const name = actor.name;
  const missing = () => reply(404, { error: "not_found" });
  if (worker && method === "POST" && path === "/v1/claim") {
    sql(
      `UPDATE jobs SET state='failed', lease=NULL, result=?
      WHERE state='running' AND ready<=? AND attempts>=?`,
      JSON.stringify({ error: "lease_expired" }),
      now,
      L.attempts,
    );
    const [job] = sql(
      `SELECT id,payload,attempts FROM jobs
      WHERE state IN ('queued','running') AND ready<=? AND attempts<?
      ORDER BY created,id LIMIT 1`,
      now,
      L.attempts,
    );
    if (!job) return reply(200, { job: null });
    const lease = crypto.randomUUID();
    sql(
      "UPDATE jobs SET state='running', lease=?, ready=?, attempts=attempts+1 WHERE id=?",
      lease,
      now + L.leaseMs,
      job.id,
    );
    return reply(200, {
      job: { id: job.id, lease, ...JSON.parse(job.payload) },
    });
  }
  const match = /^\/v1\/jobs\/([0-9a-f-]{36})$/.exec(path);
  if (worker && method === "POST" && match) {
    if (
      !data ||
      typeof data.lease !== "string" ||
      !["ok", "retry", "failed"].includes(data.outcome)
    )
      return reply(400, { error: "invalid_result" });
    const [job] = sql(
      "SELECT attempts FROM jobs WHERE id=? AND state='running' AND lease=? AND ready>?",
      match[1],
      data.lease,
      now,
    );
    if (!job) return reply(409, { error: "stale_lease" });
    const state =
      data.outcome === "ok"
        ? "done"
        : data.outcome === "retry" && job.attempts < L.attempts
          ? "queued"
          : "failed";
    const result =
      state === "done"
        ? data.result
        : {
            error: [
              "timeout",
              "size",
              "unavailable",
              "blocked",
              "empty",
              "invalid_result",
              "rate_limited",
            ].includes(data.error)
              ? data.error
              : "unavailable",
          };
    if (state === "done" && (!result || typeof result !== "object"))
      return reply(400, { error: "invalid_result" });
    sql(
      "UPDATE jobs SET state=?, result=?, lease=NULL, ready=? WHERE id=?",
      state,
      state === "queued" ? null : JSON.stringify(result),
      now + L.retryMs,
      match[1],
    );
    return reply(200, { state });
  }
  if (worker) return missing();
  if (match && method === "GET") {
    const [job] = sql(
      "SELECT id,state,result,attempts FROM jobs WHERE id=? AND client=?",
      match[1],
      name,
    );
    return job
      ? reply(200, { ...job, result: JSON.parse(job.result) })
      : missing();
  }
  if (method !== "POST" || path !== "/v1/jobs") return missing();
  let payload;
  try {
    const job = validatedJob(data.job, actor.hosts);
    if (!actor.operations.includes(job.operation))
      return reply(403, { error: "not_allowed" });
    payload = JSON.stringify(job);
  } catch {
    return reply(400, { error: "invalid_job" });
  }
  if (typeof data.key !== "string" || !/^[A-Za-z0-9_-]{12,100}$/.test(data.key))
    return reply(400, { error: "invalid_key" });
  const [prior] = sql(
    "SELECT id,payload FROM jobs WHERE client=? AND dedupe=?",
    name,
    data.key,
  );
  if (prior)
    return prior.payload === payload
      ? reply(200, { id: prior.id })
      : reply(409, { error: "key_reused" });
  const day = Math.floor(now / 86400000);
  const [quota] = sql(
    "SELECT used FROM daily WHERE client=? AND day=?",
    name,
    day,
  );
  const [recent] = sql(
    `SELECT sum(created>?) AS minute, sum(state IN ('queued','running')) AS pending
    FROM jobs WHERE client=?`,
    now - 60000,
    name,
  );
  if (
    recent.minute >= L.requestsPerMinute ||
    recent.pending >= L.maxPending ||
    quota?.used >= L.requestsPerDay
  )
    return reply(429, { error: "quota" });
  const id = crypto.randomUUID();
  sql(
    "INSERT INTO jobs(id,client,dedupe,payload,created,state,ready) VALUES (?,?,?,?,?,'queued',?)",
    id,
    name,
    data.key,
    payload,
    now,
    now,
  );
  sql(
    "INSERT INTO daily VALUES (?,?,?) ON CONFLICT(client) DO UPDATE SET day=excluded.day, used=excluded.used",
    name,
    day,
    (quota?.used ?? 0) + 1,
  );
  return reply(202, { id });
}
