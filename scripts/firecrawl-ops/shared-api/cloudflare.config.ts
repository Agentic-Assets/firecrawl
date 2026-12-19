import { bindings, defineConfig, exports } from "cf/config";
import * as entrypoint from "./gateway.mjs" with { type: "cf-worker" };

export default defineConfig({
  worker: {
    name: "aa-firecrawl-private",
    compatibilityDate: "2026-10-23",
    entrypoint,
    workersDev: true,
    previewUrls: false,
    observability: { enabled: false },
    env: { ACCESS: bindings.secret() },
    exports: { JobStore: exports.durableObject({ storage: "sqlite" }) },
  },
});
