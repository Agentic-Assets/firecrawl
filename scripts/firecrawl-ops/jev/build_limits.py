"""Embed shared ops limits at build time so Node callers need no Python runtime."""

from pathlib import Path
from runpy import run_path

ROOT = Path(__file__).resolve().parent
limits = run_path(str(ROOT.parent / "limits_and_budgets.py"))
(ROOT / "limits.generated.ts").write_text(
    f"export const timeoutMs = {limits['JEV_TIMEOUT_MS']};\n"
    f"export const maxRetries = {limits['JEV_MAX_RETRIES']};\n"
    f"export const maxInputBytes = {limits['JEV_MAX_INPUT_BYTES']};\n"
    f"export const maxExcerptChars = {limits['JEV_REVIEW_EXCERPT_MAX_CHARS']};\n"
    f"export const maxReviewRows = {limits['JEV_REVIEW_BATCH_MAX_ROWS']};\n",
    encoding="utf-8",
)
