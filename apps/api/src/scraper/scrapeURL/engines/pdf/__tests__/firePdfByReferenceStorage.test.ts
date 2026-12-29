const gcsFake = vi.hoisted(() => ({
  copies: [] as Array<{
    srcBucket: string;
    srcKey: string;
    generation?: string;
    destBucket: string;
    destKey: string;
  }>,
  reset() {
    this.copies = [];
  },
}));

vi.mock("../../../../../lib/pdf-storage", async () => {
  const { PassThrough } = await import("node:stream");
  const makeFile = (
    bucket: string,
    key: string,
    opts?: { generation?: string },
  ) => ({
    _bucket: bucket,
    _key: key,
    copy: async (dest: { _bucket: string; _key: string }) => {
      gcsFake.copies.push({
        srcBucket: bucket,
        srcKey: key,
        generation: opts?.generation,
        destBucket: dest._bucket,
        destKey: dest._key,
      });
    },
    createWriteStream: () => {
      const p = new PassThrough();
      p.resume();
      return p;
    },
  });
  return {
    storage: {
      bucket: (bucket: string) => ({
        file: (key: string, opts?: { generation?: string }) =>
          makeFile(bucket, key, opts),
      }),
    },
  };
});

import {
  byReferenceReachableForRequest,
  largePdfLimitBytes,
  rewritePdfInputForFirePdf,
  uploadPdfInputForFirePdf,
} from "../fire-pdf/by-reference";
import { config } from "../../../../../config";
import { unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

function makeMeta() {
  const noopLogger: any = {
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
    debug: vi.fn(),
    child: vi.fn(function child() {
      return noopLogger;
    }),
  };
  return {
    id: "scrape-id-handoff",
    logger: noopLogger,
    abort: {
      throwIfAborted: vi.fn(),
      asSignal: vi.fn(() => new AbortController().signal),
      scrapeTimeout: vi.fn(() => undefined),
    },
    internalOptions: { teamId: "team-x" },
  } as any;
}

describe("fire-engine GCS handoff (bucket allowlists)", () => {
  // The inbound allowlist is opt-in: configure it for these tests so the
  // rejection cases exercise the bucket comparison, not the unset guard.
  const ORIGINAL_BUCKET = config.FIRE_ENGINE_PDF_GCS_BUCKET;
  beforeAll(() => {
    (config as any).FIRE_ENGINE_PDF_GCS_BUCKET = "fire-engine-scrape-storage";
  });
  afterAll(() => {
    (config as any).FIRE_ENGINE_PDF_GCS_BUCKET = ORIGINAL_BUCKET;
  });

  it("rewrite refuses a source outside fire-engine's handoff bucket", async () => {
    // Never copies out of an arbitrary bucket named by response data; the
    // caller falls back to the streaming upload of the local temp file.
    await expect(
      rewritePdfInputForFirePdf(makeMeta(), {
        uri: "gs://attacker-bucket/inputs/evil.pdf",
        sha256: "ab".repeat(32),
        sizeBytes: 1024,
      }),
    ).resolves.toBeNull();
  });

  it("rewrite refuses a malformed uri", async () => {
    await expect(
      rewritePdfInputForFirePdf(makeMeta(), {
        uri: "https://storage.googleapis.com/not-a-gs-uri.pdf",
        sha256: "ab".repeat(32),
        sizeBytes: 1024,
      }),
    ).resolves.toBeNull();
  });
});

describe("FirePDF by-reference routing", () => {
  const original = {
    FIRE_PDF_BASE_URL: config.FIRE_PDF_BASE_URL,
    FIRE_PDF_BY_REFERENCE_ENABLE: config.FIRE_PDF_BY_REFERENCE_ENABLE,
  };

  afterEach(() => {
    Object.assign(config, original);
  });

  it.each([
    ["https://fire-pdf.example.com", true, false, true],
    ["https://fire-pdf.example.com", false, false, false],
    ["https://fire-pdf.example.com", true, true, false],
    ["http://host.docker.internal:31337", true, false, false],
  ] as const)(
    "checks by-reference eligibility for %s with placement %s and ZDR %s",
    (url, enabled, zeroDataRetention, expected) => {
      config.FIRE_PDF_BASE_URL = url;
      config.FIRE_PDF_BY_REFERENCE_ENABLE = enabled;
      const meta = makeMeta();
      meta.options = { parsers: [{ type: "pdf", pages: true }] };
      meta.internalOptions.zeroDataRetention = zeroDataRetention;
      expect(byReferenceReachableForRequest(meta)).toBe(expected);
    },
  );
});

describe("largePdfLimitBytes (team tiers)", () => {
  const ORIGINAL = {
    ids: config.PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS,
    def: config.PDF_BY_REFERENCE_MAX_BYTES_DEFAULT,
    priv: config.PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED,
  };
  afterEach(() => {
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = ORIGINAL.ids;
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_DEFAULT = ORIGINAL.def;
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED = ORIGINAL.priv;
  });

  function metaForTeam(teamId?: string) {
    return { internalOptions: { teamId } } as any;
  }

  it("returns the default cap (50MB) for unlisted teams", () => {
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = "team-a, team-b";
    expect(largePdfLimitBytes(metaForTeam("team-x"))).toBe(50 * 1024 * 1024);
    expect(largePdfLimitBytes(metaForTeam(undefined))).toBe(50 * 1024 * 1024);
  });

  it("returns the privileged cap (256MB) for allowlisted teams", () => {
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = "team-a, team-b";
    expect(largePdfLimitBytes(metaForTeam("team-a"))).toBe(256 * 1024 * 1024);
    expect(largePdfLimitBytes(metaForTeam("team-b"))).toBe(256 * 1024 * 1024);
  });

  it("returns the privileged cap for teams with the largePdfs flag", () => {
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = "";
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_DEFAULT = 50 * 1024 * 1024;
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED = 200 * 1024 * 1024;
    const meta = (teamFlags: unknown) =>
      ({ internalOptions: { teamId: "team-x", teamFlags } }) as any;
    expect(largePdfLimitBytes(meta({ largePdfs: true }))).toBe(
      200 * 1024 * 1024,
    );
    expect(largePdfLimitBytes(meta({ largePdfs: false }))).toBe(
      50 * 1024 * 1024,
    );
    expect(largePdfLimitBytes(meta({ largePdfs: "true" }))).toBe(
      50 * 1024 * 1024,
    );
    expect(largePdfLimitBytes(meta({}))).toBe(50 * 1024 * 1024);
    expect(largePdfLimitBytes(meta(null))).toBe(50 * 1024 * 1024);
  });

  it("clamps configured caps to the 256MB architectural ceiling", () => {
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = "team-a";
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED = 999 * 1024 * 1024;
    expect(largePdfLimitBytes(metaForTeam("team-a"))).toBe(256 * 1024 * 1024);
  });
});

describe("fire-engine GCS handoff (positive paths, mocked storage)", () => {
  const ORIGINAL_BUCKET = config.FIRE_ENGINE_PDF_GCS_BUCKET;
  beforeAll(() => {
    (config as any).FIRE_ENGINE_PDF_GCS_BUCKET = "fire-engine-scrape-storage";
  });
  afterAll(() => {
    (config as any).FIRE_ENGINE_PDF_GCS_BUCKET = ORIGINAL_BUCKET;
  });
  beforeEach(() => gcsFake.reset());

  it("rewrites into the fire-pdf input bucket with a generation-pinned copy", async () => {
    const meta = makeMeta();
    const res = await rewritePdfInputForFirePdf(meta, {
      uri: "gs://fire-engine-scrape-storage/pdf-handoff/x.pdf",
      sha256: "ab".repeat(32),
      sizeBytes: 1024,
      generation: "123456789012345678",
    });
    expect(res).toEqual({
      gcsUri: expect.stringMatching(
        /^gs:\/\/firecrawl-pdf-pipeline\/inputs\/[0-9a-f]{8}-scrape-id-handoff\.pdf$/,
      ),
      sha256: "ab".repeat(32),
      sizeBytes: 1024,
    });
    expect(gcsFake.copies).toHaveLength(1);
    expect(gcsFake.copies[0]).toMatchObject({
      srcBucket: "fire-engine-scrape-storage",
      srcKey: "pdf-handoff/x.pdf",
      generation: "123456789012345678",
      destBucket: "firecrawl-pdf-pipeline",
    });
    expect(gcsFake.copies[0].destKey).toMatch(
      /^inputs\/[0-9a-f]{8}-scrape-id-handoff\.pdf$/,
    );
  });
});

describe("per-team cap enforcement at the placement functions", () => {
  const ORIGINAL_BUCKET = config.FIRE_ENGINE_PDF_GCS_BUCKET;
  const ORIGINAL_IDS = config.PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS;
  const ORIGINAL_DEFAULT = config.PDF_BY_REFERENCE_MAX_BYTES_DEFAULT;
  const ORIGINAL_PRIVILEGED = config.PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED;
  // Explicit caps, so the size assertions below can never drift from the
  // schema defaults or be skewed by env overrides.
  const DEFAULT_CAP = 50 * 1024 * 1024;
  const PRIVILEGED_CAP = 200 * 1024 * 1024;
  beforeAll(() => {
    (config as any).FIRE_ENGINE_PDF_GCS_BUCKET = "fire-engine-scrape-storage";
  });
  afterAll(() => {
    (config as any).FIRE_ENGINE_PDF_GCS_BUCKET = ORIGINAL_BUCKET;
  });
  beforeEach(() => {
    gcsFake.reset();
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = "team-privileged";
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_DEFAULT = DEFAULT_CAP;
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED = PRIVILEGED_CAP;
  });
  afterEach(() => {
    (config as any).PDF_BY_REFERENCE_PRIVILEGED_TEAM_IDS = ORIGINAL_IDS;
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_DEFAULT = ORIGINAL_DEFAULT;
    (config as any).PDF_BY_REFERENCE_MAX_BYTES_PRIVILEGED = ORIGINAL_PRIVILEGED;
  });

  const HANDOFF = {
    uri: "gs://fire-engine-scrape-storage/pdf-handoff/x.pdf",
    sha256: "ab".repeat(32),
    generation: "123456789012345678",
  };

  function metaForTeam(teamId: string) {
    const meta = makeMeta();
    meta.internalOptions.teamId = teamId;
    return meta;
  }

  // Over the default tier, under the privileged one — the size that tells
  // the two caps apart.
  const OVER_DEFAULT_BYTES = DEFAULT_CAP + 1024 * 1024;

  it("rewrite refuses a handoff above the default cap for an unlisted team", async () => {
    await expect(
      rewritePdfInputForFirePdf(metaForTeam("team-x"), {
        ...HANDOFF,
        sizeBytes: OVER_DEFAULT_BYTES,
      }),
    ).resolves.toBeNull();
    expect(gcsFake.copies).toEqual([]);
  });

  it("rewrite allows the same size for a privileged team", async () => {
    const res = await rewritePdfInputForFirePdf(
      metaForTeam("team-privileged"),
      {
        ...HANDOFF,
        sizeBytes: OVER_DEFAULT_BYTES,
      },
    );
    expect(res).toMatchObject({ sizeBytes: OVER_DEFAULT_BYTES });
    expect(gcsFake.copies).toHaveLength(1);
  });

  it("rewrite refuses above the privileged cap even for a privileged team", async () => {
    await expect(
      rewritePdfInputForFirePdf(metaForTeam("team-privileged"), {
        ...HANDOFF,
        sizeBytes: PRIVILEGED_CAP + 1024 * 1024,
      }),
    ).resolves.toBeNull();
    expect(gcsFake.copies).toEqual([]);
  });

  it("upload refuses an over-cap file before reading a byte", async () => {
    // The path deliberately does not exist: an over-cap upload must be
    // refused by the size guard alone, before any disk or network I/O.
    await expect(
      uploadPdfInputForFirePdf(
        metaForTeam("team-x"),
        path.join(tmpdir(), "does-not-exist.pdf"),
        OVER_DEFAULT_BYTES,
      ),
    ).resolves.toBeNull();
  });

  it("upload accepts a within-cap size for a privileged team", async () => {
    const filePath = path.join(
      tmpdir(),
      `upload-test-${crypto.randomUUID()}.pdf`,
    );
    await writeFile(filePath, Buffer.alloc(1024, 7));
    try {
      const res = await uploadPdfInputForFirePdf(
        metaForTeam("team-privileged"),
        filePath,
        // Declared size sits over the default tier but under the privileged
        // one — the guard must use the team's own cap.
        OVER_DEFAULT_BYTES,
      );
      expect(res).toMatchObject({ sizeBytes: OVER_DEFAULT_BYTES });
    } finally {
      await unlink(filePath);
    }
  });
});
