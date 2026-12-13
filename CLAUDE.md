# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A two-tier personal knowledge base. Open-tier documents are embedded into Qdrant
in plaintext; sensitive ones live in an encrypted, sealed-by-default SQLCipher
vault. A local LLM reaches both through MCP; ingestion is driven from the
Makefile. See [README.md](README.md) for user-facing setup.

This file is the terse list of invariants and gotchas. The reasoning behind them
lives in [docs/](docs/) — start with [docs/architecture.md](docs/architecture.md),
then [docs/status.md](docs/status.md) for what is built and
[docs/decisions.md](docs/decisions.md) for why. Before changing anything
security-related, read [docs/security-model.md](docs/security-model.md).

**Consumers**: Open WebUI (`~/Dev/LLM`) is the query plane. The Makefile is the
control plane. `make query` bypasses MCP and talks to Qdrant directly, so it
works with the servers down.

## The invariant that governs everything

**Extract → scan → route → embed, in that order.** Embedding an open-tier
document writes a plaintext vector, and inversion attacks reconstruct most of
the source text from a vector. So a misfiled sensitive document that reaches
`embed_passages` is effectively published; there is no cleaning it up after.

Consequences you must preserve when changing [app/pipeline/sync.py](app/pipeline/sync.py):

- No code path may reach the embedder before the tier is resolved.
- `tier_of()` raises on an unknown domain rather than defaulting — a typo must
  never silently become open-tier.
- Sensitive data never touches Qdrant. Encrypting a payload while leaving its
  vector searchable protects the wrong half.

**Only an inbox file is moved to quarantine** (ADR-041). Any other source is a
working tree mounted `:ro`: a flagged file there is recorded where it lies
(`quarantine.path == origin_path`, one open record per file). The record closes
when the file is clean, gone, excluded or retracted; an exit that skips
`release_in_place` leaves `make doctor` warning about nothing.

## Commands

```bash
make build && make up      # llm-net must exist first: cd ~/Dev/LLM && docker compose up -d
make doctor                # run this before trusting anything
make ingest / query / list / status / add / reindex / rebuild-index
make transcribe URI=<pdf> PAGES=3,5-7|all   # vision-read PDF pages (ADR-030)
make eval                  # retrieval eval: tests/retrieval/questions.yaml
make lifecycle / supersede / stale / retract / restore
make unlock / lock / vault-list / vault-query / vault-lifecycle / approve / vault-audit
make ledger / ledger-review / ledger-resolve   # receipts, in exact cents
make receipts-reread [URI=...]   # re-read filed receipts from their encrypted originals
make receipts-compare [MODEL=<id>]    # the same, diff only, writes nothing
make admin                 # read-only dashboard, 127.0.0.1:8090 (ADR-031)
make backup / backup-list / backup-verify / backup-restore   # ADR-032; restic on the host
make tenant-create / tenant-token / tenant-list / tenant-revoke / tenant-delete   # ADR-035, admin only
make worker-token / init-collection / reset-collection   # ADR-037, admin only (qdrant-admin)
make test                  # pytest inside the worker image
```

[scripts/rag](scripts/rag) forwards all of these from any directory
(`rag list`, `rag add <file> <domain>`, `rag query "..."`). It is a script
rather than an alias because an alias cannot resolve a relative path against
the caller's cwd before make cd's into the repo, and does not exist in cron or
systemd units. **Full reference: [docs/cli.md](docs/cli.md)** — update it when
you add a target, along with the README command list.

Local dev without Docker (`.venv` is gitignored):

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -r requirements.ingest.txt
FASTEMBED_CACHE_PATH=/tmp/fecache .venv/bin/python -m pytest tests/ -q
.venv/bin/python -m pytest tests/test_security.py::test_sealed_vault_denies_model -q   # single test
```

Tests need a writable `FASTEMBED_CACHE_PATH` (the default `/models` is the
in-image path). Argon2id is capped low in `conftest.py`, or the vault tests crawl.

## Architecture

| Module | Role |
|---|---|
| [app/domains.py](app/domains.py) | The single domain→tier map. Also the frozen `POINT_NAMESPACE` and `SCHEMA_VERSION`. |
| [app/documents.py](app/documents.py) | Lifecycle states and citation formatting. Dependency-free, because both tiers need it and neither may import the other. |
| [app/pipeline/embedder.py](app/pipeline/embedder.py) | **The only module that imports fastembed.** |
| [app/pipeline/classify.py](app/pipeline/classify.py) | Sensitivity scan (open tier) + redaction (vault tier). |
| [app/pipeline/sync.py](app/pipeline/sync.py) | Orchestration, tier routing, the sweep. |
| [app/pipeline/qdrant_store.py](app/pipeline/qdrant_store.py) | Open tier only. |
| [app/vault/](app/vault/) | Crypto, key agent, identity, grants, audit. Not importable from the open MCP server. |
| [app/ingest.py](app/ingest.py) | Control-plane CLI the Makefile drives. |

### Why embedder.py is the only fastembed importer

Ingest-time and query-time vectors must be produced identically or retrieval
degrades silently. Two verified fastembed behaviours are encoded there and are
easy to get wrong:

- Dense `query_embed`/`passage_embed` **do not apply prefixes**. In
  `text_embedding_base.py` both delegate to `embed`; only `JinaEmbeddingV3`
  overrides them. So prefixing is ours. `bge-*-v1.5` needs none, but the table
  stays so a model swap is one line.
- Sparse BM25 `query_embed` **is** genuinely different from `embed` — weights of
  1.0 versus term frequency. Queries must use it.

Neither mistake raises. Do not call fastembed directly elsewhere.

### Chunking

Token-based, using the model's own tokenizer, via a **truncation-free clone** —
fastembed's instance truncates at 512, so counting with it would cap every
measurement and hide the rest of a document. Tokenize once and slice by token
index; the naive recursive splitter is O(n²) and takes minutes on a large PDF.

Markdown prepends its heading breadcrumb to the embedded text and charges it to
the token budget. A **split markdown table repeats its header** on every
continuation chunk, charged the same way — otherwise chunk 2 of a torque table
is bare numbers with nothing saying which column is torque.

`chunk_blocks` **accumulates** page numbers across a chunk rather than letting
the last block win. A chunk built from pages 11 and 12 that cited only 12 sends
the reader past the answer.

**PDF sections get their own chunks.** The extractor cuts each page at its
headings, found by **font size** via `pdftohtml -xml` (as text a heading is
indistinguishable from a table cell). `chunk_blocks` starts a chunk at every
`section_start` block unless what is pending is under `SECTION_MIN_TOKENS`
(40 — a bare chapter title), and prefixes `title > heading path`. Blocks
without `heading_path` (transcript turns) pack exactly as before. Tune against
`make eval`, not intuition: 120 looked safer and dropped hit@3 from 79% to
57%. ADR-025.

**Contents pages are dropped** (`_is_contents_page`: mostly dot-leader lines
whose page numbers exist and mostly ascend). Their entries are heading-sized,
so the section split made each line its own chunk — 231 of 872 manual chunks,
matching every query and answering none. Mostly ascending, not strictly:
`-raw` reads a two-column contents page in stored order.

### PDF extraction: `-raw`, re-spaced from reading order

Every page is `pdftotext -raw`: text in the order the PDF stores it. That keeps
columns whole, numbered steps in sequence and most table rows on one line.
`-layout` interleaves the columns of any multi-column page, and default reading
order scrambles dense ones (Roland's A3 sheets split the POLY row from its
table). The old whitespace classifier choosing between those two was retired
after `-raw` beat both on the whole corpus — see ADR-024.

`-raw`'s one defect is **glued words** in letter-spaced text
(`INJURYORDEATH.THISPUMP`). Reading order has the same characters with the
spaces restored, so each page is still extracted twice and `_respace` splits a
raw token back into reading-order words — only when reading order never
produced the token itself, and in the fewest pieces.

Do not reintroduce a per-page choice of mode: it was measured, and no
threshold separates the glued pages from good ones. A PDF whose *stored* order
is scrambled would defeat this; none seen yet, and the Phase 2 VLM pass is the
answer if one appears. The extractor no longer sets `flagged_pages`; the column
and `make status` line remain for whatever flags pages next.

### PDF pages read by the vision model

`extract/transcribe.py`, given a `PagePlan` by the caller (ADR-030). Pages
under 100 characters go to the vision model (`qwen4`) automatically, **per page** (a
per-document average let scanned inserts vanish), capped at
`transcribe_max_auto_pages`; past that the document waits for
`rag transcribe`, which is also how a human sends a page the text layer
mangles. The answer is markdown, so tables reach the table-aware chunker and
headings feed `_split_sections`.

- **Numbers are checked, not trusted.** On a page with a text layer, a reading
  containing any number the layer lacks is `rejected` and the page keeps its
  `pdftotext` text. Scans have nothing to check against.
- **Asked for as plain text, capped by `max_tokens`.** As a JSON string the
  first real page transcribed correctly and then emitted `\n` until the
  context filled. A capped-out reading is `rejected`, not `failed`.
- **The cache** (`page_transcriptions` in `rag.db`, keyed by doc, page and file
  hash) is written only after a scan of what it stores, and is not cleared by
  `rebuild-index`. Everything but `failed` is cached, so a bad page costs the
  model once. Retraction and the sweep delete it.
- **Vault: inbox only.** The parse worker cannot open the vault, so it has no
  cache; a consumed inbox file is read once anyway. A vault source indexed in
  place would re-buy every page every run, so it never transcribes.
- **`state` must not import `transcribe`** — the MCP server imports `state`
  and has no Pillow.

### Citations

Payloads carry a generic `locator` (`{"page": 12, "pages": [12,13]}`,
`{"lines": [40,58]}`, `{"anchor": ...}`), not a page field, so git and web
sources need no second rebuild. `search()` returns it plus a prebuilt
`citation`. Both MCP servers' tool docstrings tell the model to quote numeric
specs verbatim and cite — ugly-but-checkable beats fluent-but-wrong for a
torque figure.

The MCP servers do **not** send that full row: `documents.for_model` cuts it
to content, citation, `doc_id`/`chunk_index` and score, plus lifecycle only
when it isn't `active`. Every tool-result token is prefilled on a CPU-only
llama-server at ~70 tokens/s, and the dropped fields were 37% of a search
result. `search_docs` defaults to 3 hits; `search_vault` keeps 5 because a
follow-up costs the owner another approval. The open `fetch_context` caps its
window at 2 either side. The CLI still prints everything.

### Document lifecycle

`documents.lifecycle` is **separate from `documents.status`**. `status` is
whether the pipeline could read the file (`indexed`, `ocr_required`, …);
`lifecycle` is whether its contents should still be believed (`active`,
`superseded`, `stale`, `retracted`). One column cannot answer both.

- `superseded` and `stale` are filtered out by default and opt-in-able. A stale
  hit's warning banner is added **at read time** in `_hit`, never stored —
  storing it would change the embedded text and make flipping a flag a re-embed.
- `retracted` has **no opt-in**: its points are deleted, so "never returned"
  holds by absence rather than by a filter three query paths must remember.

The file is still on disk, so a flag has to survive the next run:

- `sync_source` reads tombstones **before** `extract.extract(path)`, so a
  retracted document costs no parsing and has no path to the embedder.
- `documents_missing_run` **excludes tombstones**. A retracted document never
  gets the run marker, so collecting it would delete the row that keeps it out
  and the next run would re-index it.
- Re-indexing preserves the existing lifecycle: editing a superseded file must
  not quietly make it current.
- `schedule_review` sets only the date. Reusing `set_lifecycle` for it
  overwrote `lifecycle_reason` with `None` and erased why a document was
  flagged.

**Supersession and staleness are never inferred.** Ingest names likely pairs
and stops. Candidates must share a directory and carry no date — matching bare
filenames flags every `CLAUDE.md` in a tree against every other, and a March
statement is not a newer version of February's.

### Schema migrations

`CREATE TABLE IF NOT EXISTS` is a no-op against an existing file, so a new
column in `SCHEMA` never reaches a live database — `_ADDED_COLUMNS` +
`_migrate()` do. Two consequences:

- A `CREATE INDEX` on a new column **cannot live in `SCHEMA`**: the script runs
  before the column is added and the whole thing fails. Create it in `_migrate`.
- **Readers cannot migrate** — the MCP servers mount `data/state` read-only —
  so reader-side helpers (`count_by_lifecycle`, `flagged_pages`) catch
  `OperationalError` and return empty rather than crashing a server that is
  waiting on the worker.

### Deletion — two mechanisms, both required

- **Shrink** (10 chunks → 6): `delete_doc_tail` runs unconditionally after every
  upsert. A no-op when nothing shrank, and it repairs prior partial failures.
- **Disappearance**: every run stamps `last_seen_run`; unchanged docs get it
  refreshed without re-embedding, then `sweep_source` deletes what the run did
  not touch. **`touch_doc` runs after every document, changed or not**: an
  upsert stamps only the chunks that changed, and touching only unchanged
  documents let a one-paragraph edit cost a document its other chunks.

`sweep_source` is **the most dangerous function here**. It refuses without
`enumeration_complete`, and refuses to delete more than 50% of a source without
`--force`, because a source that enumerates to zero (bad mount, unreadable path,
`sources.yaml` typo) is indistinguishable from one that genuinely lost its
files. Do not relax either guard.

### The vault

Three gates in [app/vault/service.py](app/vault/service.py): unlocked → verified
identity, from a chat → per-request approval bound to `(subject, chat_id,
query_hash)`, single-use. CLI skips only gate 3. **Claude Code gets no
exemption** — it is a model.

**A verified MCP call with no chat id is refused** (`CHAT_REQUIRED`, ADR-038):
Open WebUI 0.14's `/api/v1/mcp/{server_id}` sends a valid identity and no chat.
It relies on the header being absent, not trusted. Do not add custom headers
to Open WebUI's `rag_vault` connection without rereading the ADR.

**The parent trusts nothing in a parse-worker record** (ADR-037): `_check_vault_record`
requires `rel_uri` to be a file it sent (relative, no `..`), `doc_id ==
doc_id_for(source.id, rel_uri)` and every vector `embed_dim * 4` bytes;
tombstones are honoured in the parent; each record is written in a `SAVEPOINT`.
`reread_receipts` keeps decrypted originals inside its 0700 directory and does
not rename them (the child derives `doc_id` from the path). Vault `limit`s and
context windows are bounded in `service.py` before `_gate` (20 / 500 / 5).

**Vault extraction must never run in a process holding the key.**
`app/pipeline/parse_worker.py` parses, redacts, chunks and embeds with no key;
`sync.py` holds the key and writes. Do not import `sync` from `parse_worker`
(it pulls in `keyagent`), do not switch the transport to `multiprocessing`
(fork inherits the key) or to `pickle` (the child is the untrusted half). The
shared chunking helper lives at `extract.base.chunks_for` for exactly this
reason. `make ingest` prompts for the passphrase; it is never read from a
flag, a file or the environment.

An address-space split is not a boundary on its own: the child is the same uid
in the same container, and same uid reads `/proc/<ppid>/mem` (verified on the
real image under Docker's default seccomp, ADR-036). So:

- **`KeyAgent.unlock` makes the process non-dumpable before deriving**
  (`deny_same_uid_inspection`), and fails closed on Linux if it cannot.
- **The child's environment is an allowlist** (`sync._parse_worker_env`):
  non-secret `Settings` fields plus system variables. The worker has
  `env_file: .env`, so a full copy hands the parser the Qdrant main key.
- **`ingest._run` runs open-tier sources first and unlocks after them.**
  Open-tier extractors (Pillow for transcription) run in-process; with the
  key already resident, a parser exploit there runs inside the key holder.
- **`/app` is root-owned in the worker image**, so the child cannot rewrite
  modules the parent imports later. `make test` passes `-p no:cacheprovider`.

**`enumerate_files` never enters the stack's own data directories or follows
a symlink.** `dev-notes` mounts all of `~/Dev`, which contains `RAG/data`:
walking it embedded vault-inbox markdown and restored backups as open-tier.
The data paths are pruned by `(st_dev, st_ino)`, because `/data` and
`/docs/RAG/data` are one directory under two names. A symlink's name passes
the include and dotfile rules whatever it points at (`notes.md ->
../RAG/.env` in a cloned repo), so links are skipped outright.

`fetch_context` runs the same three gates as `search`, and an approval for one
does not release the other. Otherwise a whole document could be walked out one
neighbour at a time on the strength of a single approved search. There is
deliberately **no MCP tool for lifecycle**: retraction decides what the system
believes, which is a human's call at a terminal.

The key lives only in the vault server's memory with a TTL. `make unlock` reaches
that specific process over a **Unix socket** ([app/vault/control.py](app/vault/control.py)),
not HTTP — an unlock endpoint here would be reachable from every container on
`llm-net`, including Open WebUI, handing a model a way to try passphrases. A
one-shot container cannot unlock the vault: it would derive a key into its own
memory and exit.

**Nothing joins `vault-net` except `mcp-vault` and `open-webui`** — no new
service, sidecar or `network_mode: container:` here or in `~/Dev/LLM`. Open
WebUI sends the identity assertion to every tool server, so `mcp-server` holds
a valid one every turn, and the vault accepts any bearer until `exp` (no
audience or one-time check). Being unable to reach `mcp-vault` is what stops
it. Verify with `~/Dev/LLM/scripts/check-vault-net.sh`.

Identity comes from Open WebUI's **signed HS256 assertion**, not the plaintext
`X-OpenWebUI-User-*` headers, which anything reaching the port could set. There
is no model identifier in any forwarded header, so keeping vault tools off
frontier presets is configuration, and the approval prompt is the backstop.

**`vaultctl` runs in a fresh interpreter** (`docker exec`), whose key agent is
empty. Anything that reads or writes the vault must therefore be an action on
`control.sock`, executed in the server (`control._cli_actions`). A command that
calls `service`/`AGENT` directly in `vaultctl` can only ever report "sealed";
list, query, ledger and lifecycle shipped that way and never worked.

**The socket's location is the boundary, not its permissions.** `mcp-vault` and
the worker both run as uid 1000 (the vault needs its files readable by the
worker), so `control.sock` lives on a tmpfs private to the vault container
(`settings.vault_control_socket`, `/run/vault`) — never on `./data/vault`, which
the worker mounts. Put it back on the shared directory and the parse worker can
read an unlocked vault.

### Receipts and the ledger

Images and PDFs filed under `receipts` (`app/receipts.py` `RECEIPT_DOMAINS`)
are routed **by domain, not suffix** in `parse_worker` to
`extract/receipt.py`, which asks the vision model (`settings.vision_model`,
`qwen4` on llama-server's router, ADR-039) for a JSON reading: an e-receipt's text
layer when it has one, since that is far cheaper than an image; otherwise
images scaled to 1536 px. A markdown note under `receipts` is still text.

- **The prompt depends on the input** (`receipts.prompt_for`). Text-layer rules
  (wrapped descriptions, subtotal/tax are not items) fixed a real PDF and, sent
  with a photo of the same receipt, stripped every amount from it. Test a prompt
  change on both, then apply it to filed receipts with `rag receipts-reread`.
  `rag receipts-compare [MODEL=]` shows a prompt or model change against the
  ledger first, writing nothing.
- **Every schema field is required** (nullable but `line_items`). Optional,
  Qwen4 left out a receipt's tax and failed the sum check on correct lines;
  the same change broke Qwen3-VL. A schema change is tested per model.
- **A USD receipt's `4/12/2026` is not ambiguous**; only other currencies get
  the month/day note. Flagging it put four US receipts in ten up for review.
- **`query_ledger`'s merchant filter is a case-insensitive contains**, LIKE
  wildcards escaped. The model cannot know the printed name: "Batteries Plus"
  matched nothing exactly against "Batteries Plus Bulbs #583".
- **A model never sees cents** (ADR-040): `receipts.ledger_for_model` sends
  `total` and `amount` as text. Given `30684`, Qwen4 wrote $306.82. `category`
  is folded to its stored spelling **before** `_gate`, so an unknown one is
  refused without costing an approval. `rag ledger` still prints cents.
  Reword a tool description only with a rerun of the chat eval: listing the
  categories made Coder-Next filter by `other` unasked and halve a total.

- **llama-server needs `LLAMA_API_KEY`** (ADR-043), the same value as in
  `~/Dev/LLM/.env`. It is the one secret the parse worker is given: do not add
  it to `_CHILD_SECRET_SETTINGS`, or every reading fails with a 401.
- **The model copies strings; Python does arithmetic.** Amounts and dates come
  back as printed; `receipts.parse_amount` (Decimal to integer cents) and
  `parse_date` read them. Never ask the model for a number.
- **The parent validates** (`sync._write_ledger` → `receipts.validate`) on the
  raw reading, and never trusts a verdict from the parse worker. Anything
  doubtful — lines that do not sum, no total (recorded as 0), no date (the
  file's date is used), an ambiguous `03/04/25` — sets `needs_review` with notes.
- **Duplicates are flagged, never merged:** same date, same cents,
  same-looking merchant (`same_merchant` compares first words).
- Ledger rows follow their document: `replace_ledger` on every re-index;
  `retract` and `delete_document` delete them. A surviving row would keep
  counting in totals.
- **Unchanged receipts are skipped by FILE hash before the model is called**
  (a reading costs minutes of CPU); other documents compare extracted text.
- Review is CLI only (`rag ledger-review`, `rag ledger-resolve`), for the same
  reason lifecycle is.

### Approved clients of the open tier

`mcp-server` answers only clients named in `MCP_CLIENT_TOKENS`
(`name:token,...`, ADR-033), checked by [app/mcp_auth.py](app/mcp_auth.py)
before the MCP app sees anything.

- **Fails closed.** Unset refuses everyone; a malformed entry raises at
  startup. Do not make either skip and carry on.
- **`make doctor` asks `mcp-server` for its clients** (`python -m
  app.mcp_auth`). The worker has no client tokens, so a check there always
  reads "unset". Do not hand them to the worker to fix a doctor row.
- **Pure ASGI**, not `BaseHTTPMiddleware`, which buffers and breaks SSE.
- `main()` runs uvicorn on `build_app()` itself, so `mcp.run()` would bypass
  the gate. Do not switch back.
- A token approves a client, not a model. Which Open WebUI presets may search
  is still tool scoping there.
- Changing the variable needs `docker compose up -d mcp-server`; a restart
  does not re-read `.env`.
- **The worker never holds the main key** (ADR-037). `ingestion-worker` has no
  `env_file` and `QDRANT_API_KEY: ${QDRANT_WORKER_TOKEN:-}`, a token for this
  install's collection pair from `make worker-token`. **`:-`, not `:?`**:
  compose interpolates every service before filtering by profile, so a
  required variable there made `make worker-token` itself fail until the token
  existed. `get_client` raises `QdrantKeyMissing` instead. The main key is in
  `qdrant-admin` (profile `admin`, no document mounts) only. poppler subprocesses
  get `tool_env()`: PATH and locale.
- **Qdrant keys are required** (`${VAR:?}`): unkeyed, anything on `llm-net`
  reads the index around the gate. Readers get the read-only key, so
  `mcp-server` calls `check_collection()`, never `init_collection()`.
- **No `env_file: .env` on `mcp-server` or `rag-admin`**: list the variables.
  The vault's settings live in `.env.vault`, read by `mcp-vault` alone.
  `tests/test_compose.py` enforces all of this from `docker-compose.yml`.

### Tenants of a shared Qdrant

ADR-035: [app/tenants.py](app/tenants.py), `rag tenant-*`. Qdrant runs with
`JWT_RBAC`; each tenant's token names only `<name>` and `<name>__meta`, and
Qdrant refuses the rest. The boundary is Qdrant's check, not ours.

- **The worker is a tenant of its own install** (ADR-037): `issue_worker_token`,
  registry row `__worker__`. Re-issuing rotates. Admin commands (`tenant-*`,
  `worker-token`, `init-collection`, `reset-collection`) run through the
  Makefile's `$(ADMIN)`, never `$(WORKER)`; `TenantScopeError` names them.
- **Only the main key mints.** Tokens signed with the read-only key are
  rejected (verified), so readers holding it cannot mint. Admin commands
  refuse to run under a token.
- **Every token has `exp`**; Qdrant honours one without it indefinitely.
- **Revocation is the `rag_tenants` row** (`value_exists`), with a
  nanosecond generation, so a recreated row never revives an old token. The
  registry is deliberately not backed up: a restore would undo revocations.
- **A tenant cannot create, drop or recover a collection.** `rebuild-index`
  clears instead (fingerprint checked first); `backup-restore` clears and
  marks for re-embed (`state.mark_for_reembed`, tombstones untouched).
  `qdrant_store.is_tenant()` reads the token's claims, **unverified**, to
  pick the path, never to grant anything.
- **Snapshots are downloaded through the API** (`download_snapshot`,
  checksum-checked), not copied from `data/qdrant-snapshots`: a tenant is on
  another machine.
- `create_collection` writes the fingerprint; `init_collection` adds one to
  an empty unfingerprinted collection, and only warns on a full one.

### The admin dashboard

`rag-admin` (ADR-031): [app/admin_server.py](app/admin_server.py) serves
[app/report.py](app/report.py)'s data, rendered by
[app/report_html.py](app/report_html.py), at `127.0.0.1:8090`.

- **Read-only.** State mounted `:ro`, Qdrant's read-only key. Lifecycle,
  uploads and quarantine decisions stay CLI-only. A write path needs its own ADR.
- **Open tier only, filtered in `report.py`**, not trusted to the data:
  `rag.db` records vault inbox sources (`inbox:receipts`) and run notes carry
  their errors. Run notes are never shown. New views must filter the same
  way; `test_no_view_shows_vault_data` seeds vault rows to catch it.
- **Not an Open WebUI Function.** Those run in the container holding the JWT
  signing secret, on `vault-net`; `~/Dev/LLM` keeps `ENABLE_FUNCTIONS=false`.
  Do not "integrate" the dashboard by turning them on.
- **`REPORT_TOKEN`, not the identity assertion.** Under 32 characters means
  404 everywhere. The container gets only the variables it reads, not
  `env_file: .env`, so it never sees the vault JWT secret.
- **No inline script** (CSP `script-src 'self'`): page JS goes in
  `report_html.CHART_JS`, served from `/admin/static/`.

### Backups

`rag backup` (ADR-032): [app/backup.py](app/backup.py) takes a bundle in the
worker; [scripts/rag-backup](scripts/rag-backup) runs restic on the host.

- **A bundle is an allowlist**, never "all of `data/`": `rag.db`, the vault
  files, Qdrant snapshots, `manifest.json`. No `.env`, no key. Restore copies
  manifest entries only.
- **`vault.salt` is in every bundle**, and a vault without one is refused:
  without it the passphrase cannot rebuild the key.
- **The vault is copied without its key**, so not via the backup API:
  `copy_stable` copies only while no `-journal` exists and size and mtime hold
  still, because `mcp-vault` writes audit rows at any time. It refuses WAL.
- **Nothing leaves unencrypted.** restic only; no rsync path. The restic
  password lives in `~/.config/rag-backup/`, never in `.env` (the worker gets
  all of `.env`).
- **Destinations are assumed hostile** (the NAS gets no updates). The rollback
  state (`~/.local/state/rag-backup/<repo>.last`) lives on this machine so the
  destination cannot edit it. `forget` must `--group-by tags`: the bundle's
  path changes daily, and grouping by path would never forget anything.
- **Probe before touching a hard NFS mount.** A hung one blocks in D state
  where `timeout` cannot reach.
- **Restore moves, never deletes** (`data/pre-restore-<stamp>/`), and fills an
  inbox only if it is empty.

### Makefile values are literals

User values (`URI`, `FILE`, `Q`, `MERCHANT`, ...) are frozen after `-include .env`
by `override VAR := $(value VAR)` (`USER_VARS`) and used in recipes **only as
`"$$VAR"`**. Never write `"$(VAR)"`: a backtick or quote in a file name or a
receipt's merchant runs as shell, and `$(shell ...)` runs in make itself --
the global `export` re-expands recursive variables, so quoting alone is not
enough. `$(if $(VAR),--flag "$$VAR")` is fine: the condition's value is
dropped. A new user variable goes in `USER_VARS`; `tests/test_makefile_injection.py`
enforces both halves.

### Rebuilding the index

`rebuild-index` blanks hashes with `mark_for_reembed`; it never deletes
`documents` rows, which are the only home of tombstones and lifecycle flags.

### Updates wait one week after release

Pin the newest release that is at least 7 days old: images (Qdrant, base
images) and Python packages in `requirements.*.txt` and `pyproject.toml`. Go
sooner only for a fix to a **published high or critical** advisory; "security
fixes, update promptly" in release notes is not one. Same rule as `~/Dev/LLM`
(its ADR-009).

## Gotchas that have already bitten

| Thing | Why |
|---|---|
| `mcp` major version | 1.x `FastMCP` became 2.x `MCPServer`. Pinned `<3`. |
| `qdrant-client` floor | `client.search()` was **removed** in 1.12+. Use `query_points`, read `.points`. Pinned `>=1.12,<2`. |
| Qdrant image | `dhi.io/qdrant` (ADR-034): no shell, so **no healthcheck** and no `docker exec qdrant` debugging. Dependents use `service_started`; `mcp-server` waits for it (`check_collection(wait_seconds=60)`). Do not add a shell back for a healthcheck. Pulling needs `docker login dhi.io`. |
| Qdrant image digest | Snapshot restore needs a matching minor version, so `:latest` breaks migration. Pinned by digest with a rollback comment (the official image, same version, verified against the same storage and snapshots). |
| Snapshot size in a tmpfs | A snapshot of storage on tmpfs came out 20x larger (665 MB vs 31.6 MB): the segments lose their sparseness. Measure snapshot sizes on the real disk, never in `/tmp`. |
| Glob matching | `fnmatch("a.md", "**/*")` is **False** — `**/` needs a literal slash. `_matches` handles the prefix; an empty `include` means everything. |
| Bind-mounted files | Docker creates a *directory* when a bind-mounted file is missing. Mount directories: `data/state/` and `data/vault/` are separate so `mcp-server` gets state read-only and no vault mount at all. |
| Vault ingestion vs file ownership | `mcp-vault` stayed root after the others moved to 1000, and its `0600` files shut the worker out: every vault ingest failed with `Permission denied: vault.salt`. Everything is 1000 now; the socket moved to a private tmpfs so the shared uid does not hand it to the worker. |
| RAG chat model | `qwen4`, in Open WebUI's Qwen4-Local-RAG preset (ADR-042). Coder-Next answered 8 of 27 document questions without searching, despite a system prompt telling it to; `qwen3-vl` chose tools worse and slowed as a chat grew. Judge a replacement with `~/Dev/LLM/docs/rag-chat-eval.md`, never by how the reply reads. New Open WebUI presets default every built-in tool ON — ~9k tokens of definitions per prompt. |
| Vault inbox sweep | A vault inbox file is **consumed** into a blob when filed, so the next run finds the folder empty. The sweep treated that as disappearance and deleted every receipt and its blob. Vault `INBOX` sources are never swept; their documents leave only by retraction. |
| `FORCE=1` does not re-embed | It only overrides the sweep's deletion floor. A document re-embeds when its **extracted text** changes, so a chunking-only change reaches the index through `rag reindex`, which blanks the stored hashes (never deletes rows: that dropped the retracted tombstone and every lifecycle flag). |
| Fingerprint guard | Dimension alone cannot detect a model swap — bge-base, nomic-v1.5, gte-base and arctic-m are all 768-dim. |
| llama-server router and disconnects | A client that times out or is killed does **not** stop generation: an abandoned looping request ran on toward its 32k context until `POST /models/unload {"model": "<id>"}`. `vlm` sends `max_tokens` on every request for this reason; never drop it. |
| `rag.db` journal mode | **Not WAL.** A WAL file opens read-only only if its `-wal`/`-shm` exist or can be created; the worker deletes them on exit and the readers' `:ro` mount can't recreate them, so every MCP state read failed. `_connect` sets `DELETE` on each write open, which also converts an old file. |

## Storage layout

Everything under `data/` as bind mounts, so the stack is one rsync-able tree
(named volumes are root-owned and need sudo even to inspect):

```
data/inbox/<domain>/   the drop folder; directory name IS the domain
data/quarantine/       inbox files held back by the sensitivity scan
data/state/rag.db      SQLite (rollback journal): runs, sources, documents, quarantine
data/vault/vault.db    SQLCipher: rows, chunk text, vectors, ledger, audit
data/vault/blobs/      AES-256-GCM originals
data/qdrant/           open-tier index (derived; rebuildable)
data/backups/rag-*/    local backup bundles (ADR-032); restic sends them off the machine
```

Qdrant is a **derived index, not the source of truth** — deterministic point IDs
mean `make rebuild-index` reconstructs it exactly. Snapshots are an optimisation
over that.

## Phase 2 (in progress)

Built: receipts into the ledger (2a, 2e; see *Receipts and the ledger*) and
PDF page transcription (2b; see *PDF pages read by the vision model*). Not yet
built: git/web sources with Crawl4AI (**ingest image only** — Playwright is
1-2 GB); tesseract for bulk scanned OCR, which keeps the narrower job of
plain-text OCR where structure is not the content and a minute a page is too
dear. `sources.yaml` rejects `git`/`web` types until then rather than failing
obscurely. Whitespace-aligned tables are still not detected automatically;
`rag transcribe` is the manual route.
