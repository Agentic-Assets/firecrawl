const RATE_LIMIT_INITIAL_DELAY_MS = 3_000;
const MAX_ATTEMPTS = 3;

function retryDateMs(value: string, nowMs: number): number {
  // Normalize HTTP's two obsolete date formats to the standard wire form.
  const asctime = /^([A-Z][a-z]{2}) ([A-Z][a-z]{2}) ( [1-9]|[0-9]{2}) (\d{2}:\d{2}:\d{2}) (\d{4})$/.exec(value);
  if (asctime) {
    const [, day, month, date, clock, year] = asctime;
    value = `${day}, ${date.trim().padStart(2, "0")} ${month} ${year} ${clock} GMT`;
  }
  const legacy = /^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), (\d{2})-([A-Z][a-z]{2})-(\d{2}) (\d{2}:\d{2}:\d{2}) GMT$/.exec(value);
  if (legacy) {
    const [, day, date, month, digits, clock] = legacy;
    const currentYear = new Date(nowMs).getUTCFullYear();
    let year = Math.floor(currentYear / 100) * 100 + Number(digits);
    if (year > currentYear + 50) year -= 100;
    value = `${day.slice(0, 3)}, ${date} ${month} ${year} ${clock} GMT`;
  }
  const at = new Date(value);
  return at.toUTCString() === value ? at.getTime() : NaN;
}

/** A minimum wait for the same settled GET, or null when the provider must be held. */
export function providerRetryDelayMs(headers: Headers, status: number, remainingMs: number, attempt: number, nowMs = Date.now()): number | null {
  if ((status !== 429 && status !== 503) || !Number.isSafeInteger(attempt) || attempt < 1 || attempt >= MAX_ATTEMPTS ||
      !Number.isFinite(remainingMs) || remainingMs <= 0) return null;
  const value = headers.get("retry-after");
  let delay: number;
  if (value === null) {
    if (status !== 429) return null;
    delay = RATE_LIMIT_INITIAL_DELAY_MS * 2 ** (attempt - 1);
  } else if (/^\d+$/.test(value)) {
    delay = Math.max(1, Number(value) * 1_000);
  } else {
    delay = Math.ceil(retryDateMs(value, nowMs) - nowMs);
  }
  return Number.isSafeInteger(delay) && delay > 0 && delay < remainingMs ? delay : null;
}
