// Preserve Newmark's original eight-snapshot budget across all held rows.
export const NEWMARK_ROW_BYTES = 1_000_000;
export const NEWMARK_HELD_BYTES = 8 * NEWMARK_ROW_BYTES;
// Five failed DAUM passes can each appear in both transaction results.
// Keep room for the surrounding artifact under the 256 MiB review limit.
export const DAUM_REJECTED_PASS_BYTES = 8 * 1024 * 1024;
