import { limits as L } from "./limits.mjs";
import { readJson } from "./contract.mjs";

export const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function connect({ endpoint, token }) {
  const base = new URL(endpoint);
  if (
    (base.protocol !== "https:" &&
      !(base.protocol === "http:" && base.hostname === "127.0.0.1")) ||
    base.href !== base.origin + "/" ||
    !/^[a-f0-9]{64}$/.test(token)
  )
    throw new Error("invalid_configuration");
  async function request(path, body) {
    const response = await fetch(base.origin + path, {
      method: body ? "POST" : "GET",
      ...(body && { body: JSON.stringify(body) }),
      headers: {
        Authorization: "Bearer " + token,
        "Content-Type": "application/json",
      },
      redirect: "error",
      signal: AbortSignal.timeout(L.requestTimeoutMs),
    });
    if (!response.ok) throw new Error("gateway_" + response.status);
    return readJson(response, L.resultBytes + L.requestBytes);
  }
  const status = (id) => {
    if (!/^[0-9a-f-]{36}$/.test(id)) throw new Error("invalid_job_id");
    return request("/v1/jobs/" + id);
  };
  const submit = (operation, url, key = crypto.randomUUID()) =>
    request("/v1/jobs", { job: { operation, url }, key });
  async function run(operation, url, key = crypto.randomUUID()) {
    const { id } = await submit(operation, url, key);
    const deadline = Date.now() + L.clientWaitMs;
    do {
      await pause(L.pollMs);
      const report = await status(id).catch((error) => {
        if (
          ["gateway_401", "gateway_403", "gateway_404"].includes(error.message)
        )
          throw error;
        return { id, state: "pending" };
      });
      if (report.state === "done" || report.state === "failed") return report;
    } while (Date.now() < deadline);
    return { id, state: "pending" };
  }
  return { request, submit, run, status };
}
