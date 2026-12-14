import "dotenv/config";
import { z } from "zod";
import { noLimits } from "../service/defaults";
import type { ServiceConfig } from "../service/service";
import { selfHostedConcurrencyLimit } from "./self-hosted-concurrency";

const dbAuthentication = z.stringbool().optional();
const defaultConcurrencyLimit = 2;

declare module "../service/request" {
  interface ScrapeOptionsFields {
    maxAge?: number;
    storeInCache?: boolean;
  }
}

export function selfHostedServiceConfig(
  env: NodeJS.ProcessEnv = process.env,
): ServiceConfig {
  const useDbAuthentication = dbAuthentication.parse(env.USE_DB_AUTHENTICATION);
  if (useDbAuthentication === true) {
    throw new Error(
      "USE_DB_AUTHENTICATION=true requires an authentication module. The self-hosted entry point does not provide one.",
    );
  }

  const limit = selfHostedConcurrencyLimit(
    useDbAuthentication,
    defaultConcurrencyLimit,
    env.SELF_HOSTED_CONCURRENCY_LIMIT,
  );
  return {
    modules: {
      limits: {
        ...noLimits(),
        concurrency: async () => limit,
        teamConcurrency: async () => limit,
      },
    },
    extensions: [
      {
        name: "fork-self-hosted",
        request: {
          scrapeOptions: {
            // Keep the wire contract for clients that opt out of cache reads
            // and writes. The self-hosted service has no URL index backend.
            maxAge: z.int().nonnegative().optional(),
            storeInCache: z.boolean().prefault(true),
          },
        },
      },
    ],
  };
}
