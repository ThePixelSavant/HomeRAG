# Architecture

A two-tier personal knowledge base. Open-tier documents are embedded into
Qdrant in plaintext; sensitive ones live in an encrypted, sealed-by-default
SQLCipher vault. A local LLM reaches both through MCP. Ingestion is driven from
the Makefile.

## The shape of it

```
                    ┌──────────────────────────────────────────┐
   you ──▶ Open WebUI (~/Dev/LLM) ──▶ local LLM                │
                    │                    │                      │
                    │                    ├─▶ mcp-server  :8000 ─┼─▶ Qdrant
                    │                    │   search_docs        │   (plaintext)
                    │                    │   fetch_context      │
                    │                    │   list_sources       │
                    │                    │   get_index_status   │
                    │                    │                      │
                    │                    └─▶ mcp-vault   :8001 ─┼─▶ vault.db
                    └──────────────────────┐ search_vault       │   (SQLCipher)
                                           │ fetch_context      │   + blobs/
   you ──▶ make ingest ──▶ ingestion-worker│ query_ledger       │
                              │            │ vault_status       │
                              │            └────────────────────┘
                              ├─▶ Qdrant (write)                  ▲
                              ├─▶ data/state/rag.db (write)       │
                              └─▶ vault.db (write, needs unlock) ─┘

   make unlock ──▶ unix socket ──▶ mcp-vault (the process holding the key)

   you (browser) ──▶ rag-admin :8090 ──▶ rag.db (read-only) + Qdrant (read-only key)
                     read-only dashboard, open tier only (ADR-031)

   rag-backup.timer ──▶ worker: bundle ──▶ data/backups/rag-<stamp>/ (vault as ciphertext)
                    └─▶ host: restic ──▶ NAS share, USB drive (encrypted; assumed hostile)
                        ADR-032
```

Four containers plus a one-shot worker, on two external networks owned by
`~/Dev/LLM`; this stack joins them rather than creating them.

- `llm-net` — `qdrant`, `mcp-server` and `rag-admin`, alongside `open-webui`
  and `llama-server`.
- `vault-net` — `mcp-vault` and `open-webui`, and nothing else. `mcp-server`
  parses untrusted documents and is deliberately not in the broadcast domain
  the identity assertion travels through. See
  [security-model.md](security-model.md#network-segmentation).

## Control plane and query plane

They are deliberately separate.

- **Control plane**: the Makefile → `ingestion-worker`. Ingest, reindex, flag,
  retract, rebuild. Runs as a one-shot container, writes to everything.
- **Query plane**: Open WebUI → the local model → MCP. Reads only.

`make query` bypasses MCP and talks to Qdrant directly, so it works with the
servers down. That is a debugging path, not the intended interface.

A model has no route into the control plane. There is no MCP tool that ingests,
deletes, retracts or unlocks.

## Module map

| Module | Role |
|---|---|
| [app/domains.py](../app/domains.py) | The domain→tier map. Also the frozen `POINT_NAMESPACE` and `SCHEMA_VERSION`. |
| [app/documents.py](../app/documents.py) | Lifecycle states, citation formatting, and the trimmed result row the MCP servers send a model (`for_model`). Dependency-free — both tiers need it and neither may import the other. |
| [app/receipts.py](../app/receipts.py) | What the vision model is asked for, and how its reading becomes a validated ledger row: amounts to integer cents, dates, arithmetic checks, duplicate matching. Dependency-free, so both halves of vault ingestion import it. |
| [app/config.py](../app/config.py) | Settings from the environment. |
| [app/sources.py](../app/sources.py) | The source manifest plus implicit inbox sources. |
| [app/pipeline/embedder.py](../app/pipeline/embedder.py) | **The only module that imports fastembed.** |
| [app/pipeline/chunker.py](../app/pipeline/chunker.py) | Token-accurate chunking, table headers, char offsets. |
| [app/pipeline/extract/](../app/pipeline/extract/) | Per-type extractors: text/markdown, PDF, Claude Code transcripts, and receipts (`receipt.py`, dispatched by domain). |
| [app/pipeline/vlm.py](../app/pipeline/vlm.py) | The client for llama-server's vision model, JSON-schema constrained. Runs in the keyless parse worker. |
| [app/pipeline/classify.py](../app/pipeline/classify.py) | Sensitivity scan (open tier) and redaction (vault tier). |
| [app/pipeline/sync.py](../app/pipeline/sync.py) | Orchestration, tier routing, the sweep. |
| [app/pipeline/qdrant_store.py](../app/pipeline/qdrant_store.py) | Open tier only. |
| [app/pipeline/state.py](../app/pipeline/state.py) | Operational state: runs, sources, documents, quarantine. |
| [app/vault/](../app/vault/) | Crypto, key agent, identity, grants, audit, store, service, control socket. |
| [app/ingest.py](../app/ingest.py) | Control-plane CLI. |
| [app/vaultctl.py](../app/vaultctl.py) | Vault CLI. Separate so the vault image needs no qdrant-client; every read and write runs in the vault server over `control.sock` ([ADR-027](decisions.md#adr-027-the-vault-cli-runs-inside-the-vault-server)). |
| [app/main.py](../app/main.py) | Open-tier MCP server. |
| [app/vault_server.py](../app/vault_server.py) | Vault MCP server. |

### Why `app/ingest.py` and `app/vaultctl.py` are separate

`ingest.py` imports `qdrant_store` at module level. The vault image
deliberately does not install `qdrant-client`, keeping the open tier's
dependencies out of the container that holds the key. So vault commands get
their own entry point that imports nothing from the open tier, and the
isolation is enforced by the dependency set rather than by convention.

### Why `embedder.py` is the only fastembed importer

Ingest-time and query-time vectors must be produced identically or retrieval
degrades silently — no error, just worse answers. Two verified fastembed
behaviours are encoded there and are easy to get wrong:

- Dense `query_embed`/`passage_embed` **do not apply prefixes**. In
  `text_embedding_base.py` both delegate to `embed`; only `JinaEmbeddingV3`
  overrides them. So prefixing is ours. `bge-*-v1.5` needs none, but the table
  stays so a model swap is one line.
- Sparse BM25 `query_embed` **is** genuinely different from `embed` — weights
  of 1.0 versus term frequency. Queries must use it.

Neither mistake raises.

## How a document becomes searchable

```
  file on disk
       │
       ▼
  enumerate_files()          glob include/exclude, report completeness
       │
       ▼
  tombstone check            retracted? skip here, before any parsing
       │
       ▼
  extract.extract()          → RawDoc(text | blocks, strategy, extra)
       │
       ▼
  classify.scan()            open tier only; a hit means QUARANTINE, not index
       │
       ▼
  tier_of(domain)            raises on unknown; never defaults
       │
       ├──── open ────▶ chunk → embed → Qdrant upsert → delete_doc_tail
       │
       └──── vault ───▶ redact → chunk → embed → SQLCipher → blob the original
```

The tombstone check sits above `extract` on purpose: a retracted document costs
no parsing, and more importantly there is then no code path from it to the
embedder at all.

### Extraction strategies

`RawDoc.strategy` picks the chunker:

| Strategy | Source | Chunker | Locator produced |
|---|---|---|---|
| `MARKDOWN` | `.md` | `chunk_markdown` — heading breadcrumb prepended and charged to the budget | `{"lines": [40, 58]}` |
| `TEXT` | `.txt`, anything plain | `chunk_text` | `{"lines": [...]}` |
| `BLOCKS` | PDF pages, transcript turns | `chunk_blocks` — packs atomic units, never splits one unless it must | `{"page": 12, "pages": [12, 13]}` |

### PDF extraction: stored order, re-spaced

Every page is `pdftotext -raw`, which emits text in the order the PDF stores
it. Publishing tools store a text frame's content in the frame's own order, so
columns come out whole, numbered steps stay in sequence and most table rows
stay on one line. The two geometry-based modes both fail on real manuals:
`-layout` interleaves the columns of any multi-column page, and default reading
order scrambles dense ones.

`-raw` takes word gaps from the stored glyphs rather than their positions, so
letter-spaced text comes out glued (`INJURYORDEATH.THISPUMP`). Reading order
holds the same characters with the spaces restored from geometry, so each page
is extracted both ways and `_respace` splits a glued raw token back into
reading-order words. A token reading order also produced is never touched.

Each page is then cut at its section headings, found by font size from
`pdftohtml -xml`: a heading is any line set at least 2pt above body text, at a
size used at least three times, with words in it. Each section becomes a block
carrying its heading path, and `chunk_blocks` starts a new chunk at each one, so
a chunk is about one thing and says which, with a `title > heading path`
breadcrumb. See [decisions.md](decisions.md#adr-025-pdf-chunks-follow-section-headings).

This replaced a whitespace classifier that chose `-layout` or reading order per
page. See [decisions.md](decisions.md#adr-024-pdf-pages-use--raw-re-spaced-from-reading-order).

## Receipts: from a photo to a ledger row

```
data/inbox/receipts/coffee.jpg
  └─ parse_worker (no key)        by DOMAIN: receipts + image/PDF → extract/receipt.py
       ├─ file hash unchanged?    → skipped before the model is asked
       ├─ PDF text layer?         → sent as text      (cheap)
       │  else                    → pdftoppm / Pillow → ≤1536 px JPEG
       ├─ vlm.read_json           → llama-server "qwen4", JSON-schema constrained
       └─ record: rendered text + chunks + vectors + the RAW reading
  └─ sync (holds the key)
       ├─ chunks → vault.db       (search_vault finds the rendered text)
       ├─ receipts.validate(raw)  → cents, dates, arithmetic, notes
       ├─ ledger_matches          → possible duplicate? flag, never merge
       ├─ replace_ledger          (a re-index replaces, never doubles)
       └─ blobs.consume           → encrypted original; plaintext deleted
```

`rag receipts-reread` runs the same path again for receipts already filed:
the originals are decrypted into `/dev/shm`, read by the keyless parse worker,
and their chunks and ledger rows replaced by doc_id. It exists because the
reading improves — a better prompt, a better model — after the inbox copies are
gone.

The instructions depend on the input (`receipts.prompt_for`): a text layer gets
rules about wrapped descriptions and non-item lines; an image gets only the
charged-amount rule. The text rules fixed a PDF's reading and, given to a photo
of the same receipt, stripped every amount from it.

A vault inbox is never swept: consumed files leave the drop folder empty on
purpose. Its documents leave only by retraction, which also deletes their
ledger rows. See [ADR-026](decisions.md#adr-026-receipts-are-read-by-a-vision-model-and-validated-in-python).

## Deletion: two mechanisms, both required

Qdrant has no cascade and no foreign keys, so a document's stale chunks have to
be removed explicitly. Two different failures need two different mechanisms.

- **Shrink** (10 chunks → 6). `delete_doc_tail` runs unconditionally after
  every upsert, removing chunks at index ≥ the new count. A no-op when nothing
  shrank, and it repairs a prior partial failure.
- **Disappearance** (the file is gone). Every run stamps `last_seen_run` on
  everything it touched; unchanged documents get it refreshed without
  re-embedding. `sweep_source` then deletes what the run did not touch.

`sweep_source` is **the most dangerous function in the repo**. It refuses
without `enumeration_complete`, and refuses to delete more than 50% of a source
without `--force`, because a source that enumerates to zero — a bad mount, an
unreadable path, a typo in `sources.yaml` — is indistinguishable from one that
genuinely lost its files. Do not relax either guard.

Tombstoned documents are excluded from the disappearance sweep. They never get
the run marker (they are skipped before extraction), so collecting them would
delete the row that keeps them out.

## Storage layout

Everything under `data/` as bind mounts, so the stack is one rsync-able tree.
Named volumes are root-owned and need sudo even to inspect, which makes moving
the stack to new hardware unnecessarily painful.

```
data/inbox/<domain>/   the drop folder; directory name IS the domain
data/quarantine/       inbox files held back by the sensitivity scan
data/state/rag.db      SQLite (rollback journal): runs, sources, documents, quarantine
data/vault/vault.db    SQLCipher: rows, chunk text, vectors, ledger, audit
data/vault/blobs/      AES-256-GCM originals
data/qdrant/           open-tier index (derived; rebuildable)
data/qdrant-snapshots/ snapshots -- outside data/qdrant so a restore into an
                       empty storage dir does not have to step around them
```

Everything above is owned by the **host user**, not root, because the
containers that write it run unprivileged. See
[Who each container runs as](#who-each-container-runs-as).

Qdrant is a **derived index, not the source of truth**. Point IDs are
`uuid5(POINT_NAMESPACE, "source_id|doc_id|chunk_index")` — deterministic and
positional — so `make rebuild-index` reconstructs it exactly. Snapshots are an
optimisation over that, not the recovery plan.

Snapshots used to write into the container's own layer, where a `compose up`
that recreated the container discarded them silently — awkward for the one
feature whose purpose is surviving a move to other hardware. They are now bind
mounted like everything else.

Point IDs are deliberately **not** a hash of chunk content: that makes a
document's stale chunks unenumerable, and collides whenever two documents share
a boilerplate paragraph.

## Container boundaries

| Container / process | Qdrant | state.db | vault.db | Key in memory |
|---|---|---|---|---|
| `ingestion-worker` (parent) | read-write | read-write | read-write | **yes**, from a passphrase typed at the terminal |
| ↳ `parse_worker` child | no | no | **never opened** | **no** — and it imports nothing that could hold one |
| `mcp-server` | read | **read-only mount** | **not mounted** | no |
| `mcp-vault` | not installed | read-only mount | read-write | **yes** |
| `rag-admin` | read (read-only key) | **read-only mount** | **not mounted** | no |
| `ingestion-worker backup` | snapshots | online-backup copy | **copied as ciphertext** | **no** |
| `scripts/rag-backup` (host) | no | no | no (encrypted bundle only) | no; holds the restic password |
| `ingestion-worker tenant-*` (admin) | main key: creates tenants' collections, signs their tokens | no | no | no |
| A tenant's own stack | its own pair only, by token (ADR-035) | its own | its own | its own |

The worker's parent holds a key because it writes the encrypted store, so
extraction was moved out of it: every parser reads attacker-influenced bytes,
and a key that decrypts every document ever stored has no business sharing a
process with them. See
[ADR-019](decisions.md#adr-019-vault-extraction-runs-in-a-process-that-holds-no-key).

`mcp-server` has no vault mount at all — a compromise there cannot reach
`vault.db` regardless of what the process does. The read-only mount on
`data/state` is why reader-side helpers must degrade rather than migrate; see
[development.md](development.md#migrations).

### Who each container runs as

| Container | Runs as | Why |
|---|---|---|
| `ingestion-worker` | **1000:1000** | Opens untrusted input, and writes bind-mounted `./data` — as root it left host files nobody could edit without sudo |
| `mcp-server` | **1000:1000** | The HTTP surface the model talks to |
| `mcp-vault` | **1000:1000** | Holds the key. Migrated 2026-09-27, sealed and backed up first |
| `rag-admin` | **1000:1000** | Read-only dashboard; `cap_drop: [ALL]`, `no-new-privileges` |
| `qdrant` | **1000:1000** | Set in compose: the hardened image defaults to 65532, and the storage tree stays owned by the host user. Read-only root filesystem, no capabilities (ADR-034) |

`RAG_UID`/`RAG_GID` are build args and compose variables, defaulting to
`1000:1000`. They must match the owner of `./data` or every write fails. On a
host where you are not uid 1000, set them in `.env` and rebuild.

**`mcp-vault` was the last one on root, and that broke vault ingestion.** The
worker must read `vault.salt` and `vault.verifier` and write `vault.db` and
`blobs/`; root-owned `0600` files shut it out, so every vault-tier ingest failed
with a permission error from the day the others moved to 1000. The files were
re-owned with the vault sealed, backed up, and checksummed before and after.

**The control socket did not move with them.** It lives on a tmpfs inside the
vault container (`/run/vault/control.sock`, mode `0700` directory), not on the
`./data/vault` bind mount. The worker runs as the same uid and mounts that
directory, so a socket there would be reachable from the process that parses
untrusted files — and while the vault is unlocked, the socket reads the vault.
Every legitimate caller (`make unlock`, the vault CLI) runs in the vault
container via `docker exec`. From anywhere else `make status` and `make doctor`
report vault state as not readable from here, by design, and point at
`make vault-status`.

`data/state/` and `data/vault/` are separate directories precisely so these
mounts can differ. Mount directories, never files: Docker creates a *directory*
when a bind-mounted file is missing, and you get a confusing failure later.
