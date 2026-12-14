#!/bin/sh
set -eu
cd "$(dirname "$0")"
python3 -B - <<'PY' > limits.mjs
import json, runpy
print("// Generated from ../limits_and_budgets.py by generate.sh")
print("export const limits = " + json.dumps(runpy.run_path("../limits_and_budgets.py")["SHARED_API"],indent=2) + ";")
PY
