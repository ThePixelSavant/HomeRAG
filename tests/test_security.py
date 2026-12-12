"""The gates must fail closed.

These are the tests that matter most: every one of them asserts that something
is REFUSED. A regression here does not break a feature, it silently exposes
financial and personal data, so each failure mode gets its own case.
"""

from __future__ import annotations

import time

import pytest

from app.vault import grants, identity, service
from app.vault.crypto import VaultSealed, WrongPassphrase
from app.vault.keyagent import AGENT


def mcp_ctx(tok, chat="c1", message="m1"):
    return service.Context(
        transport=service.MCP,
        headers={"X-OpenWebUI-User-Jwt": tok},
        chat_id=chat,
        message_id=message,
    )


# --- gate 1: sealed --------------------------------------------------------


def test_sealed_vault_denies_model(vault_dir, token):
    with pytest.raises(VaultSealed):
        service.search("anything", ctx=mcp_ctx(token()))


def test_sealed_vault_denies_cli_too(vault_dir):
    """The CLI skips only the approval gate, never the key."""
    with pytest.raises(VaultSealed):
        service.search("anything", ctx=service.Context())


def test_status_readable_while_sealed(vault_dir):
    status = service.status()
    assert status["unlocked"] is False
    assert "chunks_by_domain" not in status  # reveals no contents


def test_wrong_passphrase_rejected(unlocked):
    AGENT.lock()
    with pytest.raises(WrongPassphrase):
        AGENT.unlock("not the passphrase")


def test_key_ttl_wipes(vault_dir):
    from app.vault import crypto, store

    AGENT.unlock("test passphrase", ttl_seconds=600)
    conn = AGENT.connect()
    store.init(conn)
    conn.close()
    crypto.write_verifier(AGENT.key())

    AGENT.unlock("test passphrase", ttl_seconds=1)
    time.sleep(1.1)
    assert AGENT.is_unlocked() is False
    with pytest.raises(VaultSealed):
        AGENT.key()


# --- gate 2: identity ------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"secret": "wrong-secret-entirely-0000000000"}, id="forged-signature"),
        pytest.param({"ttl": -10}, id="expired"),
        pytest.param({"email": "someone@else.com"}, id="email-not-allowlisted"),
        pytest.param({"role": "user"}, id="role-not-permitted"),
    ],
)
def test_identity_rejected(unlocked, token, kwargs):
    with pytest.raises(identity.IdentityError):
        service.search("receipts", ctx=mcp_ctx(token(**kwargs)))


def test_missing_jwt_rejected(unlocked):
    ctx = service.Context(transport=service.MCP, headers={}, chat_id="c1", message_id="m1")
    with pytest.raises(identity.IdentityError):
        service.search("receipts", ctx=ctx)


def test_plaintext_headers_are_not_identity(unlocked):
    """Open WebUI's unsigned X-OpenWebUI-User-* headers must carry no weight.

    Anything that can reach the port can set them, which is exactly why the
    signed assertion is the only thing checked.
    """
    ctx = service.Context(
        transport=service.MCP,
        headers={"X-OpenWebUI-User-Email": "owner@example.com", "X-OpenWebUI-User-Role": "admin"},
        chat_id="c1",
        message_id="m1",
    )
    with pytest.raises(identity.IdentityError):
        service.search("receipts", ctx=ctx)


def test_empty_allowlist_denies_everyone(unlocked, token, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "vault_allowed_emails", "")
    with pytest.raises(identity.IdentityError):
        service.search("receipts", ctx=mcp_ctx(token()))


# --- gate 2: the call comes from a chat (ADR-038) ---------------------------

GATED_CALLS = [
    ("search_vault", lambda ctx: service.search("receipts", ctx=ctx)),
    ("fetch_context", lambda ctx: service.fetch_context("d1", 0, ctx=ctx)),
    ("query_ledger", lambda ctx: service.query_ledger(ctx=ctx)),
]


@pytest.mark.parametrize("chat", ["", "   ", "\t\n"])
@pytest.mark.parametrize("tool,call", GATED_CALLS, ids=[c[0] for c in GATED_CALLS])
def test_a_verified_caller_without_a_chat_is_refused(unlocked, token, tool, call, chat):
    """Open WebUI 0.14's /api/v1/mcp/{server_id} relays a signed-in user's call
    with a valid assertion and no chat id. No approval request may come of it."""
    grants.REGISTRY.clear()
    with pytest.raises(service.ChatRequired):
        call(mcp_ctx(token(), chat=chat))
    assert grants.REGISTRY.pending() == []


def test_identity_is_checked_before_the_chat(unlocked):
    """Pins the order: the audit row for a missing chat must name a principal."""
    ctx = service.Context(transport=service.MCP, headers={})
    with pytest.raises(identity.IdentityError):
        service.search("receipts", ctx=ctx)


def test_the_chatless_denial_is_audited_with_its_principal(unlocked, token):
    from app.vault import audit

    with pytest.raises(service.ChatRequired):
        service.search("receipts", ctx=mcp_ctx(token(), chat=""))
    conn = AGENT.connect()
    try:
        row = dict(audit.tail(conn, limit=1)[0])
    finally:
        conn.close()
    assert row["decision"] == audit.DENIED
    assert row["tool"] == "search_vault"
    assert "owner@example.com" in row["principal"]
    assert row["reason"].startswith("no chat id")


class _HTTPContext:
    """What a tool needs of the MCP context: the request's headers."""

    def __init__(self, headers):
        self.headers = headers


@pytest.mark.parametrize(
    "tool,args",
    [
        ("search_vault", {"query": "receipts"}),
        ("fetch_context", {"doc_id": "d1", "chunk_index": 0}),
        ("query_ledger", {}),
    ],
)
def test_every_gated_tool_replies_chat_required(unlocked, token, tool, args):
    """A distinct code, from each tool. query_ledger has no PermissionError
    handler, so without its own clause the denial would escape as a crash."""
    import app.vault_server as vault_server

    grants.REGISTRY.clear()
    call = getattr(vault_server, tool)
    jwt = {"X-OpenWebUI-User-Jwt": token()}
    reply = call(**args, ctx=_HTTPContext(jwt))
    assert reply["error"] == "CHAT_REQUIRED"
    assert "Open WebUI chat" in reply["detail"]

    reply = call(**args, ctx=_HTTPContext(jwt | {"X-OpenWebUI-Chat-Id": "c1"}))
    assert reply["error"] == "PENDING_APPROVAL"


# --- gate 3: per-request approval -----------------------------------------


def test_valid_identity_still_needs_approval(unlocked, token):
    grants.REGISTRY.clear()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(token()))
    grant = excinfo.value.grant
    assert grant.code.isdigit() and len(grant.code) == 6
    # The approver must be able to see who and what they are releasing.
    assert "owner@example.com" in grant.principal
    assert "receipts" in grant.query_preview


def test_approval_releases_then_cannot_be_replayed(unlocked, token):
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    service.search("receipts", ctx=mcp_ctx(tok))  # released

    with pytest.raises(grants.PendingApproval):
        service.search("receipts", ctx=mcp_ctx(tok))  # single use


def test_grant_redeems_on_the_next_turn_in_the_same_chat(unlocked, token):
    """The approval is typed at a terminal after the triggering turn has ended.

    So the next turn -- a new message_id, same chat, same query -- is the one
    that must redeem it. Binding to message_id instead would leave the grant
    permanently unredeemable.
    """
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok, message="m1"))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    service.search("receipts", ctx=mcp_ctx(tok, message="m2"))  # released

    with pytest.raises(grants.PendingApproval):
        service.search("receipts", ctx=mcp_ctx(tok, message="m3"))  # still single use


def test_grant_does_not_carry_to_another_chat(unlocked, token):
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok, chat="c1"))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    with pytest.raises(grants.PendingApproval):
        service.search("receipts", ctx=mcp_ctx(tok, chat="c2"))


def test_grant_does_not_carry_to_another_query(unlocked, token):
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    with pytest.raises(grants.PendingApproval):
        service.search("something else entirely", ctx=mcp_ctx(tok))


def test_grant_expires(unlocked, token, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "vault_grant_ttl_seconds", 1)
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok))
    code = excinfo.value.grant.code
    time.sleep(1.2)
    with pytest.raises(KeyError):
        grants.REGISTRY.approve(code)


def test_cli_path_skips_approval_only(unlocked):
    """A human at a terminal is already the approval."""
    assert service.search("receipts", ctx=service.Context()) == []


# --- ledger SQL ------------------------------------------------------------


def test_ledger_rejects_unknown_filter(unlocked):
    with pytest.raises(ValueError, match="Unsupported filter"):
        service.query_ledger(evil="1; DROP TABLE ledger", ctx=service.Context())


def test_ledger_rejects_unknown_group_by(unlocked):
    with pytest.raises(ValueError, match="Unsupported group_by"):
        service.query_ledger(group_by="1; DROP TABLE ledger", ctx=service.Context())


# --- bounded requests (audit: unbounded-negative-limit) --------------------


@pytest.mark.parametrize("limit", [-1, 0, 10**6, True, "5"])
def test_search_limit_out_of_range_is_rejected_before_a_grant_exists(unlocked, token, limit):
    grants.REGISTRY.clear()
    with pytest.raises(ValueError, match="limit"):
        service.search("anything", limit=limit, ctx=mcp_ctx(token()))
    assert grants.REGISTRY.pending() == []


@pytest.mark.parametrize("limit", [-1, 0, 10**6])
def test_query_ledger_limit_out_of_range_is_rejected(unlocked, token, limit):
    grants.REGISTRY.clear()
    with pytest.raises(ValueError, match="limit"):
        service.query_ledger(limit=limit, ctx=mcp_ctx(token()))
    assert grants.REGISTRY.pending() == []


@pytest.mark.parametrize("kw", [{"before": -1}, {"after": -1}, {"before": 99}, {"after": 99}])
def test_fetch_context_window_out_of_range_is_rejected(unlocked, token, kw):
    grants.REGISTRY.clear()
    with pytest.raises(ValueError):
        service.fetch_context("d", 0, ctx=mcp_ctx(token()), **kw)
    assert grants.REGISTRY.pending() == []


def test_in_range_limits_still_reach_the_gate(unlocked, token):
    grants.REGISTRY.clear()
    with pytest.raises(grants.PendingApproval):
        service.search("x", limit=service.MAX_SEARCH_LIMIT, ctx=mcp_ctx(token()))


def test_vault_tool_schema_bounds_limits():
    import asyncio

    from app import vault_server

    tools = {t.name: t.input_schema["properties"] for t in asyncio.run(vault_server.mcp.list_tools())}
    assert (tools["search_vault"]["limit"]["minimum"], tools["search_vault"]["limit"]["maximum"]) == (1, 20)
    assert tools["query_ledger"]["limit"]["maximum"] == 500
    assert tools["fetch_context"]["before"]["maximum"] == 5
    assert tools["fetch_context"]["chunk_index"]["minimum"] == 0


# --- encryption at rest ----------------------------------------------------


def test_vault_file_is_ciphertext(unlocked):
    from app.vault import store
    from app.vault.keyagent import AGENT as agent

    conn = agent.connect()
    store.upsert_document(
        conn,
        doc_id="d1",
        source_id="inbox:receipts",
        domain="receipts",
        uri="r.jpg",
        title="Distinctive Merchant Name",
        content_hash="h",
        extractor="vlm",
        status="indexed",
    )
    conn.commit()
    conn.close()

    raw = (unlocked / "vault.db").read_bytes()
    assert b"Distinctive Merchant Name" not in raw
    assert not raw.startswith(b"SQLite format 3")


def test_open_tier_domain_rejected_by_vault_search(unlocked):
    with pytest.raises(PermissionError, match="open-tier"):
        service.search("x", domains=["manuals"], ctx=service.Context())


# --- fetch_context is not a bypass ------------------------------------------


def test_fetch_context_denied_while_sealed(vault_dir, token):
    """A context fetch returns vault chunk text, so it is gated exactly like a
    search. Anything less would be a hole straight through the boundary."""
    with pytest.raises(VaultSealed):
        service.fetch_context("d1", 0, ctx=mcp_ctx(token()))


def test_fetch_context_denied_without_identity(unlocked):
    with pytest.raises(identity.IdentityError):
        service.fetch_context("d1", 0, ctx=service.Context(transport=service.MCP, headers={}))


def test_fetch_context_needs_its_own_approval(unlocked, token):
    grants.REGISTRY.clear()
    with pytest.raises(grants.PendingApproval):
        service.fetch_context("d1", 0, ctx=mcp_ctx(token()))


def test_search_approval_does_not_release_fetch_context(unlocked, token):
    """Otherwise a model could walk a whole document out one neighbour at a
    time on the strength of a single approved search."""
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    with pytest.raises(grants.PendingApproval):
        service.fetch_context("d1", 0, ctx=mcp_ctx(tok))


# --- lifecycle is not a model-facing control --------------------------------


def test_model_cannot_change_what_counts_as_true():
    """There is deliberately no MCP tool for lifecycle. Retraction decides what
    the system believes; that is a human's call, made at a terminal."""
    import app.vault_server as vault_server

    exposed = {
        name
        for name, value in vars(vault_server).items()
        if callable(value) and not name.startswith("_")
    }
    assert "set_lifecycle" not in exposed
    assert "retract" not in exposed


def test_vault_lifecycle_change_requires_an_unlocked_vault(vault_dir):
    with pytest.raises(VaultSealed):
        service.set_lifecycle("receipt.pdf", "retracted", reason="wrong")


def test_retracting_a_vault_document_destroys_its_chunks(unlocked):
    from app import documents
    from app.vault import store

    conn = AGENT.connect()
    store.upsert_document(
        conn, doc_id="d1", source_id="s", domain="receipts", uri="receipt.pdf",
        title="Receipt", content_hash="h", extractor="vlm", status="indexed",
    )
    store.replace_chunks(conn, "d1", [{
        "chunk_id": "d1-0", "doc_id": "d1", "domain": "receipts", "chunk_index": 0,
        "text": "Distinctive Merchant Name 42.00", "content_hash": "c",
        "vector": store.pack_vector([0.1] * 384), "token_count": 8,
        "heading_path": "[]", "locator": "{}", "indexed_at": store.utcnow(),
    }])
    conn.commit()
    conn.close()

    service.set_lifecycle("receipt.pdf", documents.RETRACTED, reason="wrong merchant")

    conn = AGENT.connect()
    try:
        assert conn.execute("SELECT COUNT(*) n FROM chunks WHERE doc_id='d1'").fetchone()["n"] == 0
        row = store.get_document(conn, "d1")
        # The row stays: it IS the exclusion that keeps re-ingestion out.
        assert row is not None
        assert row["lifecycle"] == documents.RETRACTED
        assert not store.search_keyword(conn, "Distinctive", domains=["receipts"])
    finally:
        conn.close()


def test_approved_grant_survives_the_pending_window(unlocked, token, monkeypatch):
    """The clock must restart on approval, or approvals are unredeemable.

    Measured from creation, the window had to cover reading the chat, running
    `make approve`, reading the confirmation, typing `yes`, returning to the
    chat, re-asking, and the local model prefilling and generating. It did not,
    and the first real end-to-end attempt expired between the approval and the
    re-ask.
    """
    from app.config import settings

    monkeypatch.setattr(settings, "vault_grant_ttl_seconds", 1)
    monkeypatch.setattr(settings, "vault_redeem_ttl_seconds", 600)
    grants.REGISTRY.clear()
    tok = token()

    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok, message="m1"))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    time.sleep(1.2)  # past the pending window, well inside the redeem window
    service.search("receipts", ctx=mcp_ctx(tok, message="m2"))  # released


def test_unapproved_grant_still_expires_fast(unlocked, token, monkeypatch):
    """The short window is the point for anything a human has NOT approved."""
    from app.config import settings

    monkeypatch.setattr(settings, "vault_grant_ttl_seconds", 1)
    monkeypatch.setattr(settings, "vault_redeem_ttl_seconds", 600)
    grants.REGISTRY.clear()

    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(token()))
    code = excinfo.value.grant.code

    time.sleep(1.2)
    with pytest.raises(KeyError):
        grants.REGISTRY.approve(code)


def test_approved_grant_does_eventually_expire(unlocked, token, monkeypatch):
    """Restarting the clock must not mean never expiring."""
    from app.config import settings

    monkeypatch.setattr(settings, "vault_grant_ttl_seconds", 60)
    monkeypatch.setattr(settings, "vault_redeem_ttl_seconds", 1)
    grants.REGISTRY.clear()
    tok = token()

    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("receipts", ctx=mcp_ctx(tok, message="m1"))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    time.sleep(1.2)
    with pytest.raises(grants.PendingApproval):
        service.search("receipts", ctx=mcp_ctx(tok, message="m2"))


# --- an approval must be redeemable in practice ----------------------------


def test_pending_response_echoes_the_exact_call_to_retry(unlocked, token):
    """The grant hashes the arguments, so the caller has to reproduce them.
    The hash is opaque, so the response has to say what they were -- otherwise
    redemption depends on the model happening to reword nothing."""
    import app.vault_server as vault_server

    grants.REGISTRY.clear()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("hardware purchases", domains=["receipts"], limit=3,
                       ctx=mcp_ctx(token()))

    body = vault_server._pending(excinfo.value)
    assert body["error"] == "PENDING_APPROVAL"
    retry = body["retry_with"]
    # Tool-level parameter names, so the caller can hand them straight back.
    assert retry["query"] == "hardware purchases"
    assert retry["domains"] == ["receipts"]
    assert retry["limit"] == 3
    assert set(retry) == {
        "query", "domains", "limit", "include_superseded", "include_stale"
    }


def test_retrying_with_the_echoed_arguments_redeems_the_approval(unlocked, token):
    """The whole point: approve once, re-send retry_with, get data."""
    import app.vault_server as vault_server

    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("hardware purchases", domains=["receipts"], ctx=mcp_ctx(tok))

    retry = vault_server._pending(excinfo.value)["retry_with"]
    grants.REGISTRY.approve(excinfo.value.grant.code)

    # Exactly what the model was told to send, in a later turn.
    service.search(**retry, ctx=mcp_ctx(tok, message="m2"))

    # Still single-use.
    with pytest.raises(grants.PendingApproval):
        service.search(**retry, ctx=mcp_ctx(tok, message="m3"))


def test_a_reworded_retry_still_needs_its_own_approval(unlocked, token):
    """Echoing the arguments must not have loosened the binding."""
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("hardware purchases", domains=["receipts"], ctx=mcp_ctx(tok))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    with pytest.raises(grants.PendingApproval):
        service.search("purchases of hardware", domains=["receipts"], ctx=mcp_ctx(tok))


def test_omitting_an_optional_argument_matches_passing_null(unlocked, token):
    """canonical() drops None, so `merchant: null` and an absent merchant are
    one request. They mean the same thing, and treating them as different
    grants protects nothing while breaking redemption."""
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.query_ledger(start_date="2026-01-01", ctx=mcp_ctx(tok))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    service.query_ledger(
        start_date="2026-01-01", end_date=None, group_by=None, ctx=mcp_ctx(tok, message="m2")
    )


def test_resolved_domains_make_null_and_explicit_the_same_request(unlocked, token):
    """`domains: null` resolves to every vault domain, so asking that way and
    naming them all is one request rather than two approvals."""
    from app.domains import Tier, domains_in

    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.search("anything", ctx=mcp_ctx(tok))
    grants.REGISTRY.approve(excinfo.value.grant.code)

    service.search("anything", domains=domains_in(Tier.VAULT), ctx=mcp_ctx(tok, message="m2"))


def test_fetch_context_pending_also_echoes_its_arguments(unlocked, token):
    import app.vault_server as vault_server

    grants.REGISTRY.clear()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.fetch_context("d1", 4, before=2, after=1, ctx=mcp_ctx(token()))

    retry = vault_server._pending(excinfo.value)["retry_with"]
    assert retry == {"doc_id": "d1", "chunk_index": 4, "before": 2, "after": 1}


def test_the_control_socket_is_unreachable_outside_the_vault_container(tmp_path, monkeypatch):
    """The socket lives on a tmpfs private to mcp-vault. From anywhere else --
    the ingestion worker above all, which shares ./data/vault -- its absence is
    the design, and must read as such rather than as an outage."""
    from app.config import settings
    from app.vault import control

    monkeypatch.setattr(settings, "vault_control_socket", tmp_path / "absent" / "control.sock")
    with pytest.raises(control.ControlForbidden, match="only inside the mcp-vault container"):
        control.send({"action": "status"})
    # And by default it is not on the directory the worker mounts.
    defaults = type(settings).model_fields
    assert defaults["vault_control_socket"].default.parent != defaults["vault_db_path"].default.parent


def test_a_category_is_one_request_however_it_is_spelled(unlocked, token):
    grants.REGISTRY.clear()
    tok = token()
    with pytest.raises(grants.PendingApproval) as excinfo:
        service.query_ledger(category="Dining", ctx=mcp_ctx(tok))
    assert excinfo.value.grant.arguments["category"] == "dining"
    grants.REGISTRY.approve(excinfo.value.grant.code)
    service.query_ledger(category="dining", ctx=mcp_ctx(tok, message="m2"))


def test_an_unknown_category_never_costs_an_approval(unlocked, token):
    import app.vault_server as vault_server

    grants.REGISTRY.clear()
    reply = vault_server.query_ledger(
        category="Restaurants",
        ctx=_HTTPContext({"X-OpenWebUI-User-Jwt": token(), "X-OpenWebUI-Chat-Id": "c1"}),
    )
    assert reply["error"] == "INVALID_ARGUMENT" and "dining" in reply["detail"]
    assert grants.REGISTRY.pending() == []


def test_the_ledger_tool_replies_with_text_amounts(unlocked, token):
    """The whole tool path, so the formatting cannot be bypassed by the server."""
    import app.vault_server as vault_server

    grants.REGISTRY.clear()
    ctx = _HTTPContext({"X-OpenWebUI-User-Jwt": token(), "X-OpenWebUI-Chat-Id": "c1"})
    assert vault_server.query_ledger(ctx=ctx)["error"] == "PENDING_APPROVAL"
    grants.REGISTRY.approve(grants.REGISTRY.pending()[0].code)
    reply = vault_server.query_ledger(ctx=ctx)
    assert reply["total"] == "$0.00" and "total_cents" not in reply
