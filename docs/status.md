# Implementation status

As of `feat/receipts-ledger` at `48ec15e`, 2026-10-19. Phase 1 and 1.6 are on `main` (PR #1).

**Phase 1 is built and running. Phase 2 is in progress: receipts (2a, 2e) are built and verified on real receipts; PDF page transcription (2b) is built and verified on a real page, uncommitted; Tesseract (2c) and git/web sources (2d) are not started.**

## Summary

| | |
|---|---|
| Branch | `feat/receipts-ledger` — receipts verified end to end, plus contents-page removal; page transcription (2b) in the working tree |
| Tests | **213 passing** (84 pipeline, 48 receipts, 40 security, 27 transcription, 14 vault ingest) |
| Open tier | 38 active documents (+1 retracted), 1,229 chunks: `manuals` 641, `notes` 588 |
| Retrieval | `make eval`: hit@3 **80%**, hit@1 53%, MRR 0.656 over 15 questions; a model reads ~2,920 chars per search |
| Vault | Sealed at this refresh, so counts are as of 2026-09-27: 12 documents, 9 transcripts (500 chunks) and 3 receipts; ledger of 3 rows, 2 flagged. All three gates exercised end to end |
| Stack | 3 containers up, all running as the host user; llama-server serves `qwen3-coder-next` + `qwen4` (router; `qwen4` replaced `qwen3-vl`, ADR-039); `make doctor` 10 ok, 6 warn, 0 fail |

The warnings are six empty inbox domains, which is expected. Nothing is
waiting on a human any more — see [Blocked on you](#blocked-on-you).

## Component status

Legend: **done** = built, tested and exercised against real data ·
**partial** = works with a documented gap · **not started** = design only.

### Ingestion

| Component | Status | Notes |
|---|---|---|
| Source manifest + implicit inbox sources | done | Directory name is the domain |
| Enumeration with include/exclude globs | done | `**/` prefix bug fixed and regression-tested |
| Text / markdown extraction | done | |
| PDF extraction | done | `pdftotext -raw`, re-spaced from reading order (ADR-024); see [gaps](#known-gaps) |
| Claude Code transcript extraction | done | Tool calls collapsed, results dropped except errors |
| Token-accurate chunking | done | Truncation-free tokenizer clone |
| PDF section chunking | done | Headings by font size (`pdftohtml -xml`); a chunk per section with a `title > heading path` breadcrumb ([ADR-025](decisions.md#adr-025-pdf-chunks-follow-section-headings)) |
| PDF contents-page removal | done | `_is_contents_page`: mostly dot-leader lines whose page numbers exist and mostly ascend |
| Markdown table header repetition | done | Whitespace tables deliberately excluded |
| Sensitivity scan + quarantine | done | Luhn-checked; findings never echo the secret |
| Tier routing | done | `tier_of()` raises rather than defaults |
| Shrink deletion (`delete_doc_tail`) | done | Unconditional, self-healing |
| Disappearance sweep (`sweep_source`) | done | Two guards, tombstone-aware |
| Git sources | not started | `sources.yaml` rejects the type on purpose |
| Web sources | not started | Same |
| PDF page transcription (VLM) | done | Pages without a text layer automatically, per page, ≤30 per document; others via `rag transcribe`; numbers checked against the text layer; cached by file hash ([ADR-030](decisions.md#adr-030-pdf-pages-the-text-layer-cannot-serve-are-read-by-the-vision-model)) |
| Bulk OCR (Tesseract) | not started | Phase 2c; scans past the automatic limit stay `ocr_required` until `rag transcribe` |
| Receipt/VLM extraction | done | `extract/receipt.py` via `parse_worker`, by domain; tested end to end against a stub of llama-server ([ADR-026](decisions.md#adr-026-receipts-are-read-by-a-vision-model-and-validated-in-python)) |

### Storage and retrieval

| Component | Status | Notes |
|---|---|---|
| Qdrant hybrid search (dense + BM25, RRF) | done | `Modifier.IDF`, server-side corpus stats |
| Deterministic point IDs | done | `rebuild-index` reconstructs exactly |
| Embedding fingerprint guard | done | Catches model swaps dimension alone would miss |
| Payload indexes | done | 6 fields |
| Citations (`locator` + `citation`) | done | Pages, page ranges, line ranges, anchors |
| `fetch_context` (open tier) | done | Ordered neighbours, capped at 2 either side, refuses vault doc_ids |
| Model-facing result trimming | done | `documents.for_model`: content, citation, ids, score; `search_docs` returns 3 ([ADR-023](decisions.md#adr-023-the-model-gets-a-trimmed-result-row)) |
| Deterministic result order | done | RRF ties broken by position in the document |
| Retrieval eval (`make eval`) | done | Known-answer ranks, hit@1/hit@3/MRR; `tests/retrieval/questions.yaml` |
| Document lifecycle | done | 4 states, tombstones, scheduled review dates |
| Cross-encoder reranking | not started | Phase 3, deprioritised — see [roadmap](roadmap.md) |
| Snapshot/restore for migration | partial | Qdrant pinned by digest; rebuild is the real recovery path |

### Vault

| Component | Status | Notes |
|---|---|---|
| SQLCipher schema + migrations | done | Documents, chunks, FTS5, ledger, audit |
| Argon2id key derivation | done | Memory-only key with TTL |
| Unix-socket control channel | done | Never HTTP |
| Gate 1 — sealed | done | 6 tests; checked first, so a sealed vault reveals nothing about gates 2-3 |
| Gate 2 — signed identity | done | 5 tests, plus 7 cases driven over real MCP against the running server |
| Gate 2 — the call comes from a chat | done | 14 tests. Not yet driven against Open WebUI 0.14's `/api/v1/mcp` ([ADR-038](decisions.md#adr-038-the-vault-answers-only-calls-that-carry-a-chat-id)) |
| Gate 3 — per-request approval | done | 10 tests. Bound to `(subject, chat_id, query_hash)`; two clocks, see [ADR-021](decisions.md#adr-021-two-clocks-on-a-grant-not-one) |
| Vault-tier ingestion | done | Parses in a keyless child process ([ADR-019](decisions.md#adr-019-vault-extraction-runs-in-a-process-that-holds-no-key)); 13 tests |
| Brute-force vector search | done | Sub-millisecond at this scale |
| FTS5 keyword search | done | Malformed queries return empty, not an error |
| AES-256-GCM blobs | done | `consume()` deletes the plaintext |
| Audit log | done | Records denials too |
| `fetch_context` (vault) | done | Separately gated, 4 tests |
| Lifecycle / retraction | done | Destroys chunks, vectors and the blob |
| Ledger + `query_ledger` | done | Validated rows in integer cents, `needs_review` with reasons, duplicates flagged; rows follow retraction. `rag ledger`, `ledger-review`, `ledger-resolve` |
| Vault CLI over the control socket | done | `vault-list`/`query`/`lifecycle`/`ledger` run in the server ([ADR-027](decisions.md#adr-027-the-vault-cli-runs-inside-the-vault-server)); the socket is on a tmpfs private to the vault container ([ADR-028](decisions.md#adr-028-the-vault-runs-as-the-host-user-its-socket-stays-private)) |
| `rag receipts-reread` | done | Re-reads filed receipts from their encrypted originals via the keyless worker |

### Interfaces

| Component | Status | Notes |
|---|---|---|
| Makefile control plane | done | 34 targets, reachable from any directory via `rag` |
| `make doctor` preflight | done | |
| Open-tier MCP server | done | 4 tools, verified over the wire |
| Open-tier client tokens | built | `MCP_CLIENT_TOKENS` (ADR-033). Verified live 2026-11-09: no token, a wrong token, and `open-webui`'s container without one are all 401; Claude Code's token initialises. Open WebUI's connection, set to Bearer with its token, is refused before and answered 200 after; a fresh Claude Code connection with its header reports Connected |
| Hardened Qdrant container | built | ADR-034: `dhi.io/qdrant` 1.20.1 (from 1.20.0 on 2026-11-14: all three collections green after restart, 1,268 points in `docs`, search verified), read-only root filesystem, no capabilities, `no-new-privileges`, telemetry off. Verified live 2026-11-09: every point, vector and payload and the top-5 hits for three queries identical before and after; last night's bundle (taken with the official image) restores into it identically; a live backup bundle is 43.1 MB as before; `check-vault-net.sh` now probes it from a helper in its namespace, with a positive control that the helper detects a reachable vault |
| Shared Qdrant tenants | built | ADR-035: `rag tenant-*`, JWT RBAC, per-tenant revocation through `rag_tenants`, `docker-compose.tenant.yml`. Verified 2026-11-10 on a throwaway Qdrant 1.20 (hardened image): tenant tokens reach only their own pair; another tenant's collection, name probing, server-wide calls, forged, read-only-key-signed and expired tokens are all refused; revocation kills one tenant's tokens only; the real `qdrant_store`/`backup` code ran under a tenant token. Not built: exposing Qdrant beyond this host (TLS, firewall) |
| Qdrant keys and per-container environments | built | ADR-033. Verified live 2026-11-09: `open-webui` → Qdrant without a key is 401; the read-only key reads 1,268 points and gets 403 on a write; `search_docs` through `mcp-server`, `make query`, `doctor` and the dashboard all work. `VAULT_JWT_SECRET` is present in `mcp-vault` only (checked with `env` in `mcp-server`, `rag-admin` and the worker) |
| Vault MCP server | done | 4 tools, verified to fail closed over the wire |
| Open WebUI integration | done | Verified end to end through a real browser session, 2026-09-21 |
| Admin dashboard (`rag-admin`) | built | Read-only, open tier only, `127.0.0.1:8090` (ADR-031). Verified live 2026-11-07: healthy, uid 1000, `cap_drop: [ALL]`, state mounted read-only, `llm-net` only, no JWT secret in its environment; login redirect, 401 without a token, foreign Host refused; reads Qdrant (1,268 chunks) with the read-only key; `check-vault-net.sh` confirms it cannot reach `mcp-vault`. Driven in Firefox 159 over WebDriver BiDi: all five views, the documents filter form, chart hover, dark mode, a 390 px viewport with no sideways scroll, logout, and no CSP violations |
| Eval history | built | `make eval` records each run in `rag.db` for the dashboard's chart |
| Backups | built | `rag backup` (ADR-032): local bundle of `rag.db`, the vault as ciphertext with its salt, and Qdrant snapshots; restic to the NAS (assumed compromised) and USB, with a rollback check. A live bundle 2026-11-08: 43.1 MB in 2 s, verifies against its manifest. Off-machine step tested against a stand-in restic; not yet run live |
| systemd timers | done | Units written; `croniter` cadences honoured in code |

## What was verified, and how

Everything below was run against the live stack on this machine, not asserted
from unit tests.

| Claim | Evidence |
|---|---|
| Two-column PDF pages are no longer scrambled | IntelliFlo p2 extracted as contiguous prose; the `-layout` output for comparison splices "General Warnings" into the middle of the body text |
| Row structure survives | XPS p86 keeps `1 Turn on the computer.` on one line under `-raw`, as `-layout` did |
| Dense multi-column sheets read in order | SH-01A p2 extracted with `-raw`: "Selecting Assign Mode" is followed by its steps and the MONO/UNISON/POLY/CHORD table, where `-layout` interleaved four columns (ADR-024) |
| Glued words are re-spaced | IntelliFlo p2's warning box reads "INJURY OR DEATH. THIS PUMP SHOULD BE INSTALLED" instead of `-raw`'s `INJURYORDEATH.THISPUMP…` |
| Table headers survive splitting | Torque fixture: 1 of 5 chunks carried column labels before, 5 of 5 after, all under the 480-token ceiling |
| Small tables are untouched | 1 chunk, exactly 1 header |
| Page citations point at the right page | `…install-guide.pdf, page 21` — `pdftotext -f 21` contains the quoted step |
| Line citations point at the right lines | `RAG/CLAUDE.md, lines 92-102` — `sed -n '92,102p'` matches the chunk |
| Supersede filters by default | v1 hidden, `SUPERSEDED=1` returns it tagged `[SUPERSEDED]` |
| Stale banner is read-time, not stored | Payload `content` unchanged; banner appears only in the hit |
| Retraction is absolute | 0 points; invisible with both `SUPERSEDED=1` and `STALE=1` |
| Tombstones survive ingestion | Two further `make ingest` runs, file still on disk, `skipped(retracted): 1` both times, row intact after the run that would otherwise sweep it |
| Restore works | `make restore` + `make ingest` → back as active with its original chunk count |
| Review dates flip only when past | Yesterday's date flipped; tomorrow's did not |
| Schema bump forces a rebuild | Fingerprint refused the stale collection with `schema_version: stored=1 configured=2` |
| v1→v2 migration works on a real old database | All 7 columns added, existing rows defaulted to `active`, index created |
| `fetch_context` returns ordered neighbours | Chunks 54, 55, 56 in order, with citations |
| Vault fails closed over MCP | Both `search_vault` and `fetch_context` return `VAULT_SEALED` over streamable-http |
| Both servers expose the new tools | `tools/list` over the wire confirms 4 tools each |
| Gate 2 discriminates, not just denies | 7 cases over real MCP against an unlocked vault: no header, plaintext-only, wrong secret, wrong email, wrong role and expired all `IDENTITY_REJECTED`; valid identity reached gate 3 |
| The full three-gate path releases data | Audit: `20:57:49 pending_approval` → `make approve` at a TTY → `20:59:08 allowed … rows=5` from Open WebUI, 2026-09-21 |
| An approval survives into the next turn | Redeemed 79s after being granted, in a later turn with a different `message_id` |
| An approval does not cross a chat or a query | Same question in a new chat, and a reworded search in the same chat, both minted fresh `PENDING` grants rather than redeeming |
| An approval is redeemable without guesswork | `PENDING_APPROVAL` echoes `retry_with`; re-sending it unchanged redeems, re-sending it reworded does not. Unit-level against the real service layer — the live MCP round-trip needs the vault unlocked |
| Vault ingestion writes real documents | 12 transcripts in: 9 indexed, 500 chunks, 3 empty; `vault: unlocked docs=9` |
| Extraction holds no key | A fresh interpreter importing `parse_worker` pulls in neither `keyagent` nor `crypto` |
| A same-uid child cannot read the key holder | Child of an unhardened process: `/proc/<ppid>/mem` opens. After `deny_same_uid_inspection`: `mem-denied`, `environ-denied` (ADR-036) |
| `dev-notes` cannot reach the data root | In the worker container `/data` and `/docs/RAG/data` report the same `(st_dev, st_ino)`, which `enumerate_files` prunes (ADR-036) |
| `rebuild-index` keeps tombstones | `test_rebuild_index_keeps_tombstones_and_lifecycle`: retracted and superseded rows survive, hashes blanked (ADR-037) |
| One approval is one bounded request | `test_security.py`: `limit` -1, 0, 10**6, True and `before`/`after` out of range raise before a grant exists; the served schemas carry the bounds (ADR-037) |
| The parent refuses forged parse-worker records | `test_vault_ingest.py`: foreign `doc_id`, absolute and `..` and unsent `rel_uri`, tombstoned `doc_id`, 12-byte vector all refused; a ledger failure leaves no document, chunk or ledger row; `receipts-reread` and `receipts-compare` with a hostile stored uri write nothing outside their directory (ADR-037) |
| Make takes user values literally | `test_makefile_injection.py`: 17 targets and `add` run with backtick, quote, `$(shell)`, `$$(...)` payloads; nothing runs and the argument arrives intact; fails against the old Makefile (ADR-037) |
| The worker holds no admin key | `test_compose.py`: no `env_file`, `QDRANT_API_KEY` is `${QDRANT_WORKER_TOKEN:-}` and `get_client` refuses an empty key, `qdrant-admin` is profile `admin` and the only holder of the main key; `test_tenants.py`: worker token claims (collection pair, `value_exists`, `exp`); `test_extract_env.py`: poppler gets no secrets (ADR-037). Not yet exercised against a live Qdrant 1.20: owner go-live below |
| `mcp-server` cannot reach the vault | No DNS, and a raw-IP connect to `mcp-vault` times out between bridges |
| Section chunking improves retrieval | `make eval` before/after on 14 questions: hit@3 71%→79%, hit@1 36%→57%, top-3 size −36%; SH-01A poly-mode answer 8th→2nd (ADR-025) |
| Contents pages leave the index | `manuals` went from 872 chunks to 641, exactly the 231 contents-page chunks; `make eval` hit@3 80% afterwards |
| Trimming shortens a real answer | Same SH-01A question in Open WebUI: 3 min 26 s before, 88 s after (the cap, trimming and sections together) |
| Reindex keeps tombstones | `rag reindex SOURCE=inbox:manuals`: 872 chunks re-embedded, `skipped(retracted): 1`, IntelliFlo row still `retracted` |
| MCP servers read state on a read-only mount | `fetch_context`, `list_sources`, `get_index_status` all failed while `rag.db` was WAL; all return data after the switch to a rollback journal |
| `list_sources` shows inbox sources | `inbox:manuals` listed with 7 documents from `mcp-server`, which has no inbox mount |
| Search order is repeatable | Two consecutive `make eval` runs produce identical output |
| Real receipts reach the ledger | 2 PDF e-receipts (6.5 s, 34 s: text layer) and a 7.8 MB phone photo (62 s); every total, date, merchant and card correct |
| Validation catches real misreads | Photo read "Reg Price 10.00" as a charge: items + tax 217.31 vs total 207.31, flagged. Duplicate (photo of the PDF'd receipt) flagged, not merged |
| A second ingest keeps filed receipts | Empty inbox run after filing: all 3 documents and blobs intact (the sweep used to delete them) |
| Re-read replaces, never doubles | `rag receipts-reread`: PDF's line items now sum to its subtotal exactly; still 3 rows |
| The approval flow works on the ledger | Open WebUI: `query_ledger` → PENDING → `rag approve` → allowed, $414.62 across both copies, `needs_review_count` 2 |
| A real page is transcribed and passes the number check | IntelliFlo p30 (spec tables) via `qwen3-vl`: ~60 s cold; both tables exact, all 33 numbers found in the text layer; the requested page's reading `used`, 2026-10-19 |
| A scan of the same page reaches the index | Image-only PDF of p30, no text layer: transcribed automatically to the same tables |
| A runaway reading is stopped | Asked for JSON, the model looped on `\n` past 6,000 tokens; now plain text with `max_tokens` on every vision request, and a capped reading is rejected ([ADR-030](decisions.md#adr-030-pdf-pages-the-text-layer-cannot-serve-are-read-by-the-vision-model)) |
| The vault's socket is private | From the worker: vault files readable, socket absent, `control.send` → ControlForbidden |

## Known gaps

Ordered by how likely they are to bite.

1. **Photos misread a line now and then.** The Batteries Plus photo still
   reads a "Reg Price 10.00" as the charge on a line billed at 0.00. It is
   flagged every time (the arithmetic does not close), so it cannot inflate a
   total unnoticed, but it needs `rag ledger-resolve`.
2. **PDF text follows the file's stored order.** Right for every manual
   indexed so far; a PDF whose stored order is itself scrambled would come out
   scrambled, and nothing detects that yet. A token `-raw` glued that reading
   order cannot spell is left glued (Roland's `KEYTRANSPOSE`).
3. **Whitespace-aligned tables in PDFs are not detected as tables.** Deliberate
   — a whitespace gutter cannot distinguish a data table from two-column prose,
   and guessing reintroduces the exact failure just fixed. Send the page with
   `rag transcribe`; nothing finds it for you.
4. **Scanned pages are read without a check.** A page with no text layer has
   nothing to check the model's numbers against. A scan past 30 pages waits for
   `rag transcribe`, and a vault PDF is read only from a vault inbox
   ([ADR-030](decisions.md#adr-030-pdf-pages-the-text-layer-cannot-serve-are-read-by-the-vision-model)).
5. **Vault-tier sources do not ingest on a schedule.** The worker derives the
   key from a passphrase typed at a terminal ([ADR-020](decisions.md#adr-020-the-ingestion-worker-prompts-for-the-passphrase)),
   so a cron run queues them and says so. Open-tier sources are unaffected.
6. **The similar-document warning only covers documents in one source and
   domain.** Two versions filed into different domains are not compared.
7. **Vault lifecycle has no `restore`.** `make vault-lifecycle STATE=active`
   clears the flag, but a retracted vault document's chunks, vectors and blob
   are destroyed — the original file is gone too, so there is nothing to
   re-ingest. This is intentional but worth knowing before you retract.
8. **No reranking.** Hybrid RRF only. Deliberately deprioritised behind parsing
   quality; see [ADR-011](decisions.md#adr-011-parsing-quality-before-retrieval-tuning).
9. **The small embedding model misses synonyms.** "SH-01A polysynth setup" —
   the query a model actually sent — does not find the Assign Mode section,
   because the manual says "Polyphonic". `sh01a-poly-model` and `tr06-write`
   miss the top 10 in `make eval`. A larger model (bge-base) is the candidate
   fix; it needs `rag rebuild-index`, so measure it with `make eval` first.
10. **A chunking change needs `rag reindex`.** `rag ingest` re-embeds a document
    only when its extracted text changes, and `FORCE=1` does not change that.

## Blocked on you

Nothing is blocking the system any more. What remains is optional.

1. **Set the RAG preset** ("Qwen3-Local-RAG" in Open WebUI) per
   [ADR-029](decisions.md#adr-029-qwen3-vl-reads-receipts-coder-next-answers-chats):
   base model `qwen3-coder-next`; built-in tools, web search, image generation,
   code interpreter, terminal and memory OFF; system prompt starting
   `Today is {{CURRENT_DATE}}.`
2. **Re-ingest vault sources by hand as they change.** `claude-sessions` has a
   4-hourly cadence that will keep queueing; take it with an interactive
   `make ingest` when you want the newer transcripts.

Resolved on 2026-09-27: Qwen3-VL-30B-A3B is downloaded (checksums match) and
served beside Coder-Next by llama-server's router; both resident use 51 GB,
leaving 28 GB available.

Resolved on 2026-09-25: the orphaned `rag_qdrant-data` and `rag_ollama-data`
volumes were removed.

Resolved on 2026-09-21: the vault has been unlocked and ingested,
`VAULT_JWT_SECRET` is set and matching, and Open WebUI is configured and
verified end to end.

## History

| Commit | What |
|---|---|
| `48ec15e` | Drop PDF contents pages before chunking |
| `29c4719` | Docs: receipts verified on real receipts; vault user; model roles |
| `1c78f3f` | Receipts: prompt by input, USD dates, merchant contains, `receipts-reread` |
| `78778f5` | Run mcp-vault as the host user; keep its control socket private |
| `adb6161` | Receipts into the ledger, read by a vision model (Phase 2a + 2e) |
| `f113705` | Stop the vault inbox sweep deleting every filed receipt |
| `70c9720` | PDF chunks follow section headings |
| `3c8bda2` | Add `make eval`; stop reindex from resurrecting retracted documents |
| `d66ba12` | PDF extraction: `-raw`, re-spaced from reading order |
| `91e3153` | Cap `fetch_context` at 2 chunks either side |
| `a4da69d` | `list_sources` includes inbox sources the server cannot see |
| `787ebeb` | State db: rollback journal, not WAL |
| `3c203df` | Send the model a trimmed search result |
| `613acd6` | Document the `rag` command and the listing commands |
| `87d3d2b` | Run the containers as the host user instead of root |
| `339669c` | Document inventory, and a `rag` command that works from anywhere |
| `ea8fcc5` | `make add`: bind the file's own directory in for the run |
| `58d8166` | Vault: tell the caller which call an approval covers |
| `9868fe3` | Correct three claims the Open WebUI integration disproved |
| `2ee146e` | Bring status and the bug log up to date |
| `37b405c` | Restart the grant clock on approval |
| `5545cd2` | An empty document is not a failed one |
| `c4763b0` | Prompt for the vault passphrase instead of exporting the key |
| `a94ea60` | Parse vault documents in a process that holds no key |
| `3b0eacf` | Isolate mcp-vault on its own bridge, drop NET_RAW |
| `6a772c0` | Bind grants to the chat, not the message |
| `ccddc0c` | Adaptive PDF extraction, table headers, citations, lifecycle |
| `b9e41fb` | Fix doc_id collisions between same-named files in different directories |
| `ea56506` | Split the vault CLI and fix read-only state access |
| `c4edb7d` | Rewrite README and CLAUDE.md for the built system |
| `b5196bb` | Add test suite and systemd units |
| `81e97bf` | Add sync orchestration, control-plane CLI and both MCP servers |
| `a283de9` | Add the encrypted vault and its three access gates |
| `ba9696d` | Add extractors: text, PDF, and Claude Code transcripts |
| `d6a7d81` | Add classification, state store and source manifest |
| `29bbeda` | Rewrite Qdrant store and fix the infrastructure |
| `0929424` | Add config, domain-tier registry, embedder and chunker |
| `4dc60a9` | Initial commit: RAG stack skeleton |

Bugs found by running the stack rather than by the tests are catalogued in
[development.md](development.md#bugs-the-tests-did-not-catch). That list is
worth reading before adding a feature — the pattern repeats.
