import { describe, expect, it } from "vitest";
import { buildV2RequestSchemas } from "../controllers/v2/types";
import { coreParts, createService } from "../service";
import { selfHostedServiceConfig } from "./self-hosted-service";

describe("fork self-hosted service configuration", () => {
  it.each([
    [undefined, "8", 2],
    ["false", undefined, 2],
    ["false", "", 2],
    ["false", "0", 2],
    ["false", "33", 2],
    ["false", "1.5", 2],
    ["false", "8", 8],
    ["false", "32", 32],
  ])(
    "resolves both concurrency lookups for auth %s and limit %s",
    async (dbAuth, configuredLimit, expected) => {
      const instance = createService(
        selfHostedServiceConfig({
          USE_DB_AUTHENTICATION: dbAuth,
          SELF_HOSTED_CONCURRENCY_LIMIT: configuredLimit,
        }),
        coreParts(),
      );
      const ctx = { teamId: "bypass", zeroDataRetention: false };
      expect(await instance.modules.limits.concurrency(ctx)).toBe(expected);
      expect(await instance.modules.limits.teamConcurrency(ctx.teamId)).toBe(
        expected,
      );
    },
  );

  it("refuses to start the default service in legacy authenticated mode", () => {
    expect(() =>
      selfHostedServiceConfig({ USE_DB_AUTHENTICATION: "true" }),
    ).toThrow("requires an authentication module");
    expect(() =>
      selfHostedServiceConfig({ USE_DB_AUTHENTICATION: "invalid" }),
    ).toThrow();
  });

  it("preserves and validates caller cache choices through the active request schemas", () => {
    const instance = createService(selfHostedServiceConfig({}), {
      ...coreParts(),
      buildRequestSchemas: buildV2RequestSchemas,
    });
    const body = {
      url: "https://example.com",
      proxy: "stealth",
      maxAge: 0,
      storeInCache: false,
    };
    expect(instance.schemas.scrape.parse(body)).toMatchObject(body);
    expect(
      instance.schemas.batchScrape.parse({
        urls: [body.url],
        maxAge: 0,
        storeInCache: false,
      }),
    ).toMatchObject({ maxAge: 0, storeInCache: false });
    expect(
      instance.schemas.scrape.safeParse({ ...body, maxAge: -1 }).success,
    ).toBe(false);
    expect(
      instance.schemas.scrape.safeParse({ ...body, storeInCache: "false" })
        .success,
    ).toBe(false);
  });
});
