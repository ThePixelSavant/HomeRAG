# Decisions

Why the system is shaped the way it is. Each entry records what was chosen,
what was rejected, and what would have to change for the decision to be
revisited.

These are not style preferences. Most were made because the obvious
alternative fails in a way that is silent.

---

## ADR-001: FastEmbed over Ollama for embeddings

**Chosen:** FastEmbed (ONNX, in-process), `BAAI/bge-small-en-v1.5`, 384-dim,
plus `Qdrant/bm25` sparse.

**Rejected:** Ollama's embedding endpoint.

Embeddings run in the same process as the chunker, so there is no HTTP hop per
batch and no second service to keep alive during a long ingest. This box
already runs a resident `llama-server` that saturates it; adding a second model
server competing for the same cores makes ingestion slower, not faster.

`bge-small-en-v1.5` at 384 dimensions is a deliberate size choice — the index
is small enough to hold comfortably in RAM alongside the LLM, and quality at
this corpus size is not the bottleneck.

**Revisit if:** the corpus grows past a few hundred thousand chunks, or
measurement shows embedding quality limiting answers. A model swap is one line
in `_PREFIXES` plus `make rebuild-index`; the fingerprint guard enforces it.

---

## ADR-002: Sensitive data never reaches Qdrant

**Chosen:** Two physically separate stores. Sensitive documents get no Qdrant
point at all.

**Rejected:** One Qdrant collection with encrypted payloads for sensitive rows.

A vector cannot be encrypted and remain searchable. Embedding inversion attacks
reconstruct the large majority of short source texts from their embeddings, so
a receipt's vector leaks the receipt regardless of what the payload says.
Encrypting the payload while leaving the vector searchable protects the wrong
half.

This is the decision every other security mechanism rests on, and it is why
`tier_of()` raises rather than defaults: a typo that silently routed a document
to the open tier would write a plaintext vector, and a published vector cannot
be unpublished.

**Revisit if:** never, on current cryptography.

---

## ADR-003: Tier is decided by domain, never by content

**Chosen:** `DOMAIN_TIERS` in [app/domains.py](../app/domains.py) is the single
map. The directory a file is dropped into decides its tier.

**Rejected:** Classifying tier from document content.

A content classifier has a false-negative rate, and a false negative here
writes a plaintext vector of a bank statement. Declarative routing has a
failure mode too — misfiling — but it is a human error that is visible and
correctable *before* embedding, because the sensitivity scan runs as a backstop
and quarantines rather than indexes.

The scan is defence in depth, not the routing mechanism. Confusing the two
would be a mistake.

---

## ADR-004: SQLCipher, not MySQL

**Chosen:** SQLCipher (SQLite with AES-256 page-level encryption).

**Rejected:** MySQL, despite more operator familiarity with it.

1. **Encryption at rest.** SQLCipher encrypts every page with a key that exists
   only in memory. MySQL's equivalents either need enterprise features or a
   keyring on disk — and a key on disk next to the data it protects is not
   protecting it from the threat that matters here (someone reading the
   filesystem or a backup).
2. **Attack surface.** A file is not a listening service. MySQL means a second
   daemon on `llm-net` with its own auth to get right.
3. **Portability.** The whole point of the bind-mount layout is that the stack
   is one `rsync` away from new hardware. `vault.db` plus `blobs/` is a
   directory. A MySQL instance is a dump, a restore, and a version-compatibility
   question.
4. **Concurrency is not needed.** One writer (the ingestion worker) and a
   handful of readers, which is exactly what WAL is designed for.

**Revisit if:** the vault ever needs concurrent writers from multiple hosts.
It does not; it is a personal knowledge base.

---

## ADR-005: Unlock over a Unix socket only

**Chosen:** `make unlock` reaches `mcp-vault` over a Unix socket on the data
volume, and the passphrase is read only from a TTY.

**Rejected:** An HTTP unlock endpoint on the vault server.

An HTTP endpoint on `llm-net` is reachable from every container on that
network, including Open WebUI. That hands a model a way to try passphrases.

The TTY requirement is not ergonomics — **it is the mechanism that stops a
model unlocking the vault.** A model has no terminal. The passphrase is
therefore deliberately not accepted from a flag, a file or an environment
variable, and `cmd_unlock` refuses outright when stdin is not a TTY.

A one-shot container cannot unlock the vault either: it would derive a key into
its own memory and then exit. That is why vault commands run via
`docker exec` against the running server, which is the process holding the key.

---

## ADR-006: Three gates, and the CLI skips only one

**Chosen:** unlocked → verified identity → per-request approval. The CLI path
skips gate 3 only.

**Rejected:** Trusting a verified identity on its own.

Gate 2 proves *who* is asking. It cannot prove that the human whose identity is
attached actually wanted this particular query — a prompt-injected model runs
under exactly the same verified identity as a legitimate one.

Gate 3 binds an approval to `(subject, chat_id, query_hash)`,
single-use, and requires the word `yes` typed at a terminal after showing the
principal, tool and query. A reflexive y/n is no defence against the one thing
this gate exists to catch.

The CLI skips gate 3 because a human is already at the terminal. It does not
skip gate 1.

**Claude Code gets no exemption.** It is a model.

---

## ADR-007: Two deletion mechanisms, both with guards

**Chosen:** `delete_doc_tail` for shrinkage, `sweep_source` for disappearance,
with two independent guards on the latter.

Qdrant has no cascade, so a document that shrinks from 10 chunks to 6 leaves
chunks 6–9 in the index forever, and they keep surfacing in results. That is
the shrink case, handled unconditionally after every upsert so it also repairs
a prior partial failure.

Disappearance is different and much more dangerous: a source that enumerates to
zero — a bad mount, an unreadable path, a `sources.yaml` typo — is
*indistinguishable* from one that genuinely lost every file. So `sweep_source`
refuses without an explicit `enumeration_complete` assertion from the caller,
and refuses to delete more than 50% of a source without `--force`.

**Do not relax either guard.** The failure they prevent is the silent
destruction of an index that looks fine until someone searches for something
that used to be there.

---

## ADR-008: PDF pages are extracted twice

**Superseded by [ADR-024](#adr-024-pdf-pages-use--raw-re-spaced-from-reading-order).**

**Chosen:** Run `pdftotext` both with and without `-layout` on every page, and
keep whichever fits the page's shape.

**Rejected:** Picking one mode per document.

`-layout` keeps a table row or a numbered step on one line and interleaves
two-column pages, splicing a safety warning into the middle of unrelated body
text. Dropping it does the reverse. Measured on the real corpus, a single
manual contains both kinds of page — so any per-document choice is wrong for
part of every document.

The discriminator is the median width of the text left of the first 3+ space
gutter, measured from the first non-space character. Short means rows; long
means column prose.

The cost is one extra subprocess per page, milliseconds against an embedding
pass measured in seconds.

Pages that fall between the thresholds are **recorded, not guessed**. Reading
order is the safer default because manuals are mostly prose, but the page goes
into `flagged_pages` so the choice is visible and Phase 2 has a work queue.

---

## ADR-009: Whitespace tables are not detected

**Chosen:** Detect markdown pipe tables. Do not attempt whitespace-aligned
tables in PDF text.

**Rejected:** A whitespace-gutter heuristic for tables.

ADR-008's measurements show exactly why: a stable whitespace gutter cannot
distinguish a data table from two-column prose — both have one. A heuristic
here would reintroduce the failure mode ADR-008 exists to fix, in a place where
it is harder to notice.

The correct fix is the Phase 2 vision model transcribing the page to markdown,
at which point the existing pipe-table detector handles it with no new code.

---

## ADR-010: Supersession is never inferred

**Chosen:** Ingest names likely version pairs and stops. A human runs
`make supersede`.

**Rejected:** Auto-detecting versions from filenames or dates.

Periodic documents are not versions of each other. A March statement does not
retire February's, and auto-retiring it would take a live financial record out
of reach of every default query — in the one domain where that matters most.

Two guards on the warning itself:

- Anything carrying a date is excluded outright.
- Candidates must share a **directory**. Matching bare filenames flagged every
  `CLAUDE.md` and `README.md` in the source tree against every other — five
  false pairs on the first real run. A warning nobody reads is worse than no
  warning.

`review_after` is not an exception to this rule: a human sets the date.

---

## ADR-011: Parsing quality before retrieval tuning

**Chosen:** Phase 2's extraction work comes before Phase 3's cross-encoder
reranking.

**Rejected:** Reranking next, as originally sequenced.

Reranking reorders candidates. It cannot recover a chunk whose column headers
were discarded, or one whose two columns were interleaved into nonsense — those
chunks are wrong in the index, and a better ranking of wrong chunks is still
wrong.

This was the clearest lesson from reviewing a fintech RAG retrospective against
this stack, and measuring the corpus confirmed it: the problems found were all
extraction problems.

---

## ADR-012: `lifecycle` is separate from `status`

**Chosen:** A new `lifecycle` column alongside the existing `status`.

**Rejected:** Reusing `status` with extra values.

`documents.status` already means "could the pipeline read this file" —
`indexed`, `ocr_required`, `extract_failed`, `empty`, `quarantined`,
`queued_vault_sealed`. It is read by `count_by_status` and has its own index.

Adding `active` / `superseded` to it would make "is this document extractable"
and "is this document true" the same question, and they are not. A document can
be perfectly extractable and completely wrong.

---

## ADR-013: Retraction deletes, it does not filter

**Chosen:** Retracting a document deletes its points from Qdrant (or its chunks
and vectors from the vault) and leaves a tombstone row in the state database.

**Rejected:** Keeping the points and excluding them at query time.

"Never returned" then holds by **absence**. A filter-based guarantee is only as
strong as every query path remembering to apply it — and there are three
(`search`, `fetch_context`, and the vault's own search), with more coming in
Phase 2. One forgotten filter silently un-retracts the document.

The trade is that un-retracting needs a re-ingest. The file is still on disk, so
`make restore && make ingest` recovers it.

**The tombstone is the point.** Deleting the file is not a removal: a copy
elsewhere in the tree, or a restored backup, is re-indexed on the next run. The
row is what makes removal stick, which is why it is read *before* extraction and
excluded from the disappearance sweep.

---

## ADR-014: The stale banner is added at read time

**Chosen:** `_hit()` prepends `[STALE since …]` to the content it returns.

**Rejected:** Storing the banner in the payload.

Storing it changes the embedded text and therefore the content hash, which
turns flipping a lifecycle flag into a re-embed of the whole document. At read
time it costs one string concatenation, and marking a 300-page manual stale
stays a single `set_payload` call.

---

## ADR-015: A generic `locator`, not a page number

**Chosen:** `{"page": 12, "pages": [12, 13]}` / `{"lines": [40, 58]}` /
`{"anchor": "install"}` in one payload field.

**Rejected:** A `page` field.

Phase 2 adds git sources (line ranges) and web sources (anchors). A `page`
field would need a payload migration and a full re-embed to accommodate them.
The generic shape costs nothing now and saves a rebuild later.

A chunk can span pages, so `pages` keeps the range and the citation names the
**first** one. Citing only the last sends the reader past the answer — which is
what `chunk_blocks` did before, because `dict.update` kept only the last
block's page.

---

## ADR-016: Deterministic, positional point IDs

**Chosen:** `uuid5(POINT_NAMESPACE, "source_id|doc_id|chunk_index")`.

**Rejected:** Hashing chunk content.

Positional IDs mean re-ingestion overwrites rather than duplicating, and
`make rebuild-index` reconstructs the index exactly — which is what makes
Qdrant a derived index rather than a source of truth.

Content hashing breaks both: a document's stale chunks become unenumerable (you
cannot ask "what are chunks 6-9 of this document" if the ID depends on text you
no longer have), and two documents sharing a boilerplate paragraph collide onto
one point.

`POINT_NAMESPACE` is frozen. Changing it re-IDs every point and orphans
everything already stored.

---

## ADR-017: Bind mounts, not named volumes

**Chosen:** Everything under `data/` as bind mounts.

**Rejected:** Docker named volumes.

The stack has to move to new home-server hardware without ceremony. A bind
mount tree is one `rsync`. Named volumes are root-owned, need sudo even to
inspect, and turn migration into a per-volume export/import.

Qdrant is additionally pinned **by digest** rather than `:latest`, because
snapshot restore requires a matching minor version — `:latest` silently breaks
migration at exactly the moment you need it to work.

---

## ADR-018: The Makefile is the only control plane

**Chosen:** Ingest, flag, retract, unlock and rebuild are Makefile targets
only. No MCP tool performs any of them.

A model can read the open tier freely, and the vault through three gates. It
cannot write, delete, retract or unlock anything. Retraction in particular
decides what the system believes is true, which is a human's call at a
terminal.

`test_model_cannot_change_what_counts_as_true` asserts the vault server exposes
no lifecycle function, so this cannot regress by someone adding a convenient
tool.

---

## ADR-019: Vault extraction runs in a process that holds no key

**Chosen:** Split vault-tier ingestion in two. `app/pipeline/parse_worker.py`
extracts, redacts, chunks and embeds; `app/pipeline/sync.py` holds the key and
does the SQLCipher writes. They communicate with JSON over pipes.

**Rejected:** Extracting in the same process that holds the key, which is what
the code did.

Every parser in this pipeline reads attacker-influenced bytes -- a PDF, a
transcript, whatever lands in `data/inbox/receipts/` -- and those libraries are
the largest attack surface in the project. The key decrypts *every document
ever stored*, so an exploit in a parser that shares a process with it
escalates from "leak the document being parsed" to "leak the whole vault,
including at rest". Keeping the two apart makes the blast radius one document.

`subprocess` rather than `multiprocessing`: a `fork` inherits the parent's
address space, key included, which is the entire thing being avoided. `exec`
gives a clean interpreter.

JSON rather than `pickle`: the child is the half assumed to be compromised,
and unpickling its output would let it execute code in the process that holds
the key -- reintroducing the vulnerability through the mitigation.

`_chunks_for` moved to `extract.base.chunks_for` because both halves need it
and neither may import the other. A duplicated copy would eventually chunk
vault documents differently from open-tier ones, silently.

**Revisit if:** extraction moves out of Python, or the writes move into
`mcp-vault` (which would remove the need for the worker to hold a key at all).

---

## ADR-020: The ingestion worker prompts for the passphrase

**Chosen:** `make ingest` prompts at the terminal when a vault-tier source is
in the run. The worker derives the key itself.

**Rejected:** A `key` action on the control socket, which would hand the
derived key to any caller that can open it.

`AGENT` is a per-process singleton, and `make unlock` is
`docker exec … mcp-vault` -- it unlocks the vault *server*, in a different
container. The ingestion worker's agent is therefore always empty, which is
why vault-tier ingestion silently queued as sealed no matter what the server
reported. Something had to put a key in the worker.

Exporting it over the socket would have kept the `0 */4 * * *` cadence working
for vault sources, and the socket is not a bad place for a privileged
operation -- mode 0600, never a network endpoint, and `mcp-server` mounts only
`./data/state` so it cannot reach it. But it makes the socket key-equivalent:
anything that can open it can decrypt the vault, forever, without a human.

Prompting keeps the property the whole design rests on. The passphrase is
never accepted from a flag, a file or an environment variable, and a model has
no terminal. Nothing gains the ability to decrypt the vault that did not
already have it.

**The cost is real and is accepted:** vault-tier sources cannot be ingested by
a scheduled run. They queue, and the next interactive `make ingest` takes
them. Open-tier sources are unaffected and still run unattended. A run with no
TTY says so in the log and queues rather than hanging.

**Revisit if:** the writes move into `mcp-vault` (see ADR-019), which would let
a scheduled worker ship records to the process that already holds the key,
with no export and no prompt.

---

## ADR-021: Two clocks on a grant, not one

**Chosen:** An unapproved grant expires `VAULT_GRANT_TTL_SECONDS` (120s) after
creation. An approved one expires `VAULT_REDEEM_TTL_SECONDS` (300s) after the
*approval*.

**Rejected:** One window measured from creation, which is what shipped.

The two windows are doing different jobs and a single value cannot serve both.

Before approval, short is the point: a request a human has not examined --
possibly one a prompt-injected model made -- should not linger waiting for a
distracted rubber stamp.

After approval the constraint inverts. The owner has to read the confirmation
prompt, type `yes` in full, return to the chat, re-ask, and wait for the local
model to prefill and generate before the call goes out. At ~15 t/s that does
not fit in what remains of a 120s window that started before any of it.

This was found the first time the full path was exercised end to end: the
approval succeeded and the grant expired before the re-ask could redeem it,
leaving a `pending_approval` in the audit log with no `allowed` after it.

Restarting the clock does not mean never expiring -- an approved grant still
expires, and a test asserts it.

**Revisit if:** generation gets fast enough that the redeem window stops
mattering, or if approval moves into the chat itself rather than a terminal.

---

## ADR-022: The pending response echoes the call it covers

**Chosen:** `PENDING_APPROVAL` returns `retry_with` — the exact arguments the
grant is bound to, in the tool's own parameter names — and tells the caller to
re-send them unchanged.

**Rejected:** Loosening the binding to a fuzzy or semantic match so that a
reworded retry redeems anyway.

The grant hashes the arguments because a human approved *one* query and nothing
else. That is the prompt-injection defence, and it has to stay exact.

But the hash is opaque, so before this the caller had no way to know what it
had been approved for. Models compose their tool arguments fresh each turn and
reword freely, so a perfectly legitimate re-ask would arrive with a different
string, miss the grant, and mint a second `PENDING` — leaving the owner to
approve the same request repeatedly and wonder why nothing was being released.
Observed twice on the first end-to-end run.

Echoing the arguments fixes that without touching the binding. The hash, the
single use, the chat scope and the two clocks are all unchanged; the owner
still reads the real query before approving. The only thing removed is the
guessing.

Two normalisations go with it, both of which make redemption robust without
widening what a grant covers:

- **`canonical()` drops keys whose value is None**, so omitting an optional
  argument and passing it as `null` are one request. They mean the same thing
  to every one of these tools. `False` and `0` are kept — `include_stale:
  false` is a real choice.
- **`_gate` receives resolved arguments**, so `domains: null` and an explicit
  list of every vault domain hash alike. Both are literally the same query.

The arguments are hashed in the tool's own parameter names rather than as a
pre-joined payload string, which is what makes them replayable. A string like
`f"{query}|{','.join(domains)}|{limit}"` hashes perfectly well and tells the
caller nothing about how to reconstruct the call.

**Revisit if:** approval moves into the chat itself, where the approved call
could be replayed by the server rather than by the model.

## ADR-023: The model gets a trimmed result row

**Chosen:** Both MCP servers pass every row through `documents.for_model`,
which keeps `content`, `citation`, `doc_id`, `chunk_index` and `score`, and adds
`lifecycle`/`superseded_by` only when the document is not `active`.
`search_docs` defaults to 3 results.

**Rejected:** Sending the full row, as `make query` prints it.

On the CPU-only llama-server a question's latency is dominated by prefilling
the tool result, at 60–100 tokens/s. Measured on a TB-03 manual query, the
five-hit result was 3,331 tokens, of which 1,247 were metadata: `locator`,
`uri` and `title` restate the citation, `heading_path` is already the first
line of a markdown chunk, and `source_id`, `indexed_at` and `domain` are
bookkeeping the model has no use for. That was ~17s of a ~75s answer. Two of
the five hits were from a different device's manual, so the default limit
drops to 3; the docstring tells the model to raise it rather than rephrase.

`search_vault` keeps its default of 5. There a follow-up search costs the owner
another approval at a terminal, which is dearer than the prefill.

`fetch_context` is capped at 2 chunks either side. Asked an SH-01A question,
the model requested 5 either side; prefilling those 11 chunks (5,165 tokens)
took 85s of a 3.5-minute answer, and the detail was in the adjacent chunk. It
can call again from the last chunk returned. The vault's `fetch_context` is
not capped: each call there is approved by a human who sees the arguments.

The trim happens at the MCP boundary, not in `_hit`, so the CLI and the tests
still see the full row.

**Revisit if:** inference moves to a GPU, where prefill is cheap enough that
recall is worth more than the tokens.

## ADR-024: PDF pages use `-raw`, re-spaced from reading order

**Chosen:** Extract every page with `pdftotext -raw` (the PDF's stored text
order), and re-split tokens `-raw` glued together using the words the same page
yields in reading order.

**Rejected:** ADR-008's per-page choice between `-layout` and reading order;
`-raw` alone; `-raw` with a per-page fallback to reading order.

The classifier chose wrongly on the pages that mattered. Roland's A3 sheets
(SH-01A, TR-06) are dense four-column pages whose short gutter segments read as
table rows, so they kept `-layout`, which interleaved all four columns. Asked
how to set the SH-01A to poly mode, the model found "Selecting Assign Mode" in
one chunk and the POLY row in the next, surrounded by other sections, fetched
eleven chunks to piece it together, and took 3.5 minutes to answer. Reading
order was no better on those pages: it split the TB-03's settings table from
its own rows.

Compared across the 382 pages of the six indexed manuals (Roland, Arturia,
Pentair, Dell), `-raw` was never worse than either mode on the pages compared
side by side. It kept every procedure on the Roland sheets in sequence, kept
the Pentair spec table intact where `-layout` spliced the next column into it,
kept the Dell and IntelliFlo numbered steps that ADR-008 chose `-layout` for,
and kept 90-97% of real table rows in the Arturia and Dell manuals.

Its defect is spacing. On 7 of IntelliFlo's 32 pages, letter-spaced warning
boxes came out as runs like `INJURYORDEATH.THISPUMPSHOULDBEINSTALLED`, up to
53% of a page's characters. A fallback was measured and rejected: `-raw` and
reading order contain identical characters on every page, so a length check
never fires, and a glue-rate threshold cannot separate those pages from the
Dell contents pages and the TB-03 sheet, which glue a little and are still far
better as `-raw`. Re-spacing from reading order's own words fixes the runs,
costs 0.06s across all 382 pages, and cannot invent a word: a token is split
only into words reading order produced, only when reading order never produced
the token itself, and into the fewest pieces.

The extractor no longer sets `flagged_pages`. Its "ambiguous" pages were the
Roland and IntelliFlo pages `-raw` now reads correctly.

**Revisit if:** a PDF turns up whose stored order is itself scrambled. `-raw`
cannot fix that; a page render through the Phase 2 vision model can.

## ADR-025: PDF chunks follow section headings

**Chosen:** Cut each PDF page at its section headings, found by font size from
`pdftohtml -xml`, and start a new chunk at every heading unless what is pending
is under 40 tokens. Prefix each chunk with `document title > heading path`.

**Rejected:** Packing sections up to the token budget; detecting headings from
the text; a page-margin filter for running headers; a larger merge floor.

Cut by size alone, a Roland page's chunk held arpeggio, chord memory, Key
Transpose and Assign Mode together. Its embedding matched none of them, and the
answer to "how do I set the SH-01A to play as a polysynth?" ranked 8th.

Measured with `make eval` (14 questions over five manuals; hit@3 is what a
model sees, since `search_docs` returns 3):

| | hit@1 | hit@3 | MRR@10 | top-3 chars |
|---|---:|---:|---:|---:|
| Size-based chunks (baseline) | 36% | 71% | 0.547 | 4,382 |
| Sections, floor 40 | 50% | 79% | 0.633 | 2,980 |
| + title root, front-matter levels | **57%** | **79%** | **0.699** | **2,801** |
| same, floor 120 | 43% | 57% | 0.537 | 3,351 |

The SH-01A answer moved from 8th to 2nd, the Key Transpose answer from past
10th to 2nd, and the model reads 36% less per search. Two answers fell out of
the top 3: TB-03's tempo (2nd to 5th, behind the manual's opening settings
table, which says "TB-03" and "tempo" repeatedly) and XPS system setup (1st to
4th, behind three chunks of the same section). Neither is a chunking defect,
and tuning further against 14 questions would be fitting the test.

Why each rule:

- **Font size, not text.** `MONO Monophonic` and a bold numbered step look like
  headings as text. Every manual sets headings at least 2pt above body text;
  98-100% of those match a `-raw` line exactly. The misses are correct
  non-cuts: Dell contents entries (dot leaders) and TR-06 table cells at heading
  size.
- **No margin filter.** Excluding the top and bottom 6% of each page, meant
  for running headers, removed only real headings — 66 chapter titles in Analog
  Lab, and section titles at the top of an A3 sheet's columns. No manual sets a
  running header at heading size.
- **Front-matter levels.** Arturia sets "Table Of Contents" at 17pt, above its
  15pt chapters, so it sat at the root of every breadcrumb. A size confined to
  under 10% of a document of 10+ pages takes the next size's level.
- **Title root.** A Roland section says "Setting the tempo", never which
  instrument; the question always names one. Transcripts already carry their
  title the same way.
- **Floor of 40.** A bare chapter title as its own chunk matches every question
  about the chapter and answers none. 120 packed real sections together again.

This also found that `FORCE=1` does not re-embed — it only overrides the
sweep — so a chunking change reaches the index through `rag reindex`, which
now blanks hashes rather than deleting rows. Deleting them dropped the
retracted tombstone, so reindex re-indexed a retracted document.

**Revisit if:** a manual sets headings at body size (bold only), or the eval
set grows enough to tune the floor honestly.

## ADR-026: Receipts are read by a vision model and validated in Python

**Chosen:** Images and PDFs filed under `receipts` are sent to the vision
model (Qwen3-VL-30B-A3B, served beside Coder-Next by llama-server's router)
for a JSON reading, constrained by a schema. Amounts and dates come back as
printed strings; `app/receipts.py` turns them into integer cents and ISO dates
and checks the arithmetic. Anything doubtful is written to the ledger with
`needs_review` and its reasons; possible duplicates are flagged, never merged.

**Rejected:** Asking the model for numbers; trusting the parse worker's own
verdict; dropping receipts that fail validation; auto-merging duplicates; an
MCP tool for review.

- **Strings, not numbers.** A model asked for a number rounds, drops a sign,
  or quietly adds things up. Asked to copy text, it only has to read.
  `Decimal` does the rest, and an ambiguous `03/04/25` is read where the
  ambiguity can be noted.
- **The parent validates.** The reading crosses from the process that parsed
  attacker-influenced bytes; the key-holding parent re-runs `validate` on the
  raw reading. The JSON schema guarantees the answer parses, not that it is
  right.
- **Flag, don't drop.** A receipt whose total cannot be read gets a row at 0
  cents, flagged. Leaving it out would make a total silently short;
  `needs_review_count` on every `query_ledger` response is how a total says
  how far to trust it.
- **Duplicates are a human's call.** The same receipt photographed twice and
  two identical coffees on one day look the same. The match is loose on
  merchant (first word) because the date and amount already matched exactly.
- **Text before pixels.** An e-receipt's text layer is sent as text: a few
  hundred tokens against ~1,500 image tokens plus the projector's encode, all
  prefilled on the CPU. Photos are scaled to 1536 px on the long edge; full
  size would be ~15k tokens.
- **Skip unchanged by file hash, before the model is called.** Every other
  document compares extracted text, but here extraction IS the model call.

Measured on real receipts (2026-09-27), Qwen3-VL-30B-A3B Q4_K_M on the CPU:

| Receipt | Input | Prompt tokens | Time |
|---|---|---:|---:|
| Anthropic e-receipt (PDF) | text layer | 306 | 6.5 s |
| Batteries Plus (PDF) | text layer | 582 | 34 s (525 tokens of line items written) |
| Batteries Plus (phone photo, 7.8 MB) | image | 1,820 | 62 s |

Every total, date, merchant and card read correctly. Validation flagged what
was actually wrong: the photo read a "Reg Price 10.00" as a charge on a line
billed at 0.00 (items + tax 217.31 against a total of 207.31), and the photo
was flagged as a duplicate of the PDF of the same receipt. Two changes came
from that run:

- **The prompt depends on the input.** Rules for a text layer's wrapped
  descriptions fixed the PDF exactly (7 items summing to the printed subtotal)
  and, sent with the photo, stripped every amount from it. `prompt_for` now
  gives images only the charged-amount rule.
- **A USD receipt's `4/12/2026` is month/day by convention** and is no longer
  flagged as ambiguous.

`rag receipts-reread` exists because the reading improves after the inbox copies
are consumed: it decrypts each original into `/dev/shm`, reads it in the keyless
parse worker, and replaces the rows by doc_id.

**Revisit if:** receipts arrive in volume enough that a reading's cost per page
matters more than its accuracy, or a smaller vision model turns out good
enough.

## ADR-027: The vault CLI runs inside the vault server

**Chosen:** Every `vaultctl` command that reads or writes the vault (list,
query, ledger, lifecycle, ledger review) is an action on `control.sock`,
executed in the server process that holds the key.

**Rejected:** Calling the service layer from `vaultctl` directly.

`vaultctl` runs through `docker exec`, which starts a fresh interpreter with an
empty key agent. Called directly, those commands could only ever report
"sealed". They were written that way, passed their tests (which unlock in the
same process), and never worked against the running stack. Unlock, approve
and audit already went over the socket, which is why they did.

The socket is `0600` and owned by the vault container's user, who can already
approve a model's request or read the server's memory, so the new actions
widen nothing. Gate 3 is skipped for them as it always was for the CLI: a human
is at the terminal.

## ADR-028: The vault runs as the host user; its socket stays private

**Chosen:** `mcp-vault` runs as uid 1000 like every other container, owns the
vault files, and keeps its control socket on a tmpfs inside its own container
(`/run/vault/control.sock`), not on the `./data/vault` bind mount.

**Rejected:** Leaving the vault on root and sharing its files through a group;
running the worker as root for vault runs; keeping the socket on the shared
directory.

When the other containers moved to 1000, the vault stayed root, deliberately,
because re-owning its secret material deserved its own sealed, backed-up step.
The cost turned out to be total: the worker must read `vault.salt` and
`vault.verifier` and write `vault.db`, and root-owned `0600` files made every
vault-tier ingest fail. The migration was done sealed, with a backup and
checksums before and after, and only ownership changed.

Sharing a uid removes file permissions as the line between the vault and the
worker, and the worker mounts `./data/vault`. The socket reads the vault while
it is unlocked, so it moved off that mount to where only processes inside the
vault container can reach it. Every legitimate caller already runs there
(`docker exec`). A group would have kept root in the vault but added the moving
part declined earlier; root for the worker would have put root back into the
process that parses untrusted receipts.

## ADR-029: Qwen3-VL reads receipts; Coder-Next answers chats

*Vision half superseded by [ADR-039](#adr-039-qwen4-replaces-qwen3-vl-as-the-vision-model): `qwen4` reads receipts. Chat half superseded by [ADR-042](#adr-042-qwen4-answers-rag-chats): `qwen4` answers them too. The advice on built-in tools and the date still holds.*

**Chosen:** llama-server's router serves both models. `qwen3-vl` reads
receipts at ingest. RAG chats run on `qwen3-coder-next`, with Open WebUI's
built-in tools off.

**Rejected:** Qwen3-VL for everything, which was the first plan, made on a
measurement that hid the problem.

On a short 1,500-token prompt Qwen3-VL was faster (86 vs 63 tokens/s prefill).
In a real multi-step RAG chat it was not:

- Its chat template writes each tool as a full JSON schema, about three times
  Coder-Next's rendering: a new chat's first step was ~8k tokens against 2.5k.
- It uses full attention in every layer, so each step slows as the chat grows:
  18 tokens/s by 14k tokens. Coder-Next is mostly linear-attention layers and
  held about 60 at a similar length.
- It chose tools worse. Asked how to set the SH-01A to poly mode, it searched
  once with a phrasing known to miss, then answered confidently and wrongly
  ("no dedicated polysynth mode"). Coder-Next found the Assign Mode section.

Receipts are short, single-turn and visual, which is what it is good at, and its
reading was accurate on every receipt tried.

Separately: Open WebUI creates new presets with built-in tools, web search,
image generation, code interpreter, terminal and memory all ON. Their tool
definitions took a Coder-Next chat's first step from 2.5k to 9k tokens (134 s).
Turn them off in RAG presets, and put `Today is {{CURRENT_DATE}}` in the system
prompt: without the built-in timestamp tool the model guessed the year and
queried 2023.

**Revisit if:** a GPU makes long-context prefill cheap, or a vision model with
linear attention and a compact tool format appears.

## ADR-030: PDF pages the text layer cannot serve are read by the vision model

**Chosen:** the vision model (`qwen3-vl` then; `qwen4` since ADR-039) transcribes a PDF page to markdown when the page has no
text layer (automatically, per page, at most `transcribe_max_auto_pages` = 30
per document) or when a human names it with `rag transcribe`. On a page that
has a text layer, every number in the transcription must also be in that
layer, or the reading is rejected and the page keeps its `pdftotext` text.
Readings are cached in `rag.db` by document, page and file hash.

**Rejected:**

- *An automatic detector for whitespace-aligned tables.* ADR-024 measured the
  whitespace signal and found no threshold separating a table from
  two-column prose. A human who reads a bad answer is a better trigger than a
  guess that misfires on the prose this pipeline was just fixed for.
- *Trusting the transcription.* The model reads well — on the IntelliFlo spec
  page all 33 numbers (23 distinct) matched the text layer — but a misread torque
  figure is cited with full confidence. Same rule as receipts: the model
  copies, Python checks. Scans have nothing to check against; that is the
  residual risk, and the reason citations stay verbatim.
- *The document-level `ocr_required` average as the trigger.* A digital manual
  with a few scanned pages averaged above 100 chars/page, and those pages were
  silently dropped.
- *Re-reading on a prompt or model change.* A corpus costs hours of CPU. The
  prompt version is recorded; `rag transcribe` re-reads on purpose.
- *Transcribing vault sources indexed in place.* The cache would have to live
  in the vault, which the keyless parse worker must never open (ADR-019), so
  every run would buy every page again. Vault *inbox* files are consumed once
  and are read; other vault PDFs keep `ocr_required`.

Measured on the live stack, 2026-10-19 (IntelliFlo install guide, page 30,
spec tables plus two figures; 1187×1536 render, ~1,900 prompt tokens):

- **About 60 s a page** on this CPU, ~300 output tokens.
- **Asked for JSON, the model looped.** It wrote the whole page correctly and
  then emitted `\n` inside the string until stopped — 6,000+ tokens. And the
  llama-server router does **not** cancel generation when the client
  disconnects, so a client timeout freed nothing; the slot had to be stopped
  with `POST /models/unload`. Hence plain-text answers, and `max_tokens` on
  every vision request, receipts included. A reading that hits the cap is
  rejected and cached, never retried.
- **Figure markers.** The model writes `<!-- Image (54, 284, 924, 465) -->`
  for each picture, whatever the prompt says. Unstripped, the coordinates
  rejected an exact reading (and would have been indexed as numbers on a
  scan). HTML comments are removed before the check.

The cache is written only after a scan of what it stores — the indexed text
and the rejection details, which quote numbers — and survives
`rebuild-index`, which would otherwise re-buy every page. Retraction and the
sweep delete it.

**Revisit if:** a GPU makes a page cost seconds (then re-reading on a prompt
change becomes reasonable), a whitespace-table detector proves out against
`make eval`, or a vault source indexed in place needs scans read — that needs
a cache the parent writes and passes into the worker's job.

## ADR-031: A read-only admin dashboard, in the browser, not in Open WebUI

**Chosen:** a separate `rag-admin` container serves a read-only dashboard at
`http://127.0.0.1:8090`: index overview, documents, lifecycle flags,
quarantine and retrieval eval history. It is the `mcp-server` image with a
different command (`python -m app.admin_server`). It mounts `data/state`
read-only, holds Qdrant's read-only key, joins `llm-net` only to reach Qdrant,
and drops every capability. One secret, `REPORT_TOKEN`, is typed once at
`/login` (the browser then holds an HMAC of it in an `HttpOnly`,
`SameSite=Strict` cookie) or sent as a bearer by `curl`. Unset or under 32
characters, every page answers 404. `make eval` now records each run in
`rag.db` (`eval_runs`) so there is a history to chart.

**Rejected:**

- *An Open WebUI pipe ("RAG Admin" model rendering the page as a chat
  embed).* Built first, then dropped: pipes are Functions, and `~/Dev/LLM`
  runs Open WebUI with `ENABLE_FUNCTIONS=false` because function code runs in
  the container that holds `FORWARD_USER_INFO_HEADER_JWT_SECRET` and sits on
  `vault-net`. Any function could mint a valid identity assertion for any
  user and reach `mcp-vault`, leaving only gate 3 (a human's approval) in the
  way. A dashboard is not worth that.
- *Gating on Open WebUI's identity assertion and its `role` claim.* Every
  tool server receives that assertion every turn, and it is accepted until
  `exp`, so any of them could replay an admin's (see
  [security-model.md](security-model.md#network-segmentation)).
- *A route on `mcp-server`.* `MCPServer.custom_route` would have worked, but it
  puts a second surface in the process the model talks to, and it is the wrong
  home if write actions are ever added.
- *PHP, Node, or Datasette over `rag.db`.* What is open-tier is decided by
  `domains_in`, `tier_of` and the lifecycle rules in Python. A second
  implementation that drifts is how a vault row ends up on a page, and
  Datasette would show every table unfiltered. The security comes from the
  container's mounts, network and token, not from the language.
- *Write actions (supersede, retract, upload, quarantine decisions).* They
  decide what the system believes or what gets embedded, and stay at the
  terminal for the same reasons as lifecycle ([ADR-012](#adr-012-lifecycle-is-separate-from-status) and the missing MCP
  lifecycle tool). Adding them here would need its own ADR: a writable mount,
  CSRF protection, and the tier routing invariant on an HTTP path.

**Open tier only, enforced in `app/report.py`:** documents filtered by
`tier='open'` and an open domain; sources and quarantine rows by open domain.
`rag.db` records the vault inbox sources (`inbox:receipts`) and a run's notes
carry every failing source's error text, so runs are shown only through their
open sources and their notes never. Quarantine shows rule names, not the
finding detail. A test seeds vault rows next to open ones and checks that no
view, HTML or JSON, mentions them.

**The page:** no external scripts, fonts or styles (the stack is offline);
one script, served by `rag-admin` itself, so the CSP is `script-src 'self'`
with no inline script; `frame-ancestors 'none'`; `no-store`. The Host header
must be `127.0.0.1` or `localhost`, which, with the cookie, blocks a
DNS-rebinding page.

**Revisit if:** the stack moves off this host (then TLS in front of
`rag-admin`, as for every other port), or write actions are wanted from a
browser.

## ADR-032: Backups: a local bundle, then restic to destinations assumed hostile

**Chosen:** `rag backup`, run daily by `rag-backup.timer`, in two steps.

1. **A local bundle**, taken in the ingestion worker under `data/.sync.lock`:
   `data/backups/rag-<UTC stamp>/` with `rag.db` (SQLite online backup),
   the vault as ciphertext (`vault.db`, **`vault.salt`**, `vault.verifier`,
   `blobs/`), a Qdrant snapshot of the collection and its fingerprint
   collection, and a `manifest.json` of sha256 and size per file plus the
   settings the data depends on. `BACKUP_KEEP_LOCAL` (default 7) are kept.
2. **restic on the host** (`scripts/rag-backup`) pushes the newest bundle,
   `data/inbox`, `data/quarantine` and `data/archive` to every repo described
   in `~/.config/rag-backup/repos.d/<name>.env`. Today: the NAS share at
   `/mnt/nas/dpbu/rag-restic`, and a USB drive when one is attached.

Each attempt is recorded in `rag.db` (`backup_runs`), which `rag doctor`,
`rag status` and the dashboard read.

**Why the split.** The worker already mounts `./data` read-write and has the
full Qdrant key; it never needs the vault key, because the vault is copied as
ciphertext. restic needs the NAS and USB mounts and a password, none of which
belong in a container, and the password must never be in `.env`, which the
worker receives whole.

**The vault without its key.** The worker cannot open `vault.db`, so the
online-backup API is out of reach, and `mcp-vault` writes an `audit` row on
every vault query whether or not ingest runs. The file is in rollback-journal
mode: every write creates `vault.db-journal` and moves the mtime. A copy taken
with no journal present, and with size and mtime unchanged across it, saw no
write; otherwise it retries (5 times) and then fails loudly. A WAL file is
refused outright. **The salt goes in every bundle**: without it the passphrase
cannot re-derive the key, and a bundle missing it is refused rather than
written.

**What is deliberately not in a bundle:** `.env` (every secret in it can be
regenerated, and fewer copies of secrets is better), the sources outside
`data/` (`~/Dev` notes, Claude transcripts: they have their own homes), and
anything not on the allowlist. Restore copies manifest entries only.

**The NAS is assumed compromised.** It is a ReadyNAS 212 with no more
updates, reached over NFSv3 (`sec=sys`, exported to this host only, mounted
`noexec,nosuid,nodev,hard`). Its job is to hold ciphertext:

- *Confidentiality:* restic encrypts on this side, so the password never goes
  there. The repo's key file does, wrapped by scrypt, so the password is 32
  random bytes, never chosen by a person. The vault is a second, independent
  layer under its own key.
- *Tampering:* restic authenticates every blob; the manifest's hashes sit
  inside the encrypted repo; restore reads only through `restic restore`,
  into a fresh directory, and executes nothing from a backup.
- *Rollback:* restic cannot tell that recent snapshots were deleted. The
  script remembers, **on this machine**, the last snapshot ID and how many the
  repo held after `forget`. If that snapshot is gone, or the count shrank, it
  raises an alarm that persists across runs until `rag backup-ack`, and
  doctor reports it as a failure.
- *Destruction:* nothing on a compromised box prevents it. Detection is the
  rollback check and a weekly `restic check --read-data`; recovery is the USB
  copy, kept unplugged, which doctor wants no older than its
  `RAG_BACKUP_MAX_AGE_DAYS` (30 for a drawer drive).
- *Attacking back:* push only, so the NAS holds no credential for anything.
  restic runs as the user, never root. A dead NAS is probed with a 5 s TCP
  connect before its `hard` mount is touched, because a read of a hung hard
  mount blocks in D state where no timeout reaches.

**Rejected:**

- *Plain rsync or a tar on the share.* `rag.db`, the Qdrant snapshot and the
  inbox are plaintext. Nothing leaves the machine unencrypted.
- *SFTP to the NAS.* The share was already mounted (as are three media
  shares from the same box), so SFTP would add an SSH key to protect and no
  defence against a host already treated as hostile.
- *A pull model (the NAS fetches).* It would put credentials for this machine
  on the weakest box on the network.
- *Append-only mode on the NAS (restic's rest-server).* It defends against a
  compromised workstation, but root on the NAS defeats it, and the NAS is the
  box assumed compromised. The unplugged USB copy covers both.
- *A file copy of `data/qdrant`.* Not consistent while Qdrant runs. The
  snapshot API is, and it is the format restore recovers from.
- *restic in a container.* The mounts and the password would have to be
  passed in; on the host they simply are there.

**Restore** (`rag backup-restore FROM=<bundle>|<repo>:<snapshot>`) needs
`mcp-server`, `mcp-vault` and `rag-admin` stopped and Qdrant running, verifies
the bundle first, and **moves** the current `rag.db`, vault and index (as a
snapshot) to `data/pre-restore-<stamp>/` before copying anything in. A restored
inbox, quarantine or archive is copied only into an empty directory: merging
into a live inbox would resurrect documents removed since the backup.

**Revisit if:** a copy that no box on the LAN can destroy is wanted (a B2
bucket with Object Lock is one more file in `repos.d/`), or the corpus grows
until a weekly full read takes too long (`--read-data-subset`).

## ADR-033: The open-tier MCP server takes only approved clients

**Chosen:** `mcp-server` refuses every request that lacks an approved client
token. `MCP_CLIENT_TOKENS` in `.env` names each client and its token
(`open-webui:<hex>,claude-code:<hex>`); the client sends it as
`Authorization: Bearer`. [app/mcp_auth.py](../app/mcp_auth.py) is a pure ASGI
gate in front of the SDK's Starlette app, checks every path (an unknown route
is a 401, not a 404), and compares against every token in constant time.
Unset means nobody gets in; a malformed entry (no name, under 32 characters,
a name or token used twice) stops the server at startup. `rag doctor` asks the
running `mcp-server` which clients it names; the worker, where the rest of
doctor runs, is not given the tokens (ADR-037).

**Why:** the open tier was protected only by binding to `127.0.0.1`. That
keeps the LAN out, but every process on the host, every container on
`llm-net` and any browser page that rebinds a name to localhost could query
it. The owner wants only clients they approved, Claude Code and Open WebUI,
to read it.

**Rejected:**

- *The SDK's OAuth resource-server support* (`token_verifier`,
  `AuthSettings`). It needs an issuer and protected-resource metadata, and
  makes clients go looking for an authorization server. It solves delegated
  login for many users; this is one owner approving two programs.
- *One shared token.* Revoking one client would re-key the other, and a
  refusal could not say who it was.
- *Hashing the tokens in `.env`.* Anything that can read `.env` already
  holds Qdrant's read-write key, and the tokens sit in
  plaintext in each client's config anyway. A hash would make Open WebUI's
  token impossible to recover for the admin dialog and buy nothing.
- *Open WebUI's identity assertion.* It is sent to every tool server, so it
  says which user is chatting, not which program is calling, and any of them
  could replay it.
- *Starlette's `BaseHTTPMiddleware`.* It buffers responses, which breaks the
  streamable-HTTP transport's SSE stream.

**Limits:** a token approves a client, not a model. Every model Claude Code
runs, and every Open WebUI preset with the tool attached, uses its client's
token; which Open WebUI models may search stays per-preset tool scoping. The
tokens are readable by any process running as the owner (`.env` is 0600,
`~/.claude.json` holds Claude Code's).

**Closing the way around it.** A gate on `mcp-server` means nothing while the
index behind it is open, and Qdrant had no API key: `open-webui` and
`llama-server` share `llm-net` with it and could read every chunk directly.
Both Qdrant keys are now required (`${VAR:?}` in compose, so it will not start
without them). The worker holds the read-write key; `mcp-server` and
`rag-admin` the read-only one, which cannot create a collection, so
`mcp-server` now calls `check_collection()` (verify, never create) at startup
instead of `init_collection()`.

**Each container gets only what it reads.** `mcp-server` no longer takes
`env_file: .env`; like `rag-admin`, it lists its variables, so the
model-facing server holds its client tokens and Qdrant's read-only key and
nothing else. The vault's settings (`VAULT_JWT_SECRET`, the allowlist, the
TTLs) moved to `.env.vault`, which only `mcp-vault` reads, so the ingestion
worker, which parses untrusted files and still takes `.env` whole, no longer
receives the identity secret either. `tests/test_compose.py` reads
`docker-compose.yml` and fails if any of this is undone.

**Revisit if:** the server binds off loopback (TLS first: a bearer token in
cleartext is a password on the wire), or a client is wanted that cannot send
a static header.

## ADR-034: Qdrant runs the Docker Hardened Image

**Chosen:** `qdrant` runs `dhi.io/qdrant` 1.20.0-debian13, pinned by digest,
with a read-only root filesystem, `cap_drop: [ALL]`, `no-new-privileges`,
uid 1000 (the image defaults to 65532) and `QDRANT__TELEMETRY_DISABLED`.
The image holds the Qdrant binary and its libraries: no shell, no package
manager, three entries in `/usr/bin` against the official image's 341, and
165 MB against 276 MB.

**Why:** Qdrant holds every open-tier chunk in plaintext. The official image
is a full Debian with `bash`, `apt-get` and coreutils, a toolbox for anyone
who gets code execution inside it, and nothing in this stack used any of it
but the healthcheck. Telemetry was on by default: an hourly report to
`telemetry.qdrant.io`, which failed and logged an ERROR every hour.

**Verified before switching**, against copies of `data/qdrant`, never the
live tree:

- Its built-in `config.yaml` and `production.yaml` are identical to the
  official image's, so the storage and snapshot mounts carry over unchanged.
- Every point (id, payload, dense and sparse vectors) and the top-5 hits for
  three queries are identical to the live instance.
- A snapshot taken by it restores into an empty instance of it identically;
  so does the latest backup bundle, which the official image took. Backups
  from before the switch stay restorable.
- Every file it writes stays owned by uid 1000. The read-only key cannot
  snapshot (403).

**What it costs:**

- *No healthcheck.* There is nothing in the image to run one with. The old
  one only proved the port accepted a TCP connection. `mcp-server` and
  `rag-admin` depend on `service_started`, and `mcp-server` retries
  `check_collection` for up to 60 s while Qdrant refuses connections (only
  then: a 401 or 403 is a wrong key and fails at once).
- *No `docker exec qdrant`.* `~/Dev/LLM/scripts/check-vault-net.sh` probed
  every container from inside. For one with no tools it now runs a
  throwaway container from an image that has `python3`, joined to the
  target's network namespace, so it sees exactly what the target sees. A
  probe that fails to run is reported as unproven, never as unreachable,
  and a positive control (the helper in `open-webui`'s namespace) connected.
- *A registry login.* Pulling needs `docker login dhi.io` with a Docker Hub
  account. A restore onto a new machine needs one too; the rollback below
  does not.

**Rejected:**

- *A shell or a static probe added back for the healthcheck.* It would
  re-add part of what the image removes, to check something `mcp-server`
  now checks anyway.
- *Qdrant's own `-unprivileged` tag.* It changes only the default user,
  which compose already sets.
- *Chainguard's image.* Pinning a version needs a paid plan, and pinning is
  what snapshot restore depends on.

**Measuring:** a snapshot of storage held on tmpfs came out 20 times larger
(665 MB against 31.6 MB): the segments lose their sparseness. On the real
disk both images produce 31.6 MB. Measure on disk.

**Rollback:** the official image at the same version,
`qdrant/qdrant@sha256:9bfc89f9914fc14876a88c05270685921a55b8877b254a98bcc1cc2f0a424cd2`,
reads the same storage. Restore the healthcheck with it (`bash`
`/dev/tcp` against `127.0.0.1:6333`).

**Revisit if:** Docker stops publishing the free tier, or a Qdrant upgrade
lands there late: snapshot restore pins the minor version, so the image tag
moves only when a backup has been verified against it.

## ADR-035: Tenants share one Qdrant, each confined by Qdrant to their own collections

**Chosen:** Qdrant runs with `QDRANT__SERVICE__JWT_RBAC`. Each tenant gets a
collection pair (`<name>` and `<name>__meta`), created by the admin, and
tokens that name exactly those two collections: `rw` for their ingestion
worker, `r` for their MCP server and dashboard. The admin commands are
`rag tenant-create`, `tenant-token`, `tenant-list`, `tenant-revoke` and
`tenant-delete` ([app/tenants.py](../app/tenants.py)). A tenant's machine
runs this stack with `docker-compose.tenant.yml`: no local Qdrant, every
service pointed at `QDRANT_URL`. Their documents, `rag.db` and vault never
leave it.

**Why:** the question was whether several people could each run their own
MCP server against one Qdrant without seeing each other's data. Two ways to
split a Qdrant:

- *A collection per tenant, scoped by token.* Qdrant refuses anything outside
  the token's collections. A buggy or compromised tenant server cannot read
  a neighbour, whatever it sends.
- *One collection with a tenant field, filtered per query.* This is Qdrant's
  pattern for thousands of tenants, but the separation is a filter the
  client chooses to send. Every server would hold a key that reads every
  tenant, and one missing filter returns everyone's documents.

The first one, because the second makes isolation a property of every query
path being right forever.

**Verified** against Qdrant 1.20 (the hardened image) with JWT RBAC on,
before any code was written. Each item below is a call made with a real
token:

- *Inside the token's own collections:* reads, writes, payload indexes,
  creating, listing and downloading snapshots, and deleting points all
  succeed.
- *Another tenant's collection:* querying, retrieving, upserting, deleting
  it, downloading its snapshots, or pointing `COLLECTION_NAME` at it all get
  403.
- *Probing for collection names:* `exists` answers 403 for a real name and a
  made-up one alike, and `get_collections` lists only the token's own.
- *Server-wide operations:* creating, deleting or recovering a collection, a
  full snapshot, `/metrics` and `/cluster` all need global access, so a
  tenant gets 403.
- *Forged, read-only-key and expired tokens:*
  - A token with a forged signature is rejected.
  - **A token signed with the read-only key is rejected**, even one claiming
    global manage. `mcp-server` and `rag-admin` hold that key, so they
    cannot mint tokens.
  - An expired token is rejected beyond a clock-skew allowance of a few
    seconds.
- *Existing keys:* the plain main and read-only keys keep working
  unchanged, so turning RBAC on changed nothing for this install.
- *The real code:* `qdrant_store` and `backup` ran end to end under a tenant
  token (`rag tenant-*` throughout).

**Revocation is a registry row, not a key rotation.** Every token carries a
`value_exists` claim: it is valid only while `rag_tenants` holds a row with
the tenant's name and the generation it was issued under. `tenant-revoke`
writes a new generation and that tenant's old tokens fail with 401 at once,
nobody else's. Tenants cannot read the registry. The generation is a
nanosecond timestamp, not a counter, so a lost or recreated registry never
revives an old token: a fresh row gets a fresh value, and every tenant needs
a new token, which is the safe way to fail. For the same reason the registry
is not in backups: restoring an old copy would undo every revocation since.

**Every token expires** (1-730 days, default 365). Qdrant accepts a token
with no `exp` indefinitely. `rag doctor` shows a tenant's token, its scope
and its expiry, warns 14 days ahead, and fails once it has passed.

**What a tenant cannot do, and what replaces it:**

| Needs global access | Under a tenant token |
|---|---|
| Create the collection | `init_collection` says to ask the admin for `rag tenant-create <name>` |
| `rebuild-index` drops it | It clears every point instead, after checking the fingerprint, so a model the collection cannot hold fails before anything is deleted |
| `backup-restore` recovers the snapshot | It keeps the current index aside (downloading its own snapshots works), empties the collection, and marks every open-tier document in the restored `rag.db` for re-embedding. Tombstones keep their rows. The next `rag ingest` rebuilds the index |
| A new embedding model | The admin deletes and re-creates the tenant. The vector size is fixed at creation, and a tenant's collections take the server's model |

**Two changes reach the single-user install too:**

- *Backups download snapshots through the API* (`download_snapshot`) instead
  of copying them out of `data/qdrant-snapshots`. That directory is on the
  Qdrant host, not a tenant's machine. The download is checked against
  Qdrant's own SHA-256 and written to a `.part` file first. Restore still
  stages through the shared directory, which only the admin uses.
- *The fingerprint gap is closed.* A collection created by someone else and
  never fingerprinted left the model-swap guard off for good:
  `verify_fingerprint` passes when there is nothing to compare. Now
  `tenant-create` writes it, and `init_collection` writes one into an empty,
  unfingerprinted collection. A non-empty one gets a warning rather than a
  guess, since recording today's model would bless points of unknown
  origin.

**Not built: exposing Qdrant beyond this host.** It still listens only on
`llm-net`. Remote tenants need it published behind TLS (Qdrant's own
`QDRANT__SERVICE__ENABLE_TLS`, or a proxy) or over an encrypted link such as
WireGuard, and a firewall. That is a deployment step for the first real
tenant. `rag doctor` warns when a key is sent over plain http to anything
but a local name.

**What sharing does not hide:**

- *From the operator:* whoever holds the main key, or the host's disk, reads
  every tenant. Payloads hold chunk text in plaintext, and vectors invert to
  most of their source text. Tenants are separated from each other, not from
  the admin. Anyone who should not trust the admin with their open-tier data
  needs their own Qdrant.
- *Key custody:* the main key signs every token, so it mints anything. It
  stays in the admin's `.env` and worker, as before.
- *Vault data:* it never reaches Qdrant, so sharing changes nothing for it.

**Rejected:**

- *Payload-filter isolation*, as above.
- *Tokens restricted by a payload filter.* Some older Qdrant versions had
  this. It is the same filter-as-boundary idea with the filter moved into
  the token, and collection scoping already does the job.
- *A Qdrant per tenant on one host.* This is strongest, and right for a
  tenant who should not trust the admin. For people who do, it costs a
  process and its memory per tenant on a box that shares RAM with
  llama-server.
- *Revoking by rotating the main key.* It kills every tenant, the admin's
  own readers included.

**Revisit if:** tenants number in the dozens (per-collection overhead starts
to matter, and Qdrant's tiered multitenancy becomes the better trade), or a
tenant needs isolation from the operator.

## ADR-036: The key holder is non-dumpable, and ingestion never reaches its own data

**Chosen:** four changes to the parse-worker split (ADR-019's keyless child),
and two to source enumeration.

- `KeyAgent.unlock` calls `prctl(PR_SET_DUMPABLE, 0)` before deriving the key,
  and refuses to continue on Linux if the call fails.
- `sync._run_parse_worker` passes the child an allowlisted environment:
  every `Settings` field except the secrets, plus system variables.
- `ingest._run` syncs open-tier sources first and prompts for the passphrase
  only when it reaches the first vault source. It locks the agent when the
  run ends.
- The worker image leaves `/app` root-owned.
- `enumerate_files` prunes every configured data directory by
  `(st_dev, st_ino)`, and skips symlinks, file and directory alike.

**Why:** run-1 of the security audit (2026-12-06) confirmed two findings
that each defeated a documented control.

1. *The split held only an address space apart.* The child is the same uid
   in the same container, the host has `ptrace_scope=0`, and nothing set the
   parent non-dumpable. In the real worker image under Docker's default
   seccomp, a child read a marker from `/proc/<ppid>/mem`; a sandbox run
   recovered the `PRAGMA key` hex and decrypted a dummy vault. The child also
   inherited `env_file: .env`, Qdrant main key included. And the key was
   unlocked for the whole run, while open-tier PDFs were transcribed with
   Pillow in that same process.
2. *`dev-notes` walked into the vault.* It mounts all of `~/Dev` at `/docs`,
   and `~/Dev/RAG/data` is in it. Markdown in a vault inbox, or in a
   `restore-*` tree the backup script writes there, would have been embedded
   open-tier by an unattended run. None had been yet. A symlink in a cloned
   repository reaches the same place, or `.env`, because the link's own name
   is what the filters see.

**Identity, not path,** for the data directories: the worker knows the data
root as `/data` and meets it again as `/docs/RAG/data`. Verified on the real
mounts: both report the same device and inode. A path exclude in
`sources.yaml` would depend on the checkout being called `RAG`.

**Open tier first, passphrase second.** The alternative, vault first and
lock before the open tier, leaves the key's hex in unwiped Python strings
(`crypto.connect` builds the `PRAGMA` from it) while untrusted PDFs are
parsed in the same heap. The cost is that the prompt arrives after the
open-tier work rather than before it, with the sync lock held while it
waits.

**Rejected:**

- *A separate uid or user namespace for the child.* It would also stop the
  child reading files the uid can, `.env` through `/docs` among them. But it
  needs root or a setuid helper inside a container that deliberately has
  neither. Non-dumpable closes the memory path, which is what reaches the
  vault; the file path reaches secrets that are not the vault key.
- *Wiping the hex string after each connect.* CPython strings are immutable
  and may be copied by the allocator; there is nothing reliable to wipe.

**Revisit if:** the worker gains `CAP_SYS_PTRACE` or runs privileged (that
undoes non-dumpable), or an open-tier extractor that needs the vault appears.


## ADR-037: Records from the parser are checked, limits are bounded, and the worker holds no admin key

**Chosen:** five fixes from the remaining medium findings of security audit
run-1 (2026-12-06), one commit each.

- **`rebuild-index` keeps every row.** It calls `state.mark_for_reembed`
  instead of deleting open-tier `documents` rows, as `reindex` and
  `backup-restore` already did.
- **One approval releases one bounded request.** `service.search` takes
  `limit` 1..20, `query_ledger` 1..500, `fetch_context` `before`/`after`
  0..5. They are checked before `_gate` mints a grant, so a bad value never
  reaches an approval prompt. The tool schemas carry the same bounds, and the
  open-tier `search_docs` and `fetch_context` clamp likewise.
- **The key-holding parent validates what the parse worker returns.** A
  record is refused unless its `rel_uri` is one of the files sent, relative
  and free of `..`, its `doc_id` equals `doc_id_for(source.id, rel_uri)`, and
  every vector is `embed_dim * 4` bytes. Tombstones are enforced in the parent
  as well as the child. Each record is written inside a `SAVEPOINT`, so a
  failure at the ledger or when the original is consumed leaves nothing.
  `reread_receipts` refuses a stored uri that is absolute, has `..`, or
  resolves outside its private directory. `parse_amount` returns None above
  `MAX_ABS_CENTS`, so an absurd amount cannot raise `OverflowError` mid-record.
- **The Makefile treats user values as literals.** Every variable a user
  types is frozen after `-include .env` with `override VAR := $(value VAR)`,
  and recipes read it only as a quoted shell variable (`"$$URI"`).
- **The ingestion worker holds a scoped token, not the main key.** The main
  key is Qdrant's global admin key and the HS256 key for every tenant token.
  `make worker-token` mints a read-write token for this install's collection
  and its `__meta`, with `exp` and a `value_exists` claim on a reserved
  `__worker__` row of `rag_tenants`. The worker has no `env_file`; it lists
  its variables. Admin commands (`tenant-*`, `worker-token`,
  `init-collection`, `reset-collection`) run in `qdrant-admin`, profile
  `admin`, which mounts no documents. poppler and `pdftoppm` start with
  PATH and locale only.

**Why:** each was confirmed with a reproduction.

1. `rebuild-index` deleted tombstones: retracted files still on disk were
   re-embedded as active, and superseded ones became current.
2. `limit=-1` is no limit to SQLite and a slice from the end to numpy. One
   approved `search_vault` released nearly the whole vault while the prompt
   read `limit : -1`.
3. The parent wrote whatever identity the child sent: a forged `doc_id`
   overwrote another source's document, a retracted receipt gained ledger
   rows, a 12-byte vector broke every later search, and a forged uri made
   `receipts-reread` write a decrypted original outside its 0700 directory.
4. A backtick, a closing quote or `$(shell ...)` in a file name, URI or
   merchant string ran on the host in 18 targets. Quoting alone is not enough:
   the global `export` makes make expand every command-line variable again
   when it builds a recipe's environment, so the freeze is what closes it.
5. A compromised poppler or Pillow in the worker could read the main key from
   its environment, then read, overwrite or delete every tenant's collection
   and mint tokens that revocation cannot kill.

**Re-issuing rotates.** `worker-token` writes a new generation, so the
previous worker token stops working. Renewing and revoking are one command;
`REVOKE=1` kills the token without minting another.

**The admin profile never parses.** `reset-collection` drops and re-creates the
collection for the configured model and blanks the document hashes
(tombstones kept); the worker, on its scoped token, then re-embeds. Doing the
rebuild inside `qdrant-admin` would have put the main key back in the process
that opens PDFs.

**Rejected:**

- *Keeping the main key in the worker and only scrubbing its subprocesses'
  environment.* The parser and the worker are one process for open-tier
  sources, and `/proc/<ppid>/environ` is readable at the same uid. Kept as
  defence in depth, not as the fix.
- *Rewriting `doc_id` in the parent from the record.* The parent derives it
  from the path it handed the child; a mismatch means the child lied, so the
  record is refused rather than repaired.
- *Renaming a re-read file to `<doc_id><suffix>`.* The child derives `doc_id`
  from the relative path, so a rename would create duplicate documents.
- *Only quoting `"$(VAR)"` in recipes.* Fixes backticks and quotes but not
  `$(shell ...)`, which make runs itself.
- *`extends` for `qdrant-admin`.* It would inherit the worker's mounts; a
  YAML anchor shares only the environment.

**Revisit if:** the worker needs to create collections (it should not), a
second install shares this Qdrant as admin, or the ledger gains a field
that `parse_amount` should bound separately.

## ADR-038: The vault answers only calls that carry a chat id

**Chosen:** `_gate` refuses an MCP call whose `chat_id` is empty or
whitespace, after identity is verified and before an approval request exists.
The tools reply `CHAT_REQUIRED`, and the denial is audited with the principal.
The CLI path is unaffected.

Open WebUI 0.14.0 is itself an MCP server. `POST /api/v1/mcp/{server_id}`
relays `tools/call` to any configured tool server, `mcp-vault` included, for
any signed-in session. The relayed call carries a valid identity assertion but
no chat id or message id, so it passed gate 2 with nothing to show it came
from outside a chat. Gates 1 and 3 still held. `~/Dev/LLM` accepted the
endpoint (its ADR-010) on the condition that the vault closes this route.

**The check relies on the header being absent, not on it being trusted.**
`X-OpenWebUI-Chat-Id` is unsigned, and a present value still proves nothing.
Absence is meaningful because on that route Open WebUI builds the outgoing
headers itself (`build_tool_server_headers`, read in the 0.14.0 source):
from the connection's auth, its `headers` templates and the user-info block,
never from the caller's request. Only `open-webui` and `mcp-vault` are on
`vault-net`, so nothing else can present an assertion and a header of its own.
The `rag_vault` connection had no auth, no forwarded cookies and no custom
headers when checked on 2026-12-12.

**Also refused, on purpose:** anything else that reaches the vault through
Open WebUI without a chat -- channel replies, automations that run outside a
chat, and `/api/chat/completions` calls sent without a `chat_id`. None is used
here, and refusing is the safe direction. It is not a bug.

**Still allowed:** `POST /api/v1/mcp` (no server id) with a `turn` parameter
replays a live agent turn, with that chat's real id. It needs a real chat with
the vault tools selected, so tool scoping and gate 3 cover it. Its
`tool_approval_mode: 'full'` is Open WebUI's own approval, not gate 3.

**Rejected:**

- *Blocking the route at a proxy.* There is no proxy in front of Open WebUI.
- *Checking before identity.* The audit row would not name who used the route.
- *Reusing `NOT_PERMITTED`.* A distinct code can be searched for in tool
  replies, and tells a model that retrying will not help.

**Undecided, and separate:** accepting only temporary chats (a `temporary:`
prefix on the id). It could be added on top of this.

**Revisit if:** the `rag_vault` connection gains custom headers, or an Open
WebUI release starts copying request headers to tool servers.

## ADR-039: Qwen4 replaces Qwen3-VL as the vision model

*The eval mentioned below has been run: RAG chats moved to `qwen4` too ([ADR-042](#adr-042-qwen4-answers-rag-chats)).*

**Chosen:** `settings.vision_model` is `qwen4` (Qwen4-35B-A3B Q4_K_M plus its
Q8_0 `mmproj`) for receipts and PDF page transcription, and `qwen3-vl` leaves
llama-server's router. Every field of the receipt schema is required, nullable
except `line_items`. RAG chats stay on Coder-Next until `~/Dev/LLM`'s
`docs/rag-chat-eval.md` is run; this decides the vision half of ADR-029 only.

Measured on 2026-12-12 with `rag receipts-compare` (read-only, added for this)
and the same 19 PDF pages through both models:

- **Receipts.** Same totals and dates on all three filed receipts. On the
  Batteries Plus photo Qwen3-VL charged a description's "Reg Price 10.00" as a
  +10.00 line -- the misread the image prompt already warns against -- so
  lines + tax missed the total by 10.00. Qwen4 read all seven lines right, and
  under the required schema its reading needed no review at all. Photo: 28 s
  against 68 s.
- **Transcription.** 14 of 19 readings passed the number check for each model.
  Qwen4 was better on six pages, Qwen3-VL on one (IntelliFlo p30, where Qwen4
  merged two side-by-side tables and gridded a chart). Qwen3-VL invented ten
  numbers on one page as fake image links (`imgur.com/1234567.png`); Qwen4's
  two wrong numbers were both caught by the check. Qwen4 drops running
  headers and footers as the prompt asks, and transcribes text inside
  screenshots, which the check then rejects because a text layer cannot hold
  it. Same speed on ordinary pages. Both run out of tokens on Roland's A3
  sheets.

**The schema change is the model's, not a general fix.** With only merchant,
date, line items and total required, Qwen4 omitted the tax and the
lines-plus-tax check failed on a correct reading. Required, it wrote 8.52.
The same schema broke Qwen3-VL on a scanned PDF (every amount null, total
lost), so it cannot be applied to one model and kept for the other. Required,
Qwen4 also writes a bare `$` as the currency, and asking for null instead did
not stop it, so validation reads a bare `$` as no currency: USD, no review.

**Rejected:** keeping Qwen3-VL for transcription alone, which would keep a
second 19 GB model resident to win one page in nineteen.

**Revisit if:** a receipt or page reads worse than its filed version under
`receipts-compare`, or the chat eval moves RAG chats to Qwen4 (ADR-029's
other half).

## ADR-040: A model gets ledger amounts as text, and categories in any case

**Chosen:** `query_ledger` over MCP returns `total` and every `amount` as text
ready to quote (`"$306.84"`) and no integer cents (`receipts.ledger_for_model`).
`category` is folded to its stored spelling before the gate, and an unknown one
is refused with the valid list. The CLI still prints cents.

Both came from the chat eval of 2026-12-12 (`~/Dev/LLM/docs/rag-chat-eval.md`),
run against a simulated vault with invented figures:

- **A wrong total.** Given `total_cents: 30684`, Qwen4 wrote "$306.82" in one
  run of three. ADR-026 already says the model copies strings and Python does
  arithmetic; moving a decimal point is arithmetic.
- **A missing category.** Qwen4 asked for `Dining` in all three runs. The
  ledger stores `dining` and compared exactly, so it found nothing, and twice
  the model reported no dining spending.

The category is folded before the gate, not in the SQL, so `Dining` and
`dining` are one approval, and a category that can only return nothing never
reaches the owner.

**Rejected:**

- *Sending cents and text together.* The model can still pick the cents.
- *A line in the prompt about dividing by 100.* It asks for care instead of
  removing the step.
- *An enum in the tool's schema.* `Dining` would fail validation with an
  SDK error instead of working.
- *Listing the categories in the tool description.* Tried first. Coder-Next
  then added `category: other` to "How much did I spend at Batteries Plus this
  year?" in 3 runs of 5, which dropped one of the two receipts and halved the
  total. The refusal of an unknown category carries the list instead.
- *"Leave it out unless the question asks about one."* Tried second. Asked
  about dining, Qwen4 then left the filter out in 3 runs of 8, and in two of
  them fetched the whole month and picked the rows out itself.

The description now reads "One exact category, such as dining." With it both
models answered both questions correctly in 8 runs of 8. Tool descriptions are
prompt: rerun the eval's vault questions on every chat model after editing one.

The eval document is excluded from `dev-notes` (`sources.yaml`): it holds the
expected answers, and ranked in the top 3 for five of its own questions.

**Revisit if:** the ledger holds more than one currency. A grouped or overall
total still adds them together and labels the sum USD, as it did before.

## ADR-041: A flagged file is moved only out of the inbox

**Chosen:** the sensitivity scan moves a flagged file to `data/quarantine/` only
when it came from an inbox. A file in any other source is recorded where it
lies: `quarantine.path` equals `origin_path`, nothing is copied, and its
`documents` row reads `quarantined`. Each run updates the one open record. The
record closes itself when the file is clean, deleted, excluded or retracted.

`dev-notes` mounts `~/Dev` read-only. On 2026-12-12 it met a cloned repository's
`SKILL.md` containing all three words of the `bank_statement` rule (not listed
here: spelled out, they got this file held back too). The move copied the file,
could not delete the original, and raised before recording anything. The flagged
file never reached the embedder, but the run reported a failure,
`review-quarantine` listed nothing, and every later run would have failed on it.

The inbox is this stack's own drop folder. Everything else is somebody's
working tree, where removing a file breaks a repository even if the mount
allows it, so the source type decides, not whether the move succeeds.

**Rejected:**

- *Mounting `/docs` writable.* It would let the worker, which parses untrusted
  files, change every repository on the machine.
- *Copying to quarantine and leaving the original.* A second copy of something
  flagged as sensitive, and one that backups would then carry.
- *Loosening the bank-statement rule.* Three ordinary words are a weak signal,
  but a real statement may offer no stronger one, and a missed one cannot be
  taken back out of a vector.
- *An override that indexes a flagged file anyway.* Nothing needs it yet, and
  it is a switch that turns the scan off.

**Cost:** a held file is read and scanned again on every run. For markdown that
is nothing. A flagged scanned PDF in a `local` source would be transcribed
again each time, since a flagged reading is never cached; no such source exists
today.

**Revisit if:** a `local` source holds PDFs, or false positives become common
enough that people wave them through.

## ADR-042: Qwen4 answers RAG chats

**Chosen:** RAG chats run on `qwen4`, in Open WebUI's Qwen4-Local-RAG preset.
Supersedes the chat half of ADR-029. Coder-Next stays loaded for coding, and its
Qwen3-Local-RAG preset stays as the fallback. Nothing in this repository selects
the chat model; the preset does.

Measured on 2026-12-12 with `~/Dev/LLM/docs/rag-chat-eval.md`, twelve questions
three times each per model, against the live index and a simulated vault:

| | Coder-Next | Qwen4 |
|---|---|---|
| Passed, of 36 | 21 | 28 |
| Document answers given without searching, of 27 | 8 | 0 |
| Median time per reply | 14 s | 21 s |

The middle row decides it. A wrong answer with a citation can be checked; an
answer that never looked cannot, and it reads the same. Coder-Next did it with
the system prompt telling it to search first. It did it again in Open WebUI,
where Qwen4 then gave the right ledger total from the real vault.

Coder-Next was the better of the two on the ledger (9 of 9 against 5). Three of
Qwen4's four misses came from two faults on this side, which ADR-040 fixed. On a
rerun, both models passed those two questions in 8 runs of 8.

Neither of ADR-029's objections to Qwen3-VL applies. Qwen4's first step is as
short as Coder-Next's (about 2.5k tokens), and generation held at about 15
tokens/s past 8k of context.

**Rejected:**

- *Keeping Coder-Next and strengthening the prompt.* The prompt already says to
  search before answering, and was added for this same failure.
- *Coder-Next for the ledger, Qwen4 for documents.* The owner would have to
  choose the preset before knowing where the answer is.

**Cost:** a typical reply takes 21 s instead of 14. One model now serves chats,
receipts and page transcription, on two slots, so a long transcription run can
slow a chat. And Qwen4 dropped a button press from one procedure in two runs of
three, so a sequence of steps should be read off the cited page.

**Revisit if:** the eval is rerun with a different result, or a chat model
appears that passes the procedure questions.

## ADR-043: The worker sends llama-server an API key

**Chosen:** `LLAMA_API_KEY` in `.env`, the same value as in `~/Dev/LLM/.env`,
given to `ingestion-worker` only and sent by `app/pipeline/vlm.py`.

llama-server used to answer anyone who could reach it, which included any web
page open in the owner's browser (`~/Dev/LLM` ADR-012). It now refuses requests
without the key, and receipts and page transcription are the one caller on this
side.

**The parse worker gets it**, unlike every other secret (ADR-037), because the
parse worker is what calls the model. A parser exploit there could already use
the model; the key adds model time and no data.

It is `:-` in compose, not `:?`, for the same reason as `QDRANT_WORKER_TOKEN`:
compose interpolates every service before filtering by profile. A missing or
wrong key is a 401, reported as `LLAMA_API_KEY in .env must match`.

**Rejected:** a separate key per client. llama-server accepts several, but they
all grant the same thing.

**Cost:** `mcp-vault` reads all of `.env`, so it holds the key too. It is not on
`llm-net` and cannot use it.
