import { createServer } from "node:http";
import { once } from "node:events";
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

    it.skipIf(!config.ALLOW_LOCAL_WEBHOOKS)(
      "scrapes new content with the collector's fresh-detail request",
      async () => {
        let title = "First listing title";
        const fixture = createServer((_req, res) => {
          res.writeHead(200, { "Content-Type": "text/html" });
          res.end(
            `<!doctype html><title>${title}</title><main><h1>${title}</h1><a href="/listing">Details</a></main>`,
          );
        });
        try {
          fixture.listen(0, "127.0.0.1");
          await once(fixture, "listening");
          const address = fixture.address();
          if (!address || typeof address === "string") {
            throw new Error("Expected a loopback fixture port");
          }
          const body = {
            url: `http://127.0.0.1:${address.port}/property`,
            formats: [
              "markdown",
              "links",
              "images",
              "rawHtml",
              {
                type: "attributes",
                selectors: [
                  { selector: "div[component=video]", attribute: "url" },
                  { selector: "iframe", attribute: "src" },
                  { selector: "a", attribute: "href" },
                  { selector: "video source", attribute: "src" },
                  { selector: "[data-video-url]", attribute: "data-video-url" },
                ],
              },
            ],
            onlyMainContent: false,
            proxy: "stealth",
            maxAge: 0,
            storeInCache: false,
            timeout: 15_000,
          };
          const scrape = async () => {
            const response = await fetch(`${config.TEST_API_URL}/v2/scrape`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            const result = await response.json();
            expect(response.status, JSON.stringify(result)).toBe(200);
            expect(result).toMatchObject({ success: true });
            return result;
          };
          expect(await scrape()).toMatchObject({
            data: {
              markdown: expect.stringContaining("First listing title"),
              attributes: expect.arrayContaining([
                {
                  selector: "a",
                  attribute: "href",
                  values: [`http://127.0.0.1:${address.port}/listing`],
                },
              ]),
            },
          });
          title = "Updated listing title";
          expect(await scrape()).toMatchObject({
            data: {
              markdown: expect.stringContaining("Updated listing title"),
            },
          });
        } finally {
          fixture.close();
          fixture.closeAllConnections();
        }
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
