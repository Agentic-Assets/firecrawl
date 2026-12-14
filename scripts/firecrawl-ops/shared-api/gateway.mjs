import { DurableObject } from "cloudflare:workers";
import { init, handle, expire } from "./jobs.mjs";
import { readJson } from "./contract.mjs";
import { limits as L } from "./limits.mjs";

export class JobStore extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = (query, ...values) =>
      ctx.storage.sql.exec(query, ...values).toArray();
    init(this.sql);
  }

  async invoke(actor, method, path, data) {
    const storage = this.ctx.storage;
    if (path === "/v1/jobs" && method === "POST" && !(await storage.getAlarm()))
      await storage.setAlarm(Date.now() + L.retentionMs);
    const response = storage.transactionSync(() =>
      handle(this.sql, actor, method, path, data),
    );
    if (path !== "/v1/claim" && method === "POST")
      console.log(
        JSON.stringify({
          client: actor.name,
          action: path === "/v1/jobs" ? "submit" : "report",
          status: response.status,
          at: new Date().toISOString(),
        }),
      );
    return response;
  }

  async alarm() {
    expire(this.sql, Date.now());
    const [{ next }] = this.sql("SELECT MIN(created) AS next FROM jobs");
    if (next) await this.ctx.storage.setAlarm(next + L.retentionMs);
  }
}

export default {
  async fetch(request, env, ctx) {
    const fail = (status) =>
      new Response(null, { status, headers: { "cache-control": "no-store" } });
    const url = new URL(request.url);
    if (
      (url.protocol !== "https:" && url.hostname !== "127.0.0.1") ||
      url.search ||
      request.headers.has("origin") ||
      !["POST", "GET"].includes(request.method)
    )
      return fail(403);
    const token = request.headers
      .get("authorization")
      ?.match(/^Bearer ([a-f0-9]{64})$/)?.[1];
    if (!token || !env.ACCESS) return fail(401);
    const bytes = await crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(token),
    );
    const hash = Array.from(new Uint8Array(bytes), (b) =>
      b.toString(16).padStart(2, "0"),
    ).join("");
    const actor = JSON.parse(env.ACCESS)[hash];
    if (
      !actor ||
      !["client", "worker"].includes(actor.role) ||
      !(actor.until > Date.now())
    )
      return fail(401);
    let data;
    if (request.method === "POST") {
      if (
        request.headers.get("content-type")?.split(";")[0] !==
        "application/json"
      )
        return fail(415);
      try {
        data = await readJson(
          request,
          actor.role === "worker" ? L.resultBytes : L.requestBytes,
        );
      } catch {
        return fail(400);
      }
    }
    const store = ctx.exports.JobStore.getByName("pilot");
    return store.invoke(actor, request.method, url.pathname, data);
  },
};
