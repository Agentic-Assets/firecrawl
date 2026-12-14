# Jev decisions for Firecrawl tools

This optional Node package uses the [AI SDK decision API](https://vercel.com/docs/ai-gateway/modalities/decision)
and Vercel AI Gateway. One request can evaluate multiple typed questions about
one observation. All callers share the model, validation, timeout and error
handling in [index.ts](index.ts). Build it separately from the API and collector.
No scheduled process imports it.

## Try it offline

Use Node 22.12 or newer and Python 3 for the build. The build reads the
[shared limits](../limits_and_budgets.py). Run from this directory.

```sh
npm ci --ignore-scripts
npm test
echo '{"declaredKind":"guide","hasProceduralSteps":true,"hasParameterTable":false,"hasVersionedChanges":false}' | node dist/cli.js page-kind
```

The default command validates one JSON object from stdin and prints field and
question names. It sends nothing. It exits nonzero on invalid input. To make a
billable request, supply `AI_GATEWAY_API_KEY` through the calling process's secret
store and append `--live`. Use a dedicated budgeted key. Never put a key on the
command line, in a fixture or in this repository.

```sh
echo '{"observedMarketState":"unknown","observedTenure":"sale","askingPriceUsd":8400000,"offeredRentUsdPerSfYear":null,"existingTenantRentUsdPerSfYear":null,"inPlaceAnnualIncomeUsd":321000,"hasConflict":true}' | node dist/cli.js offer-review
```

This example represents a property advertised for sale that also appeared in a
lease search. Keep the conflicting source observations for review. Existing
annual rental income belongs to the occupied property. It does not establish
space available to a new tenant or an asking rent per square foot. Use null
when the units or period cannot be proven. Keep evidence IDs and private
source text local.

## Review a public rent excerpt

Select one short public passage after collection. Check that the passage contains
no names, contact information, internal IDs or private material before marking
it approved. Only the approved text is sent. Validation catches some common
mistakes such as URLs and HTML. It cannot verify that a passage is public.

```sh
echo '{"approvedExcerpt":"An existing tenant pays annual base rent of $120,000."}' | node dist/cli.js rent-language
```

The [rent language task](tasks/rent-language.ts) asks independently about the
role of the figure and an explicit time period. A rate can be an asking rent
while its monthly or annual basis remains unknown. An excerpt containing both
current income and a new asking rate needs separate review. Never copy a
period between figures. Prefer a single figure per excerpt.

## Reuse in another tool

Import the built module from its location in this repository. For a separate
local package, use a file dependency on this directory after building it.
The function returned by `createJev()` makes a live request when configured.

```ts
import { createJev, type DecisionTask } from "./dist/index.js";

const route = {
  questions: {
    needsReview: {
      type: "boolean",
      instructions: "Do these two source signals conflict?",
      criteria: {
        true: "A page claims to be empty but contains result cards.",
        false: "The two signals are consistent.",
      },
    },
  },
  project(input: unknown) {
    if (!input || typeof input !== "object" ||
        !("empty" in input) || typeof input.empty !== "boolean" ||
        !("cards" in input) || typeof input.cards !== "boolean") throw new TypeError();
    return { empty: input.empty, cards: input.cards };
  },
} as const satisfies DecisionTask;

const review = createJev();
const result = await review(route, { empty: true, cards: true });
if (result.ok) console.log(result.answers.needsReview.probability, result.usage);
else console.log(result.reason);
```

Prefer ordinary code for deterministic checks like the one above. The example
shows the interface. For a new workflow, define static questions and a projector
that validates and selects only permitted primitive fields. A caller can pass
a task directly without changing the client or CLI. Register only trusted tasks
in the CLI. See [offer review](tasks/offer-review.ts) and [page kind](tasks/page-kind.ts).

## Failure behavior

Create one client per batch and optionally pass an AbortSignal as the third
argument. There are no automatic retries. A Gateway quota rejection returns
`budget_exceeded` and suppresses later calls on that client. Start a fresh
batch after budget recovery. Other records remain eligible after an invalid
input, refusal, timeout, cancellation or provider failure. Preserve the
original input locally for unresolved cases. The single-task commands handle one record.

Answers are review suggestions. A probability may be absent for a choice or
rounded by the provider. Rounded values may not sum to one. Never use model output alone to reconcile identities,
infer listing disappearance, change market status or approve writes. Measure
decisions on labeled examples before relying on them. The CLI reports token
usage when supplied by Gateway. Usage can be incomplete on errors.

## Review a batch after collection

From this package, send a JSON array to the CLI. Select only the original
`leaseRateText` field or one reviewed public `approvedExcerpt` per item.
Keep your source references and the full artifact private. Match results back
by zero-based input index. This command never opens the database.

```sh
echo '[{"leaseRateText":"$15 SF/year (NNN)"},{"approvedExcerpt":"Existing tenant pays $500 monthly."}]' | node dist/cli.js rent-review
```

The dry run shows local classifications and the number of distinct passages.
Only `--live` sends the approved passages to Gateway. The field route never
calls a model. An unparsed field stays unresolved. A numeric quote identifies
a text pattern, with no conclusion about units, occupancy or availability.
Check each passage for permission and sensitive information before submission.
The shared limits reject oversized batches before the first call.

Each duplicate points to the first result, including when that decision failed.
Invalid entries, refusals and network failures leave other entries eligible.
A quota or provider pause suppresses further requests for this client. Local
checks still finish. Keep stdout even on nonzero exit to see partial results.
Review the source whenever the model labels a market benchmark as asking rent
or infers a payment period from the first year of a lease. The CLI never
applies a suggestion to a listing.
