"""Control-plane CLI.

argparse rather than typer: a handful of subcommands does not justify another
dependency in an image that will carry Playwright in Phase 2.

Querying the open tier here goes straight to Qdrant rather than through MCP, so
it still works when the servers are down.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import logging
import shlex
import shutil
import sys
from pathlib import Path

import yaml

from app import documents
from app.config import settings
from app.domains import DOMAIN_TIERS, Tier, UnknownDomainError, domains_in, tier_of
from app.pipeline import embedder, qdrant_store, state, sync
from app.pipeline.extract import transcribe
from app.sources import INBOX, Source, SourceConfigError, all_sources
from app.vault.crypto import WrongPassphrase
from app.vault.keyagent import AGENT

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("ingest")

OK, WARN, BAD = "ok", "warn", "FAIL"


def _snippet(text: str, width: int = 260) -> str:
    """One-line preview: chunks carry newlines and a heading breadcrumb."""
    flat = " ".join(text.split())
    return flat[:width] + ("..." if len(flat) > width else "")


def _print_rows(rows: list[tuple[str, str, str]]) -> None:
    for status, label, detail in rows:
        marker = {OK: "  ok  ", WARN: " warn ", BAD: " FAIL "}[status]
        print(f"[{marker}] {label:<26} {detail}")


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------

# Hostnames a Qdrant key may be sent to over plain http without crossing a network.
LOCAL_HOSTS = {"qdrant", "localhost", "127.0.0.1", "::1"}
TOKEN_RENEW_DAYS = 14


def _qdrant_access_rows(now: float | None = None) -> list[tuple[str, str, str]]:
    """What the configured Qdrant key is, and whether it is about to stop working."""
    import time
    from datetime import datetime, timezone
    from urllib.parse import urlsplit

    rows: list[tuple[str, str, str]] = []
    now = time.time() if now is None else now
    claims = qdrant_store.token_claims()
    if claims is None:
        detail = "API key" if settings.qdrant_api_key else "no key"
        rows.append((OK, "qdrant access", f"{detail} (not a tenant token)"))
    else:
        scope = claims.get("access")
        if isinstance(scope, list):
            names = ", ".join(f"{a.get('collection')}:{a.get('access')}" for a in scope)
            label = f"tenant token for {names}"
        else:
            label = f"token with global access {scope!r}"
        exp = claims.get("exp")
        if exp is None:
            rows.append((WARN, "qdrant access", f"{label}; NEVER expires -- ask for one that does"))
        else:
            when = datetime.fromtimestamp(exp, timezone.utc).date().isoformat()
            left = (exp - now) / 86400
            if left <= 0:
                rows.append((BAD, "qdrant access", f"{label}; EXPIRED {when}"))
            elif left < TOKEN_RENEW_DAYS:
                rows.append((WARN, "qdrant access", f"{label}; expires {when}, ask for a new one"))
            else:
                rows.append((OK, "qdrant access", f"{label}; expires {when}"))

    url = urlsplit(settings.qdrant_url)
    if settings.qdrant_api_key and url.scheme == "http" and url.hostname not in LOCAL_HOSTS:
        rows.append(
            (WARN, "qdrant transport",
             f"key sent in clear to {url.hostname}; use https unless the link is already encrypted")
        )
    return rows


def cmd_doctor(args) -> int:
    import platform

    rows: list[tuple[str, str, str]] = []
    failed = False

    rows.append((OK, "architecture", f"{platform.machine()} / python {platform.python_version()}"))

    try:
        client = qdrant_store.get_client()
        version = client.info().version if hasattr(client, "info") else "?"
        rows.append((OK, "qdrant", f"reachable at {settings.qdrant_url} (v{version})"))
        try:
            qdrant_store.verify_fingerprint()
            rows.append((OK, "embedding fingerprint", f"{settings.embed_model} / {settings.embed_dim}d"))
        except qdrant_store.FingerprintMismatch as exc:
            rows.append((BAD, "embedding fingerprint", str(exc)[:96]))
            failed = True
    except Exception as exc:  # noqa: BLE001
        rows.append((BAD, "qdrant", f"unreachable: {type(exc).__name__}: {exc}"))
        failed = True

    access_rows = _qdrant_access_rows()
    rows.extend(access_rows)
    failed = failed or any(status == BAD for status, _, _ in access_rows)

    if shutil.which("pdftotext"):
        rows.append((OK, "pdftotext", shutil.which("pdftotext")))
    else:
        rows.append((WARN, "pdftotext", "missing; PDFs will fail (install poppler-utils)"))

    try:
        embedder.count_tokens("warm")
        rows.append((OK, "model cache", str(settings.fastembed_cache_path)))
    except Exception as exc:  # noqa: BLE001
        rows.append((BAD, "model cache", f"{type(exc).__name__}: {exc}"))
        failed = True

    try:
        state.init()
        rows.append((OK, "state db", str(settings.state_db_path)))
    except Exception as exc:  # noqa: BLE001
        rows.append((BAD, "state db", f"not writable: {exc}"))
        failed = True

    # Every configured path must exist and be non-empty. This is the check that
    # catches the failure mode the sweep guards against: a source pointing at
    # nothing looks identical to a source whose files were all deleted.
    try:
        sources = all_sources()
    except SourceConfigError as exc:
        rows.append((BAD, "sources.yaml", str(exc)[:96]))
        _print_rows(rows)
        return 1

    for source in sources:
        if source.path is None:
            continue
        if not source.path.exists():
            rows.append((BAD, f"source {source.id}", f"{source.path} does not exist"))
            failed = True
        elif not any(source.path.rglob("*")):
            rows.append((WARN, f"source {source.id}", f"{source.path} is empty"))
        else:
            files, complete = sync.enumerate_files(source)
            rows.append(
                (OK if complete else BAD, f"source {source.id}",
                 f"{len(files)} file(s), {source.domain} -> {source.tier.value}")
            )
            failed = failed or not complete

    # No MCP_CLIENT_TOKENS row here: this container is not given the client
    # tokens (ADR-037), so it would always read as unset. `make doctor` asks
    # mcp-server itself (`python -m app.mcp_auth`).

    try:
        from app.vault import control

        reply = control.send({"action": "status"})
        status = reply.get("status", {})
        rows.append(
            (OK, "vault", f"{'unlocked' if status.get('unlocked') else 'sealed'}; "
                          f"identity {'configured' if status.get('identity_configured') else 'NOT configured'}")
        )
        if not status.get("identity_configured"):
            rows.append((WARN, "VAULT_JWT_SECRET", "unset; every model-initiated vault call will be denied"))
    except control.ControlForbidden:
        # Expected: this container is unprivileged and the socket belongs to
        # the vault server's user. Not a warning -- nothing is wrong.
        rows.append((OK, "vault", "not readable from here (by design); use `make vault-status`"))
    except Exception as exc:  # noqa: BLE001
        rows.append((WARN, "vault", f"control socket unavailable: {exc}"))

    with state.reader() as conn:
        counts = state.count_by_status(conn)
        pending = len(state.open_quarantine(conn))
    if counts.get(state.OCR_REQUIRED):
        rows.append((WARN, "ocr backlog", f"{counts[state.OCR_REQUIRED]} document(s) have no text layer"))
    if pending:
        rows.append((WARN, "quarantine", f"{pending} document(s) awaiting review (make review-quarantine)"))

    rows.extend(_backup_rows())
    failed = failed or any(r[0] == BAD for r in rows if r[1].startswith("backup"))

    _print_rows(rows)
    return 1 if failed else 0


def _backup_rows() -> list[tuple[str, str, str]]:
    with state.reader() as conn:
        overview = state.backup_overview(conn)
    if not any(b["kind"] == state.BACKUP_LOCAL for b in overview):
        return [(WARN, "backup local", "never run -- `rag backup` (ADR-032)")]
    rows = []
    for b in overview:
        level = {"ok": OK, "warn": WARN, "bad": BAD}[b["level"]]
        when = f"{b['age_days']:.1f} days ago" if b["age_days"] is not None else "never"
        detail = f"last good {when}" + (f"; {b['why']}" if b["why"] else "")
        rows.append((level, f"backup {b['target']}", detail))
    return rows


# --------------------------------------------------------------------------
# ingest / reindex
# --------------------------------------------------------------------------


def _select(args) -> list[Source]:
    sources = all_sources()
    if getattr(args, "source", None):
        sources = [s for s in sources if s.id == args.source]
        if not sources:
            raise SystemExit(f"No source with id {args.source!r}")
    if getattr(args, "domain", None):
        sources = [s for s in sources if s.domain == args.domain]
    return sources


def _unlock_for_vault_sources(sources: list[Source]) -> None:
    """Derive the vault key in this process, from a passphrase typed here.

    The worker runs as its own container, so `make unlock` -- which reaches the
    vault *server* over the control socket -- leaves this process's key agent
    empty. Without this, a vault-tier source queues as sealed no matter what
    the server knows.

    The passphrase is prompted for rather than fetched, on purpose. The key
    never travels over the socket, so nothing that can open that socket gains
    the ability to decrypt the vault, and the rule that holds the whole design
    up still holds: a passphrase is typed at a terminal, and a model has no
    terminal.

    The cost is that vault-tier sources cannot be ingested by a scheduled run.
    They queue, and the next interactive `make ingest` picks them up. Open-tier
    sources are unaffected and still run unattended.
    """
    if not any(s.is_vault for s in sources):
        return
    if AGENT.is_unlocked():
        return
    if not sys.stdin.isatty():
        logger.info(
            "Vault-tier sources present but no terminal to unlock with; they will queue. "
            "Run `make ingest` interactively to take them."
        )
        return

    vault_ids = ", ".join(s.id for s in sources if s.is_vault)
    print(f"Vault-tier sources in this run: {vault_ids}")
    passphrase = getpass.getpass("Vault passphrase (blank to skip and queue them): ")
    if not passphrase:
        print("Skipped. Vault sources will queue.")
        return
    try:
        AGENT.unlock(passphrase)
    except WrongPassphrase as exc:
        raise SystemExit(str(exc)) from None


def _run(sources: list[Source], *, force: bool, dry_run: bool) -> int:
    run_id = state.new_run_id()
    qdrant_store.init_collection()

    # Open-tier sources first, and the vault unlocked only after them. Open-tier
    # extraction runs in this process -- pdftotext output, Pillow for page
    # transcription -- so a parser exploit there would run inside the key
    # holder if the key were already in memory. Vault sources parse in the
    # keyless child and need the key only to write. The cost is that the
    # passphrase prompt comes after the open-tier work rather than before it.
    ordered = [s for s in sources if not s.is_vault] + [s for s in sources if s.is_vault]

    with sync.sync_lock():
        with state.writer() as conn:
            state.start_run(conn, run_id, [s.id for s in sources])

        results = []
        prompted = False
        try:
            for source in ordered:
                if source.is_vault and not dry_run and not prompted:
                    # Once per run: a blank answer queues every vault source.
                    _unlock_for_vault_sources(ordered)
                    prompted = True
                logger.info("Syncing %s (%s -> %s)", source.id, source.domain, source.tier.value)
                results.append(sync.sync_source(source, run_id, force=force, dry_run=dry_run))
        finally:
            AGENT.lock()

        errors = [r for r in results if r.error]
        with state.writer() as conn:
            state.finish_run(conn, run_id, "error" if errors else "ok",
                             "; ".join(r.error for r in errors if r.error))

    _print_results(run_id, results)
    return 1 if errors else 0


def _print_results(run_id: str, results: list) -> None:
    print(f"\nrun {run_id}")
    for result in results:
        print(
            f"  {result.source_id:22s} seen={result.docs_seen:<4} indexed={result.docs_indexed:<4} "
            f"skipped={result.docs_skipped:<4} chunks+={result.chunks_upserted:<5} "
            f"chunks-={result.chunks_deleted:<4}"
        )
        for label, count in (("quarantined", result.quarantined), ("ocr_required", result.ocr_required),
                             ("queued(sealed)", result.queued_sealed),
                             ("skipped(retracted)", result.skipped_retracted),
                             ("empty (nothing to index)", result.docs_empty),
                             ("pages flagged for review", result.flagged_pages),
                             ("receipts read", result.receipts_read),
                             ("receipts needing review (rag ledger-review)", result.receipts_flagged),
                             ("pages read by the vision model", result.pages_transcribed),
                             ("of those, rejected: numbers not in the text layer", result.pages_rejected),
                             ("failed", result.failed)):
            if count:
                print(f"      {label}: {count}")
        if result.error:
            print(f"      ERROR: {result.error}")
        for note in result.notes[:5]:
            print(f"      note: {note}")


def cmd_ingest(args) -> int:
    return _run(_select(args), force=args.force, dry_run=args.dry_run)


def cmd_receipts_reread(args) -> int:
    """Read filed receipts again from their encrypted originals (see
    sync.reread_receipts). Needs the key to decrypt them, so it prompts for the
    passphrase exactly as a vault ingest does."""
    from app.receipts import RECEIPT_DOMAINS

    marker = Source(id="receipts (re-read)", type=INBOX, domain=sorted(RECEIPT_DOMAINS)[0],
                    path=settings.inbox_path)
    _unlock_for_vault_sources([marker])
    if not AGENT.is_unlocked():
        raise SystemExit("The originals are encrypted; nothing was re-read without the key.")
    run_id = state.new_run_id()
    with sync.sync_lock():
        result = sync.reread_receipts(run_id, uri=args.uri)
    _print_results(run_id, [result])
    return 1 if result.failed else 0


_COMPARED_FIELDS = ("txn_date", "merchant", "amount_cents", "currency", "category",
                    "payment_method", "description", "needs_review")


def _compared_value(field: str, value):
    if field == "amount_cents" and isinstance(value, int):
        return f"{value / 100:.2f}"
    return "" if value is None else str(value)


def _line_items(raw) -> list[tuple[str, int | None]]:
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return []
    return [
        (" ".join(str(i.get("description") or "").split()), i.get("amount_cents"))
        for i in items if isinstance(i, dict)
    ] if isinstance(items, list) else []


def cmd_receipts_compare(args) -> int:
    """Read filed receipts with the configured vision model and print each
    reading beside the ledger row it would replace. Writes nothing (see
    sync.compare_receipts); `make receipts-compare MODEL=...` picks the model."""
    from app.receipts import RECEIPT_DOMAINS

    marker = Source(id="receipts (compare)", type=INBOX, domain=sorted(RECEIPT_DOMAINS)[0],
                    path=settings.inbox_path)
    _unlock_for_vault_sources([marker])
    if not AGENT.is_unlocked():
        raise SystemExit("The originals are encrypted; nothing was read without the key.")
    print(f"Reading with {settings.vision_model}; the ledger is not changed.\n")
    with sync.sync_lock():
        entries = sync.compare_receipts(uri=args.uri)

    same = differ = failed = 0
    seconds: dict[str, list[float]] = {}
    for entry in entries:
        kind = "text" if entry["input"] == "text" else "image"
        print(f"== {entry['uri']}  ({entry['input'] or '?'}, {entry['seconds']} s)")
        if entry["read"] is None:
            failed += 1
            print(f"   NOT READ: {entry['error']}\n")
            continue
        seconds.setdefault(kind, []).append(entry["seconds"])
        filed = entry["filed"][0] if entry["filed"] else {}
        if filed and (filed.get("review_notes") or "").startswith("resolved by hand"):
            print("   filed row was resolved by hand: treat it as the right answer")
        if filed:
            print(f"   filed by {filed.get('extracted_by')}")
        changed = [
            f for f in _COMPARED_FIELDS
            if _compared_value(f, filed.get(f)) != _compared_value(f, entry["read"].get(f))
        ]
        if not changed:
            same += 1
            print("   same on every compared field")
        else:
            differ += 1
            width = max(len(f) for f in changed)
            for f in changed:
                print(f"   {f:<{width}}  filed: {_compared_value(f, filed.get(f)) or '-':<30}"
                      f"  new: {_compared_value(f, entry['read'].get(f)) or '-'}")
        # As returned by each model, before parsing: "-" is null, i.e. the
        # model said it was not printed.
        print("   raw      " + "  ".join(f"{f:>10}" for f in sync.RECEIPT_SUM_FIELDS))
        for label, sums in (("filed", entry["filed_sums"]), ("new", entry["read_sums"])):
            if sums:
                print(f"   {label:<8} " + "  ".join(
                    f"{sums.get(f) if sums.get(f) is not None else '-':>10}" for f in sync.RECEIPT_SUM_FIELDS
                ))
            else:
                print(f"   {label:<8} (no stored reading)")
        if filed.get("review_notes") != entry["read"].get("review_notes"):
            print(f"   filed review notes: {filed.get('review_notes') or '-'}")
            print(f"   new review notes:   {entry['read'].get('review_notes') or '-'}")
        # Line items are compared as (description, amount), so a dropped or
        # merged line shows up as exactly which line it was.
        old_items, new_items = (_line_items(r.get("line_items")) for r in (filed, entry["read"]))
        for label, items in (("only filed", [i for i in old_items if i not in new_items]),
                             ("only new  ", [i for i in new_items if i not in old_items])):
            for description, amount in items:
                print(f"   {label}  {_compared_value('amount_cents', amount) or '?':>9}  {description}")
        print()

    print(f"{len(entries)} receipt(s): {same} same, {differ} different, {failed} not read.")
    for kind, values in sorted(seconds.items()):
        values.sort()
        print(f"  {kind}: median {values[len(values) // 2]} s over {len(values)}")
    return 1 if failed else 0


def cmd_reindex(args) -> int:
    sources = [s for s in all_sources() if s.id == args.source_id]
    if not sources:
        raise SystemExit(f"No source with id {args.source_id!r}")
    source = sources[0]
    if not source.is_vault:
        with state.writer() as conn:
            state.mark_for_reembed(conn, source.id)
    return _run(sources, force=True, dry_run=False)


# --------------------------------------------------------------------------
# add
# --------------------------------------------------------------------------


def cmd_add(args) -> int:
    source_file = Path(args.path)
    if not source_file.is_file():
        raise SystemExit(f"{source_file} is not a file")
    try:
        tier = tier_of(args.domain)
    except UnknownDomainError as exc:
        raise SystemExit(str(exc)) from None

    target_dir = settings.inbox_path / args.domain
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / source_file.name

    if args.move:
        shutil.move(str(source_file), target)
    else:
        shutil.copy2(source_file, target)
    print(f"{'Moved' if args.move else 'Copied'} to {target}  (domain={args.domain}, tier={tier.value})")
    if tier is Tier.VAULT:
        print("This is a vault domain: ingestion needs an unlocked vault, and the original "
              "in the inbox will be encrypted into the vault and removed.")
    return _run([s for s in all_sources() if s.id == f"inbox:{args.domain}"],
                force=False, dry_run=False)


# --------------------------------------------------------------------------
# lifecycle
# --------------------------------------------------------------------------


def _resolve_one(conn, uri: str, domain: str | None):
    """Exactly one open-tier document, or a usable error."""
    rows = state.find_by_uri(conn, uri, domain)
    if not rows:
        raise SystemExit(
            f"No open-tier document matches {uri!r}"
            + (f" in domain {domain!r}" if domain else "")
            + ".\nIf it is a vault document, use `make vault-retract` / `make vault-stale`."
        )
    if len(rows) > 1:
        listed = "\n".join(f"  {r['uri']}  ({r['domain']})" for r in rows)
        raise SystemExit(f"{uri!r} matches {len(rows)} documents. Narrow it with DOMAIN=\n{listed}")
    return rows[0]


def _apply(conn, row, lifecycle: str, **fields) -> None:
    """Write a lifecycle change to the state row AND the index, together."""
    state.set_lifecycle(conn, row["doc_id"], lifecycle, **fields)
    if lifecycle == documents.RETRACTED:
        # Deleted, not filtered. "Never returned" then holds because the points
        # are gone, rather than because every query path remembered to exclude
        # them. The state row stays behind as the tombstone.
        qdrant_store.delete_doc(row["doc_id"])
        conn.execute("UPDATE documents SET chunk_count=0 WHERE doc_id=?", (row["doc_id"],))
        # Cached page readings are the document's text too. The request (page
        # numbers only) stays, so a restore reads the same pages again.
        state.delete_transcriptions(conn, row["doc_id"])
    else:
        qdrant_store.set_lifecycle(
            row["doc_id"],
            {
                "lifecycle": lifecycle,
                "lifecycle_reason": fields.get("reason"),
                "lifecycle_set_at": state.utcnow(),
                "superseded_by": fields.get("superseded_by"),
            },
        )


def cmd_supersede(args) -> int:
    with state.writer() as conn:
        old = _resolve_one(conn, args.old, args.domain)
        new = _resolve_one(conn, args.new, args.domain)
        if old["doc_id"] == new["doc_id"]:
            raise SystemExit("OLD and NEW are the same document.")
        _apply(
            conn, old, documents.SUPERSEDED,
            reason=f"replaced by {new['uri']}", superseded_by=new["uri"],
        )
        state.set_lifecycle(conn, new["doc_id"], new["lifecycle"], supersedes=old["uri"])
    print(f"{old['uri']}  ->  superseded by  {new['uri']}")
    print("It is excluded from search by default; pass include_superseded to see it.")
    return 0


def cmd_stale(args) -> int:
    with state.writer() as conn:
        row = _resolve_one(conn, args.uri, args.domain)
        if args.after:
            # Scheduled, not applied. The flip happens on the ingest run that
            # first sees the date has passed, so it is recorded and visible.
            state.schedule_review(conn, row["doc_id"], args.after)
            print(f"{row['uri']}: will be marked stale on or after {args.after}")
            return 0
        _apply(conn, row, documents.STALE, reason=args.reason)
    print(f"{row['uri']}: marked stale. Excluded from search unless include_stale is passed.")
    return 0


def cmd_retract(args) -> int:
    with state.writer() as conn:
        row = _resolve_one(conn, args.uri, args.domain)
        _apply(conn, row, documents.RETRACTED, reason=args.reason)
    print(f"{row['uri']}: retracted. {row['chunk_count']} chunk(s) deleted from the index.")
    print("A tombstone keeps it out of future runs even though the file is still on disk.")
    print(f"To undo: make restore URI={row['uri']} && make ingest FORCE=1")
    return 0


def cmd_restore(args) -> int:
    with state.writer() as conn:
        row = _resolve_one(conn, args.uri, args.domain)
        if row["lifecycle"] == documents.ACTIVE:
            print(f"{row['uri']} is already active.")
            return 0
        was = row["lifecycle"]
        state.set_lifecycle(conn, row["doc_id"], documents.ACTIVE, reason=None)
        state.clear_review(conn, row["doc_id"])
        if was == documents.RETRACTED:
            # The chunks were deleted, so clearing the flag is only half of it:
            # nothing comes back until the file is read again.
            conn.execute("UPDATE documents SET content_hash='' WHERE doc_id=?", (row["doc_id"],))
        else:
            qdrant_store.set_lifecycle(
                row["doc_id"],
                {"lifecycle": documents.ACTIVE, "lifecycle_reason": None,
                 "lifecycle_set_at": state.utcnow(), "superseded_by": None},
            )
    print(f"{row['uri']}: restored to active (was {was}).")
    if was == documents.RETRACTED:
        print("Its chunks were deleted. Run `make ingest` to re-index it.")
    return 0


def cmd_transcribe(args) -> int:
    """Have the vision model read named pages of an open-tier PDF (ADR-030).

    For pages the text layer mangles -- a whitespace-aligned table -- and for
    a scanned document past the automatic page limit. The request is stored,
    so a changed file is read again on the same pages; the named pages' cached
    readings are dropped, so they are read fresh now. Then the document's
    source is ingested, which is where the reading actually happens.
    """
    with state.writer() as conn:
        row = _resolve_one(conn, args.uri, args.domain)
        if not row["uri"].lower().endswith(".pdf"):
            raise SystemExit(f"{row['uri']} is not a PDF; only PDF pages can be transcribed.")
        if row["lifecycle"] in documents.TOMBSTONED:
            raise SystemExit(f"{row['uri']} is retracted. `make restore` it first.")
        if args.clear:
            state.set_transcription_request(conn, row["doc_id"], None)
            print(f"{row['uri']}: request cleared. Pages without a text layer are still read "
                  "automatically; the rest go back to the text layer.")
        else:
            try:
                pages, all_pages = transcribe.parse_pages(args.pages)
            except ValueError as exc:
                raise SystemExit(f"PAGES: {exc}. Use e.g. PAGES=12 or PAGES=3,5-7 or PAGES=all.") from None
            spec = transcribe.format_pages(pages, all_pages)
            state.set_transcription_request(conn, row["doc_id"], spec)
            state.delete_transcriptions(conn, row["doc_id"], None if all_pages else pages)
            print(f"{row['uri']}: page(s) {spec} will be read by {settings.vision_model}, "
                  "about a minute a page on this CPU.")
            print("A reading whose numbers are not all in the page's text layer is rejected "
                  "and the page keeps its pdftotext text (see `rag status`).")
    sources = [s for s in all_sources() if s.id == row["source_id"]]
    if not sources:
        raise SystemExit(f"Source {row['source_id']!r} is not in sources.yaml any more; nothing to ingest.")
    return _run(sources, force=False, dry_run=False)


def cmd_list(args) -> int:
    """Every open-tier document, which is the inventory `status` only counts.

    Open tier only, and it says so: vault documents live in the encrypted
    database and are not readable from here at all. `make vault-list` is their
    equivalent and needs an unlocked vault.
    """
    sql = (
        "SELECT uri, domain, lifecycle, chunk_count, status, flagged_pages, "
        "indexed_at, size_bytes FROM documents"
    )
    where, params = [], []
    if args.domain:
        where.append("domain=?")
        params.append(args.domain)
    if args.match:
        where.append("uri LIKE ?")
        params.append(f"%{args.match}%")
    if not args.all:
        where.append("lifecycle=?")
        params.append(documents.ACTIVE)
    if where:
        sql += " WHERE " + " AND ".join(where)

    with state.reader() as conn:
        rows = conn.execute(sql + " ORDER BY domain, uri", params).fetchall()

    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2, default=str))
        return 0
    if not rows:
        print("No documents match." if (args.domain or args.match) else "Nothing indexed yet.")
        return 0

    width = min(max(len(r["uri"]) for r in rows), 62)
    for row in rows:
        uri = row["uri"] if len(row["uri"]) <= width else "…" + row["uri"][-(width - 1):]
        # Only annotate what is not the ordinary case, so the exceptions are
        # what catches the eye rather than a column of "active" on every line.
        notes = []
        if row["lifecycle"] != documents.ACTIVE:
            notes.append(row["lifecycle"].upper())
        if row["status"] != state.INDEXED:
            notes.append(row["status"])
        if row["flagged_pages"]:
            notes.append(f"{row['flagged_pages']} page(s) flagged")
        suffix = f"  [{', '.join(notes)}]" if notes else ""
        print(f"  {uri:<{width}}  {row['domain']:<10} {row['chunk_count']:>4} chunks"
              f"  {(row['indexed_at'] or '')[:10]}{suffix}")

    total = sum(r["chunk_count"] for r in rows)
    scope = "" if args.all else " active"
    print(f"\n  {len(rows)}{scope} document(s), {total} chunks."
          + ("" if args.all else "  Add --all to include superseded/stale/retracted."))
    return 0


def cmd_lifecycle(args) -> int:
    with state.writer() as conn:
        rows = conn.execute(
            "SELECT uri, domain, lifecycle, lifecycle_reason, lifecycle_set_at, "
            "superseded_by, review_after FROM documents "
            "WHERE lifecycle<>? OR review_after IS NOT NULL ORDER BY lifecycle, uri",
            (documents.ACTIVE,),
        ).fetchall()
        counts = state.count_by_lifecycle(conn)
    if args.json:
        print(json.dumps({"counts": counts, "flagged": [dict(r) for r in rows]},
                         indent=2, default=str))
        return 0
    print("  ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no documents")
    for row in rows:
        detail = row["lifecycle_reason"] or ""
        if row["lifecycle"] == documents.SUPERSEDED and row["superseded_by"]:
            detail = f"-> {row['superseded_by']}"
        elif row["lifecycle"] == documents.ACTIVE and row["review_after"]:
            detail = f"review on {row['review_after']}"
        print(f"  {row['lifecycle']:11s} {row['uri']:48s} ({row['domain']})  {detail}")
    return 0


# --------------------------------------------------------------------------
# query / status
# --------------------------------------------------------------------------


def cmd_query(args) -> int:
    domains = args.domains.split(",") if args.domains else None
    if domains:
        vault = [d for d in domains if tier_of(d) is Tier.VAULT]
        if vault:
            raise SystemExit(
                f"{', '.join(vault)} live in the vault. Use `make vault-query` instead."
            )
    hits = qdrant_store.search(
        args.query, limit=args.limit, domains=domains or domains_in(Tier.OPEN),
        hybrid=not args.dense,
        include_superseded=args.include_superseded,
        include_stale=args.include_stale,
    )
    if args.json:
        print(json.dumps(hits, indent=2, default=str))
        return 0
    if not hits:
        print("no results")
        return 0
    for hit in hits:
        crumb = " > ".join(hit["heading_path"]) if hit["heading_path"] else ""
        flag = "" if hit["lifecycle"] == documents.ACTIVE else f"  [{hit['lifecycle'].upper()}]"
        print(f"\n[{hit['score']:.4f}] {hit['title']}  ({hit['domain']}){flag}")
        print(f"  {hit['citation'] or hit['uri']}  chunk {hit['chunk_index']}"
              + (f"  |  {crumb}" if crumb else ""))
        print(f"  {_snippet(hit['content'])}")
    return 0


_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})


def _squash(text: str) -> str:
    """Compare text regardless of spacing, case and curly quotes.

    Extraction changes move line breaks and spaces (`1–16,OFF` vs `1–16, OFF`)
    without changing what a chunk says, and must not read as a miss.
    """
    return "".join(text.translate(_QUOTES).lower().split())


def cmd_eval(args) -> int:
    """Rank each question's known answer in the open-tier search.

    Measures what a model gets: `search_docs` returns the top 3 by default, so
    hit@3 is the number that matters, and the size of those 3 is what gets
    prefilled. Ranks are searched to `--depth` so a near miss shows as one.
    """
    raw = Path(args.file).read_bytes()
    questions = yaml.safe_load(raw)["questions"]
    rows = []
    for q in questions:
        hits = qdrant_store.search(q["question"], limit=args.depth, domains=domains_in(Tier.OPEN))
        want = _squash(q["expect"])
        rank = next(
            (n for n, h in enumerate(hits, 1) if h["uri"] == q["uri"] and want in _squash(h["content"])),
            None,
        )
        rows.append({"id": q["id"], "rank": rank, "top3_chars": sum(len(h["content"]) for h in hits[:3])})

    total = len(rows)
    summary = {
        "questions": total,
        "hit@1": sum(1 for r in rows if r["rank"] == 1) / total,
        "hit@3": sum(1 for r in rows if r["rank"] and r["rank"] <= 3) / total,
        f"mrr@{args.depth}": sum(1 / r["rank"] for r in rows if r["rank"]) / total,
        "mean_top3_chars": round(sum(r["top3_chars"] for r in rows) / total),
    }
    # Kept so the admin report can chart retrieval over time (ADR-031). The
    # file hash marks where the question set changed, so a jump across it is
    # not mistaken for a retrieval change.
    if not args.no_record:
        with state.writer() as conn:
            state.record_eval(
                conn,
                questions_file=args.file,
                questions_hash=hashlib.sha256(raw).hexdigest(),
                depth=args.depth,
                summary=summary,
                per_question=rows,
            )
    if args.json:
        print(json.dumps({"summary": summary, "questions": rows}, indent=2))
        return 0

    width = max(len(r["id"]) for r in rows)
    for r in rows:
        rank = str(r["rank"]) if r["rank"] else f">{args.depth}"
        print(f"  {r['id']:<{width}}  rank {rank:>4}  top-3 {r['top3_chars']:>5} chars")
    print(
        f"\nhit@1 {summary['hit@1']:.0%}   hit@3 {summary['hit@3']:.0%}   "
        f"mrr@{args.depth} {summary[f'mrr@{args.depth}']:.3f}   "
        f"mean top-3 {summary['mean_top3_chars']} chars   ({total} questions)"
    )
    return 0


def cmd_status(args) -> int:
    payload: dict = {
        "collection": settings.collection_name,
        "embed_model": settings.embed_model,
        "embed_dim": settings.embed_dim,
    }
    try:
        qdrant_store.init_collection()
        payload["open_tier_points"] = qdrant_store.count_points()
        payload["by_domain"] = {
            d: qdrant_store.count_points(qdrant_store.build_filter(domains=[d]))
            for d in domains_in(Tier.OPEN)
        }
    except Exception as exc:  # noqa: BLE001
        payload["qdrant_error"] = str(exc)

    with state.reader() as conn:
        payload["documents_by_status"] = state.count_by_status(conn)
        payload["documents_by_lifecycle"] = state.count_by_lifecycle(conn)
        payload["flagged_pages"] = [dict(r) for r in state.flagged_pages(conn)]
        payload["transcribed_pages"] = state.transcription_counts(conn)
        payload["rejected_transcriptions"] = [dict(r) for r in state.rejected_transcriptions(conn)]
        payload["quarantined_open"] = len(state.open_quarantine(conn))
        payload["sources"] = [dict(r) for r in state.all_sources(conn)]
        payload["last_runs"] = [dict(r) for r in state.last_runs(conn, 5)]
        payload["backups"] = state.backup_overview(conn)

    try:
        from app.vault import control

        payload["vault"] = control.send({"action": "status"}).get("status")
    except control.ControlForbidden:
        payload["vault"] = {"unreadable_here": "run `make vault-status`"}
    except Exception as exc:  # noqa: BLE001
        payload["vault"] = {"error": str(exc)}

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0

    print(f"collection {payload['collection']}  model {payload['embed_model']} "
          f"({payload['embed_dim']}d)")
    print(f"open-tier points: {payload.get('open_tier_points', '?')}")
    for domain, count in (payload.get("by_domain") or {}).items():
        print(f"    {domain:14s} {count}")
    print(f"documents by status: {payload['documents_by_status']}")
    lifecycle = payload["documents_by_lifecycle"]
    print(f"documents by lifecycle: {lifecycle or 'not yet migrated -- run make ingest'}")
    inactive = sum(n for k, n in lifecycle.items() if k != documents.ACTIVE)
    if inactive:
        print(f"  {inactive} not active -- see `make lifecycle`")
    flagged = payload["flagged_pages"]
    if flagged:
        total = sum(r["flagged_pages"] for r in flagged)
        print(f"pages flagged for review: {total} across {len(flagged)} document(s)")
        for row in flagged[:5]:
            print(f"    {row['flagged_pages']:3d}  {row['uri']}  ({row['domain']})")
    transcribed = payload["transcribed_pages"]
    if transcribed:
        print(f"pages read by the vision model: {transcribed}")
        for row in payload["rejected_transcriptions"]:
            print(f"    rejected  {row['uri']} page {row['page']}: {row['detail']}")
    if payload["quarantined_open"]:
        print(f"  !! {payload['quarantined_open']} quarantined document(s) awaiting review")
    vault = payload.get("vault") or {}
    if "unreadable_here" in vault:
        print(f"vault: {vault['unreadable_here']}  (its control socket exists only inside "
              "the vault container, which is the point)")
    elif "error" in vault:
        print(f"vault: unavailable ({vault['error']})")
    else:
        print(f"vault: {'unlocked' if vault.get('unlocked') else 'SEALED'}  "
              f"docs={vault.get('documents','?')} chunks={vault.get('chunks_by_domain','?')} "
              f"ledger={vault.get('ledger_rows','?')} needs_review={vault.get('needs_review','?')}")
    backups = payload["backups"]
    if backups:
        print("backups: " + "  ".join(
            f"{b['target']} {b['status']}"
            + (f" {b['age_days']:.1f}d ago" if b["age_days"] is not None else "")
            + (" !!" if b["level"] != "ok" else "")
            for b in backups
        ))
    else:
        print("backups: none recorded -- `rag backup`")
    print("\nsources:")
    for row in payload["sources"]:
        print(f"  {row['source_id']:22s} {row['last_status'] or '-':8s} "
              f"seen={row['docs_seen']} last={row['last_finished_at'] or '-'}")
    return 0


def cmd_rebuild_index(args) -> int:
    if not args.yes:
        print("This drops the Qdrant collection and re-embeds every open-tier document.")
        print("The vault is NOT touched.")
        if input("Type 'rebuild' to continue: ").strip() != "rebuild":
            print("aborted")
            return 1
    if qdrant_store.is_tenant():
        # A tenant token cannot drop a collection, so empty it instead. That
        # keeps the vector size the admin created it with, so the model must
        # still match: check before deleting anything (ADR-035).
        try:
            qdrant_store.verify_fingerprint()
        except qdrant_store.FingerprintMismatch as exc:
            print(f"{exc}\nA scoped token cannot change the embedding model itself. On the "
                  "machine that hosts Qdrant, run `make reset-collection` (admin profile), then "
                  "`make ingest`. A tenant needs the Qdrant admin to delete and re-create the "
                  "tenant first.", file=sys.stderr)
            return 1
        qdrant_store.clear_collection()
    else:
        qdrant_store.drop_collection()
    with state.writer() as conn:
        # Blank the hashes, never delete rows: a row is the only home of a
        # tombstone and of every lifecycle flag.
        state.mark_for_reembed(conn)
    qdrant_store.init_collection()
    return _run([s for s in all_sources() if not s.is_vault], force=True, dry_run=False)


# --------------------------------------------------------------------------
# backups (ADR-032)
# --------------------------------------------------------------------------


def _quiet_http() -> None:
    # One line per Qdrant request buries the result in the journal.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_backup(args) -> int:
    from app import backup

    _quiet_http()
    try:
        result = backup.create_bundle(keep=args.keep)
    except (backup.BackupError, RuntimeError, OSError) as exc:
        with state.writer() as conn:
            state.record_backup(conn, kind=state.BACKUP_LOCAL, target="local", status="failed",
                                detail=str(exc)[:500])
        print(f"backup FAILED: {exc}", file=sys.stderr)
        return 1
    with state.writer() as conn:
        state.record_backup(
            conn, kind=state.BACKUP_LOCAL, target="local", status=result["status"],
            bytes=result["bytes"], snapshot_id=result["bundle"], detail=result["detail"] or None,
        )
    print(f"{result['status']}: {result['bundle']}  {result['bytes'] / 1e6:.1f} MB")
    if result["detail"]:
        print(f"  {result['detail']}")
    if result["pruned"]:
        print(f"  pruned {len(result['pruned'])} older bundle(s)")
    return 0 if result["status"] == "ok" else 1


def cmd_backup_list(args) -> int:
    from app import backup

    _quiet_http()

    bundles = backup.list_bundles()
    if args.json:
        print(json.dumps([json.loads((b / backup.MANIFEST).read_text()) for b in bundles], indent=2))
        return 0
    print(f"local bundles in {settings.backups_path}:")
    if not bundles:
        print("  none")
    for b in bundles:
        manifest = json.loads((b / backup.MANIFEST).read_text())
        size = sum(f["size"] for f in manifest.get("files", {}).values())
        partial = "  (no Qdrant snapshot)" if "error" in manifest.get("qdrant", {}) else ""
        print(f"  {b.name}  {size / 1e6:7.1f} MB  {manifest.get('embed_model')}{partial}")
    with state.reader() as conn:
        overview = state.backup_overview(conn)
    if overview:
        print("\nlatest attempt per destination:")
        for o in overview:
            print(f"  {o['target']:12s} {o['status']:9s} {o['run_at']}  "
                  f"{o['why'] or ''}")
    return 0


def cmd_backup_verify(args) -> int:
    from app import backup

    _quiet_http()

    try:
        bundle = backup.resolve_bundle(args.bundle)
    except backup.BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    passphrase = None
    if args.vault:
        if not sys.stdin.isatty():
            print("--vault prompts for the passphrase and needs a terminal.", file=sys.stderr)
            return 2
        passphrase = getpass.getpass("Vault passphrase (to check this bundle opens): ")
    print(f"verifying {bundle.name}")
    ok, rows = backup.verify_bundle(bundle, passphrase=passphrase)
    _print_rows(rows)
    return 0 if ok else 1


def cmd_backup_restore(args) -> int:
    from app import backup

    _quiet_http()

    try:
        bundle = backup.resolve_bundle(args.bundle)
    except backup.BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    ok, rows = backup.verify_bundle(bundle)
    _print_rows(rows)
    if not ok:
        print("Refusing: this bundle does not verify.", file=sys.stderr)
        return 1
    manifest = json.loads((bundle / backup.MANIFEST).read_text())
    print(f"\nRestore {bundle.name} (taken {manifest['created_at']}).")
    for note in backup.compatibility(bundle):
        print(f"  !! {note}")
    print("  The current rag.db, vault and index are moved to data/pre-restore-<stamp>/, not deleted.")
    print("  Anything ingested after the backup is lost from them; `rag ingest` re-reads what is")
    print("  still on disk, but receipts filed since were consumed and exist only in that pre-restore copy.")
    if not args.yes:
        if not sys.stdin.isatty():
            print("Not a terminal: pass --yes to confirm.", file=sys.stderr)
            return 2
        if input("Type 'restore' to continue: ").strip() != "restore":
            print("aborted")
            return 1
    trees = {k: Path(v) for k, v in (("inbox", args.inbox), ("quarantine", args.quarantine),
                                     ("archive", args.archive)) if v}
    try:
        for line in backup.restore_bundle(bundle, trees=trees):
            print(f"  {line}")
    except (backup.BackupError, RuntimeError) as exc:
        print(f"restore FAILED: {exc}", file=sys.stderr)
        return 1
    print("\nNext: make up && make doctor, then `rag ingest` to catch up anything newer.")
    return 0


def cmd_backup_record(args) -> int:
    """Called by scripts/rag-backup after each off-machine repo."""
    with state.writer() as conn:
        state.record_backup(
            conn, kind=args.kind, target=args.target, status=args.status, bytes=args.bytes,
            snapshot_id=args.snapshot_id, snapshot_count=args.snapshot_count,
            max_age_days=args.max_age_days, detail=args.detail,
        )
    return 0


# --------------------------------------------------------------------------
# tenants of a shared Qdrant (ADR-035) -- admin only
# --------------------------------------------------------------------------


def _tenant_call(fn, *args, **kwargs):
    from app import tenants

    _quiet_http()
    try:
        return fn(*args, **kwargs)
    except tenants.TenantError as exc:
        raise SystemExit(f"tenant: {exc}") from exc


def cmd_tenant_create(args) -> int:
    from app import tenants

    _tenant_call(tenants.create, args.name)
    print(f"Created tenant {args.name}: collections {args.name} and "
          f"{qdrant_store.meta_collection(args.name)} ({settings.embed_model}, {settings.embed_dim}d).")
    print(f"Next: rag tenant-token NAME={args.name}  (and again with READ=1 for their MCP server)")
    return 0


def cmd_tenant_token(args) -> int:
    from datetime import datetime, timezone

    from app import tenants

    access = "read" if args.read else "write"
    token, expires = _tenant_call(tenants.issue_token, args.name, access=access, days=args.days)
    when = datetime.fromtimestamp(expires, timezone.utc).date().isoformat()
    where = "QDRANT_READ_ONLY_API_KEY" if args.read else "QDRANT_API_KEY"
    # The token alone on stdout, so it can be piped; the advice on stderr.
    print(f"{access} token for {args.name}, expires {when}. Goes in the tenant's .env as "
          f"{where}, with COLLECTION_NAME={args.name}. Shown once; not stored here.",
          file=sys.stderr)
    print(token)
    return 0


def cmd_tenant_list(args) -> int:
    from app import tenants

    rows = _tenant_call(tenants.list_tenants)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no tenants")
    for r in rows:
        points = "MISSING" if r["points"] is None else f"{r['points']} points"
        print(f"  {r['tenant']:<24} {points:>14}  created {r['created_at']}  "
              f"tokens valid since {r['tokens_valid_since']}")
    return 0


def cmd_tenant_revoke(args) -> int:
    from app import tenants

    _tenant_call(tenants.revoke, args.name)
    print(f"Every token issued to {args.name} before now is dead. Issue new ones with "
          f"`rag tenant-token NAME={args.name}`.")
    return 0


def cmd_tenant_delete(args) -> int:
    from app import tenants

    if not args.yes:
        if not sys.stdin.isatty():
            print("Not a terminal: pass --yes to confirm.", file=sys.stderr)
            return 2
        print(f"This drops {args.name}'s index from this Qdrant and kills its tokens.")
        print("Their documents and rag.db are on their machine and are not touched.")
        if input(f"Type '{args.name}' to continue: ").strip() != args.name:
            print("aborted")
            return 1
    dropped = _tenant_call(tenants.delete, args.name)
    print(f"Deleted: {', '.join(dropped)}")
    return 0


def cmd_worker_token(args) -> int:
    """Mint (or revoke) the ingestion worker's scoped token. Admin profile only."""
    from datetime import datetime, timezone

    from app import tenants

    if args.revoke:
        _tenant_call(tenants.revoke_worker)
        print("Every worker token issued before now is dead. Mint a new one with `make worker-token`.",
              file=sys.stderr)
        return 0
    token, expires = _tenant_call(tenants.issue_worker_token, days=args.days)
    when = datetime.fromtimestamp(expires, timezone.utc).date().isoformat()
    print(f"worker token for {settings.collection_name}, expires {when}. Put it in .env as "
          "QDRANT_WORKER_TOKEN. Any earlier worker token is now revoked. Renew with "
          "`make worker-token` before it expires.", file=sys.stderr)
    print(token)
    return 0


def cmd_init_collection(args) -> int:
    """Create this install's collection if it is missing. Needs the main key."""
    qdrant_store.init_collection()
    print(f"Collection {settings.collection_name!r} is ready.")
    return 0


def cmd_reset_collection(args) -> int:
    """Drop and re-create the collection for the configured embedding model.

    The step after changing EMBED_MODEL or EMBED_DIM, which a scoped token
    cannot do. It touches only Qdrant and the document hashes: nothing is
    parsed here, so the main key stays out of the process that opens PDFs.
    `make ingest` then re-embeds everything.
    """
    if qdrant_store.is_tenant():
        raise qdrant_store.TenantScopeError(
            "reset-collection needs the main key; this install holds a scoped token."
        )
    if not args.yes:
        print("This drops the Qdrant collection and re-creates it empty for the configured model.")
        print("Run `make ingest` afterwards to re-embed every open-tier document.")
        if input("Type 'reset' to continue: ").strip() != "reset":
            print("aborted")
            return 1
    qdrant_store.drop_collection()
    qdrant_store.init_collection()
    with state.writer() as conn:
        marked = state.mark_for_reembed(conn)
    print(f"Collection re-created ({settings.embed_model}, {settings.embed_dim}d). "
          f"{marked} open-tier document(s) will re-embed on the next `make ingest`.")
    return 0


def cmd_warm_cache(args) -> int:
    embedder.warm_cache()
    return 0


def cmd_review_quarantine(args) -> int:
    with state.reader() as conn:
        rows = state.open_quarantine(conn)
    if not rows:
        print("Quarantine is empty.")
        return 0
    print(f"{len(rows)} document(s) held back by the sensitivity scan:\n")
    for row in rows:
        print(f"  id={row['id']}  {Path(row['path']).name}")
        print(f"     filed as : {row['domain']}  (from {row['origin_path']})")
        print(f"     tripped  : {row['reason']}")
        if row["path"] == row["origin_path"]:
            print("     held     : where it is. Nothing was moved or copied, and it is not indexed")
            print(f"     resolve  : rag retract {shlex.quote(_held_uri(row))} \"<reason>\"   (never index it)")
            print("                or edit it, or exclude it in sources.yaml, then re-run ingest\n")
            continue
        # The host's path, not the container's: the command runs on the host.
        print(f"     resolve  : rag add {shlex.quote('data/quarantine/' + Path(row['path']).name)} <vault-domain>")
        print("                or re-file and re-run ingest to index it as open\n")
    return 0


def _held_uri(row) -> str:
    """The uri `retract` knows a file held in place by: relative to its source."""
    held = Path(row["origin_path"])
    for source in all_sources():
        if source.path and source.type != INBOX and held.is_relative_to(source.path):
            return str(held.relative_to(source.path))
    return str(held)


# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app.ingest", description="RAG control plane")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="preflight checks").set_defaults(func=cmd_doctor)
    sub.add_parser("warm-cache", help="download and load the embedding models").set_defaults(
        func=cmd_warm_cache
    )

    p = sub.add_parser("ingest", help="sync sources")
    p.add_argument("--source")
    p.add_argument("--domain")
    p.add_argument("--force", action="store_true", help="override the sweep deletion floor")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("receipts-reread", help="read filed receipts again from their encrypted originals")
    p.add_argument("--uri", help="just this receipt, e.g. IMG_1234.jpg")
    p.set_defaults(func=cmd_receipts_reread)

    p = sub.add_parser("receipts-compare",
                       help="read filed receipts again and diff against the ledger, writing nothing")
    p.add_argument("--uri", help="just this receipt, e.g. IMG_1234.jpg")
    p.set_defaults(func=cmd_receipts_compare)

    p = sub.add_parser("reindex", help="force a full re-embed of one source")
    p.add_argument("source_id")
    p.set_defaults(func=cmd_reindex)

    p = sub.add_parser("add", help="file a document into an inbox domain and ingest it")
    p.add_argument("path")
    p.add_argument("--domain", required=True, choices=sorted(DOMAIN_TIERS))
    p.add_argument("--move", action="store_true")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("query", help="search the open tier (direct to Qdrant)")
    p.add_argument("query")
    p.add_argument("--domains")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--dense", action="store_true", help="disable hybrid, dense only")
    p.add_argument("--include-superseded", action="store_true")
    p.add_argument("--include-stale", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_query)

    p = sub.add_parser("eval", help="rank known answers in open-tier search")
    p.add_argument("--file", default="tests/retrieval/questions.yaml")
    p.add_argument("--depth", type=int, default=10, help="how far down to look for the answer")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-record", action="store_true",
                   help="do not save this run to the eval history")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("rebuild-index")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_rebuild_index)

    sub.add_parser("review-quarantine").set_defaults(func=cmd_review_quarantine)

    # --- lifecycle ---
    p = sub.add_parser("supersede", help="mark one document as replaced by another")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--domain")
    p.set_defaults(func=cmd_supersede)

    p = sub.add_parser("stale", help="mark a document out of date, now or on a date")
    p.add_argument("uri")
    p.add_argument("--after", help="schedule instead: mark stale on or after this date")
    p.add_argument("--reason")
    p.add_argument("--domain")
    p.set_defaults(func=cmd_stale)

    p = sub.add_parser("retract", help="delete a document's vectors and keep it out for good")
    p.add_argument("uri")
    p.add_argument("--reason", required=True)
    p.add_argument("--domain")
    p.set_defaults(func=cmd_retract)

    p = sub.add_parser("restore", help="clear a lifecycle flag")
    p.add_argument("uri")
    p.add_argument("--domain")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("transcribe", help="have the vision model read pages of an open-tier PDF")
    p.add_argument("uri")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--pages", help="12, 3,5-7 or all")
    group.add_argument("--clear", action="store_true", help="drop the request")
    p.add_argument("--domain")
    p.set_defaults(func=cmd_transcribe)

    p = sub.add_parser("list", help="every open-tier document")
    p.add_argument("--domain")
    p.add_argument("--match", help="substring of the uri")
    p.add_argument("--all", action="store_true", help="include superseded/stale/retracted")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("lifecycle", help="documents that are not plainly active")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_lifecycle)

    p = sub.add_parser("backup", help="take a local backup bundle (ADR-032)")
    p.add_argument("--keep", type=int, help="local bundles to keep (default BACKUP_KEEP_LOCAL)")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("backup-list", help="local bundles and the latest attempt per destination")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_backup_list)

    p = sub.add_parser("backup-verify", help="check a bundle against its manifest")
    p.add_argument("--bundle", help="bundle name or path (default: newest)")
    p.add_argument("--vault", action="store_true", help="prompt for the passphrase and open the vault")
    p.set_defaults(func=cmd_backup_verify)

    p = sub.add_parser("backup-restore", help="restore a bundle (servers but qdrant stopped)")
    p.add_argument("--bundle", required=True)
    p.add_argument("--inbox")
    p.add_argument("--quarantine")
    p.add_argument("--archive")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_backup_restore)

    p = sub.add_parser("backup-record", help="record an off-machine attempt (scripts/rag-backup)")
    p.add_argument("--kind", default=state.BACKUP_OFFSITE, choices=sorted(state.BACKUP_MAX_AGE_DAYS))
    p.add_argument("--target", required=True)
    p.add_argument("--status", required=True, choices=state.BACKUP_STATUSES)
    p.add_argument("--bytes", type=int)
    p.add_argument("--snapshot-id")
    p.add_argument("--snapshot-count", type=int)
    p.add_argument("--max-age-days", type=float)
    p.add_argument("--detail")
    p.set_defaults(func=cmd_backup_record)

    # --- tenants of a shared Qdrant (ADR-035), admin only ---
    p = sub.add_parser("tenant-create", help="create a tenant's collections on this Qdrant")
    p.add_argument("name")
    p.set_defaults(func=cmd_tenant_create)

    p = sub.add_parser("tenant-token", help="issue a token scoped to one tenant's collections")
    p.add_argument("name")
    p.add_argument("--read", action="store_true", help="read-only, for their MCP server")
    p.add_argument("--days", type=int, default=365, help="lifetime in days (1-730)")
    p.set_defaults(func=cmd_tenant_token)

    p = sub.add_parser("tenant-list", help="tenants, their size, and when tokens were last revoked")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_tenant_list)

    p = sub.add_parser("tenant-revoke", help="invalidate every token issued to a tenant")
    p.add_argument("name")
    p.set_defaults(func=cmd_tenant_revoke)

    p = sub.add_parser("tenant-delete", help="drop a tenant's collections and tokens")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_tenant_delete)

    p = sub.add_parser("worker-token", help="mint the ingestion worker's scoped Qdrant token (admin)")
    p.add_argument("--days", type=int, default=365, help="lifetime in days (1-730)")
    p.add_argument("--revoke", action="store_true", help="kill every worker token without minting one")
    p.set_defaults(func=cmd_worker_token)

    sub.add_parser("init-collection", help="create the collection if missing (admin)").set_defaults(
        func=cmd_init_collection)

    p = sub.add_parser("reset-collection", help="drop and re-create the collection after a model change (admin)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_reset_collection)

    # Vault commands live in app/vaultctl.py: they run inside the vault
    # container, which deliberately lacks this module's qdrant dependency.

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SourceConfigError as exc:
        print(f"sources.yaml: {exc}", file=sys.stderr)
        return 1
    except UnknownDomainError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except qdrant_store.QdrantKeyMissing as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except qdrant_store.TenantScopeError as exc:
        print(f"{exc}\nThe ingestion worker holds a collection-scoped token, not Qdrant's main "
              "key (ADR-037). Admin steps run through the admin profile: make init-collection, "
              "make reset-collection, make worker-token, make tenant-*.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
