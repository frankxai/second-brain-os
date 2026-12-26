# Privacy-first export pipeline

This guide walks through moving a chat export from the provider's download
page into your vaults without letting conversations you did not choose reach
`brain/`. The privacy filter runs before any stub, summary, or file is
produced. It uses only the Python standard library and makes no network calls.

## What the pipeline protects

Two vaults, two jobs:

- `brain/` holds distilled notes, summaries, and an index. It is the only
  vault a site or agent deployment may read.
- `private/` holds the byte-exact source export, source graphs, artifact
  manifests, and the audit log. It never ships anywhere.

The filter has one goal: decide, per conversation, whether it may enter the
pipeline at all. Anything skipped is never written to `brain/`, never written
as a per-conversation note in `private/`, never logged in `audit.jsonl`, and
never sent to a summarizer. Companion `memories.json` auto-export is disabled
during filtered imports until memories have their own review gate. For ChatGPT
ZIP imports, the byte-exact source archive backup under
`private/_distill/chatgpt/exports/` retains the full original ZIP strictly
inside `private/` for batch provenance; never deploy `private/`.

## 1. Export

Download the official export from the provider. Keep it in a private folder
outside both vaults until the import succeeds, then delete the loose copy.

- ChatGPT exports arrive as a ZIP archive containing either one
  `conversations.json` or contiguous numbered shards
  (`conversations-000.json`, `conversations-001.json`, ...). Leave the archive
  zipped. The importer streams shards one at a time and never extracts the
  ZIP.
- Newer sharded exports can omit `mapping[node].children` and keep only `id`,
  `message`, and `parent` per node. The importer derives the missing child
  lists from the parent pointers, sorted by `(create_time, node_key)`, and
  falls back to `current_node`, then to a deterministic newest-child descent
  when `current_node` is absent or invalid. Malformed cycles cannot loop.
- Attachments and generated images can be referenced through `asset_pointer`
  values such as `sediment://file-...` or `file-service://file-...`. The
  review helpers extract the file ID, declared dimensions, and any DALL-E
  prompt metadata without opening the files.

## 2. Preview with `--dry-run`

Do the first pass with the filter flags and `--dry-run`. The preview parses
every shard, applies the filter, and prints the counts; it writes nothing.

```bash
sbo-ingest \
  --brain-root "$HOME/vault/brain" \
  --private-root "$HOME/vault/private" \
  --allow-ids review.csv \
  --exclude-ids never-import.txt \
  --private-guard \
  --require-privacy-filter \
  --dry-run \
  ~/Downloads/chatgpt-export.zip
```

What the output tells you:

- `kept N/M` is how many conversations would proceed.
- `excluded` counts deny-list hits.
- `not allowlisted` counts conversations absent from the allowlist.
- `private` counts conversations the privacy guard flagged for review.
- `redactions` counts credential occurrences that would be replaced, without
  changing the preview copy.

`--dry-run` without any privacy flag keeps its existing meaning: a smoke test
that writes raw copies plus stub summaries. With at least one privacy flag it
becomes the zero-write preview described above.

## 3. The three-stage filter

Every conversation is evaluated in this fixed order. The first gate that
rejects it decides the outcome.

1. **Denylist — `skip_excluded`.** If any identifier for the conversation is
   in the exclude list, it is skipped. This gate runs first and always wins,
   even when the same ID also appears on the allowlist.
2. **Allowlist — `skip_not_allowlisted`.** Only runs when an allowlist was
   supplied. A conversation whose ID is not on it is skipped. An explicitly
   supplied empty allowlist therefore skips everything.
3. **Privacy guard — `skip_private`.** When `--private-guard` is on, the title
   and a bounded sample of at most 24 KB of message text are scanned for five
   categories:
   - `credentials_accounts`
   - `employer_confidential`
   - `health_medical`
   - `personal_finance_tax`
   - `psychometric_journal`

   A conversation allowlisted by ID but matching a category is still skipped.
   The guard is conservative by design: a match means "review this", and an
   empty result does not prove a conversation is safe.

`--require-privacy-filter` makes the run fail closed. If no allowlist and no
non-empty denylist were supplied, the command exits with an error before
reading the export. An empty denylist does not count as a filter.

## Preparing an allowlist

`--allow-ids` accepts either format below. `--exclude-ids` accepts the same
formats, with one difference: every ID listed in a denylist file is denied
regardless of any label column.

Newline-delimited IDs:

```text
# synthetic review list
chatgpt:<conversation-id>
<conversation-id>
<another-id>  # trailing comment
```

- Blank lines and lines starting with `#` are skipped.
- A trailing ` # comment` after whitespace is stripped from the ID.
- A `platform:id` prefix is understood for common platforms (`chatgpt:`,
  `claude:`, `claude.ai:`, `openai:`, `anthropic:`, ...). Both the prefixed
  token and the bare ID match at filter time.
- A single-column file whose first line is `id`, `conversation_id`, or
  `thread_id` is treated as a header and skipped.

Review CSV (RFC-4180, UTF-8 or UTF-8 with BOM):

```csv
conversation_id,label,notes
<conversation-id>,keep,useful design discussion
<another-id>,drop,duplicate
<third-id>,private,mentions medical history
```

- The ID column is auto-detected from `id`, `conversation_id`, or
  `thread_id` (case-insensitive; spaces and punctuation ignored).
- An optional `label`, `decision`, or `verdict` column filters rows. Only
  rows whose label is in `("keep",)` proceed by default, compared
  case-insensitively with spaces and hyphens folded to underscores. Empty
  labels are dropped.
- The column order does not matter. Extra columns such as `notes` are ignored.
- A CSV with no recognised header treats the first column as IDs and keeps
  every row.

How to find a conversation ID: open the conversation in ChatGPT and read the
last path segment of its URL (`chatgpt.com/c/<id>`). For a Claude export, use
the conversation UUID. Do not guess IDs from titles.

Each filter file loaded from disk records its path, SHA-256 digest of the exact
bytes read, and entry count. Store that digest beside your import receipt so a
later review can prove which allowlist produced a vault state.

## Credential redaction

Kept conversations are passed through a redactor before they enter the
pipeline. Matching text is replaced with a typed placeholder that survives
review:

| Secret | Placeholder |
| --- | --- |
| PEM private key block | `[REDACTED:private_key]` |
| `sk-ant-`, `sk-proj-`, `sk-live-`, `AIza`, `AKIA` keys | `[REDACTED:api_key]` |
| `ghp_`, `github_pat_` tokens | `[REDACTED:github_token]` |
| Slack `xox*` tokens | `[REDACTED:slack_token]` |
| JSON Web Tokens | `[REDACTED:jwt]` |
| `Bearer` / `Basic` authorization values | `[REDACTED:token]` |
| URL passwords (`scheme://user:pass@host`) | `[REDACTED:password]` |
| `api_key=`, `password=`, `secret=`, `token=` assignments | `[REDACTED:secret]` |

Details that matter in practice:

- The redactor is idempotent. Running it twice produces the same text; the
  second pass reports zero replacements.
- It skips code references such as `os.environ[...]` and `process.env`, and
  ordinary prose such as "password reset flow".
- Redaction applies to the conversation title and message projection written
  to `brain/` and per-conversation notes. Raw `source_graph` provenance and
  the batch source ZIP snapshot stay strictly confined to `private/`. Redaction
  reduces accidental exposure; it does not replace the allowlist or the deploy
  guard.
- The filter reports the number of replacements per import. A sudden rise is
  worth reading before continuing.

## 4. Dual write to `brain/` and `private/`

Run the same command without `--dry-run` once the preview counts look right:

```bash
sbo-ingest \
  --brain-root "$HOME/vault/brain" \
  --private-root "$HOME/vault/private" \
  --allow-ids review.csv \
  --exclude-ids never-import.txt \
  --private-guard \
  --require-privacy-filter \
  ~/Downloads/chatgpt-export.zip
```

For each kept conversation the importer writes:

- a redacted entry in `private/` holding the source graph and provenance,
- a note in `brain/` holding the summary (or a stub for the distillation
  pass),
- an entry in `private/_distill/audit.jsonl`.

Skipped conversations produce no source graph, no brain note, no index row,
and no audit entry. For ChatGPT ZIP imports the byte-exact export archive is
still preserved once under `private/_distill/chatgpt/exports/` as provenance
for the whole batch; it stays in `private/` and is never deployed. The run
prints the filter totals at the end of each file; the counts should match the
preview. The import receipt under `private/_distill/` records only processed
conversations, so copy the printed filter totals into your own run log.

## 5. FTS5 recall

Search stays local. Build the archive search index over `private/` with the
command documented in `docs/archive-search.md`; it stores a SQLite FTS5 index
inside the private root.

- Query the index from your machine or a private agent. Do not serve it.
- Re-index after each import so new conversations are searchable.
- The index contains conversation text after redaction and provenance
  metadata; it is still private data. Back it up with the rest of `private/`.

## 6. Public deploy guard

Before deploying any site, agent, or export that reads from the vaults, run
this checklist and keep the output with the release record.

1. Confirm the deployment reads only `brain/`. `private/` must not be mounted,
   copied, or reachable through a symlink. Check for link paths before
   publishing:
   - `find brain -type l` returns nothing pointing into `private/`.
2. Confirm ignore and exclude files list `private/` and the export directory.
3. Re-run the `--dry-run` preview against the same filters and confirm the
   counts match the imported state.
4. Scan the deploy artifact for secrets, for example with
   `gitleaks detect --source <build-dir>`. Any hit blocks the deploy.
5. Confirm no raw export JSON (`mapping`, `source_graph`, `conversations-*.json`)
   appears in the build output.
6. Review the list of `skipped_private` titles from the preview. Allowlist a
   skipped conversation only after editing it by hand or deciding the matched
   category does not apply.

## Failure modes

- **`require_filter=True but no privacy filter was supplied`** — pass
  `--allow-ids` or `--exclude-ids` with at least one entry.
- **`Filter file must be UTF-8 encoded`** — re-export the list as UTF-8 or
  UTF-8 with BOM.
- **Everything skipped as not allowlisted** — the allowlist file was empty,
  used a header name other than `id` / `conversation_id` / `thread_id`, or
  every row had a label other than `keep`.
- **A conversation you expected is `skip_private`** — read the printed
  category. Remove it from the allowlist if you agree, or review the content
  and adjust the review CSV.
- **`redactions` is higher than expected** — inspect the placeholder counts
  in the preview and confirm the kept conversations are the ones you intend
  to keep.
