import { limits } from "./limits.mjs";

export const sourceUrl =
  "https://github.com/Agentic-Assets/firecrawl/tree/main/scripts/firecrawl-ops/shared-api";

export const operations = ["scrape", "map", "crawl"];

export function validatedJob(input, hosts) {
  if (
    !input ||
    Object.keys(input).some((k) => !["operation", "url"].includes(k)) ||
    !operations.includes(input.operation) ||
    typeof input.url !== "string" ||
    input.url.length > limits.maxUrl
  )
    throw new Error("invalid_job");
  const url = new URL(input.url);
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    url.port ||
    url.search ||
    url.hash ||
    !hosts.includes(url.hostname) ||
    !/^[a-z][a-z0-9.-]*\.[a-z]{2,}$/.test(url.hostname)
  )
    throw new Error("invalid_url");
  return { operation: input.operation, url: url.href };
}

export async function readJson(source, maxBytes) {
  if (!source.body || Number(source.headers.get("content-length")) > maxBytes)
    throw new Error("size");
  const reader = source.body.getReader();
  let bytes = 0,
    body = "";
  const decoder = new TextDecoder("utf-8", { fatal: true });
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    bytes += value.byteLength;
    if (bytes > maxBytes) {
      await reader.cancel();
      throw new Error("size");
    }
    body += decoder.decode(value, { stream: true });
  }
  return JSON.parse(body + decoder.decode());
}
