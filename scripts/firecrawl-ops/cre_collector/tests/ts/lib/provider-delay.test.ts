import assert from "node:assert/strict";
import test from "node:test";
import { providerRetryDelayMs } from "../../../lib/provider-delay.js";

const now = Date.UTC(2026, 11, 13, 0, 0, 0);
const withDelay = (value: string) => new Headers({ "Retry-After": value });

test("provider delay honors both wait forms and rejects attempts outside the time budget", () => {
  assert.equal(providerRetryDelayMs(withDelay("12"), 503, 20_000, 1, now), 12_000);
  assert.equal(providerRetryDelayMs(withDelay("0"), 429, 20_000, 1, now), 1);
  for (const stamp of [
    "Sun, 13 Dec 2026 00:00:15 GMT", "Sunday, 13-Dec-26 00:00:15 GMT", "Sun Dec 13 00:00:15 2026",
  ]) {
    assert.equal(providerRetryDelayMs(withDelay(stamp), 429, 20_000, 2, now), 15_000);
    assert.equal(providerRetryDelayMs(withDelay(stamp), 429, 15_000, 2, now), null);
  }
  assert.equal(providerRetryDelayMs(withDelay("20"), 503, 20_000, 1, now), null);
  assert.equal(providerRetryDelayMs(withDelay("60"), 503, Infinity, 1, now), null);
});

test("only 429 without a header gets exponential backoff and no request retries more than twice", () => {
  const headers = new Headers();
  assert.equal(providerRetryDelayMs(headers, 429, 20_000, 1, now), 3_000);
  assert.equal(providerRetryDelayMs(headers, 429, 20_000, 2, now), 6_000);
  assert.equal(providerRetryDelayMs(headers, 429, 20_000, 3, now), null);
  assert.equal(providerRetryDelayMs(headers, 503, 20_000, 1, now), null);
  for (const status of [401, 403, 451, 500]) {
    assert.equal(providerRetryDelayMs(withDelay("1"), status, 20_000, 1, now), null);
  }
});

test("provider delay never guesses after an invalid, expired or ambiguous Retry-After", () => {
  for (const value of [
    "", "-1", "1.5", "1, 2", "1e3", "99999999999999999999999", "not a date",
    "Sat, 12 Dec 2026 23:59:59 GMT", "Sun, 13 Dec 2026 00:00:00 GMT",
    "Mon, 13 Dec 2026 00:00:15 GMT", "Sun, 13 Dec 2026 00:00:15 GMT, 4",
  ]) assert.equal(providerRetryDelayMs(withDelay(value), 429, 60_000, 1, now), null, value);
});
