import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { detectPdf } from "@mendable/firecrawl-rs";
import { config } from "../../../../../config";
import type { Meta } from "../../..";
import { PDFOCRBackpressureError } from "../../../error";
import { robustFetch } from "../../../lib/fetch";
import { scrapePDFWithFirePDFAsync } from "../fire-pdf/async";
import { scrapePDF } from "..";

vi.mock("@mendable/firecrawl-rs", () => ({
  detectPdf: vi.fn(),
  processPdf: vi.fn(),
}));

vi.mock("../../../lib/fetch", () => ({ robustFetch: vi.fn() }));
vi.mock("../fire-pdf/async", () => ({
  scrapePDFWithFirePDFAsync: vi.fn(),
}));

describe("the PDF engine with the local Docling adapter", () => {
  const original = {
    FIRE_PDF_BASE_URL: config.FIRE_PDF_BASE_URL,
    FIRE_PDF_ENABLE: config.FIRE_PDF_ENABLE,
    FIRE_PDF_ASYNC_ALLOW_REQUEST_OVERRIDE:
      config.FIRE_PDF_ASYNC_ALLOW_REQUEST_OVERRIDE,
    FIRE_PDF_BY_REFERENCE_ENABLE: config.FIRE_PDF_BY_REFERENCE_ENABLE,
  };
  let dir: string;
  let meta: Meta;

  beforeEach(async () => {
    vi.clearAllMocks();
    config.FIRE_PDF_BASE_URL = "http://host.docker.internal:31337";
    config.FIRE_PDF_ENABLE = true;
    config.FIRE_PDF_ASYNC_ALLOW_REQUEST_OVERRIDE = true;
    config.FIRE_PDF_BY_REFERENCE_ENABLE = true;

    dir = await mkdtemp(join(tmpdir(), "firecrawl-docling-engine-"));
    const filePath = join(dir, "example.pdf");
    await writeFile(filePath, "%PDF-1.4");
    const logger = {
      debug: vi.fn(),
      info: vi.fn(),
      warn: vi.fn(),
      error: vi.fn(),
      child: vi.fn(() => logger),
    };
    const url = "https://example.invalid/example.pdf";
    const ctx = { teamId: "team-local" };
    meta = {
      id: "docling-parse-test",
      ctx,
      url,
      options: {
        parsers: [
          {
            type: "pdf",
            mode: "ocr",
            pages: true,
            maxPages: 1,
            __firePdfAsync: true,
          },
        ],
      },
      internalOptions: { teamId: "team-local", forceEngine: "pdf" },
      abort: {
        asSignal: () => new AbortController().signal,
        scrapeTimeout: () => 60_000,
        throwIfAborted: vi.fn(),
      },
      logger,
      pdfPrefetch: {
        filePath,
        url,
        status: 200,
        proxyUsed: "basic",
      },
    } as unknown as Meta;
    vi.mocked(detectPdf).mockResolvedValue({
      pageCount: 2,
      pdfType: "Scanned",
      title: "Fixture",
      processingTimeMs: 1,
      pagesNeedingOcr: [1, 2],
      confidence: 1,
      isComplex: false,
      logs: [],
    });
  });

  afterEach(async () => {
    Object.assign(config, original);
    await rm(dir, { recursive: true, force: true });
  });

  it("uses sync OCR and returns the per-page data and diagnostics", async () => {
    vi.mocked(robustFetch).mockResolvedValue({
      markdown: "Page one markdown",
      metadata: { engine: "docling", profile: "research-page-aware" },
      pages: [{ page: 1, markdown: "Page one markdown" }],
      pages_processed: 1,
    });

    await expect(scrapePDF(meta)).resolves.toMatchObject({
      markdown: "Page one markdown",
      pages: [{ pageNumber: 1, markdown: "Page one markdown" }],
      pdfMetadata: {
        numPages: 1,
        totalPages: 2,
        title: "Fixture",
        ocr: { engine: "docling", profile: "research-page-aware" },
      },
    });
    expect(robustFetch).toHaveBeenCalledOnce();
    expect(robustFetch).toHaveBeenCalledWith(
      expect.objectContaining({
        url: "http://host.docker.internal:31337/ocr",
        body: expect.objectContaining({
          mode: "ocr",
          max_pages: 1,
          include_page_markdown: true,
        }),
      }),
    );
    expect(scrapePDFWithFirePDFAsync).not.toHaveBeenCalled();
  });

  it("propagates local capacity errors through the PDF engine", async () => {
    vi.mocked(robustFetch).mockRejectedValue({
      cause: {
        response: { status: 429, body: { code: "LOCAL_FIREPDF_BACKPRESSURE" } },
      },
    });

    await expect(scrapePDF(meta)).rejects.toBeInstanceOf(
      PDFOCRBackpressureError,
    );
    expect(robustFetch).toHaveBeenCalledOnce();
    expect(scrapePDFWithFirePDFAsync).not.toHaveBeenCalled();
  });
});
