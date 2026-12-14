# Offline collector artifact review index

On Linux or macOS, from `scripts/firecrawl-ops/cre_collector`, run the index against one existing
artifact in a trusted local directory.

```sh
python3 -m reporting.review_index /path/to/private-collector-artifact.json
```

The reader accepts an unchanged, owner-owned mode `0600` regular JSON file up
to 256 MiB. It refuses symlinks, hardlinks, special files and ambiguous JSON.
For a partitioned observation, point it at one collector part per invocation.
The reader leaves the artifact untouched and writes only the index to stdout.

Match `sha256` to the original bytes before following its JSON Pointers. Each
pointer names a nonempty retained-observation or held array in that file. The
count beside a pointer is its length. At most 128 pointers appear per source
entry, with `evidenceArrayCount` reporting all recognized arrays. Distinct
arrays can describe the same held records, so do not sum them as unique holds.

The index covers recognized collector sources. It shows the reported listing
and request counts, error presence and truncation flag when available. A null
transaction means no recognized sale or lease value. It emits no raw provider
data, source URLs, error messages, evidence files or local paths. It only
indexes recognized array locations and does not follow references, inspect
sidecars, requery providers, stage records, or certify source coverage or writes.
