import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { createJev } from "../index.js";

const model = "typesafe-ai/jev";
const apiKey = "synthetic-jev-test-key";
const excluded = "synthetic-excluded-input";
const input = { label: "Reviewed offer", sourceText: excluded };
const task = {
  questions: {
    tenure: {
      type: "choice",
      instructions: "Identify the type of offer.",
      criteria: { sale: "Purchase offer.", lease: "Space offered for lease." },
    },
    active: {
      type: "boolean",
      instructions: "Assess whether the offer is current.",
      criteria: { true: "Currently offered.", false: "Historical or unclear." },
    },
  },
  project(value: unknown) {
    if (typeof value !== "object" || value === null || !("label" in value) || typeof value.label !== "string") {
      throw new Error("Missing synthetic label");
    }
    return { label: value.label };
  },
} as const;

const answers = {
  tenure: { type: "choice", choice: "sale", probabilities: { sale: 0.9, lease: 0.1 } },
  active: { type: "boolean", probability: 0.95 },
};

const originalFetch = globalThis.fetch;
before(() => {
  globalThis.fetch = async () => { throw new Error("Unexpected live fetch"); };
});
after(() => { globalThis.fetch = originalFetch; });

function providerResponse(providerAnswers: object = answers): Response {
  return Response.json({
    model,
    answers: providerAnswers,
    usage: { inputTokens: 100, outputTokens: 12 },
  });
}

test("sends only projected state with the SDK decision protocol and returns typed answers", async () => {
  const requests: Request[] = [];
  const run = createJev({
    apiKey,
    fetch: async (url, init) => {
      requests.push(new Request(url, init));
      return providerResponse();
    },
  });

  const result = await run(task, input);

  assert.equal(requests.length, 1);
  const [request] = requests;
  assert.equal(new URL(request.url).pathname, "/v4/ai/decision-model");
  assert.equal(request.method, "POST");
  assert.equal(request.headers.get("authorization"), `Bearer ${apiKey}`);
  assert.equal(request.headers.get("ai-model-id"), model);
  assert.equal(request.headers.get("ai-decision-model-specification-version"), "4");
  const requestBody = await request.text();
  assert.doesNotMatch(requestBody, new RegExp(excluded));
  const { stateParts, questions } = JSON.parse(requestBody);
  assert.deepEqual(stateParts, [{ type: "json", value: { label: input.label } }]);
  assert.deepEqual(questions, task.questions);
  assert.ok(result.ok);
  assert.equal(result.model, model);
  const tenure: "sale" | "lease" = result.answers.tenure.choice;
  assert.equal(tenure, "sale");
  assert.deepEqual(result.answers, answers);
  assert.deepEqual(result.usage, { inputTokens: 100, outputTokens: 12, totalTokens: 112 });
});

test("maps an answer refusal to a sanitized outcome", async () => {
  const run = createJev({
    apiKey,
    fetch: async () => providerResponse({ ...answers, tenure: { type: "refusal" } }),
  });
  assert.deepEqual(await run(task, input), { ok: false, reason: "refused" });
});

test("rejects invalid choice and boolean probabilities", async () => {
  const invalidAnswers = [
    { ...answers, tenure: { ...answers.tenure, probabilities: { sale: 1 } } },
    { ...answers, active: { ...answers.active, probability: 1.1 } },
  ];
  for (const providerAnswers of invalidAnswers) {
    const run = createJev({ apiKey, fetch: async () => providerResponse(providerAnswers) });
    assert.deepEqual(await run(task, input), { ok: false, reason: "invalid_response" });
  }
});

test("does not retry HTTP 429 or return provider error details", async () => {
  let calls = 0;
  const run = createJev({
    apiKey,
    fetch: async () => {
      calls++;
      return Response.json({
        error: { type: "rate_limit_exceeded", message: "Synthetic provider detail" },
      }, { status: 429 });
    },
  });
  assert.deepEqual(await run(task, input), { ok: false, reason: "deferred" });
  assert.deepEqual(await run(task, input), { ok: false, reason: "deferred" });
  assert.equal(calls, 1);
});

test("passes caller cancellation to the transport", async () => {
  const controller = new AbortController();
  let transportWasAborted = false;
  const run = createJev({
    apiKey,
    fetch: async (_url, init) => {
      controller.abort(new Error("Synthetic cancellation reason"));
      transportWasAborted = init?.signal?.aborted === true;
      init?.signal?.throwIfAborted();
      return providerResponse();
    },
  });
  assert.deepEqual(await run(task, input, controller.signal), { ok: false, reason: "cancelled" });
  assert.equal(transportWasAborted, true);
});

test("rejects a blank key or a non-finite projection before reaching the transport", async () => {
  let calls = 0;
  const fetch = async () => {
    calls++;
    return providerResponse();
  };
  const unconfigured = createJev({ apiKey: " \t ", fetch });
  assert.deepEqual(await unconfigured(task, input), { ok: false, reason: "unconfigured" });

  const run = createJev({ apiKey, fetch });
  const invalidTask = { ...task, project: () => ({ price: Infinity }) };
  assert.deepEqual(await run(invalidTask, input), { ok: false, reason: "invalid_input" });
  assert.equal(calls, 0);
});

test('budget exhaustion suppresses later calls only on that client', async () => {
  let calls = 0;
  const run = createJev({ apiKey, fetch: async () => {
    calls++;
    return Response.json({
      error: { type: 'quota_for_entity_exceeded', message: 'private billing detail' },
    }, { status: 402 });
  } });
  for (const label of ['first', 'second']) {
    assert.deepEqual(await run(task, { label }), { ok: false, reason: 'budget_exceeded' });
  }
  assert.equal(calls, 1);
  const fresh = createJev({ apiKey, fetch: async () => providerResponse() });
  assert.equal((await fresh(task, input)).ok, true);
});

test('invalid successful responses never produce a suggestion', async () => {
  for (const response of [
    { wrong: true },
    { model: 'unrequested', answers },
    { model, answers, usage: { inputTokens: -1, outputTokens: 0.5 } },
  ]) {
    const run = createJev({ apiKey, fetch: async () => Response.json(response) });
    assert.deepEqual(await run(task, input), { ok: false, reason: 'invalid_response' });
  }
});

test('provider warning content and decision inputs stay out of SDK diagnostics', async t => {
  const { channel } = await import('node:diagnostics_channel');
  const events = channel('tracing:ai:telemetry:start');
  const observed = t.mock.fn();
  events.subscribe(observed);
  const previous = globalThis.AI_SDK_LOG_WARNINGS;
  globalThis.AI_SDK_LOG_WARNINGS = observed;
  try {
    const run = createJev({ apiKey, fetch: async () => Response.json({
      model, answers, warnings: [{ type: 'other', message: 'synthetic warning' }],
    }) });
    assert.ok((await run(task, input)).ok);
    assert.equal(observed.mock.callCount(), 0);
  } finally {
    events.unsubscribe(observed);
    globalThis.AI_SDK_LOG_WARNINGS = previous;
  }
});

test('an expired deadline returns a timeout without sending a request', async t => {
  t.mock.method(AbortSignal, 'timeout', () => AbortSignal.abort(new DOMException('expired', 'TimeoutError')));
  const fetch = t.mock.fn(async () => providerResponse());
  const run = createJev({ apiKey, fetch });
  assert.deepEqual(await run(task, input), { ok: false, reason: 'timeout' });
  assert.equal(fetch.mock.callCount(), 0);
});
