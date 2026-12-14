function isAmount(value: unknown): value is number | null {
  return value === null || (
    typeof value === "number" && Number.isFinite(value) && value >= 0
  );
}

export const offerReview = {
  questions: {
    offerKind: {
      type: "choice",
      instructions: "Classify the principal offer. If the market state is historical choose historical. Otherwise if hasConflict is true choose ambiguous.",
      criteria: {
        investmentSale: "A property offered for sale. In-place annual income and existing tenant rent describe investment income. Neither is an offer to lease vacant space.",
        tenantLease: "Space currently offered to an incoming tenant for lease. An offered rent describes terms available to that tenant.",
        historical: "The source explicitly identifies a past or closed offer.",
        ambiguous: "Tenure is unknown, both sale and lease are offered, or the evidence conflicts.",
      },
    },
    evidenceSupportsRouting: {
      type: "boolean",
      instructions: "Is observedMarketState explicitly current, hasConflict false and a single tenure supported by corresponding terms? Unknown market state always means false.",
      criteria: {
        true: "A current sale or lease has consistent tenure and the corresponding asking price or offered rent, without conflicting observations.",
        false: "The offer is historical, its current status or terms are unknown, it spans both tenures, or its observations conflict.",
      },
    },
  },
  project(input: unknown): Record<string, string | number | boolean | null> {
    if (typeof input !== "object" || input === null || Array.isArray(input)) {
      throw new TypeError("Expected an offer observation object");
    }

    const {
      observedMarketState,
      observedTenure,
      askingPriceUsd,
      offeredRentUsdPerSfYear,
      existingTenantRentUsdPerSfYear,
      inPlaceAnnualIncomeUsd = null,
      hasConflict,
    } = input as Record<string, unknown>;

    if (
      observedMarketState !== "current" && observedMarketState !== "historical" &&
      observedMarketState !== "unknown"
    ) {
      throw new TypeError("Invalid observedMarketState");
    }
    if (
      observedTenure !== "sale" && observedTenure !== "lease" &&
      observedTenure !== "both" && observedTenure !== "unknown"
    ) {
      throw new TypeError("Invalid observedTenure");
    }
    if (!isAmount(askingPriceUsd)) throw new TypeError("Invalid askingPriceUsd");
    if (!isAmount(offeredRentUsdPerSfYear)) throw new TypeError("Invalid offeredRentUsdPerSfYear");
    if (!isAmount(existingTenantRentUsdPerSfYear)) throw new TypeError("Invalid existingTenantRentUsdPerSfYear");
    if (!isAmount(inPlaceAnnualIncomeUsd)) throw new TypeError("Invalid inPlaceAnnualIncomeUsd");
    if (typeof hasConflict !== "boolean") throw new TypeError("Invalid hasConflict");

    return {
      observedMarketState,
      observedTenure,
      askingPriceUsd,
      offeredRentUsdPerSfYear,
      existingTenantRentUsdPerSfYear,
      inPlaceAnnualIncomeUsd,
      hasConflict,
    };
  },
} as const;
