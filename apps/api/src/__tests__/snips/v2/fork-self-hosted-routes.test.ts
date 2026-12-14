import { config } from "../../../config";
import { scrapeTimeout } from "../lib";

describe.skipIf(!config.TEST_SUITE_SELF_HOSTED)(
  "self-hosted service routes",
  () => {
    it(
      "exposes the local PDF format contract",
      async () => {
        const response = await fetch(`${config.TEST_API_URL}/v2/parse/formats`);
        expect(response.status).toBe(200);
      },
      scrapeTimeout,
    );

    it.each([
      ["POST", "/v2/agent"],
      ["GET", "/v2/browser"],
      ["POST", "/v2/browser"],
      ["POST", "/v2/interact"],
      ["POST", "/v2/extract"],
    ])(
      "returns 404 for removed %s %s",
      async (method, path) => {
        const response = await fetch(`${config.TEST_API_URL}${path}`, {
          method,
          ...(method === "POST"
            ? { headers: { "Content-Type": "application/json" }, body: "{}" }
            : {}),
        });
        expect(response.status).toBe(404);
      },
      scrapeTimeout,
    );
  },
);
