# Ingestion Guide

> How to export from Claude.ai and ChatGPT, then run `sbo-ingest`.

## Claude.ai

### Request the export

1. Open Claude.ai in a browser.
2. Click your avatar (lower-left) → **Settings** → **Privacy**.
3. Click **Export data**.
4. Confirm. You'll receive an email with a download link.

**Delivery:** usually minutes, longer on a large account. The download link expires 24h after it lands.

### What you get

A ZIP archive containing `conversations.json` or `conversations.jsonl` (Claude.ai's format has varied — `sbo-ingest` accepts both).

Each line / record:
- `uuid` — conversation ID
- `name` — conversation title
- `created_at`, `updated_at`
- `chat_messages` — array of messages with `uuid`, `text`, `sender` (human|assistant), `created_at`.

### Run ingest

```bash
sbo-ingest path/to/conversations.jsonl
```

## ChatGPT

### Request the export

1. Open ChatGPT in a browser (not the mobile app).
2. Click your name (lower-left) → **Settings** → **Data Controls**.
3. Click **Export data** → **Confirm export**.
4. Email arrives within minutes to hours.

**Note:** Not available on ChatGPT Business / Enterprise plans.

### What you get

A ZIP archive containing:
- `conversations.json` — legacy single-file full message history; or
- `conversations-000.json`, `conversations-001.json`, … — current numbered shards,
  each with the same `mapping` tree per conversation
- `chat.html` — human-readable browser version (ignore for ingestion)

### Run ingest

```bash
sbo-ingest path/to/the-downloaded-chatgpt-export.zip
```

Do not extract multi-gigabyte exports first. `sbo-ingest` reads the ZIP directly,
orders numbered shards deterministically, excludes `shared_conversations.json`,
and releases each shard's message bodies after their private-vault files are written.
An already-extracted legacy `conversations.json` remains supported.

The ZIP layout is validated before ingestion. Mixed legacy/sharded members, nested
conversation members, duplicate or missing shard indexes, and duplicate conversation
IDs fail closed instead of silently dropping data. A completed import writes a private
receipt under `private/_distill/imports/` with the selected members and counts.

Re-running an export preserves curated work: raw source files are refreshed with an
atomic replace, while an existing brain note with the same conversation ID is kept.
The lookup covers promoted notes across the brain vault, and the summary path is
identity-addressed, so moves or title changes do not fork a second note.

### Images and files in the export

A ChatGPT export references images, uploads and tool-output files by provider file
ID, and regularly leaves some of those files out of the ZIP. During a ZIP import
each referenced file is matched against the archive and recorded in a private
manifest under `private/_distill/chatgpt/artifacts/`:

- a file the ZIP contains gets its member name, size, SHA-256 and a media type read
  from its leading bytes;
- a file the ZIP does not contain is recorded as `missing-from-export`;
- two different files under one ID are recorded as `ambiguous`, and neither is chosen;
- a plain `conversations.json` import records every file as `export-has-no-binaries`.

The files stay inside the preserved ZIP. Nothing is extracted, and no manifest,
file name or pointer is written to the brain vault. To see what an export covered:

```bash
sbo-artifacts --private-root /path/to/private
```

The report prints counts and conversation IDs only. A manifest records that a file
was captured; it never approves the file for reuse or publication. Rendered
screenshots, interactive states and Canvas documents are not in the manifest,
because the official export does not carry them.

## What happens during ingest

For each conversation:

1. **Parse** the raw export into a `Conversation` object (handler).
2. **Summarize** via Anthropic API (Haiku, cached system prompt).
3. **Voice-check** the summary against the AI-slop banned-phrase list.
4. **Dual-write:**
   - `private/chat-history/{platform}/YYYY-MM-DD-{conversation-id}.md` (full raw)
   - `brain/_inbox/{platform}/YYYY-MM-DD-{conversation-token}.md` (summary + insights)

The brain file links to the private file by relative path. Your MCP server cannot resolve the link (that's the privacy contract).

## Cost considerations

- Default model: `claude-haiku-4-5-20251001` — cheap.
- Prompt caching reduces re-cost for the system prompt significantly on subsequent calls within ~5 min windows.
- A typical 50-message conversation costs ~$0.005 to summarize.
- 1,000 conversations ≈ $5 first-time, less with cache utilization.

## Selective ingest

To ingest only conversations from the last 30 days, pre-filter the JSONL:

```bash
# Linux/macOS
jq -c 'select(.created_at >= "2026-04-12")' conversations.jsonl > recent.jsonl
sbo-ingest recent.jsonl
```

## Re-ingest behavior

Re-running ingest on the same conversation preserves curated work: the raw source file is refreshed with an atomic replace, while an existing brain note with the same conversation ID is kept. Brain notes are never overwritten by a re-ingest. Duplicate conversation IDs within one export fail closed instead of silently dropping data; conversation IDs are otherwise stable, so a re-ingest does not fork a second note.

## Phase 2 — when MCP-to-MCP memory bridges exist

When Anthropic / OpenAI ship native memory MCP servers, SBO will add handlers under `src/sbo_ingestion/handlers/claude_memory_mcp.py` etc. The JSON-dump path will still work (as a bridge), but realtime MCP-to-MCP will become the recommended path. The public API of `ingest()` does not change.

Built on SIP.
