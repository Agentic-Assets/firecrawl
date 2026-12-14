import { spawnSync } from "node:child_process";
import assert from "node:assert/strict";
import { test } from "node:test";
import { maxExcerptChars, maxInputBytes } from "../limits.generated.js";

function run(args: string[], input: string) {
  const child = spawnSync(process.execPath, ["dist/cli.js", ...args], {
    env: { AI_GATEWAY_API_KEY: "" }, input, encoding: "utf8",
  });
  assert.equal(child.stderr, "");
  const output = JSON.parse(child.stdout);
  assert.equal(child.status, output.ok ? 0 : 1);
  return output;
}

test("CLI validates without credentials and emits field names only by default", () => {
  const input = JSON.stringify({
    declaredKind: "guide", hasProceduralSteps: true, hasParameterTable: false,
    hasVersionedChanges: false, excluded: "private",
  });
  const check = run(["page-kind"], input);
  assert.equal(check.dryRun, true);
  assert.deepEqual(check.questions, ["documentationKind", "evidenceSupportsRouting"]);
  assert.doesNotMatch(JSON.stringify(check), /private|excluded|guide/);
  assert.equal(run(["page-kind", "--live"], input).reason, "unconfigured");
});

test("CLI refuses malformed input, excess bytes and unknown flags", () => {
  assert.equal(run(["offer-review"], "{").reason, "invalid_input");
  assert.equal(run(["offer-review"], "a".repeat(maxInputBytes + 1)).reason, "input_too_large");
  assert.equal(run(["offer-review", "--other"], "{}").reason, "usage");
});

test("rent analysis requires a separate public excerpt and never echoes it", () => {
  const args = ["rent-language"];
  const result = run(args, JSON.stringify({ approvedExcerpt: "Annual rent is $100", name: "private" }));
  assert.deepEqual(result.fields, ["approvedExcerpt"]);
  assert.doesNotMatch(JSON.stringify(result), /Annual|private/);
  for (const approvedExcerpt of [null, " ", 42, "a".repeat(maxExcerptChars + 1), "<div>copy</div>", "example@example.org", "https://example.org"]) {
    assert.equal(run(args, JSON.stringify({ approvedExcerpt })).reason, "invalid_input");
  }
});
