import assert from "node:assert/strict";
import { test } from "node:test";
import { offerReview } from "../tasks/offer-review.js";
import { pageKind } from "../tasks/page-kind.js";

const offer = {
  observedMarketState: "current",
  observedTenure: "sale",
  askingPriceUsd: 8_400_000,
  offeredRentUsdPerSfYear: null,
  existingTenantRentUsdPerSfYear: 17,
  inPlaceAnnualIncomeUsd: null,
  hasConflict: false,
};

const document = {
  declaredKind: "guide",
  hasProceduralSteps: true,
  hasParameterTable: true,
  hasVersionedChanges: false,
};

test("offer observations keep in-place rent distinct from offered rent", () => {
  const sale = Object.freeze({
    ...offer,
    privateContact: "excluded",
    get sourcePayload() {
      throw new Error("Projection must leave raw source payload unread");
    },
  });
  assert.deepEqual(offerReview.project(sale), offer);

  const lease = {
    ...offer,
    observedTenure: "lease",
    askingPriceUsd: null,
    offeredRentUsdPerSfYear: 22,
    existingTenantRentUsdPerSfYear: null,
  };
  assert.deepEqual(offerReview.project(lease), lease);

  const conflict = { ...offer, observedTenure: "both", offeredRentUsdPerSfYear: 22, hasConflict: true };
  assert.deepEqual(offerReview.project(conflict), conflict);
});

test("offer projection rejects missing and invalid primitive fields", () => {
  for (const [field, value] of [
    ["observedMarketState", "available"],
    ["observedTenure", ["sale"]],
    ["askingPriceUsd", NaN],
    ["offeredRentUsdPerSfYear", Infinity],
    ["existingTenantRentUsdPerSfYear", -1],
    ["inPlaceAnnualIncomeUsd", "no amount"],
    ["hasConflict", "false"],
  ] as const) {
    assert.throws(() => offerReview.project({ ...offer, [field]: value }), TypeError, field);
  }
  assert.throws(() => offerReview.project({ ...offer, askingPriceUsd: undefined }), /askingPriceUsd/);
});

test("page observations include normalized documentation signals", () => {
  assert.deepEqual(pageKind.project({ ...document, rawPage: "excluded", internalUrl: "excluded" }), document);
  const incomplete = {
    declaredKind: "unknown",
    hasProceduralSteps: false,
    hasParameterTable: false,
    hasVersionedChanges: false,
  };
  assert.deepEqual(pageKind.project(incomplete), incomplete);
});

test("page projection rejects missing and invalid primitive fields", () => {
  assert.throws(() => pageKind.project({ ...document, declaredKind: "blog" }), /declaredKind/);
  assert.throws(() => pageKind.project({ ...document, hasProceduralSteps: "true" }), /hasProceduralSteps/);
  assert.throws(() => pageKind.project({ ...document, hasParameterTable: 1 }), /hasParameterTable/);
  assert.throws(() => pageKind.project({ ...document, hasVersionedChanges: undefined }), /hasVersionedChanges/);
});

test("both tasks reject non-object and array inputs", () => {
  for (const invalidInput of [null, undefined, "page", true, 0, []]) {
    assert.throws(() => offerReview.project(invalidInput), TypeError);
    assert.throws(() => pageKind.project(invalidInput), TypeError);
  }
});

test("total annual tenant income never fills either per-area lease term", () => {
  const observation = {
    ...offer, observedMarketState: "unknown", existingTenantRentUsdPerSfYear: null,
    inPlaceAnnualIncomeUsd: 321000, hasConflict: true,
  };
  assert.deepEqual(offerReview.project(observation), observation);
});
