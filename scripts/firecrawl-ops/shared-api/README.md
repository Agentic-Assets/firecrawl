[AGENTIC-3730](https://linear.app/agenticassets/issue/AGENTIC-3730) · [Private pilot](https://linear.app/agenticassets/issue/AGENTIC-6925)

# Private Firecrawl jobs

Use this service for small reads of approved public HTTPS pages. The
authenticated gateway accepts a job and stores the result for the submitting
client. The runner polls outbound from its own host. Only it talks to the
loopback Firecrawl Local engine. No CRE credentials, database access, public
engine port or paid Firecrawl fallback are needed.

This pilot supports static Markdown scrape, map and bounded same-host crawl.
No customer routes, browser actions, JavaScript rendering, uploads, AI,
custom headers, callbacks, queries, signed URLs or arbitrary domains. Use
the existing full stack for advanced workflows. The job protocol differs
from the hosted Firecrawl SDK. Never substitute the gateway for a v2 base URL.
Send public material only, including in URL paths. Treat results as untrusted.

## Use from an agent or server

If installed, choose `firecrawl-private` in Codex or Claude. Submit a URL
using `scrape`, `map` or `crawl`. Save the job ID, then call `status`.
A large result is available through the server client. Never put tokens
into chat, MCP arguments, a browser bundle or a public environment variable.

From a trusted Node 24.2+ backend with its own credential, use the local module.

```js
import { connect } from "./client.mjs";
const api = connect({
  endpoint: process.env.SHARED_URL,
  token: process.env.SHARED_TOKEN,
});
const { id } = await api.submit("scrape", "https://example.com/", crypto.randomUUID());
const report = await api.status(id);
```

Persist the idempotency key before submission and reuse it on network retries.
Poll an existing job or call `api.run(operation, url, key)` if the caller has
enough time to wait. A pending result still has an ID. A failed job returns a
reason without provider text. Check warnings, omissions and failed pages.
A crawl is a bounded sample. A blocked seed or positive robots delay withholds
discovery, and HTTP 429 halts follow-up pages for that job. Successful pages
survive partial failures. No result proves full inventory coverage.

## Install and verify

Use a clean checkout with the pinned upstream commit fetched. Run commands
from this directory. Node 24.2+ and Python 3 are required for development.
Only the gateway build needs npm dependencies. Use `npm ci`, `npm test`,
`npm run build`, and `sh generate.sh && git diff --exit-code -- limits.mjs`.
[Central limits](../limits_and_budgets.py) control per-client quotas,
result size, retries, polling and the logical retention window. Generate
into a new directory outside all checkouts and cloud-sync folders.

```sh
umask 077
node provision.mjs "$KEY_DIR" "$EXPIRY_UTC" example.com www.iana.org
node_modules/.bin/cf deploy --dry-run --secrets-file "$KEY_DIR/gateway.json"
```

Confirm the intended account and worker name before deploying without
`--dry-run`. Only the SHA-256 lookup table goes to the gateway. Supply
a dedicated runner with just its runner credential, the exact HTTPS
gateway origin and the matching comma-separated host list. All clients share one network
allowlist, including redirects and sitemap discovery. Use separate engines
for distinct network policies. Direct scrapes do not enforce robots rules.
Keep each client
key in its own server secret store. For local stdio clients, install
`agent.sh`, `mcp.mjs`, `client.mjs`, `limits.mjs` and `contract.mjs` in a
private, stable directory alongside an `endpoint` file and only the applicable
`codex` or `claude` key files. Register the absolute script path and identity.

```sh
codex mcp add firecrawl-private -- "$CLIENT_DIR/agent.sh" codex
claude mcp add --scope user --transport stdio firecrawl-private -- "$CLIENT_DIR/agent.sh" claude
```

### Restricted engine and runner

The engine is a modified [Firecrawl Local](https://github.com/firecrawl/firecrawl/tree/e60c2bec873eb567acf6e2c9b52af5d41ef7699a/apps/local)
under [AGPL-3.0](https://github.com/firecrawl/firecrawl/blob/e60c2bec873eb567acf6e2c9b52af5d41ef7699a/LICENSE).
The pinned source including the [native dependency](https://github.com/firecrawl/firecrawl/tree/e60c2bec873eb567acf6e2c9b52af5d41ef7699a/apps/api/native),
[patches and preparation script](engine/), and the following instructions
provide the corresponding source. Keep source links available to users.
Build from the clean archive with Rust 1.100.1 and its locked dependencies.

```sh
sh engine/prepare.sh "$NEW_BUILD_DIR"
(cd "$NEW_BUILD_DIR/apps/local" && cargo build --release --locked)
```

On a dedicated Linux host create a root-owned release directory below
`/opt/aa-firecrawl`. Install the resulting `firecrawl-local`, verified Node 24.2+
executable as `node`, `engine/start.sh` as `start.sh`, plus `worker.mjs`, `contract.mjs`, `client.mjs` and
`limits.mjs`. Make binaries executable and modules readable by the dynamic
service users. Point `/opt/aa-firecrawl/current` to that directory. Keep
`/etc/aa-firecrawl` root-only with four mode 0600 files.

| File | Content |
| --- | --- |
| hosts | `SHARED_HOSTS=example.com,www.iana.org` or the approved set |
| gateway | `SHARED_URL=https://<approved-origin>` |
| engine | Independent loopback secret from `openssl rand -hex 32` on the host |
| runner | Raw runner credential only, supplied via systemd LoadCredential |

Install the [service units](systemd/) under `/etc/systemd/system`.
Verify with `systemd-analyze verify`, reload systemd, start the engine first,
check its loopback-only listener and local `/health` (401 without a token,
200 with the engine credential supplied as a Bearer header via a private
configuration stream), then start the runner.
Keep browser and cloud fallback off. Never run the unpatched binary.
From the provisioning machine test the running service with
`LIVE_RUNNER=1 SHARED_URL="$ORIGIN" KEY_DIR="$KEY_DIR" node pilot-check.mjs`.
Set `CLIENT_DIR` as well to test installed launchers. The check exercises two stdio identities and two backend identities. Verify native
client registration and each protected product preview separately.

### Recovery and shutdown

Review `journalctl -u aa-firecrawl-runner` for job ID, host, state, reason
and duration. Do not log raw requests, results or credentials. A lost lease
can be reclaimed after expiry, and old reports cannot overwrite a new lease.
An engine or gateway credential rejection stops the runner with exit 77. Replace the credential and
restart. Expired jobs are inaccessible and swept by alarm and on requests.
Provider backups can outlast this window.

For revocation remove the affected digest from ACCESS and redeploy. For
rotation provision a fresh directory with an explicit expiry, deploy its
hashes, replace each secret and test. Keep client names stable only when the
same principal should retain access to old jobs. Stop admission by deploying
an empty ACCESS object (`{"ACCESS":"{}"}` in a separate secrets file).
Stop both services with `systemctl disable --now aa-firecrawl-runner aa-firecrawl-engine`.
For rollback switch the release symlink back, restore matching service units,
reload and recheck. Preserve the job store and verify the gateway revision
still enforces current revocations before resuming.
