import { reviewRents } from "./rent-review.js";
import { type DecisionTask, createJev, modelId, offerReview, pageKind, projectState, rentLanguage } from "./index.js";
import { maxInputBytes } from "./limits.generated.js";

const [name, mode, ...extra] = process.argv.slice(2);
const tasks = new Map<string, DecisionTask>([
  ["offer-review", offerReview], ["page-kind", pageKind], ["rent-language", rentLanguage],
]);
const task = tasks.get(name);

async function main() {
  if ((!task && name !== "rent-review") || (mode !== undefined && mode !== "--live") || extra.length) {
    return { ok: false, reason: "usage", usage: "node dist/cli.js <offer-review|page-kind|rent-language|rent-review> [--live] < input.json" };
  }
  const chunks: Buffer[] = [];
  let bytes = 0;
  let input: unknown;
  try {
    for await (const chunk of process.stdin) {
      bytes += chunk.length;
      if (bytes > maxInputBytes) return { ok: false, reason: "input_too_large" };
      chunks.push(chunk);
    }
    input = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
    if (!task) return reviewRents(input, mode ? createJev() : undefined);
    if (!mode) {
      const fields = Object.keys(projectState(task, input));
      return { ok: true, dryRun: true, model: modelId, fields, questions: Object.keys(task.questions) };
    }
  } catch {
    return { ok: false, reason: "invalid_input" };
  }
  return createJev()(task, input);
}

const result = await main();
console.log(JSON.stringify(result));
if (!result.ok) process.exitCode = 1;
