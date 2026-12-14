import {
  APICallError, createGateway, experimental_decide as decide,
  Experimental_DecisionRefusalError, Experimental_DecisionUnsupportedQuestionTypeError,
  InvalidArgumentError, InvalidResponseDataError,
  type Experimental_DecisionQuestion, type Experimental_DecisionResult,
} from "ai";
import { maxInputBytes, maxRetries, timeoutMs } from "./limits.generated.js";

export { offerReview } from "./tasks/offer-review.js";
export { rentLanguage } from "./tasks/rent-language.js";
export { pageKind } from "./tasks/page-kind.js";

export const modelId = "typesafe-ai/jev";
type Questions = Record<string, Experimental_DecisionQuestion>;
type State = Record<string, string | boolean | number | null>;

/** Questions are trusted application code. Only project() output leaves the caller. */
export interface DecisionTask<Q extends Questions = Questions> {
  readonly questions: Q;
  project(input: unknown): State;
}

export type Decision<Q extends Questions> =
  | ({ ok: true; model: typeof modelId } & Pick<Experimental_DecisionResult<Q>, "answers" | "usage">)
  | { ok: false; reason: "invalid_input" | "unconfigured" | "cancelled" | "timeout"
      | "refused" | "deferred" | "budget_exceeded" | "invalid_response" | "unavailable" };

export function projectState(task: DecisionTask, input: unknown): State {
  const state = task.project(input);
  if (!state || Object.getPrototypeOf(state) !== Object.prototype) throw new TypeError();
  const fields = Object.entries(state);
  if (!fields.length || fields.some(([, value]) =>
    value !== null && typeof value !== "string" && typeof value !== "boolean" && !Number.isFinite(value)
  )) throw new TypeError();
  // Snapshot primitives before asynchronous SDK work. Never pass a raw record,
  // an attached serializer, or a file part that could trigger another request.
  const snapshot = Object.fromEntries(fields);
  if (Buffer.byteLength(JSON.stringify(snapshot)) > maxInputBytes) throw new RangeError();
  return snapshot;
}

export function createJev({
  apiKey = process.env.AI_GATEWAY_API_KEY, fetch: transport,
}: { apiKey?: string; fetch?: typeof fetch } = {}) {
  const key = apiKey?.trim();
  const model = key ? createGateway({ apiKey: key, fetch: transport }).decisionModel(modelId) : undefined;

  // One exhausted budget is enough evidence for every remaining item in
  // this batch. A new client can try again after the budget resets.
  let paused: "deferred" | "budget_exceeded" | undefined;
  return async function run<const Q extends Questions>(
    task: DecisionTask<Q>, input: unknown, signal?: AbortSignal,
  ): Promise<Decision<Q>> {
    if (!model) return { ok: false, reason: "unconfigured" };
    if (signal?.aborted) return { ok: false, reason: "cancelled" };
    if (paused) return { ok: false, reason: paused };
    let state: State;
    try {
      state = projectState(task, input);
    } catch {
      return { ok: false, reason: "invalid_input" };
    }

    const timeout = AbortSignal.timeout(timeoutMs);
    const abortSignal = signal ? AbortSignal.any([signal, timeout]) : timeout;
    try {
      const result = await decide({
        // Keep provider warning text out of the SDK's default process logger.
        model: {
          specificationVersion: model.specificationVersion,
          provider: model.provider,
          modelId: model.modelId,
          supportedQuestionTypes: model.supportedQuestionTypes,
          async doDecide(options) {
            return { ...await model.doDecide(options), warnings: [] };
          },
        },
        questions: task.questions, state, abortSignal, maxRetries, telemetry: { isEnabled: false },
      });
      abortSignal.throwIfAborted();
      if (result.response.modelId !== modelId || Object.values(result.usage).some(
        n => n !== undefined && (!Number.isSafeInteger(n) || n < 0)
      )) return { ok: false, reason: "invalid_response" };
      return { ok: true, model: modelId, answers: result.answers, usage: result.usage };
    } catch (error) {
      // Provider errors may include request bodies, identifiers and headers.
      if (abortSignal.aborted) return { ok: false, reason: signal?.aborted ? "cancelled" : "timeout" };
      if (Experimental_DecisionRefusalError.isInstance(error)) return { ok: false, reason: "refused" };
      if (InvalidArgumentError.isInstance(error) || Experimental_DecisionUnsupportedQuestionTypeError.isInstance(error)) {
        return { ok: false, reason: "invalid_input" };
      }
      if (error instanceof Error && APICallError.isInstance(error.cause)) {
        const status = error.cause.statusCode;
        const data = error.cause.data as { error?: { type?: unknown } } | undefined;
        if (status === 402 && data?.error?.type === "quota_for_entity_exceeded") {
          paused = "budget_exceeded";
          return { ok: false, reason: "budget_exceeded" };
        }
        if (status === 429 || status === 401 || status === 403 || status === 402 ||
            error.cause.responseHeaders?.["retry-after"] !== undefined) {
          paused = "deferred";
          return { ok: false, reason: paused };
        }
        if (status && status >= 200 && status < 300) return { ok: false, reason: "invalid_response" };
      }
      if (InvalidResponseDataError.isInstance(error)) return { ok: false, reason: "invalid_response" };
      return { ok: false, reason: "unavailable" };
    }
  };
}
