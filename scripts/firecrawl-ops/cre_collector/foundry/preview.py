"""Show which Foundry listings first-seen admission would add, without writing.

Usage: python3 -m foundry.preview --run-dir RUN_DIR --env-file ENV_FILE

Reads a gated run, including one collected with admission switched off, and
compares its stored artifact with the database in one read-only transaction.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from cre_ingest import (
    assert_expected_database_target,
    find_psql,
    load_db_url,
    psql_connection_args,
    psql_connection_env,
)

from foundry.admission import verify
from foundry.partition import SOURCE
from foundry.sql import preview_sql


def preview(run_dir, env_file):
    run_dir = Path(run_dir).resolve()
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    checkpoint = manifest["sources"][SOURCE]
    binding = (checkpoint.get("gate") or {}).get("current_inventory_proof")
    if not binding:
        raise ValueError("Foundry run has no admitted source gate to preview")
    # Bind to the code that collected the run: a later checkout may preview it.
    data, _rows = verify(run_dir / checkpoint["artifact"]["path"], manifest,
                         code_sha=manifest["collector_git_sha"], dirty=manifest["collector_git_dirty"])
    db_url, _ = load_db_url(env_file)
    assert_expected_database_target(db_url, manifest["preflight"]["database_target"]["value"])
    sql = preview_sql(data, {**binding, "admit_first_seen": True}, "0" * 32)
    result = subprocess.run([find_psql(), *psql_connection_args(db_url), "-X", "-qAt", "-v", "ON_ERROR_STOP=1"],
                            input=sql, text=True, capture_output=True, env=psql_connection_env(db_url),
                            timeout=120, check=False)
    if result.returncode:
        raise RuntimeError("Foundry preview query failed: " + result.stderr.strip()[-500:])
    return json.loads(result.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--env-file", required=True)
    args = parser.parse_args(argv)
    json.dump(preview(args.run_dir, args.env_file), sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
