# Security model

What the vault protects, what it does not, and why each mechanism is shaped the
way it is.

## The requirement

Financial and personal material must be queryable by the account holder and by
nobody and nothing else. A model may reach it only when the account holder
deliberately allows that specific request. Everything sensitive is stored
encrypted.

## Threat model

Defended against:

| Threat | Mechanism |
|---|---|
| A model deciding on its own to read financial records | Per-request approval, granted at a TTY |
| A prompt-injected model exfiltrating vault data | Same, plus a typed confirmation naming the principal and query. After an approval, Open WebUI's Content-Security-Policy stops the reply sending it out in an image URL (`~/Dev/LLM` ADR-013); a link you click yourself is not stopped |
| A web page or container using llama-server | It requires `LLAMA_API_KEY` ([ADR-043](decisions.md#adr-043-the-worker-sends-llama-server-an-api-key)) |
| An unapproved agent, container or browser page querying the open tier | `mcp-server` refuses any request without a per-client token from `MCP_CLIENT_TOKENS`; Qdrant itself requires a key, so it cannot be read around `mcp-server` ([ADR-033](decisions.md#adr-033-the-open-tier-mcp-server-takes-only-approved-clients)) |
| One tenant of a shared Qdrant reading or altering another's index | Each tenant's token names only their own collections, and Qdrant refuses the rest, including probing for names. Tokens are revocable per tenant, and tokens signed with the read-only key are rejected ([ADR-035](decisions.md#adr-035-tenants-share-one-qdrant-each-confined-by-qdrant-to-their-own-collections)) |
| A compromised `mcp-server` or worker minting identity assertions | Neither receives `VAULT_JWT_SECRET`: it lives in `.env.vault`, read by `mcp-vault` alone; `tests/test_compose.py` holds it there |
| Another container on `llm-net` reaching vault data | `mcp-vault` is not on `llm-net`; identity gate; no unlock endpoint on the network |
| A compromised `mcp-server` replaying the identity assertion it is handed every turn | It cannot reach `mcp-vault`: separate `vault-net` bridge with only `open-webui`; verified by `~/Dev/LLM/scripts/check-vault-net.sh` |
| A compromised `mcp-server` ARP-spoofing the `open-webui` ↔ `mcp-vault` hop | Not in that broadcast domain; `mcp-server` runs `cap_drop: [NET_RAW]` |
| Someone reading `vault.db` off the disk or a backup | SQLCipher AES-256; the key is never on disk |
| Someone reading or tampering with an off-machine backup (the NAS is assumed compromised) | restic encrypts and authenticates on this host; the vault inside is SQLCipher under a separate key; a vanished snapshot raises a persistent alarm ([ADR-032](decisions.md#adr-032-backups-a-local-bundle-then-restic-to-destinations-assumed-hostile)) |
| Sensitive text recovered from a vector | Sensitive data never gets a Qdrant vector at all |
| A misfiled sensitive document reaching the open tier | Pre-embedding sensitivity scan → quarantine |
| Forged `X-OpenWebUI-User-*` headers | Identity comes from a signed HS256 assertion, not plaintext headers |
| Open WebUI's own MCP endpoint (`/api/v1/mcp/{server_id}`, 0.14+) relaying a signed-in user's call from outside any chat | `_gate` refuses a verified call with no chat id, before an approval request exists ([ADR-038](decisions.md#adr-038-the-vault-answers-only-calls-that-carry-a-chat-id)) |
| An approval replayed for a second query | Grants are single-use and bound to `(subject, chat_id, query_hash)` |
| A model walking a document out one chunk at a time | `fetch_context` is gated separately from `search` |
| A malicious PDF or transcript exploiting a parser to reach the key | Vault extraction runs in a child process that holds no key; only the parent writes |

**Not** defended against, and you should know it:

- **Root on this host.** Root can read the key out of `mcp-vault`'s memory
  while the vault is unlocked. There is no defence against this and none is
  attempted.
- **A compromised `~/Dev/LLM`.** Open WebUI holds the JWT signing secret. Code
  execution there lets an attacker mint a valid identity. They still need a
  per-request approval from a terminal, which is why that gate exists.
- **You approving a bad request.** The approval prompt shows the principal, the
  tool, the chat, and the query, and requires typing `yes` — but it is the last
  line and it trusts your reading of it.
- **Traffic analysis.** The audit log records that a query happened and its
  hash, which reveals timing and volume.
- **The open tier.** It is plaintext by design. Anything in `manuals`,
  `sdk-docs`, `notes` or `infra` is readable by any model an approved client
  runs: the client token says which program is asking, not which model.
- **Processes running as you.** The client tokens sit in `.env` and in each
  client's own config (`~/.claude.json` for Claude Code), readable by
  anything running under your account.
- **The operator of a shared Qdrant.** A tenant's open-tier chunks are
  plaintext on the admin's disk, readable with the main key, which also mints
  any token. Tenants are isolated from each other, not from the admin
  (ADR-035).

### Ingestion runs across a process boundary

Vault-tier extraction happens in `app/pipeline/parse_worker.py`, a child
process that never opens `vault.db` and holds no key. The parent
(`app/pipeline/sync.py`) holds the key, does the SQLCipher writes, and calls no
extractor.

The reason is that parsers are the largest attack surface here -- they read
whatever lands in `data/inbox/receipts/` -- while the key decrypts every
document ever stored. Sharing a process between them turns a parser exploit
into total vault disclosure. Split, it costs the one document being parsed.

The transport is JSON over pipes. `multiprocessing` would `fork` and inherit
the parent's address space, key included; `pickle` would let a compromised
child execute code in the parent on the way back. A test asserts in a fresh
interpreter that `parse_worker` imports neither `keyagent` nor `crypto`.

A separate address space is not enough by itself. The child runs as the same
uid in the same container, and same uid can open `/proc/<pid>/mem` — on this
host (`ptrace_scope=0`) and inside the real worker image under Docker's
default seccomp, a child read a marker out of its parent's memory. Four
things close that (ADR-036):

- The key holder calls `prctl(PR_SET_DUMPABLE, 0)` before it derives the key,
  so `/proc/<pid>/mem`, `ptrace` and `process_vm_readv` are refused to
  anything without `CAP_SYS_PTRACE`, which the container does not have.
- The child gets an allowlisted environment, without the Qdrant main key, the
  MCP client tokens or the dashboard token.
- `make ingest` extracts open-tier sources before it asks for the passphrase,
  so no in-process extractor ever shares memory with the key.
- `/app` is root-owned in the image, so the child cannot plant code the parent
  imports later in the run.

The open-tier worker no longer holds Qdrant's main key either (ADR-037): it
runs on a token scoped to this install's own collections, with no `env_file`,
and poppler is started with PATH and locale only. The main key lives in the
`qdrant-admin` container, which opens no documents. The parent also treats
the child's records as untrusted: it recomputes `doc_id`, requires the path
to be one it sent, honours tombstones, checks vector length, and writes each
record in a savepoint.

What remains: the child can still read every *file* its uid can. The vault
key is in no file, so that does not reach the vault. But if `LOCAL_DOCS_PATH`
covers this checkout (it is `~/Dev` here), `/docs/RAG/.env` is readable, and
with it the secrets the environment allowlist withholds (the Qdrant main key is
not among them: it is in `.env` only for `qdrant-admin`). Running the child
under its own uid or user namespace would close that; it is not done yet.

**The worker gets its key from a passphrase typed at the terminal**, not from
the control socket. `make ingest` prompts when a vault-tier source is in the
run. A `key` action on the socket would have kept the scheduled cadence
working for vault sources, but it would make the socket key-equivalent --
anything able to open it could decrypt the vault without a human. The rule
that holds the design up is that a passphrase is typed at a terminal and a
model has no terminal, so vault-tier sources simply do not ingest unattended.
They queue until someone runs `make ingest` interactively.

### Receipts are read by a model, and the model's answer is not trusted

A receipt in a vault inbox is decoded (Pillow, `pdftoppm`) in the keyless
parse worker, like any other vault document, and then sent to llama-server's
vision model. Three consequences:

- **The receipt leaves the worker, over `llm-net`.** It is plaintext HTTP on a
  Docker bridge to a process shared with Open WebUI's chats, and it stays in
  that process's KV cache until evicted. Every container on `llm-net` drops
  `NET_RAW` (`mcp-server` and `ingestion-worker` here; `llama-server` and
  `open-webui` in `~/Dev/LLM`), so no peer can ARP-spoof onto the path.
  llama-server's `/slots` reports token counts, never prompt text — checked,
  not assumed.
- **The answer is constrained in shape, not in truth.** A JSON schema compiles
  into a grammar, so the reading always parses; nothing makes it correct. The
  key-holding parent re-runs validation itself on the raw reading
  (`app/receipts.py`) rather than trusting any verdict computed in the process
  that read the attacker-influenced file. Amounts are parsed from the printed
  strings with `Decimal`. A card number is cut to its last four before it can
  reach the ledger, and the text is redacted before it is embedded.
- **A doubtful figure is flagged, never silently summed.** `needs_review` rows
  still count in totals, and `needs_review_count` on every `query_ledger`
  response says how much of a total to distrust. Clearing a flag is a human's
  call at a terminal (`rag ledger-resolve`). There is no MCP tool for it, for
  the same reason there is none for lifecycle.

### The vault CLI runs inside the vault server

`vaultctl` is started by `docker exec`, in a fresh interpreter whose key agent
is empty. So every command that reads or writes the vault — list, query,
ledger, lifecycle, ledger review — runs in the server process as an action
on `control.sock`, as unlock and approve always did. Gate 1 applies as usual;
gate 3 is skipped because a human is at the terminal.

**Where the socket lives is the boundary.** It is on a tmpfs private to the
vault container (`/run/vault`), not on the `./data/vault` bind mount. Since
2026-09-27 the vault and the ingestion worker run as the same uid (1000), so
file permissions no longer separate them; the mount does. The worker needs
the vault's files, never its socket, and a socket on the shared directory would
be reachable from the parse worker — the process that reads untrusted files —
while the vault is unlocked. Nothing is widened for the one caller that does
reach it: anything that can `docker exec` into `mcp-vault` could already
approve a model's pending request, or read the server's memory outright.

**Re-reading filed receipts** (`rag receipts-reread`) is the one path that
decrypts an original outside a query. The ingestion worker holds the key,
decrypts each original into a `0700` directory on `/dev/shm` (memory, not disk),
and hands it to the keyless parse worker exactly like an inbox drop; the
plaintext is deleted when the batch finishes. The key-holder still never
parses.

### Network segmentation

`mcp-vault` is deliberately **not** on `llm-net`. It sits on `vault-net`, a
bridge carrying exactly two containers: `open-webui` and `mcp-vault`.

The reason is that every container on a bridge shares a broadcast domain, and
Docker's default capability set includes `NET_RAW`. A compromised peer could
therefore ARP-spoof its way onto a path it is not part of — and the peer most
likely to be compromised is `mcp-server`, because parsing untrusted open-tier
documents is its whole job. Left on the same bridge it could have sat between
`open-webui` and `mcp-vault` and read the identity assertion, or the contents
of a reply to a request you had legitimately approved.

Segmenting is a stronger guarantee than encrypting traffic the attacker can
still see, and it costs no certificates.

**The assertion is not secret from `mcp-server`.** Open WebUI attaches it to
every tool-server connection (`utils/tools.py`, 0.13.0) and to every
llama-server request, so `mcp-server` receives a valid one each turn without
spoofing anything. `identity.verify` checks signature, issuer, `exp`, email
and role — not audience, and not single use — so any holder can present it
until it expires (300 s). Open WebUI mints one token per user, not per
destination, so an audience claim is not available to check. Reachability is
therefore the control: **no container other than `open-webui` and
`mcp-vault` may join `vault-net`**, and neither may lend its network
namespace (`network_mode: container:`). Approval (gate 3) still stands behind
this, but it should not be the only thing.

Since 2026-11-07 `vault-net` is `internal` (no gateway: `mcp-vault` has no
route off the host), `mcp-vault` publishes no host port and runs with
`cap_drop: [ALL]` and `no-new-privileges`, and `make up` fails if
`~/Dev/LLM/scripts/check-vault-net.sh` does. The host itself can still reach
`mcp-vault` on its bridge IP; on the host the boundary is the docker group and
`.env.vault` (mode 600, the JWT secret), not the network. `mcp-vault` makes no outbound network
calls and `vaultctl` reaches it over `control.sock` from inside the same
container, so it loses nothing by being unreachable from everything else.

`mcp-server` and `ingestion-worker` additionally run with
`cap_drop: [NET_RAW]`, which removes the spoofing primitive from the two
containers that touch untrusted input.

Verified by connecting from inside the containers: `mcp-server` cannot resolve
`mcp-vault`, and cannot reach it by raw IP either — the packets are dropped
between bridges, so this is isolation and not merely a missing DNS record.

> **TLS is not used on any of these hops, on purpose.** Everything is bound to
> `127.0.0.1`, so nothing crosses a wire. Capturing on loopback requires
> `CAP_NET_RAW`, i.e. root, which is already out of scope above. This changes
> the moment anything binds off-loopback — then TLS is mandatory, terminated by
> a reverse proxy at the edge rather than per-service on the bridge. Note that
> `AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL` is `True` in the Open WebUI image,
> so it verifies tool-server certificates; a self-signed cert must be trusted
> inside that container, and setting the flag to `false` to "make it work"
> buys encryption without authentication, which does not stop the MITM the TLS
> was for.

### Approved clients of the open tier

`mcp-server` serves only clients named in `MCP_CLIENT_TOKENS`
([ADR-033](decisions.md#adr-033-the-open-tier-mcp-server-takes-only-approved-clients)):
`open-webui` and `claude-code` today. Each sends its own token as
`Authorization: Bearer`; anything else gets a 401 from
[app/mcp_auth.py](../app/mcp_auth.py) before the MCP app sees the request.
Before this, the only boundary was the `127.0.0.1` port binding, which kept
the LAN out and let everything else in: every process on the host, every
container on `llm-net`, and a browser page that rebinds a name to localhost.

- **Fails closed.** Unset, every request is refused; a malformed entry stops
  the server at startup, so a typo cannot quietly drop a client or let one in.
- **One token per client**, so revoking Claude Code does not re-key Open
  WebUI, and the log names who was refused.
- **Not the identity assertion.** Open WebUI forwards that to every tool
  server, so it identifies a user, not a client, and any server could replay
  it. The client token is sent only to `mcp-server`.
- **Qdrant is keyed too.** Without that the gate is decoration: anything on
  `llm-net` could read the collection directly. The worker holds the
  read-write key; `mcp-server` and `rag-admin` the read-only one, which gets
  403 on any write. Compose refuses to start without both keys.
- **Each container gets only its own variables.** `mcp-server` and
  `rag-admin` list theirs instead of reading `.env`; the vault's settings are
  in `.env.vault`, which only `mcp-vault` reads.
- **What it does not do:** pick models. Every preset with the tool attached
  shares Open WebUI's token, so which Open WebUI models may search is still
  per-preset tool scoping. And a process running as you can read the tokens
  out of `.env` or `~/.claude.json`.

### Qdrant's container

Qdrant holds every open-tier chunk in plaintext, so a compromise of it is a
compromise of the open tier. It runs the Docker Hardened Image
(`dhi.io/qdrant`, [ADR-034](decisions.md#adr-034-qdrant-runs-the-docker-hardened-image)):
the Qdrant binary and its libraries, no shell, no package manager. An
attacker who gets code execution inside finds nothing to run. Around it:
uid 1000, a read-only root filesystem, every capability dropped,
`no-new-privileges`, no host port, keys required (ADR-033), and telemetry
off, so it makes no outbound calls.

The cost is that nothing can be run inside it: no healthcheck and no
`docker exec qdrant` debugging. `check-vault-net.sh` probes it from a
throwaway container that joins its network namespace (which sees exactly
what Qdrant sees) and treats a probe that fails to run as unproven, not as
unreachable.

### Tenants of a shared Qdrant

With `QDRANT__SERVICE__JWT_RBAC` on, Qdrant also accepts HS256 tokens signed
with its main key, each confined to the collections it names
([ADR-035](decisions.md#adr-035-tenants-share-one-qdrant-each-confined-by-qdrant-to-their-own-collections)).
That is how other people's MCP servers can share this Qdrant without seeing
each other's data, or this install's. The boundary is Qdrant's check, not
this code's. Every refusal listed in the ADR was confirmed against a real
server with a real token.

- *Who can mint:* only the main key's holder (this install's worker). Qdrant
  rejects tokens signed with the read-only key, which the readers hold.
- *Revocation:* each token is tied to a row in `rag_tenants` by a
  `value_exists` claim. `rag tenant-revoke` kills one tenant's tokens without
  touching anyone else's. A lost registry fails closed.
- *Expiry:* every token issued here has one, because Qdrant honours a token
  without `exp` indefinitely.
- *The network:* nothing here exposes Qdrant beyond `llm-net` yet. A remote
  tenant needs TLS or an encrypted link; `rag doctor` flags a key sent over
  plain http to a non-local host.

### The admin dashboard

`rag-admin` ([ADR-031](decisions.md#adr-031-a-read-only-admin-dashboard-in-the-browser-not-in-open-webui))
is a read-only browser dashboard on `127.0.0.1:8090`. What bounds it:

- **Nothing it can write.** `data/state` is mounted read-only and Qdrant is
  reached with the read-only key. No vault mount, not on `vault-net`, imports
  nothing from `app/vault/`.
- **Open tier only**, filtered in `app/report.py` rather than trusted to the
  data: `rag.db` records vault inbox sources and their run errors, and those
  are dropped before rendering.
- **Its own secret.** `REPORT_TOKEN`, at least 32 characters or every page
  answers 404. The browser holds an HMAC of it, never the token, in an
  `HttpOnly`, `SameSite=Strict` session cookie. Not Open WebUI's identity
  assertion, which every tool server receives and could replay.
- **Loopback and a pinned Host header.** Published on `127.0.0.1` only, and
  the app refuses any Host but `127.0.0.1`/`localhost`. A DNS-rebinding page
  would arrive under its own name and without the cookie.
- **A strict CSP:** `script-src 'self'` with no inline script,
  `frame-ancestors 'none'`, `default-src 'none'`.

It is deliberately not an Open WebUI Function: those run in the container
that holds the identity-signing secret, so `~/Dev/LLM` keeps them off.

Other containers on `llm-net` can reach `rag-admin:8080`. The token is what
stops them: they can send any Host header they like, so the Host check guards
against browsers, not containers.

### Backups

`rag backup` ([ADR-032](decisions.md#adr-032-backups-a-local-bundle-then-restic-to-destinations-assumed-hostile))
copies every store to `data/backups/` and then, with restic, off the
machine. What bounds it:

- **No key in a bundle.** The vault is copied as ciphertext, with the salt it
  needs and without the passphrase. Taking a bundle never unlocks anything;
  `rag backup-verify VAULT=1` derives a key from a typed passphrase in the CLI
  process, on a temporary copy, and discards it.
- **Nothing leaves unencrypted.** The only off-machine path is restic, which
  encrypts and authenticates on this host. There is no rsync mode.
- **Destinations are assumed hostile.** The NAS gets no updates. It can read
  nothing (restic), forge nothing (restic's MACs), and quietly delete
  snapshots only until the next run notices (the rollback check). It holds no
  credential for this machine, is mounted `noexec,nosuid,nodev`, and restic
  never runs as root against it.
- **Two passwords live off this machine too:** the restic password
  (`~/.config/rag-backup/restic-password`) and the vault passphrase. Neither
  is inside a backup, so losing them makes every backup useless.

Not defended against: malware on this host, which holds the restic password
and can delete the NAS repo. That is what the unplugged USB copy is for.

## The three gates

All in one place, [app/vault/service.py](../app/vault/service.py), applied in
order by `_gate()`. Every model-initiated read of vault data passes all three.

### Gate 1 — the vault is unlocked

Checked first, so a sealed vault never reveals whether an identity would have
been accepted.

The key exists only in `mcp-vault`'s memory, derived by Argon2id from a
passphrase, with a TTL after which it is wiped. It is never written to disk, an
environment variable, or a config file.

**`make unlock` reaches that specific process over a Unix socket**
([app/vault/control.py](../app/vault/control.py)), not HTTP. An unlock endpoint
would be reachable from every container on `llm-net`, including Open WebUI —
handing a model a way to try passphrases. A one-shot container cannot unlock
the vault either: it would derive a key into its own memory and exit.

The passphrase is read only from a TTY. It is deliberately not accepted from a
flag, a file or an environment variable. **That is the mechanism that stops a
model unlocking the vault: a model has no terminal.**

### Gate 2 — verified identity

Identity comes from Open WebUI's **signed HS256 assertion**
(`FORWARD_USER_INFO_HEADER_JWT_SECRET`), verified against a shared secret in
[app/vault/identity.py](../app/vault/identity.py).

The plaintext `X-OpenWebUI-User-Email` / `-Name` / `-Role` headers are **not**
identity. Anything that can reach port 8001 can set them.

`chat_id` comes from a plaintext header. It binds an approval to one
conversation, and a call without one is refused; `message_id` is recorded for
the audit log and the approval prompt but is not matched on. A forged value
can make an approval harder to obtain, never easier.

**A verified call must also carry a chat id**
([ADR-038](decisions.md#adr-038-the-vault-answers-only-calls-that-carry-a-chat-id)),
or it gets `CHAT_REQUIRED` and an audit row naming the principal. Open WebUI
0.14's `/api/v1/mcp/{server_id}` relays tool calls for any signed-in session
with a valid assertion and no chat. The check relies on the header being
*absent* there, not on it being trusted when present: Open WebUI builds the
outgoing headers on that route, its caller cannot add one, and nothing else on
`vault-net` can reach the vault. Custom headers on the `rag_vault` connection
would undo that reasoning, so recheck it before adding any.

`/api/v1/mcp` with a `turn` parameter is not blocked. It replays a live chat
turn with that chat's real id, so it needs a chat that already has the vault
tools, and it still needs gate 3.

With `VAULT_JWT_SECRET` unset, no caller's identity can be verified and every
model-initiated vault call is denied. `make doctor` warns about this; it is the
safe direction, so it is a warning and not a hard failure.

### Gate 3 — a human approved *this* request

A grant is bound to `(subject, chat_id, query_hash)` and is **single-use**.
The first call returns an approval code instead of data:

```
make approve CODE=123456
```

The grant runs on two clocks. Before approval it expires in
`VAULT_GRANT_TTL_SECONDS` (120s) -- short on purpose, so a request a human has
not looked at does not sit around waiting to be rubber-stamped. Once approved,
the clock restarts for `VAULT_REDEEM_TTL_SECONDS` (300s), because the owner has
now made a decision and needs time to act on it.

A single clock from creation made approvals unredeemable in practice: by the
time the confirmation prompt had been read and `yes` typed, too little of the
window remained to re-ask in, and the grant expired between the approval and
the redemption.

You approve, then ask again in the same chat and that turn is released. The
binding stops at the chat deliberately: Open WebUI mints a new `message_id`
every turn, and the approval is typed after the turn that triggered it has
already ended, so a message binding could never be redeemed at all.

The prompt prints the principal, the tool, the chat and message, and **every
argument of the call**, with the query first, then requires the word `yes`
typed in full. A reflexive y/n is no defence against a prompt-injected model,
which is the one thing this gate exists to catch — and neither is a prompt that
buries what was asked behind boilerplate, which is why the ordering is
deliberate rather than alphabetical.

The `PENDING_APPROVAL` response hands the caller those same arguments back as
`retry_with`, because the hash it is bound to is opaque and a caller that has
to guess what it asked a turn ago will guess wrong. That echo **widens
nothing**: the hash, the single use, the chat scope and both clocks are
unchanged, and a reworded retry still mints a fresh request needing its own
approval. See [ADR-022](decisions.md#adr-022-the-pending-response-echoes-the-call-it-covers).

The CLI path (`make vault-query`) skips **only** gate 3, because a human is
already at the terminal. It does not skip gate 1.

**Claude Code gets no exemption.** It is a model, so it passes all three
exactly as Open WebUI does.

### `fetch_context` is gated identically

Returning the chunks around a hit returns vault chunk text, so it runs the same
three gates and needs its own approval. An approval for the search does not
release it. Otherwise a whole document could be walked out one neighbour at a
time on the strength of a single approved query.

### There is no lifecycle tool

Retraction decides what the system believes is true. That is a human's call,
made at a terminal. No MCP tool on either server can flag, retract or restore a
document — `test_model_cannot_change_what_counts_as_true` asserts it.

## Why sensitive data never reaches Qdrant

A vector cannot be encrypted and remain searchable. Encrypting a payload while
leaving its vector searchable protects the wrong half.

Embedding inversion attacks (Vec2Text and successors) reconstruct the large
majority of short source texts from their embeddings. A receipt's vector in
Qdrant leaks the receipt, whatever the payload says. So sensitive documents get
no Qdrant point at all.

Semantic search still works in the vault: vectors are stored as BLOBs inside
the encrypted database and brute-forced in memory while unlocked. At ~10k
chunks × 384 float32 that is ~15 MB and sub-millisecond, which comfortably
covers six figures of chunks. FTS5 rides along for keyword search, and the
ledger answers aggregation in exact SQL.

No ANN index on the vault side, deliberately: an on-disk ANN structure is one
more thing holding derived plaintext.

## Defence in depth around the tier boundary

Routing is declarative — the domain decides the tier, never the content. But
misfiling happens, so:

1. `tier_of()` **raises** on an unknown domain rather than defaulting. A typo
   that silently became open-tier would write a plaintext vector.
2. Every open-tier document is scanned before embedding for Luhn-valid card
   numbers, SSN/IBAN/routing/account shapes, key and token prefixes, and
   co-occurring financial vocabulary. A hit means **quarantine, not index**.
   Only inbox files are moved; a file in a source indexed where it lies is
   recorded and left alone, so no second copy of it is made (ADR-041).
3. Vault-tier text is **redacted** before embedding. The vault is encrypted
   anyway, but a secret that never enters a vector is one fewer thing to reason
   about.
4. Findings never echo the live secret, so the quarantine queue and the logs do
   not become a second copy of it.

Card numbers are Luhn-checked so ordinary order numbers do not flood the queue
into noise. This catches formatted identifiers, not "my password is hunter2" in
prose — it is a backstop for misfiling, not a classifier.

## Encryption details

| What | How |
|---|---|
| `vault.db` | SQLCipher, AES-256, page-level, `PRAGMA key = "x'<hex>'"` |
| Key derivation | Argon2id from the passphrase (memory/time cost configurable; capped low in tests) |
| Original files | AES-256-GCM per-blob in `data/vault/blobs/` |
| Subkeys | HKDF from the master key |
| Key lifetime | Memory only, TTL-bounded, wiped on lock or expiry |

`blobs.consume()` deletes the plaintext original after encrypting it, so
ingesting a receipt from the inbox does not leave a cleartext copy behind.

## Audit

Every access attempt is recorded — allowed, denied, or pending — with the
principal, tool, transport, chat and message ids, query hash and row count.
Denials are recorded too, including denials that happened because the vault was
sealed.

```bash
make vault-audit N=50
```

The query itself is stored as a hash, not as text, so the audit log is not a
second unencrypted copy of what you searched for.

## Verifying it still holds

[tests/test_security.py](../tests/test_security.py) is 29 tests and every one
asserts that something is **refused**. A regression there does not break a
feature; it silently exposes financial and personal data. Each failure mode
gets its own case.

```bash
make test
.venv/bin/python -m pytest tests/test_security.py -q     # just these
```
