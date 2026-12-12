# Command reference

Every command, both forms, with the behaviour that is not obvious from the
syntax.

## Two ways to run everything

```bash
rag list                    # from anywhere
make list                   # from ~/Dev/RAG
```

`rag` is [scripts/rag](../scripts/rag), symlinked into `~/.local/bin`. It
forwards to the Makefile, which stays the single definition of what anything
does — so the two forms cannot drift apart.

Install it once:

```bash
ln -s ~/Dev/RAG/scripts/rag ~/.local/bin/rag
```

It resolves through the symlink, so moving the repo does not break it.

### Why a script and not an alias

Both matter in practice:

- **An alias cannot fix a relative path.** `rag add manual.pdf manuals` run
  from `~/Documents` has to resolve that filename against *your* directory
  before make runs in the repo. An alias would hand make a path that means
  something else, or nothing.
- **Aliases do not exist outside interactive shells.** No cron, no systemd
  units, no scripts, no other shell. A file on `PATH` works everywhere.

### Shorthand versus pass-through

Five commands take positional arguments, because they are the ones used from
other directories:

```bash
rag add <file> <domain> [--move]
rag query <text> [--limit N] [--domain d] [--stale] [--superseded] [--dense]
rag list [--domain d] [--match x] [--all]
rag remove <uri> "<reason>"
rag restore <uri>
```

Everything else passes straight through to make, so a target added tomorrow
works here tomorrow with no change to the script:

```bash
rag status
rag ingest SOURCE=inbox:manuals
rag vault-audit N=20
```

Pass-through uses make's `NAME=value` form. A bare word there is a make
*target*, not an argument — `rag stale foo.md` would silently fail to set
`URI`. The script catches that and tells you the right form rather than
letting make answer confusingly.

`rag help` prints the shorthands plus every Makefile target with its
description.

---

## Getting documents in

### `rag add` — file one document and index it

```bash
rag add <file> <domain> [--move]
make add FILE=<path> DOMAIN=<domain> [MOVE=1]
```

Copies the file into `data/inbox/<domain>/` and runs an ingest for that source.
`--move` removes the original instead of copying.

```bash
rag add ~/Documents/pump-manual.pdf manuals
rag add scan.pdf receipts --move          # relative to your cwd
```

**The domain is always required and never guessed**, because it decides whether
the document is stored in the clear or in the encrypted vault. An unknown
domain is an error rather than a default — a typo that quietly became open-tier
would publish a plaintext vector, and a published vector cannot be
un-published.

The file may live anywhere on the host. The container only mounts `./data`,
`LOCAL_DOCS_PATH` and `CLAUDE_PROJECTS_PATH`, so `make add` binds the file's own
directory in for the life of the command — read-only, or read-write when
`MOVE=1` needs to unlink the original.

Filing into a vault domain needs the vault passphrase, which is prompted for.

### Drop-folder alternative

The directory name **is** the domain, so `add` is a convenience rather than the
only route:

```bash
cp ~/Downloads/manual.pdf ~/Dev/RAG/data/inbox/manuals/
rag ingest
```

### `rag ingest` — sync sources

```bash
rag ingest [SOURCE=id] [DOMAIN=d] [FORCE=1]
```

| Variable | Effect |
|---|---|
| `SOURCE=inbox:manuals` | One source only |
| `DOMAIN=notes` | Every source in that domain |
| `FORCE=1` | Override the sweep's 50% deletion floor |

Unchanged documents are skipped by content hash, not re-embedded. Vault-tier
sources prompt for the passphrase; with no terminal they queue and say so, and
the next interactive run takes them.

`FORCE=1` exists for one case: you genuinely deleted most of a source and the
sweep is refusing. If you did not, the refusal is correct — see
[`sweep_source`](architecture.md#deletion-two-mechanisms-both-required).

### `rag reindex` — re-embed one source from scratch

```bash
rag reindex SOURCE=<id>
```

Re-reads and re-embeds every file in that source. Use after changing chunking
or extraction: a plain `rag ingest` skips any document whose extracted text is
unchanged, even with `FORCE=1`, so a chunking change never reaches the index
that way. For an embedding-model change use `rebuild-index`.

Lifecycle survives: a stale or superseded document stays flagged, and a
retracted one stays out — its tombstone is left alone and it is not re-read.

### `rag transcribe` — have the vision model read PDF pages

```bash
rag transcribe URI=<pdf> PAGES=12          # one page
rag transcribe URI=<pdf> PAGES=3,5-7       # a list and a range
rag transcribe URI=<pdf> PAGES=all         # every page
rag transcribe URI=<pdf> CLEAR=1           # drop the request
```

Pages **without a text layer** (a scan, or a scanned insert in a digital
manual) are read by the vision model (`qwen4`) automatically on every ingest, up to
`TRANSCRIBE_MAX_AUTO_PAGES` (30) per document. Use `transcribe` for the rest:

- a page whose text layer mangles it — a whitespace-aligned table comes out as
  loose columns; transcribed, it is a markdown table whose header is repeated
  on every chunk;
- a scanned document past the automatic limit — the ingest note and its
  `ocr_required` status name the command to run.

The request is remembered, so a changed file is read again on the same pages.
The named pages' cached readings are dropped, so they are read fresh; then the
document's source is ingested. Budget about a minute a page of CPU, more for a
dense one.

**A reading can be rejected.** On a page that has a text layer, every number
the model writes must appear in that layer; otherwise the page keeps its
`pdftotext` text and `rag status` lists it with the numbers that did not match.
The same goes for a reading that never ends (the model looping) — it is cut off
at `VISION_MAX_TOKENS` and rejected. Rejections are cached, so a bad page costs
the model once; ask again with `transcribe` after a prompt or model change.

Open tier only. A vault PDF is read automatically when it is dropped into a
vault inbox (it is consumed once, so no cache is needed) and never otherwise.

---

## Finding things

### `rag list` — the inventory

```bash
rag list [--domain d] [--match x] [--all]
make list [DOMAIN=d] [MATCH=x] [ALL=1] [JSON=1]
```

Open tier only. Vault documents are in the encrypted database — see
`rag vault-list`.

```
  analog-lab_Manual_5_11_1_EN.pdf           manuals   118 chunks  2026-09-23
  intelliflo3-pro3-vsf-install-guide.pdf    manuals    67 chunks  2026-09-20

  19 active document(s), 567 chunks.
```

| Flag | Effect |
|---|---|
| `--domain manuals` | One domain |
| `--match TB-03` | Substring of the uri |
| `--all` | Include superseded, stale and retracted |
| `JSON=1` | Machine-readable (make form only) |

Only exceptions are annotated — a lifecycle that is not `active`, a status that
is not `indexed`, pages flagged for review. A column reading "active" on every row would
hide the one row that is not.

### `rag query` — search the open tier

```bash
rag query "<text>" [--limit N] [--domain d] [--stale] [--superseded] [--dense]
make query Q="<text>" [LIMIT=5] [DOMAINS=a,b] [STALE=1] [SUPERSEDED=1] [ARGS=--dense]
```

```bash
rag query "how do I prime the pump"
rag query "torque spec" --domain manuals --limit 3
```

Hybrid by default: dense embeddings plus BM25, fused with reciprocal rank.
Dense retrieval is systematically weak on exact rare tokens — a part number, a
function name — which is most of what gets asked of a manual. `rag query …
--dense` (make: `ARGS=--dense`) disables the keyword half, for comparison only.

Every hit carries a **citation**: `pump.pdf, page 21`, `CLAUDE.md, lines
92-102`. A chunk spanning pages cites the first, because that is where the
passage starts.

Superseded and stale documents are excluded unless asked for. Retracted ones
cannot be asked for — their vectors are gone.

This talks to Qdrant directly rather than through MCP, so it still works with
the MCP servers down. That makes it the tool for telling a retrieval problem
apart from a transport problem.

---

## When a document stops being true

Four states. Full reasoning in
[ADR-012](decisions.md#adr-012-lifecycle-is-separate-from-status) and
[ADR-013](decisions.md#adr-013-retraction-deletes-it-does-not-filter).

| State | Meaning | Retrieval |
|---|---|---|
| `active` | Default | Returned |
| `superseded` | A *named* newer document replaced it | `--superseded` |
| `stale` | Out of date, nothing replaced it | `--stale`, with a warning in the text |
| `retracted` | Wrong, or should not be here | **Never** — vectors deleted |

### `rag remove` — retract

```bash
rag remove <uri> "<reason>"
make retract URI=<uri> REASON="<reason>" [DOMAIN=d]
```

```bash
rag remove bad-spec.md "torque figure was wrong"
```

Deletes the chunks and vectors, and writes a **tombstone** in the state
database.

**The reason is required.** It is recorded on the tombstone and is what
explains the absence to whoever notices later.

**Deleting the file is not a removal.** A copy elsewhere in the tree, or a
restored backup, is re-indexed on the next run. The tombstone is what makes it
stick: it is read *before* extraction, so a retracted document costs no parsing
and has no path to the embedder, and it is excluded from the disappearance
sweep so the row that keeps it out is not itself collected.

Retraction deletes rather than filters so that "never returned" holds by
absence, not by three query paths each remembering to exclude it.

### `rag restore` — clear a flag

```bash
rag restore <uri>
make restore URI=<uri> [DOMAIN=d]
```

Returns a document to `active`. For a retracted one the vectors are gone, so it
only comes back on the next ingest:

```bash
rag restore bad-spec.md && rag ingest
```

### `make supersede` — one document replaced by another

```bash
make supersede OLD=<uri> NEW=<uri> [DOMAIN=d]
rag supersede OLD=topology-v1.md NEW=topology-v2.md
```

Links both directions. The old document leaves default search; results for it
carry `superseded_by`.

### `make stale` — out of date, nothing replaced it

```bash
make stale URI=<uri> [REASON="..."] [AFTER=YYYY-MM-DD] [DOMAIN=d]
```

```bash
rag stale URI=rack-plan.md REASON="hardware decommissioned"
rag stale URI=firmware-notes.md AFTER=2027-01-01     # schedule it
```

With `AFTER` it schedules instead of flipping: the transition happens on the
ingest run that first sees the date has passed, and is recorded and visible in
`rag lifecycle`. A human sets the date, so nothing is inferred.

Stale content is returned with a `[STALE since <date>: <reason>]` prefix added
at **read** time. It is never stored — storing it would change the embedded
text and make flipping a flag a re-embed.

### `rag lifecycle` — what is not plainly active

```bash
rag lifecycle
make lifecycle [JSON=1]
```

```
active=22  retracted=1
  retracted   intelliflo3-pro3-vsf-install-guide.pdf   (manuals)  wrong pump
```

### Versions are never inferred

Ingest points out filenames **in the same directory** that look like versions of
each other and stops there. A March statement is not a newer version of
February's, and auto-retiring it would take a live financial record out of
reach of every default query. Anything carrying a date is excluded outright.
See [ADR-010](decisions.md#adr-010-supersession-is-never-inferred).

---

## The vault

Sealed by default. Every model-initiated read passes three gates; see
[security-model.md](security-model.md).

### `rag unlock` / `rag lock`

```bash
rag unlock [TTL=900]
rag lock
```

Prompts on a terminal, derives the key with Argon2id, holds it in the vault
server's memory with a TTL. **No key is written to disk.**

The passphrase is deliberately not accepted from a flag, a file or an
environment variable. That is the mechanism that stops a model unlocking the
vault: a model has no terminal.

### `rag vault-list` — the vault inventory

```bash
rag vault-list [DOMAIN=d] [ALL=1] [JSON=1]
```

Needs an unlocked vault, because the inventory is inside the encrypted database
— listing it *is* reading it.

### `rag vault-query` — search the vault as a human

```bash
rag vault-query Q="<text>" [LIMIT=5]
```

The CLI path skips only the **approval** gate, because you are already at a
terminal. It does not skip the key: a sealed vault returns `VAULT_SEALED`.

### `rag approve` — release one model request

```bash
rag approve              # list what is pending
rag approve CODE=123456  # release one
```

A model's first vault call returns an approval code instead of data. The prompt
prints the principal, the tool, the chat, and **every argument of the call**
with the query first, then requires the word `yes` typed in full.

The `PENDING_APPROVAL` response hands the model back `retry_with` — the exact
arguments — because the binding is a hash and a caller that has to guess what
it asked a turn ago will guess wrong. A grant is single-use and scoped to one
chat; a reworded retry needs its own approval.

### `rag vault-lifecycle` — flag a vault document

```bash
rag vault-lifecycle URI=<uri> STATE=<state> [REASON="..."] [NEW=<uri>]
```

`STATE` is `active`, `stale`, `superseded` or `retracted`. Retraction here also
destroys the encrypted original, which the open-tier `retract` has no
equivalent of — there is nothing to re-ingest afterwards.

There is deliberately **no MCP tool** for any of this. Retraction decides what
the system believes is true, which is a human's call at a terminal.

### `rag vault-audit`

```bash
rag vault-audit [N=50]
```

Every access attempt — allowed, denied, or pending — with principal, tool,
transport, chat and message ids, and row count. Denials are recorded too. The
query is stored as a hash, not as text, so the audit log is not a second
unencrypted copy of what you searched for.

### Receipts

Drop a photo (`.jpg`, `.png`, `.webp`) or a PDF into `data/inbox/receipts/`
and run `rag ingest`. The vision model reads it into the ledger, and the
original is encrypted into the vault and deleted from the inbox. A PDF
e-receipt with a text layer is read as text, which is much faster than a photo
on this CPU. Every reading is checked: lines that don't sum, a total that
doesn't add up, no date, an ambiguous date, or the same receipt filed twice
all flag the row for review rather than being corrected or dropped.

#### `rag ledger` — totals in exact cents

```bash
rag ledger [START=2026-09-01] [END=2026-09-30] [MERCHANT="Costco"] [CATEGORY=dining] [GROUP=month|merchant|category]
```

The same query `query_ledger` gives a model, run as you: sums come from SQL
over integer cents, never from reading text. `needs_review_count` says how many
rows in the total are flagged. `MERCHANT` matches part of the name in any case,
so `MERCHANT="batteries plus"` finds "Batteries Plus Bulbs #583". `CATEGORY`
takes any case, and an unknown one is an error that lists the valid ones. A
model gets the same figures as text (`"$306.84"`) instead of cents.

#### `rag ledger-review` — what needs a human

```bash
rag ledger-review [JSON=1]
```

```
  #7  2026-09-24  Blue Bottle Coffee  12.62 USD  [dining]
      from coffee-b.jpg
      - possible duplicate of coffee-a.jpg
```

#### `rag ledger-resolve` — correct or confirm

```bash
rag ledger-resolve ID=7                              # confirm the reading as it is
rag ledger-resolve ID=7 TOTAL=12.62 DATE=2026-09-24  # correct it
rag ledger-resolve ID=9 MERCHANT="Costco" CATEGORY=groceries
```

Values are read with the same rules as the model's: `TOTAL=$1,234.56` or
`TOTAL=12,49` both work, and a date in the future or before 2000 is refused.
The flag is cleared, the old notes are kept after the resolution, and the
change is recorded in the audit log. A duplicate you do not want is removed by
retracting its document: `rag vault-lifecycle URI=coffee-b.jpg STATE=retracted
REASON="duplicate"`, which also deletes its ledger row.

#### `rag receipts-reread` — read filed receipts again

```bash
rag receipts-reread                              # every filed receipt
rag receipts-reread URI=IMG20260927113610.jpg    # just one
```

For when the reading improves — a better prompt, a better model — after the
inbox copies were consumed. It asks for the passphrase, decrypts each original
into memory (`/dev/shm`), has the keyless parse worker read it exactly as a new
receipt, and replaces that receipt's chunks and ledger row. Flags are
re-evaluated from scratch; a row you resolved by hand is re-read like any other,
so re-resolve it if the reading still needs you.

#### `rag receipts-compare` — see a re-read before it happens

```bash
rag receipts-compare                             # every filed receipt, configured model
rag receipts-compare MODEL=<id> URI=IMG_1.jpg    # another model, one receipt
```

The same decrypt-and-read path as `receipts-reread`, but it **writes nothing**:
each reading is validated as a new one would be and printed beside the ledger
row it would replace, field by field, with the raw subtotal, tax, tip,
discounts and total from both readings, the line items only one of them has,
its input (text layer or image) and wall time. A row you resolved by hand is
marked as the right answer. `MODEL` starts the worker under
`VISION_MODEL=<id>`, which must be a model llama-server's router serves; the
first receipt includes its load if it is not resident. Use it before a prompt
or model change reaches the ledger, then `receipts-reread` to apply it
(ADR-039 is the worked example).

There is no MCP tool for any of this: a model may not decide that a figure is
right.

---

## Health and maintenance

### `rag doctor` — preflight

```bash
rag doctor
```

Reachability, paths, embedding fingerprint, per-source file counts, backlogs.
**Run this before trusting anything.** An empty source is a warning rather than
a failure, because that is also what a broken mount looks like and the
distinction matters to the sweep.

It also reports each backup destination: a warning when its last good backup
is older than its limit (2 days local, 3 off-machine, or the repo's
`RAG_BACKUP_MAX_AGE_DAYS`) or was never taken, and a **failure** when an
off-machine repo has lost snapshots (see `rag backup`).

The last line names the clients `mcp-server` will answer, read inside that
container because no other one holds `MCP_CLIENT_TOKENS`. It warns when the
setting is empty or the server is not running.

It names the Qdrant key this install holds: a plain key, or a tenant token
with its collections and expiry (a warning 14 days out, a failure once
expired). It also warns when a key goes over plain http to anything but a
local hostname.

Vault state reads `not readable from here (by design)` — the control socket
exists only inside the vault container, on a private tmpfs, so the worker (which
parses untrusted files) cannot reach it. Use `rag vault-status`, which runs
there.

### `rag eval` — measure retrieval

```bash
rag eval [FILE=tests/retrieval/questions.yaml] [JSON=1] [NORECORD=1]
```

Asks each question in the file and reports the rank at which the known answer
came back, then hit@1, hit@3, MRR and the size of the top 3 results. A
question passes at rank N when the Nth result is from its `uri` and contains
its `expect` text, ignoring spacing, case and curly quotes, so it survives
re-chunking. hit@3 is the number that matters: `search_docs` gives a model 3
results by default, and the size of those 3 is what the model must read.

Run it before and after any change to extraction or chunking, and add a
question whenever a real one comes back wrong.

Each run is recorded in `rag.db` (`eval_runs`) with a hash of the question
file, the embedding model and the chunk size, and charted in the dashboard
(`rag admin`). A changed question set is marked on the chart rather than read
as a retrieval change. `NORECORD=1` skips the record for a throwaway run.

```
  sh01a-poly       rank    2  top-3  4013 chars
  tb03-tempo       rank    5  top-3  4480 chars
  ...
hit@1 57%   hit@3 79%   mrr@10 0.699   mean top-3 2801 chars   (14 questions)
```

### `rag status` — index health

```bash
rag status [JSON=1]
```

Point counts per domain, documents by status and lifecycle, pages flagged
for review, quarantine backlog, source history.

### `rag admin` — the read-only dashboard

```bash
rag admin
```

Prints and opens `http://127.0.0.1:8090` (`ADMIN_PORT`), served by the
`rag-admin` container that `rag up` starts. Log in with `REPORT_TOKEN` from
`.env` (`openssl rand -hex 32`; under 32 characters and every page answers
404). Closing the browser logs out.

Views: **Overview** (chunks per domain, documents by status, sources and
their last error, recent runs), **Documents** (the `rag list` inventory, with
domain, name and lifecycle filters), **Lifecycle** (flags and reviews due),
**Quarantine** (file, domain and rule names) and **Eval** (hit@1, hit@3 and
MRR over recorded runs, and each question's rank against the previous run).

Open tier only, and read-only: every change is still made here, at the
terminal. The same data as JSON, for scripts:

```bash
curl -H "Authorization: Bearer $REPORT_TOKEN" \
  'http://127.0.0.1:8090/admin/report?view=documents&domain=manuals&format=json'
```

### `rag backup` — local bundle, then off the machine

```bash
rag backup                      # both steps; what the daily timer runs
rag backup-local [KEEP=7]       # just the bundle in data/backups/
rag backup-offsite              # just restic, newest bundle + inbox, every repo
rag backup-list                 # bundles, latest outcome per destination, snapshots
rag backup-verify [BUNDLE=rag-20261108T172116Z] [VAULT=1]
rag backup-restore FROM=rag-20261108T172116Z     # or FROM=nas:latest, FROM=nas:1a2b3c4d
rag backup-ack REPO=nas         # accept a reported rollback, take a new baseline
```

A **bundle** is `data/backups/rag-<UTC stamp>/`: `rag.db`, the vault as
ciphertext with its salt, Qdrant snapshots and a `manifest.json` of hashes.
About 43 MB today; `BACKUP_KEEP_LOCAL` (default 7) are kept. It waits up to
30 minutes for a running ingest. If Qdrant is down the bundle is still taken
and marked `partial`.

`VAULT=1` asks for the passphrase and proves the bundle's vault opens: the
verifier, `integrity_check`, and every blob's GCM tag and hash.

**Off the machine**, one file per destination in
`~/.config/rag-backup/repos.d/<name>.env`, mode 0600, `KEY=value` lines only:

```sh
# nas.env
RESTIC_REPOSITORY=/mnt/nas/dpbu/rag-restic
RESTIC_PASSWORD_FILE=$HOME/.config/rag-backup/restic-password
RAG_BACKUP_PROBE=192.168.50.180:2049        # checked before the hard NFS mount is touched

# usb.env
RESTIC_REPOSITORY=/run/media/$USER/BACKUP/rag-restic
RESTIC_PASSWORD_FILE=$HOME/.config/rag-backup/restic-password
RAG_BACKUP_REQUIRE_PATH=/run/media/$USER/BACKUP   # skipped, not failed, when unplugged
RAG_BACKUP_MAX_AGE_DAYS=30                        # doctor's limit for this one
```

Setting one up:

```bash
sudo dnf install restic
mkdir -p ~/.config/rag-backup/repos.d && chmod 700 ~/.config/rag-backup
openssl rand -base64 32 > ~/.config/rag-backup/restic-password
chmod 600 ~/.config/rag-backup/restic-password
$EDITOR ~/.config/rag-backup/repos.d/nas.env && chmod 600 ~/.config/rag-backup/repos.d/nas.env
rag backup-offsite-init REPO=nas
rag backup
```

**Copy the restic password and the vault passphrase somewhere off this
machine** (a password manager, paper). Neither is in any backup; without them
no backup can be opened.

Each run per repo: probe, list snapshots, **rollback check**, `restic backup`,
`forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune`, and once a
week `restic check --read-data`. The rollback check compares the repo with
what this machine recorded last time (`~/.local/state/rag-backup/`): if the
last snapshot is gone or the count shrank, every run reports `rollback` and
fails until `rag backup-ack`. Delete snapshots by hand and you will trip it;
ack it afterwards.

**Restore** needs the servers stopped and Qdrant running:

```bash
docker compose stop mcp-server mcp-vault rag-admin
rag backup-restore FROM=nas:latest
make up && rag doctor && rag ingest
```

It verifies the bundle, shows what differs from the current settings, asks
for `restore`, then moves the current `rag.db`, vault and index (as a
snapshot) to `data/pre-restore-<stamp>/`; nothing is deleted. A restored inbox
is copied in only if `data/inbox` is empty. Receipts filed after the backup
are not in it: their originals were consumed into the vault, so they exist
only in the `pre-restore` copy.

**The timer** (daily at 03:30, catches up after the machine was off):

```bash
sudo cp systemd/rag-backup.service systemd/rag-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rag-backup.timer
journalctl -t rag-backup
```

It runs as your user, not root (edit `User=` if that is not `jnovick`), which
must be in the `docker` group.

### `rag review-quarantine`

```bash
rag review-quarantine
```

Documents the sensitivity scan held back before embedding. A hit means
quarantine, **not index** — nothing is embedded until you decide. The listing
prints the command for each file:

- **From the inbox:** the file has moved to `data/quarantine/`. File it under
  the right domain:

  ```bash
  rag add data/quarantine/statement.pdf financial
  ```

- **From a source indexed where it lies** (`dev-notes`): nothing was moved or
  copied. Edit the file, exclude it in `sources.yaml`, or tell the index to
  leave it out for good:

  ```bash
  rag retract some-repo/SKILL.md "false positive, not my notes"
  ```

  The next ingest closes the entry. To index a false positive as it stands, the
  rule itself has to change; there is no override.

### `rag rebuild-index`

```bash
rag rebuild-index YES=1
```

Drops the collection and re-embeds every open-tier document. Required after
changing `EMBED_MODEL`, `EMBED_DIM` or `SCHEMA_VERSION`; the fingerprint stored
with the vectors enforces it rather than letting two embedding spaces mix
silently. **The vault is not touched.**

Under a tenant token (see below) it cannot drop the collection, so it empties
it instead; the ingestion worker's token is scoped the same way (ADR-037). It
keeps every document row, so tombstones and lifecycle flags survive. It checks
the fingerprint first, so a model the collection cannot hold fails before
anything is deleted. After changing `EMBED_MODEL` or `EMBED_DIM`, run
`rag reset-collection` (below), then `rag ingest`.

### Qdrant admin (ADR-037)

```bash
rag worker-token [DAYS=365] [REVOKE=1]   # mint the worker's scoped token; REVOKE=1 kills it
rag init-collection                       # create the collection if missing (first run)
rag reset-collection [YES=1]              # drop and re-create it after a model change
```

These run in `qdrant-admin` (compose profile `admin`), the only container that
holds Qdrant's main key. The ingestion worker, which parses untrusted files,
holds a token for this install's own collection pair instead. First time:
`make build`, `make init-collection`, `make worker-token`, put the printed token
in `.env` as `QDRANT_WORKER_TOKEN`. It expires (365 days by default, up to 730);
renew with `make worker-token`, which also revokes the previous one.
`reset-collection` blanks the document hashes and keeps tombstones; nothing is
parsed there, so `rag ingest` does the re-embedding on the scoped token.

### Tenants of a shared Qdrant (admin)

```bash
rag tenant-create NAME=alice              # her collections, fingerprinted with this server's model
rag tenant-token NAME=alice               # write token, for her worker (365 days)
rag tenant-token NAME=alice READ=1        # read token, for her mcp-server and dashboard
rag tenant-token NAME=alice DAYS=90       # 1-730; every token expires
rag tenant-list                           # tenants, points, when tokens were last revoked
rag tenant-revoke NAME=alice              # kill every token issued to her so far
rag tenant-delete NAME=alice [YES=1]      # drop her index and tokens (asks you to type the name)
```

Other people's MCP servers can keep their indexes in this Qdrant, each in a
collection pair that only their tokens reach. Qdrant refuses everything else
([ADR-035](decisions.md#adr-035-tenants-share-one-qdrant-each-confined-by-qdrant-to-their-own-collections)).
Run these on the machine that hosts Qdrant: they need the main key, and
refuse to run under a token. `tenant-token` prints the token alone on stdout
and nothing keeps a copy. Revoking writes a new generation to the
`rag_tenants` registry: that tenant's old tokens fail at once and nobody
else's change.

**On the tenant's machine**, this repo with `docker-compose.tenant.yml`: no
local Qdrant, every service pointed at the shared one. In their `.env`:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.tenant.yml
QDRANT_URL=https://qdrant.example:6333     # TLS or an encrypted link: the token is a bearer secret
QDRANT_API_KEY=<write token>
QDRANT_READ_ONLY_API_KEY=<read token>
COLLECTION_NAME=alice
```

Their documents, `rag.db` and vault stay on their machine. Their `rag backup`
downloads their own snapshots through the API. Their `rag backup-restore`
cannot recover a snapshot, so it empties their collection and the next
`rag ingest` re-embeds what the restored `rag.db` describes. Sharing hides a
tenant from other tenants, **not from the admin**: the main key reads every
collection.

### Stack control

```bash
rag up            # start qdrant, mcp-server, mcp-vault
rag down
rag logs
rag build
rag warm-cache    # download and load the embedding models
rag test
```

`~/Dev/LLM` must be up first — it owns the `llm-net` and `vault-net` networks.

---

## Exit codes

`0` success · `1` the operation failed · `2` usage error (missing or
malformed arguments, file not found).

Suitable for scripting:

```bash
rag doctor || echo "preflight failed"
```

---

## Where things live

| | |
|---|---|
| Wrapper | [scripts/rag](../scripts/rag) |
| Targets | [Makefile](../Makefile) |
| Open-tier CLI | [app/ingest.py](../app/ingest.py) |
| Vault CLI | [app/vaultctl.py](../app/vaultctl.py) |

The vault CLI is a separate entry point on purpose: `app/ingest.py` imports
`qdrant_store` at module level, and the vault image deliberately does not
install `qdrant-client`. The isolation is enforced by the dependency set rather
than by convention.
