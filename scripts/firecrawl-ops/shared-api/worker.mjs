import { readFileSync } from "node:fs";
import { limits as L } from "./limits.mjs";
import { readJson, validatedJob } from "./contract.mjs";
import { connect, pause } from "./client.mjs";

function checkStatus(status) {
  if (status === 429) throw new Error("rate_limited");
  if (status >= 500 || status === 408) throw new Error("unavailable");
  if (!(status >= 200 && status < 300)) throw new Error("blocked");
}

export function engine(endpoint, hosts, token) {
  if (token !== undefined && !/^[a-f0-9]{64}$/.test(token))
    throw new Error("invalid_engine_key");
  const base = new URL(endpoint);
  if (
    base.origin + "/" !== base.href ||
    base.protocol !== "http:" ||
    base.hostname !== "127.0.0.1"
  )
    throw new Error("engine_must_be_loopback");
  async function fetchPage(route, url) {
    const body =
      route === "map"
        ? { url, limit: L.mapLinks, includeSubdomains: false }
        : {
            url,
            formats: ["markdown"],
            onlyMainContent: true,
            timeout: L.engineTimeoutMs,
          };
    const response = await fetch(base.origin + "/v2/" + route, {
      method: "POST",
      body: JSON.stringify(body),
      redirect: "error",
      signal: AbortSignal.timeout(L.engineTimeoutMs),
      headers: {
        "Content-Type": "application/json",
        ...(token && { Authorization: "Bearer " + token }),
      },
    }).catch((error) => {
      if (error.name === "TimeoutError") throw error;
      throw new Error("unavailable");
    });
    // A loopback 401 concerns the runner. Target status lives in metadata.
    if (response.status === 401) throw new Error("engine_401");
    checkStatus(response.status);
    const result = await readJson(response, L.engineBytes);
    if (!result?.success || result.data?.source === "firecrawl-cloud")
      throw new Error("blocked");
    if (result.data?.metadata?.statusCode)
      checkStatus(result.data.metadata.statusCode);
    if (result.data?.blocked) throw new Error("blocked");
    return result;
  }
  async function scrape(url) {
    const { data } = await fetchPage("scrape", url);
    if (!data?.metadata) throw new Error("invalid_result");
    checkStatus(data.metadata.statusCode);
    const final = validatedJob(
      { url: data.metadata.url, operation: "scrape" },
      [new URL(url).hostname],
    );
    if (typeof data.markdown !== "string" || !data.markdown.trim())
      throw new Error("empty");
    return { url: final.url, markdown: data.markdown, warning: !!data.warning };
  }
  return async function execute({ url, operation }) {
    const job = validatedJob({ url, operation }, hosts);
    if (operation === "scrape") return scrape(job.url);
    const { links } = await fetchPage("map", job.url);
    if (!Array.isArray(links)) throw new Error("invalid_result");
    const allowed = new Set();
    for (const link of links.slice(0, L.mapLinks)) {
      try {
        allowed.add(
          validatedJob({ operation: "scrape", url: link?.url }, [
            new URL(job.url).hostname,
          ]).url,
        );
      } catch {
        /* Omit cross-site links and unsupported URLs. */
      }
    }
    // The patched mapper returns no links for a denied seed or paced site.
    // Do not turn that into a direct seed request.
    if (!allowed.size) throw new Error("empty");
    if (operation === "map") {
      return {
        links: [...allowed],
        limited: links.length >= L.mapLinks,
        omitted: links.length - allowed.size,
      };
    }
    const pages = [],
      failures = [];
    let transient;
    for (const target of [...new Set([job.url, ...allowed])].slice(
      0,
      L.crawlPages,
    )) {
      try {
        pages.push(await scrape(target));
      } catch (error) {
        if (error.message === "engine_401") throw error;
        if (!pages.length && error.message === "rate_limited") throw error;
        if (error.name === "TimeoutError" || error.message === "unavailable")
          transient = error;
        failures.push(target);
        if (error.message === "rate_limited") break;
      }
    }
    if (!pages.length) throw transient ?? new Error("empty");
    return { pages, failures, bounded: true, discovered: allowed.size };
  };
}

export async function step(gateway, execute) {
  const { job } = await gateway.request("/v1/claim", {});
  if (!job) return false;
  const started = Date.now();
  let report;
  try {
    report = { lease: job.lease, outcome: "ok", result: await execute(job) };
    if (Buffer.byteLength(JSON.stringify(report)) > L.resultBytes)
      throw new Error("size");
  } catch (error) {
    if (error.message === "engine_401") throw error;
    const reason =
      error.name === "TimeoutError"
        ? "timeout"
        : ["empty", "size", "rate_limited", "blocked", "unavailable"].includes(
              error.message,
            )
          ? error.message
          : "invalid_result";
    report = {
      lease: job.lease,
      error: reason,
      outcome: ["timeout", "unavailable", "rate_limited"].includes(reason)
        ? "retry"
        : "failed",
    };
  }
  const { state } = await gateway.request("/v1/jobs/" + job.id, report);
  console.log(
    JSON.stringify({
      id: job.id,
      operation: job.operation,
      host: new URL(job.url).hostname,
      state,
      error: report.error,
      milliseconds: Date.now() - started,
    }),
  );
  return true;
}

// systemd invokes the release through a symlink. Node resolves import.meta.url.
if (import.meta.main) {
  const gateway = connect({
    endpoint: process.env.SHARED_URL,
    token: process.env.CREDENTIALS_DIRECTORY
      ? readFileSync(
          process.env.CREDENTIALS_DIRECTORY + "/runner",
          "utf8",
        ).trim()
      : process.env.SHARED_TOKEN,
  });
  const execute = engine(
    process.env.ENGINE_URL,
    process.env.SHARED_HOSTS.split(","),
    process.env.CREDENTIALS_DIRECTORY
      ? readFileSync(
          process.env.CREDENTIALS_DIRECTORY + "/engine",
          "utf8",
        ).trim()
      : process.env.FIRECRAWL_LOCAL_TOKEN,
  );
  do {
    try {
      if (!(await step(gateway, execute))) await pause(L.idleMs);
    } catch (error) {
      console.error(
        /^(?:gateway_\d+|engine_401)$/.test(error.message)
          ? error.message
          : "gateway_unavailable",
      );
      if (["gateway_401", "gateway_403", "engine_401"].includes(error.message))
        process.exit(77);
      await pause(L.retryMs);
    }
  } while (!process.argv.includes("--once"));
}
