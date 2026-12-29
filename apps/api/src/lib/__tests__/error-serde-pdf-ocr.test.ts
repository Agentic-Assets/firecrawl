import { getErrorHttpResponse, endsEngineLoop } from "../error";
import { createService, replaceService } from "../../service/service";
import {
  coreErrors,
  deserializeTransportableError,
  serializeTransportableError,
} from "../error-serde";
import {
  PDFLowQualityError,
  PDFOCRBackpressureError,
  PDFOCRTimeoutError,
} from "../../scraper/scrapeURL/error";

describe("PDF OCR transportable error serde", () => {
  beforeAll(() => {
    replaceService(createService({}, {
      core: { name: "core", errors: coreErrors },
      logger: { error: vi.fn() },
    }));
  });

  afterAll(() => {
    replaceService(undefined);
  });
  it.each([
    {
      name: "backpressure",
      error: new PDFOCRBackpressureError("Local OCR capacity is full."),
      ErrorClass: PDFOCRBackpressureError,
      code: "SCRAPE_PDF_OCR_BACKPRESSURE",
      status: 429,
    },
    {
      name: "timeout",
      error: new PDFOCRTimeoutError("Docling timed out."),
      ErrorClass: PDFOCRTimeoutError,
      code: "SCRAPE_PDF_OCR_TIMEOUT",
      status: 504,
    },
    {
      name: "low-quality",
      error: new PDFLowQualityError(
        "Docling OCR output failed quality checks.",
      ),
      ErrorClass: PDFLowQualityError,
      code: "SCRAPE_PDF_LOW_QUALITY",
      status: 422,
    },
  ])("round-trips $name", ({ error, ErrorClass, code, status }) => {
    const roundTripped = deserializeTransportableError(
      serializeTransportableError(error),
    );

    expect(roundTripped).toBeInstanceOf(ErrorClass);
    expect(roundTripped?.code).toBe(code);
    expect(roundTripped?.message).toBe(error.message);
    expect(endsEngineLoop(roundTripped)).toBe(true);
    expect(getErrorHttpResponse(roundTripped)?.status).toBe(status);
  });
});
