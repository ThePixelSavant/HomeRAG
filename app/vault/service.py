"""The three gates, applied in order, in one place.

Every model-initiated read of vault data passes all three:

  1. the vault is unlocked      -- else there is no key and no plaintext
  2. the caller's identity verifies against Open WebUI's signed assertion,
     and the call came from a chat (it carries a chat id, ADR-038)
  3. a human approved THIS request, bound to its chat, single use

The CLI path (a human typing at a terminal) skips only gate 3, because a human
is already in the loop. Claude Code gets no exemption: it is a model, so it
passes all three, exactly as Open WebUI does.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app import documents, receipts
from app.config import settings
from app.domains import Tier, UnknownDomainError, domains_in, tier_of
from app.pipeline import embedder
from app.vault import audit, blobs, grants, identity, store
from app.vault.crypto import VaultSealed
from app.vault.keyagent import AGENT

logger = logging.getLogger(__name__)

CLI = "cli"
MCP = "mcp"

# Columns query_ledger may group by or filter on. Fixed whitelist: an
# LLM-driven tool that accepted free-form SQL against a file of financial
# history is not a thing to build.
LEDGER_FILTERS = {"merchant", "category", "payment_method", "currency"}
LEDGER_GROUPS = {"month": "substr(txn_date,1,7)", "merchant": "merchant", "category": "category"}


# One approval must release one bounded request. A negative limit is "no limit"
# to SQLite and a slice from the end to numpy, so an unchecked integer let an
# approved call mean "the whole vault" while the prompt showed "limit : -1".
MAX_SEARCH_LIMIT = 20
MAX_LEDGER_LIMIT = 500
MAX_CONTEXT_WINDOW = 5


def _bounded(name: str, value: Any, lo: int, hi: int) -> int:
    """Reject anything but an int in [lo, hi]. Runs before a grant is minted."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer between {lo} and {hi}")
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


class ChatRequired(PermissionError):
    """A verified caller, but the call carries no chat id (ADR-038)."""


@dataclass
class Context:
    transport: str = CLI
    headers: dict[str, str] = field(default_factory=dict)
    chat_id: str = ""
    message_id: str = ""

    @property
    def requires_approval(self) -> bool:
        return self.transport != CLI


def _conn():
    return AGENT.connect()


def _resolve_domains(requested: list[str] | None) -> list[str]:
    allowed = set(domains_in(Tier.VAULT))
    if not requested:
        return sorted(allowed)
    resolved = []
    for domain in requested:
        try:
            if tier_of(domain) is not Tier.VAULT:
                raise PermissionError(
                    f"{domain!r} is an open-tier domain; query it with search_docs instead."
                )
        except UnknownDomainError as exc:
            raise PermissionError(str(exc)) from None
        resolved.append(domain)
    return resolved


def _gate(ctx: Context, tool: str, arguments: dict) -> tuple[str, str]:
    """Run gates 1-3. Returns (principal_label, query_hash).

    `arguments` is the call in the TOOL's own parameter names, already
    normalised (domains resolved, defaults filled). Two things depend on that
    shape: the grant hashes it, and the PENDING_APPROVAL response echoes it
    back so the caller can re-send the identical call after approval. Passing
    a pre-joined string here would hash fine and leave the caller guessing.
    """
    qhash = grants.query_hash(tool, arguments)

    # Gate 1: sealed means sealed. Checked first so a sealed vault never even
    # reveals whether an identity would have been accepted.
    if not AGENT.is_unlocked():
        audit.record_safe(
            _conn,
            tool=tool,
            decision=audit.DENIED,
            transport=ctx.transport,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            reason="vault sealed",
        )
        raise VaultSealed(
            "Vault is sealed. Run `make unlock` at a terminal; the passphrase cannot "
            "be supplied any other way, and no model can supply it."
        )

    if ctx.transport == CLI:
        return "cli:local", qhash

    # Gate 2: verified identity.
    try:
        principal = identity.verify(ctx.headers)
    except identity.IdentityError as exc:
        audit.record_safe(
            _conn,
            tool=tool,
            decision=audit.DENIED,
            transport=ctx.transport,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            reason=f"identity: {exc}",
        )
        raise

    # Still gate 2: the call must come from a chat. Open WebUI's own MCP
    # endpoint (/api/v1/mcp/{server_id}, 0.14+) relays a signed-in user's call
    # with a valid assertion and no chat id. The header is unsigned, so its
    # presence proves nothing; what this relies on is that Open WebUI builds the
    # outgoing headers on that route, and its caller cannot add one (ADR-038).
    # After identity, so the audit row names who used the side route.
    if not ctx.chat_id.strip():
        audit.record_safe(
            _conn,
            tool=tool,
            decision=audit.DENIED,
            transport=ctx.transport,
            principal=str(principal),
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            reason="no chat id: not called from an Open WebUI chat",
        )
        raise ChatRequired(
            "The vault answers only inside an Open WebUI chat, and this call carried no "
            "chat id. Retrying will not help; ask from a chat that has the vault tools."
        )

    # Gate 3: a human approved this exact request.
    try:
        grants.REGISTRY.request(
            subject=principal.subject,
            principal=str(principal),
            tool=tool,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            qhash=qhash,
            query_preview=grants.canonical(arguments)[:300],
            arguments=arguments,
        )
    except grants.PendingApproval as pending:
        audit.record_safe(
            _conn,
            tool=tool,
            decision=audit.PENDING,
            transport=ctx.transport,
            principal=str(principal),
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            reason=f"awaiting approval code {pending.grant.code}",
        )
        raise

    return str(principal), qhash


def search(
    query: str,
    *,
    domains: list[str] | None = None,
    limit: int = 5,
    include_superseded: bool = False,
    include_stale: bool = False,
    ctx: Context | None = None,
) -> list[dict]:
    ctx = ctx or Context()
    _bounded("limit", limit, 1, MAX_SEARCH_LIMIT)
    resolved = _resolve_domains(domains)
    lifecycles = documents.visible_lifecycles(
        include_superseded=include_superseded, include_stale=include_stale
    )
    # Resolved domains rather than what was asked for, so `domains: null` and
    # an explicit list of every vault domain are one request rather than two.
    # The two booleans are hashed instead of the lifecycles they produce,
    # because lifecycles is not a tool parameter and the caller could not
    # re-send it.
    principal, qhash = _gate(
        ctx,
        "search_vault",
        {
            "query": query,
            "domains": resolved,
            "limit": limit,
            "include_superseded": include_superseded,
            "include_stale": include_stale,
        },
    )

    conn = _conn()
    try:
        dense = store.search_semantic(
            conn, embedder.embed_query(query), domains=resolved, limit=limit,
            lifecycles=lifecycles,
        )
        keyword = store.search_keyword(
            conn, query, domains=resolved, limit=limit, lifecycles=lifecycles
        )
        merged: dict[str, dict] = {}
        for rank, hit in enumerate(dense):
            merged[hit["doc_id"] + str(hit["chunk_index"])] = {**hit, "_rr": 1 / (60 + rank)}
        for rank, hit in enumerate(keyword):
            key = hit["doc_id"] + str(hit["chunk_index"])
            if key in merged:
                merged[key]["_rr"] += 1 / (60 + rank)
            else:
                merged[key] = {**hit, "_rr": 1 / (60 + rank)}
        results = sorted(merged.values(), key=lambda h: -h["_rr"])[:limit]
        for hit in results:
            hit.pop("_rr", None)

        audit.record(
            conn,
            tool="search_vault",
            decision=audit.ALLOWED,
            transport=ctx.transport,
            principal=principal,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            rows_returned=len(results),
        )
        return results
    finally:
        conn.close()


def fetch_context(
    doc_id: str,
    chunk_index: int,
    *,
    before: int = 1,
    after: int = 1,
    ctx: Context | None = None,
) -> list[dict]:
    """Neighbouring chunks of a vault hit.

    Gated exactly like `search`, and for the same reason: this returns vault
    chunk text. A context-fetch that skipped the gates because it "only" widens
    an already-approved hit would be a hole straight through the boundary --
    a model could walk an entire document one neighbour at a time off the back
    of a single approval, or off none at all.
    """
    ctx = ctx or Context()
    _bounded("before", before, 0, MAX_CONTEXT_WINDOW)
    _bounded("after", after, 0, MAX_CONTEXT_WINDOW)
    principal, qhash = _gate(
        ctx,
        "fetch_context",
        {"doc_id": doc_id, "chunk_index": chunk_index, "before": before, "after": after},
    )

    conn = _conn()
    try:
        rows = store.context_chunks(conn, doc_id, chunk_index, before=before, after=after)
        audit.record(
            conn,
            tool="fetch_context",
            decision=audit.ALLOWED,
            transport=ctx.transport,
            principal=principal,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            rows_returned=len(rows),
        )
        return rows
    finally:
        conn.close()


def query_ledger(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    group_by: str | None = None,
    limit: int = 100,
    ctx: Context | None = None,
    **filters: Any,
) -> dict:
    ctx = ctx or Context()
    _bounded("limit", limit, 1, MAX_LEDGER_LIMIT)
    unknown = set(filters) - LEDGER_FILTERS
    if unknown:
        raise ValueError(
            f"Unsupported filter(s): {', '.join(sorted(unknown))}. "
            f"Allowed: {', '.join(sorted(LEDGER_FILTERS))}"
        )
    if group_by and group_by not in LEDGER_GROUPS:
        raise ValueError(
            f"Unsupported group_by {group_by!r}. Allowed: {', '.join(sorted(LEDGER_GROUPS))}"
        )

    # Folded to the stored spelling before the gate: "Dining" matched nothing,
    # and the model reported no dining spending. An unknown one is refused here
    # so it never costs the owner an approval that can only return nothing.
    if filters.get("category"):
        filters["category"] = receipts.normalise_category(filters["category"])

    # Flat, and in the tool's own parameter names, so the whole thing can be
    # handed back to the caller to re-send. `filters` is spread rather than
    # nested for the same reason. canonical() drops the None values, so an
    # omitted merchant and an explicit null merchant are one request.
    principal, qhash = _gate(
        ctx,
        "query_ledger",
        {"start_date": start_date, "end_date": end_date, "group_by": group_by,
         "limit": limit, **filters},
    )

    where, params = ["1=1"], []
    if start_date:
        where.append("txn_date >= ?")
        params.append(start_date)
    if end_date:
        where.append("txn_date <= ?")
        params.append(end_date)
    for column, value in filters.items():
        # Column names come from the whitelist above, never from input.
        if column == "merchant":
            # Part of the name, any case. A model cannot know how a shop
            # printed itself: asked for "Batteries Plus", an exact match found
            # nothing, because the receipts say "Batteries Plus Bulbs #583".
            # The approval still binds the exact string asked for.
            escaped = str(value).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("LOWER(merchant) LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        else:
            where.append(f"{column} = ?")
            params.append(value)
    clause = " AND ".join(where)

    conn = _conn()
    try:
        if group_by:
            expression = LEDGER_GROUPS[group_by]
            rows = conn.execute(
                f"""SELECT {expression} AS bucket, COUNT(*) n, SUM(amount_cents) total_cents
                    FROM ledger WHERE {clause} GROUP BY bucket ORDER BY bucket LIMIT ?""",
                (*params, limit),
            ).fetchall()
            payload_rows = [dict(r) for r in rows]
        else:
            rows = conn.execute(
                f"SELECT * FROM ledger WHERE {clause} ORDER BY txn_date DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            payload_rows = [dict(r) for r in rows]

        totals = conn.execute(
            f"SELECT COUNT(*) n, COALESCE(SUM(amount_cents),0) total FROM ledger WHERE {clause}",
            params,
        ).fetchone()
        flagged = conn.execute(
            f"SELECT COUNT(*) n FROM ledger WHERE {clause} AND needs_review=1", params
        ).fetchone()["n"]

        audit.record(
            conn,
            tool="query_ledger",
            decision=audit.ALLOWED,
            transport=ctx.transport,
            principal=principal,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            query_hash=qhash,
            rows_returned=len(payload_rows),
        )
        return {
            "rows": payload_rows,
            "count": totals["n"],
            "total_cents": totals["total"],
            "currency": "USD",
            # Surfaced on every response: an unvalidated VLM reading must never
            # silently inflate a total the caller then trusts.
            "needs_review_count": flagged,
        }
    finally:
        conn.close()


def set_lifecycle(
    uri: str,
    lifecycle: str,
    *,
    domain: str | None = None,
    reason: str | None = None,
    superseded_by: str | None = None,
    review_after: str | None = None,
) -> list[str]:
    """Flag a vault document. CLI only -- there is no MCP tool for this.

    A model may not change what counts as true. Retraction additionally drops
    the chunks, their vectors and the encrypted original.
    """
    documents.validate(lifecycle)
    if not AGENT.is_unlocked():
        raise VaultSealed("Vault is sealed. Run `make unlock` at a terminal first.")

    conn = _conn()
    try:
        rows = store.find_by_uri(conn, uri, domain)
        if not rows:
            raise LookupError(f"No vault document matches {uri!r}.")
        touched = []
        for row in rows:
            if lifecycle == documents.RETRACTED:
                store.retract(conn, row["doc_id"], reason or "retracted")
                blobs.delete(conn, row["doc_id"])
            else:
                store.set_lifecycle(
                    conn, row["doc_id"], lifecycle, reason=reason,
                    superseded_by=superseded_by, review_after=review_after,
                )
            touched.append(row["uri"])
        conn.commit()
        return touched
    finally:
        conn.close()


def list_documents(*, domain: str | None = None, include_all: bool = False) -> list[dict]:
    """Every vault document. CLI only; listing the inventory is reading it."""
    if not AGENT.is_unlocked():
        raise VaultSealed("Vault is sealed. Run `make unlock` at a terminal first.")
    sql = "SELECT uri, domain, lifecycle, chunk_count, status, indexed_at FROM documents"
    where, params = [], []
    if domain:
        where.append("domain=?")
        params.append(domain)
    if not include_all:
        where.append("lifecycle=?")
        params.append(documents.ACTIVE)
    if where:
        sql += " WHERE " + " AND ".join(where)
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(sql + " ORDER BY domain, uri", params)]
    finally:
        conn.close()


def ledger_review() -> list[dict]:
    """Ledger rows a human must check before their amounts can be trusted."""
    if not AGENT.is_unlocked():
        raise VaultSealed("Vault is sealed. Run `make unlock` at a terminal first.")
    conn = _conn()
    try:
        return [dict(r) for r in store.ledger_for_review(conn)]
    finally:
        conn.close()


def resolve_ledger(
    entry_id: int,
    *,
    total: str | None = None,
    date: str | None = None,
    merchant: str | None = None,
    category: str | None = None,
) -> dict:
    """Correct a flagged ledger row by hand and clear its flag. CLI only.

    Like lifecycle, there is no MCP tool for this: deciding that a figure is
    right is a human's call. The corrections are parsed with the same rules as
    a model's reading, so `12,49` and `$12.49` mean what they mean there, and
    the previous notes are kept after the resolution so the history survives.
    """
    if not AGENT.is_unlocked():
        raise VaultSealed("Vault is sealed. Run `make unlock` at a terminal first.")

    changes: dict = {}
    if total is not None:
        cents = receipts.parse_amount(total)
        if cents is None:
            raise ValueError(f"cannot read {total!r} as an amount")
        changes["amount_cents"] = cents
    if date is not None:
        iso, note = receipts.parse_date(date, today=datetime.now(timezone.utc).date())
        if iso is None:
            raise ValueError(note)
        changes["txn_date"] = iso
    if merchant is not None:
        changes["merchant"] = merchant.strip()[:120] or None
    if category is not None:
        if category not in receipts.CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(receipts.CATEGORIES)}")
        changes["category"] = category

    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM ledger WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            raise LookupError(f"No ledger row {entry_id}.")
        summary = ", ".join(f"{k}={v}" for k, v in changes.items()) or "confirmed as read"
        history = f"resolved by hand ({summary})"
        if row["review_notes"]:
            history += f"; was: {row['review_notes']}"
        assignments = ", ".join(f"{column}=?" for column in changes)
        conn.execute(
            f"UPDATE ledger SET {assignments + ', ' if assignments else ''}"
            "needs_review=0, review_notes=? WHERE id=?",
            (*changes.values(), history, entry_id),
        )
        audit.record(
            conn, tool="ledger_resolve", decision=audit.ALLOWED, transport=CLI,
            principal="cli:local", reason=f"ledger row {entry_id}: {summary}", rows_returned=1,
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM ledger WHERE id=?", (entry_id,)).fetchone())
    finally:
        conn.close()


def status() -> dict:
    """Deliberately readable while sealed -- it reveals no vault content."""
    unlocked = AGENT.is_unlocked()
    info: dict[str, Any] = {
        "unlocked": unlocked,
        "seconds_remaining": AGENT.seconds_remaining(),
        "vault_db": str(settings.vault_db_path),
        "exists": settings.vault_db_path.exists(),
        "identity_configured": bool(settings.vault_jwt_secret),
        "allowed_emails": settings.allowed_emails,
        "pending_approvals": len(grants.REGISTRY.pending()),
        "domains": domains_in(Tier.VAULT),
    }
    if unlocked:
        conn = _conn()
        try:
            info["chunks_by_domain"] = store.counts_by_domain(conn)
            info["documents"] = conn.execute("SELECT COUNT(*) n FROM documents").fetchone()["n"]
            info["ledger_rows"] = conn.execute("SELECT COUNT(*) n FROM ledger").fetchone()["n"]
            info["needs_review"] = conn.execute(
                "SELECT COUNT(*) n FROM ledger WHERE needs_review=1"
            ).fetchone()["n"]
        finally:
            conn.close()
    return info


__all__ = [
    "CLI",
    "MCP",
    "Context",
    "VaultSealed",
    "audit",
    "blobs",
    "fetch_context",
    "query_ledger",
    "search",
    "set_lifecycle",
    "status",
    "store",
]
