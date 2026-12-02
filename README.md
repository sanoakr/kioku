# kioku

[日本語](README.ja.md)

kioku is a long-term memory for AI agents (Claude Code, claude.ai, local LLMs and others). It runs on a single macOS machine, and any agent can read it over MCP.
Conversations are kept verbatim in an append-only archive. The search index, summaries, topics and claims are all built from the archive, so they can be deleted and rebuilt.
Japanese is first-class: even two-character words such as 「認証」 are found by both lexical and semantic search.
It was built for one person's use (the author, a university teacher); a few prompts, such as the daily digest, assume that.

## Principles

| Principle | How |
|---|---|
| Never lose the original | Raw data (jsonl, exports) is appended to the archive by content hash. It survives even if the source file is deleted |
| Separate source of truth from derived data | Only the archive is the source of truth (raw conversations, notes, and the KG event log kept from the MemPalace migration). The index, summaries, claims and so on are derived and can be rebuilt with `kioku rebuild` |
| Never write LLM output to the source of truth | Summaries, claims and supersession judgments go to versioned caches (`derived/*.jsonl`), and tables are built from them. Changing the model or prompt regenerates them |
| Traceable to the source | Every claim carries a quote of the turn it came from; claims whose quote is not in the original are dropped |
| Time-aware | A newer claim supersedes an older one. The older one is kept as history, not deleted |
| Searchable in Japanese | Lexical search over SQLite FTS5 with two-character tokens, combined with semantic search using Ollama embeddings (`qwen3-embedding:4b`) and sqlite-vec |
| One ingestion path | Data from every source goes through the same ingestion code and gets the same metadata |

The full design and its rationale are in [docs/design.md](docs/design.md) (Japanese).

## Overall flow

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/architecture-dark.svg">
  <img src="docs/img/architecture.svg" alt="Data flow from sources through the archive and index to the outputs">
</picture>
</p>

Incoming data goes into the archive first. Ingestion reads the archive's receipt log and writes turns into the index (`kioku.db`).
For anything an LLM produces, such as summaries and claims, the LLM output is first written to a cache under `derived/`, and the tables are built from that cache.
`kioku rebuild` replays the same steps over the archive and the caches, so the index can be rebuilt without calling an LLM (embeddings are rebuilt with `kioku embed`).

## Data structures

### Where data lives

Data lives in `~/.kioku` (override with `KIOKU_HOME`).

| Path | Kind | Contents |
|---|---|---|
| `archive/blobs/` | source of truth | Raw data, gzipped and named by its sha256. Never deleted |
| `archive/sources.jsonl` | source of truth | Receipt log: which raw data arrived when. Append-only |
| `archive/kg-events.jsonl` | source of truth | Migration record: the knowledge graph (KG) moved over from MemPalace. Read-only since 2026-11-28 (see below) |
| `archive/purges.jsonl` and others | source of truth | Records of purges, claude.ai imports and MCP usage |
| `derived/digest-steps.jsonl` | derived (cache) | Per-conversation summaries and claims made by Claude |
| `derived/topic-steps.jsonl` | derived (cache) | Topics attached to summaries by the local LLM, and name-merge judgments |
| `derived/link-steps.jsonl` | derived (cache) | Judgments on claim pairs (duplicate, update, resolve, conflict, unrelated) |
| `derived/episode-steps.jsonl` | derived (cache) | Summaries by the local LLM (kept so we can switch back) |
| `kioku.db` | derived | The index; tables below |

Each cache row is keyed by the model-and-prompt version and a hash of its input. The same input never calls the LLM again; bumping the version regenerates it.

### Index tables

```mermaid
erDiagram
    session ||--o{ turn : "turns"
    session ||--o{ chunk : "semantic windows"
    session ||--o| episode : "summary"
    session ||--o| note : "if a note"
    episode }o--o{ topic : "episode_topic"
    session ||--o{ claim : "claims"
    claim }o--o{ topic : "claim_topic"
    claim ||--o{ claim_link : "older"
    claim ||--o{ claim_link : "newer"
    turn ||--o{ claim : "quoted from"
    entity ||--o{ fact : "subject / object"

    session {
        text id PK
        text source
        text project
        text started_at
    }
    turn {
        int id PK
        text session_id FK
        int seq
        text role
        text text
    }
    episode {
        text session_id PK
        text generator
        text title
        text one_line
        text sections
    }
    topic {
        int id PK
        text name
        text kind
    }
    claim {
        int id PK
        text key
        text type
        text text
        text quote
        text origin
        text observed_at
        text valid_to
        text flags
    }
    claim_link {
        text older
        text newer
        text relation
        real confidence
    }
    fact {
        text subject
        text predicate
        text object
        text valid_from
        text valid_to
    }
```

| Table | Contents |
|---|---|
| `session`, `turn` | Conversations and their turns. Turns are searched lexically via `turn_fts` (FTS5) |
| `chunk`, `chunk_vec` | Windows for semantic search (runs of consecutive turns) and their embeddings |
| `note` | Decision and memo notes. Each note is also stored as a session. A correction is a new note with `supersedes`; the old note is hidden from listings |
| `episode` | Per-conversation summary: title, one-line summary, done, decided, learned, open |
| `topic`, `topic_name`, `episode_topic` | Topics (projects, tools, machines…), their spelling variants, and which conversations they appear in |
| `claim`, `claim_topic` | Claims of seven types: decision, state, constraint, preference, open, learned, event. Each has a quote of its source turn and the time it was said |
| `claim_link` | Judgments on claim pairs, including whether the older claim was closed (`applied`) |
| `fact`, `entity` | The MemPalace KG (facts and entity aliases), built by replaying `kg-events.jsonl`. Not read by handoff, MCP, the UI or claims |

The KG that came over from MemPalace (848 facts) is kept only as a record of the migration. Its job is done by topics (instead of entities), claims (instead of facts) and supersession and per-topic review (instead of closing facts by hand); 47% of its facts were found in the claims and most of the rest were minor details or extraction errors ([docs/design.md](docs/design.md) §5.4, §5.9). It can still be read with `kioku kg` on the server host and is rebuilt by `kioku rebuild`.

Each claim has an origin (`origin`). From highest authority: explicit (notes), extracted (taken from conversations by Claude), imported (claude.ai memory and the like).

## Processing

### Ingestion

The Claude Code SessionEnd and PreCompact hooks send the conversation jsonl to the server verbatim. If the server is down, the hook keeps it locally and resends later,
and the catch-up job on each machine (`org.kioku.upload-catchup`, every 15 minutes) picks up anything that was missed. The same job also sends the Cowork (local agent mode) transcripts of the Claude desktop app, which have no end-of-session hook; they are stored as Claude Code sessions under the fixed project `claude-app/cowork`.
Chats in the Claude apps (web, desktop and mobile) live only on Anthropic's side, so there are two ways in: hand over the export zip (see "Importing claude.ai exports" below), or have the agent write the gist with `kioku_note` at the end of a chat (put that in the project instructions).

Ingestion is idempotent: feeding the same raw data any number of times gives the same result (per-turn dedup keys and per-file `(size, mtime, sha256)`).

### Search

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/search-dark.svg">
  <img src="docs/img/search.svg" alt="Lexical and semantic results are merged and returned per session">
</picture>
</p>

Search returns results per session, with excerpts of the matching turns plus the summary and topics. Secret-looking values are masked in responses (the archive keeps the originals).

### Summaries, topics, claims and supersession

A daily job at 3:00 (`scripts/episodes.fish`) runs the stages below in order (the diagram shows the first four). No stage calls the LLM for anything already in its cache.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/pipeline-dark.svg">
  <img src="docs/img/pipeline.svg" alt="The four nightly stages and where each stage writes">
</picture>
</p>

1. `kioku digest` takes each conversation that has gone quiet (two hours since its last turn), has Claude Sonnet 5.5 read it whole, and gets back the summary and claim candidates in one call. The text sent has secret-looking values masked. Conversations migrated from MemPalace (skipping MemPalace's own batch diaries) were summarized with `kioku digest --mempalace`, a little each night until 2026-11-28; the step is no longer part of the nightly job. Agent-written diaries among them are read with a separate generator and their claims get the lowest authority (imported).
2. `kioku topics` extracts topics from the summaries and merges different spellings of the same topic (local LLM, Ollama `qwen3.8:27b`).
3. `kioku claims` builds the claim table. It drops claims whose quote is not in the original turns and decisions the owner did not accept. Notes are added as explicit claims (MemPalace KG facts are not).
4. `kioku links` judges how claims relate and closes older claims that have been superseded (next section).
5. `kioku review` has Claude Opus 5.5 read, topic by topic, the live claims and the recent conversations, close claims that are no longer current (an open item that was finished later, a value that changed, a premise that disappeared), and write a short cited summary of the topic. A closure needs later evidence, never closes an event or an owner-confirmed claim, and is skipped if the owner confirmed the claim after the evidence. It then reapplies the cached judgments (`kioku links --apply`).

After these stages, `kioku daily` writes a daily digest for each of the last three days from that day's summaries and still-open decisions and open items: what was done (one line per theme), items waiting on the owner (at most five), and decisions worth checking (at most three, preferring ones flagged as possibly conflicting). Every item points back to its claim by `claim_key`. A day is regenerated only when its input changes. Conversations whose project matches a pattern in `~/.kioku/daily-exclude` (one `fnmatch` pattern per line) are counted but not sent, and are hidden from the UI's session list by default. Other services read the digests from `GET /v1/daily`.

Daily Claude calls go through `claude -p` with a Claude Code subscription token (`claude setup-token`), stored in `~/.config/kioku/claude-token`. Files named `claude-token-<name>` in the same folder act as spares: when a token hits a usage limit (5-hour, weekly, or usage credits) or fails authentication, the same request is retried with the next spare in name order. A full rebuild uses the Messages API through a gateway such as LiteLLM (`--backend gateway`; set the gateway URL in `KIOKU_LLM_GATEWAY_URL`).

### Supersession

When a newer claim supersedes an older one, the older one is closed, not deleted (`valid_to` is set to the time the newer one was said).

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/supersede-dark.svg">
  <img src="docs/img/supersede.svg" alt="How a new claim is checked against older ones and what happens for each verdict">
</picture>
</p>

There is no human review step. Low-confidence judgments do not close anything; they are shown as notes when read. Claims that only a whole-topic view can settle are closed by `kioku review` (resolved, superseded or obsolete, each with its evidence). Topic pages split claims into "current state" and a collapsed "history (superseded claims)".
In an evaluation where judge subagents checked 227 pairs, 96% of the claims Opus 5.5 closed were closed correctly, against 38% for the local LLM ([docs/design.md](docs/design.md) §5.6). The per-topic review closed 96.9% correctly with 3.3% summary errors on the same kind of check (§5.9).

### Scheduled jobs

`scripts/install.fish` registers them with launchd.

| Job | Interval | What it does |
|---|---|---|
| `server` | always on | HTTP API that receives conversation logs, MCP, Web UI (127.0.0.1:8830) |
| `embed` | every 30 minutes | Embeds new turns |
| `sync-sources` | every 15 minutes | Syncs import sources on another machine (for migrating from mempalace; registered only with `--with-sync`). The author retired it on 2026-11-28 |
| `episodes` | daily 3:00 | Summaries, topics, claims, supersession (the four stages above), the per-topic review that closes stale claims, then the daily digests |
| `backup` | daily 5:00 | Backs up the archive and rotates logs |

## Usage

### MCP

The server exposes MCP tools at `/mcp` (Streamable HTTP, stateless, Bearer token).

| Tool | What it does |
|---|---|
| `kioku_search` | Combined lexical and semantic search. Filter with `project`, `source`, `since`, `until` |
| `kioku_get_session` | Read a session's turns in order. Continue with `from_seq` / `next_seq`; filter speakers with `roles` |
| `kioku_topic` | The current state of a topic (project, machine, tool, ...): live constraints, decisions, states and open items, recent conversations and related topics. Claims older than 30 days and not from the topic's last three conversations are only counted unless `include_old` is set |
| `kioku_note` | Append a decision or memo note. Corrections use `supersedes` |
| `kioku_recent_notes` | Read recent notes |
| `kioku_status` | Counts, counts per project, latest timestamps, last receipt per machine |

Remote clients can only append notes. There is no way to rewrite existing notes; corrections are new notes. The KG tools (`kioku_kg_query`, `kioku_kg_add`) were removed on 2026-11-28.

### Handoff

A Claude Code `SessionStart` hook calls `GET /v1/context?cwd=…` at the start of a session and puts the project's handoff into context:
decisions and open items from the latest conversation summaries, decision notes, the live claims of the project's topic (constraints first) and recent sessions, up to 1,500 characters ([docs/design.md](docs/design.md) §8.1).

### Web UI

The server serves a browser UI at `/ui`: home (recent summaries and open items), sessions, search, topics (each with a timeline of how its claims changed, drawn as bars for the period each claim held and a graph of related topics), overview (a graph of all topics, then project and machine status), notes, calendar, claude.ai export upload, and scheduled-job status.
Only allowed Tailscale users (`~/.kioku/ui-users`) or people logged in with the token can enter ([docs/design.md](docs/design.md) §6.7).
If `~/.kioku/portal-links` lists `name URL description` one per line, `/` becomes a page linking to the other UIs on the same host (such as hibi).

## Try it with demo data

**Live demo (read-only):** <https://sanoakr.github.io/kioku/> — the same screens, built from the invented data below. Searching, filtering and writing do not work there; run `kioku demo` yourself to use them.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-overview-dark.png">
  <img src="docs/img/demo-overview-light.png" alt="The overview screen: project and machine status and the topic graph" width="720">
</picture>
</p>
<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/demo-topic-dark.png">
  <img src="docs/img/demo-topic-light.png" alt="A topic page: conversations on a timeline and the current state" width="720">
</picture>
</p>


`kioku demo` builds an invented data set in a new directory, so you can look at every screen without any conversations of your own. It calls no LLM and needs no Ollama. It refuses to write into `~/.kioku` or into an existing index.

```fish
uv sync
uv run kioku demo --home ./kioku-demo
KIOKU_HOME=./kioku-demo KIOKU_PORT=8831 uv run kioku serve      # then open http://127.0.0.1:8831/ui
cat ./kioku-demo/token                                          # log in with this token
```

The story is a hobbyist with three projects and two machines (all names are made up): `kotatsu`, a recipe-sharing web app whose image limit changes from 5MB to 10MB (a superseded claim); `starlog`, an observation-log CLI that has been idle for weeks with open items (shown as "stalled"); and `nas-mini`, a home server whose failing-disk item is closed by the per-topic review once the disk is replaced. You will see 15 conversations, notes, topics and a topic graph, closed and live claims and daily digests. Semantic search needs Ollama embeddings, so only lexical search works in the demo.

The read-only site is built from the same data by `scripts/export-demo-site.py` and published by the `demo-site` GitHub Actions workflow when a version tag is pushed (turn on Settings → Pages → Source: GitHub Actions once).

## Setup

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/) and Ollama (for embeddings and the local LLM). The server registers its jobs with launchd, so it assumes macOS.
To build digests and claims with Claude, you need a Claude Code subscription token or a gateway that accepts the Messages API (such as LiteLLM).

```fish
uv sync
uv run pytest

# One-off ingestion
uv run kioku ingest claude-code        # ~/.claude/projects/*/*.jsonl
uv run kioku ingest claude-ai conversations.json --account <uuid or email>
uv run kioku embed                     # semantic index (Ollama); resumable

# Use
uv run kioku search 認証 --limit 5     # lexical + semantic once embeddings exist
uv run kioku stats
uv run kioku serve                     # HTTP API + MCP (127.0.0.1:8830)
```

On the macOS server, `fish scripts/install.fish` installs dependencies, Ollama and the embedding model, and registers the launchd jobs. `--render DIR` only writes out the plists.
The server listens on 127.0.0.1; expose it to the tailnet with `tailscale serve`.

On each client, set the environment variables `KIOKU_URL` (the server URL) and `KIOKU_TOKEN_HOST` (the SSH host that holds the token), then run `fish scripts/setup-client.fish` (`--check` only checks). It places the hooks from `client/hooks/` in `~/.claude/hooks/` and adds them to Claude Code's `settings.json`, registers the catch-up job (macOS launchd), fetches the token, checks that the server is reachable, registers the MCP server with Claude Code (if not already registered) and sends existing conversation logs.

Other settings are environment variables (`KIOKU_BIND`, `KIOKU_PORT`, `KIOKU_OLLAMA_URL`, `KIOKU_EMBED_MODEL`, `KIOKU_CLAUDE_ACCOUNT` and more; see `src/kioku/config.py`).

### Importing claude.ai exports

An organization (Team) export also contains other members' conversations. So `kioku ingest claude-ai` requires
`--account <uuid or email>` (or `KIOKU_CLAUDE_ACCOUNT`); an email is resolved to a uuid via the export's `users.json`.
Conversations from other or unknown accounts are skipped and never enter the archive. Do not hand raw exports to the sync job (it does not ingest claude.ai exports).

The easiest way is to pass the export zip as is: drag it onto `/ui/import`, run `scripts/send-claude-export.fish export.zip [--delete]`,
or run `kioku ingest claude-ai-zip export.zip`. The server reads the zip in memory, keeps only the account set in `~/.kioku/account`, and discards the rest.
The zip is not stored. `--delete` removes the local zip after a successful import.

The new export format arrives as several zips. Each of these is accepted on its own:

| zip | What is imported | How ownership is checked |
|---|---|---|
| `conversations-*.zip` | conversations | per-conversation `account.uuid` |
| `projects-*.zip` | projects (description, instructions, knowledge docs) | per-project `creator.uuid` |
| `memories-*.zip` | memory (summary, per-project memory, memory files) | both the file name and `account_uuid` must match |

`users.json` comes in a separate zip (`light_metadata-*.zip`), so put the uuid, not the email, in `~/.kioku/account`.
`design_chats`, `artifact_data` and `frames` are not imported (they have no owner field or are not memory).

### Admin operations (server host only)

```fish
uv run kioku rebuild                   # rebuild the index from the archive and caches into kioku.db.rebuilt (no LLM calls)
uv run kioku reindex                   # rebuild the lexical index in place
uv run kioku digest --backend gateway --workers 4   # make summaries and claims via the API (full rebuild)
uv run kioku topics --status           # topic counts (--build rebuilds the tables from the cache without the LLM)
uv run kioku claims                    # rebuild the claim table and reapply supersession judgments
uv run kioku links --status            # supersession counts (--apply only reapplies cached judgments)
uv run kioku review --backend cli      # the per-topic review (--topic, --limit and --max-minutes narrow a run; --show lists the checked closure proposals without calling the LLM)
uv run kioku kg coverage --list        # which KG facts do not appear in the claims (one-off, used when the KG was retired)
uv run kioku daily --show 2026-11-25   # print one day's digest (--date/--days to build, --restore from the cache)
uv run kioku token create hibi --scope read,correct --out ~/.hibi/secrets/kioku-token   # a limited token for another service
uv run kioku token list|revoke <name>
uv run kioku kg query|pending|events   # read the MemPalace KG (migration record; there are no write commands)
uv run kioku purge                     # dry run by default; --apply executes (stop the server first)
uv run kioku eval cases.jsonl --modes lex,sem,hybrid -v   # recall@k and MRR per search mode
uv run kioku usage --days 7            # MCP usage (calls, latency, zero-hit queries, open rate)
```

Limited tokens (`kioku token`) carry only the scopes they were issued with: `read` for `GET /v1/daily` and `GET /v1/search`, `correct` for `POST /v1/corrections`. They cannot use MCP or the upload endpoints. `GET /v1/search?q=...&limit=N` returns related conversations by lexical search only (title, one-line summary, a snippet), skipping projects in `~/.kioku/daily-exclude` and conversations that match only in tool input or output; hibi uses it to attach related conversations to tasks. The query is not written to the usage log, only the count and time. Only the token's SHA-256 is kept under `~/.kioku/tokens/`; the token itself is written to the `--out` file and never printed.

`POST /v1/corrections` takes the owner's corrections to claims: `resolved` (an open item is done), `wrong`, `proposal` (it was only a suggestion, not the owner's decision) `changed` (with the correct text), `confirmed` (the claim is right; it stays open and is marked confirmed) and `done` (a right decision that has been carried out; marked confirmed and closed). A correction is appended to the archive as a note of kind `correction` and applied right away: the claim is closed (except for `confirmed`), confirmed claims no longer appear in daily digests, and for `changed` the correct text becomes an explicit claim. Corrections are reapplied after every supersession pass, so they survive rebuilds. hibi's today page sends them.

### Backup and restore

`scripts/backup.fish` (daily via launchd) creates generations in `~/kioku-backups/` containing `archive/` and the token.
Unchanged blobs are shared via hard links, the receipt log is checked against the blobs, and 14 generations are kept by default.
Records outside the archive that cannot be rebuilt (`eval/`, `batch/review.jsonl`) and small config files (`account`, `ui-users`, `backup-mirror`) are copied at the same relative paths.
The index and the `derived/` caches are not backed up.
Set `KIOKU_BACKUP_MIRROR=user@host:/path` (or the first line of `~/.kioku/backup-mirror`, which the launchd job reads) to rsync the latest generation to another machine.
After the backup, `scripts/rotate-logs.fish` gzips logs over 1 MiB in `~/Library/Logs/kioku/` and keeps three generations.

To restore:

```fish
cp -R ~/kioku-backups/<generation>/archive ~/.kioku/archive
install -m 600 ~/kioku-backups/<generation>/token ~/.kioku/token
# also restore eval/, batch/review.jsonl and the config files under ~/.kioku/ if present
uv run kioku rebuild --into ~/.kioku/kioku.db
uv run kioku embed
```

Without the `derived/` caches, summaries, claims and supersession have to be regenerated with the LLM (`kioku digest`, `kioku topics`, `kioku links`).

## Safety rules

- The archive is append-only. The only exception is `kioku purge`, limited to data that should never have been ingested (other people's conversations); the number removed is recorded in `archive/purges.jsonl`
- The remote MCP can only append notes
- The server listens on 127.0.0.1; `/mcp` and the API that receives conversation logs require a Bearer token (only `/health` does not)
- claude.ai exports are filtered down to your own account before entering the archive
- Secret-looking values are masked in responses and in text sent to Claude

## Status

The author uses kioku as their primary long-term memory.
In the design, only the archive is the source of truth, and digests, claims, topics and supersession are derived layers that can be regenerated.
Digests and claims are built by Claude Sonnet 5.5 (`kioku digest`) and supersession judgments by Claude Opus 5.5 (`kioku links`).
What is not built yet, the history and the evaluation results are in [docs/design.md](docs/design.md) §9 and §12.

## License

[MIT](LICENSE)
