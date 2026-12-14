Part of AGENTIC-6916 under AGENTIC-6912.

# Prebuilt scraper release boundary

Keep the guarded collector on the host with its existing Git identity, durable
receipts and writer lock. A parser-only release does not need to rebuild the
scraper services. This opt-in packaging path produces a standalone Compose JSON
artifact from the existing stack and loopback overlay. It changes no base files,
starts nothing, and leaves the experimental FoundationDB services out entirely.

Build, qualify and publish the fork's API, Playwright and NuQ PostgreSQL images
separately through the reviewed release procedure. Record the full source Git
SHA, each published repository digest and target Linux architecture. Pin Redis
and RabbitMQ by their reviewed repository digests too. Existing reviewed-update
image tools qualify live transitions; they neither publish these images nor
produce this portable artifact. This generator does not replace their gates.

Create a JSON manifest containing exactly `revision` (the full source Git SHA)
and `images` (keys `api`, `playwright-service`, `nuq-postgres`, `redis`,
`rabbitmq`). Each value must use `registry/repository@sha256:` followed by its
64 lowercase hex digest. Tags and missing pins fail closed. No example digests
are supplied because no release was built or published in this work.

From the reviewed source checkout, using Docker Compose 2.24.4 or later:

```sh
python3 scripts/firecrawl-ops/firecrawl_release_compose.py \
  /private/release-images.json --output /private/scraper-release.json
```

Generation uses only `docker compose config`, without a daemon, network calls,
image builds, interpolation or reading `.env`. The output retains environment
placeholders, removes all build instructions and requires pinned image pulls.
Existing output files are refused. The revision label records the manifest's
claimed source revision; release review must verify it matches the checkout
and published image provenance. A digest guarantees byte identity, not trust,
architecture compatibility or a successful runtime test.

Only base and loopback settings enter the artifact. Before updating an existing
host, compare the resolved service definitions to its approved configuration.
Reapply any approved private resource overrides explicitly and recheck the
five digests, port bindings and lack of build sections. An environment file
alone cannot preserve hardcoded memory, shared memory or process limits.
Pre-pull approved digests before switchover. Cached images can restart without
a registry connection.

Copy the generated artifact, reviewed manifest and a privately provisioned env
file to the approved host. A full scraper source checkout is unnecessary there;
the collector still requires its supported checkout and dependencies. Keep the
same Compose project name across releases so that containers are replaced in
place rather than starting a second scraper stack. Review configuration without
printing resolved secrets:

```sh
docker compose --project-name firecrawl --env-file /private/scraper.env \
  -f /private/scraper-release.json config --quiet
```

Only after the existing host, resource, writer-settlement and deployment gates
are satisfied, the operator can pull and start this artifact:

```sh
docker compose --project-name firecrawl --env-file /private/scraper.env \
  -f /private/scraper-release.json up --detach --no-build api
```

The API and browser publications stay on loopback; Redis, RabbitMQ and queue
PostgreSQL remain private. Queue storage, limits and browser capacity inherit
the current base stack. This does not establish capacity on a smaller server,
change concurrency or add queue durability. Run the existing health and source
qualification checks before claiming readiness. Retain the prior artifact and
manifest for an approved rollback, settle active work first, and never delete
volumes or hand writer ownership to another host as part of an image rollback.
No host, schedule, credentials, publication or production transition was enabled
by adding this packaging path.
