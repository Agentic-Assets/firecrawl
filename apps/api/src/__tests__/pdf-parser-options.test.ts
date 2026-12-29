import {
  getFirePdfAsync,
  getPDFBlocks,
  getPDFMaxPages,
  getPDFPageMarkdown,
  getPDFPageMarkers,
  getPDFRefresh,
  getPDFMode,
  scrapeOptions,
  shouldParsePDF,
} from "../controllers/v2/types";

describe("PDF parser options", () => {
  it("enables pdf by default", () => {
    expect(scrapeOptions.parse({}).parsers).toEqual(["pdf"]);
    expect(shouldParsePDF(undefined)).toBe(true);
    expect(shouldParsePDF(["pdf"])).toBe(true);
  });

  it("opts out with an empty parser list", () => {
    expect(shouldParsePDF([])).toBe(false);
    expect(scrapeOptions.parse({ parsers: [] }).parsers).toEqual([]);
  });

  it("parses pdf mode and maxPages options", () => {
    expect(getPDFMode(["pdf"])).toBe("auto");
    expect(getPDFMode([{ type: "pdf", mode: "fast" }])).toBe("fast");
    expect(getPDFMaxPages([{ type: "pdf", maxPages: 10 }])).toBe(10);
    expect(
      scrapeOptions.parse({
        parsers: [{ type: "pdf", mode: "fast", maxPages: 25 }],
      }).parsers,
    ).toEqual([{ type: "pdf", mode: "fast", maxPages: 25 }]);
  });

  it("accepts OCR mode with the existing provider options", () => {
    const { parsers } = scrapeOptions.parse({
      parsers: [{
        type: "pdf",
        mode: "ocr",
        pageMarkdown: true,
        blocks: true,
        pageMarkers: true,
        refresh: true,
        __firePdfAsync: true,
      }],
    });
    expect(getPDFMode(parsers)).toBe("ocr");
    expect(getPDFPageMarkdown(parsers)).toBe(true);
    expect(getPDFBlocks(parsers)).toBe(true);
    expect(getPDFPageMarkers(parsers)).toBe(true);
    expect(getPDFRefresh(parsers)).toBe(true);
    expect(getFirePdfAsync(parsers)).toBe(true);
  });

  it("honors the canonical pages option on direct calls and queued legacy jobs", () => {
    expect(getPDFPageMarkdown([{ type: "pdf", pageMarkdown: true }])).toBe(true);
    expect(getPDFPageMarkdown([{ type: "pdf", pages: false, pageMarkdown: true }])).toBe(false);
  });

  it("rejects unknown parser values", () => {
    expect(scrapeOptions.safeParse({ parsers: ["unknown"] }).success).toBe(
      false,
    );
  });
});
