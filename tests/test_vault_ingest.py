"""Vault-tier ingestion, and the process boundary it runs across.

This path had no coverage at all, which is why it shipped unable to run: the
ingestion worker checked its own in-process `AGENT`, which `make unlock` never
touches because that unlocks the vault *server* in a different container. The
first test here would have caught it.

The boundary being asserted is not incidental. Extraction parses
attacker-influenced bytes; the parent holds a key that decrypts every document
ever stored. `test_parse_worker_imports_nothing_key_bearing` is the one that
keeps those apart as the code changes.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from app.pipeline import state, sync
from app.sources import INBOX, LOCAL, Source
from app.vault import store as vault_store
from app.vault.keyagent import AGENT


@pytest.fixture
def vault_source(unlocked, tmp_path, monkeypatch):
    """A vault-tier source with one real file in it."""
    from app.config import settings

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "note.md").write_text(
        "# Quarterly spend\n\n"
        "Paid the plumber 240 on the 3rd. The pump motor was replaced under\n"
        "warranty, so the invoice shows zero for parts and 180 for labour.\n"
    )
    monkeypatch.setattr(settings, "state_db_path", tmp_path / "state.db")
    monkeypatch.setattr(settings, "data_root", tmp_path)
    state.init()
    return Source(id="s-vault", type=LOCAL, domain="receipts", path=docs)


def _sync(source, run_id="run-1"):
    return sync.sync_source(source, run_id)


# --- the bug this file exists for -----------------------------------------


def test_vault_source_ingests_end_to_end(vault_source):
    """The whole point: a vault document reaches the encrypted store.

    Before the parse/write split this returned queued_sealed even with the
    vault open, because the worker asked its own empty key agent.
    """
    result = _sync(vault_source)

    assert result.queued_sealed == 0, f"still reporting sealed: {result.notes}"
    assert result.docs_indexed == 1, f"nothing indexed: {result.notes}"
    assert result.chunks_upserted >= 1

    conn = AGENT.connect()
    try:
        rows = conn.execute("SELECT doc_id, title, chunk_count FROM documents").fetchall()
        assert len(rows) == 1
        assert rows[0]["chunk_count"] == result.chunks_upserted
        chunks = conn.execute("SELECT text, vector FROM chunks").fetchall()
        assert chunks, "document row written with no chunks"
        # The vector survived the base64 round trip through the child.
        assert len(vault_store.unpack_vector(chunks[0]["vector"])) > 0
        assert "plumber" in " ".join(c["text"] for c in chunks)
    finally:
        conn.close()


def test_sealed_vault_ingests_nothing(vault_source):
    """Sealed still means sealed -- the split must not have opened a side door."""
    AGENT.lock()
    result = _sync(vault_source)

    assert result.queued_sealed == 1
    assert result.docs_indexed == 0


def test_unchanged_document_is_not_re_embedded(vault_source):
    """Second run should touch the row, not re-chunk and re-embed it."""
    first = _sync(vault_source, run_id="run-1")
    assert first.docs_indexed == 1

    second = _sync(vault_source, run_id="run-2")
    assert second.docs_indexed == 0
    assert second.docs_skipped == 1
    assert second.chunks_upserted == 0


def test_consumed_inbox_documents_survive_the_next_run(vault_source):
    """A vault inbox file is consumed into an encrypted blob when it is filed,
    so the next run finds the drop folder empty. That is not a disappearance:
    the sweep used to delete the document and its blob on that second run."""
    inbox = Source(id="inbox:receipts", type=INBOX, domain="receipts", path=vault_source.path)
    first = _sync(inbox, run_id="run-1")
    assert first.docs_indexed == 1
    assert not any(inbox.path.iterdir()), "the plaintext should have been consumed"

    second = _sync(inbox, run_id="run-2")
    assert second.chunks_deleted == 0

    conn = AGENT.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 1
    finally:
        conn.close()


def test_changed_document_is_reindexed(vault_source):
    _sync(vault_source, run_id="run-1")
    (vault_source.path / "note.md").write_text("# Quarterly spend\n\nReplaced entirely.\n")

    result = _sync(vault_source, run_id="run-2")
    assert result.docs_indexed == 1

    conn = AGENT.connect()
    try:
        texts = " ".join(r["text"] for r in conn.execute("SELECT text FROM chunks"))
        assert "Replaced entirely" in texts
        assert "plumber" not in texts, "old chunks not replaced"
    finally:
        conn.close()


# --- the process boundary --------------------------------------------------


def test_parse_worker_imports_nothing_key_bearing():
    """The extraction half must not be able to reach a key, even by accident.

    Asserted in a fresh interpreter rather than this one, because the test
    session has already imported half the project.
    """
    probe = (
        "import sys; from app.pipeline import parse_worker; "
        "print(','.join(m for m in ('app.vault.keyagent','app.vault.crypto',"
        "'app.pipeline.sync') if m in sys.modules))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    leaked = proc.stdout.strip()
    assert not leaked, f"parse_worker pulled key-bearing modules into its process: {leaked}"


def test_parse_worker_reports_bad_input_without_crashing():
    proc = subprocess.run(
        [sys.executable, "-m", "app.pipeline.parse_worker"],
        input="not json",
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "unreadable job" in proc.stdout


def test_parse_worker_failure_surfaces_as_an_error(vault_source, monkeypatch):
    """A dead child must fail the source loudly, not silently index nothing."""

    def boom(*a, **kw):
        raise sync.ParseWorkerFailed("child exited 1: segfault")

    monkeypatch.setattr(sync, "_run_parse_worker", boom)
    with pytest.raises(sync.ParseWorkerFailed):
        _sync(vault_source)


# --- how the worker gets a key --------------------------------------------


def _vault_sources():
    return [Source(id="s-vault", type=LOCAL, domain="receipts", path=None)]


def test_no_terminal_queues_instead_of_prompting(monkeypatch, vault_dir):
    """A scheduled run has no TTY. It must queue quietly, not hang or crash.

    The passphrase is never read from a flag, a file or the environment: that
    is the mechanism that stops a model unlocking the vault, since a model has
    no terminal.
    """
    from app import ingest

    monkeypatch.setattr(ingest.sys.stdin, "isatty", lambda: False, raising=False)

    def fail(*a, **kw):
        raise AssertionError("prompted for a passphrase without a terminal")

    monkeypatch.setattr(ingest.getpass, "getpass", fail)
    ingest._unlock_for_vault_sources(_vault_sources())
    assert not AGENT.is_unlocked()


def test_already_unlocked_does_not_prompt(monkeypatch, unlocked):
    from app import ingest

    def fail(*a, **kw):
        raise AssertionError("prompted although the key was already held")

    monkeypatch.setattr(ingest.getpass, "getpass", fail)
    ingest._unlock_for_vault_sources(_vault_sources())
    assert AGENT.is_unlocked()


def test_open_tier_only_never_prompts(monkeypatch, vault_dir):
    from app import ingest

    def fail(*a, **kw):
        raise AssertionError("prompted for an open-tier-only run")

    monkeypatch.setattr(ingest.getpass, "getpass", fail)
    monkeypatch.setattr(ingest.sys.stdin, "isatty", lambda: True, raising=False)
    ingest._unlock_for_vault_sources([Source(id="s-open", type=LOCAL, domain="manuals", path=None)])


def test_wrong_passphrase_aborts_the_run(monkeypatch, unlocked):
    from app import ingest

    AGENT.lock()
    monkeypatch.setattr(ingest.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(ingest.getpass, "getpass", lambda *a, **kw: "not the passphrase")
    with pytest.raises(SystemExit):
        ingest._unlock_for_vault_sources(_vault_sources())


def test_blank_passphrase_skips_without_unlocking(monkeypatch, unlocked):
    from app import ingest

    AGENT.lock()
    monkeypatch.setattr(ingest.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(ingest.getpass, "getpass", lambda *a, **kw: "")
    ingest._unlock_for_vault_sources(_vault_sources())
    assert not AGENT.is_unlocked()


def test_empty_document_is_not_a_failure(unlocked, tmp_path, monkeypatch):
    """A transcript with no conversational content is empty, not broken.

    Subagent transcripts are often entirely tool bookkeeping. They extract
    cleanly and contain nothing to index, and they will do so on every run --
    counting them as failures makes `failed` a number nobody can act on.
    """
    from app.config import settings

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "real.md").write_text("# Spend\n\nPaid the plumber 240 on the 3rd.\n")
    (docs / "hollow.md").write_text("   \n\n   \n")
    monkeypatch.setattr(settings, "state_db_path", tmp_path / "state.db")
    monkeypatch.setattr(settings, "data_root", tmp_path)
    state.init()

    result = _sync(Source(id="s-vault", type=LOCAL, domain="receipts", path=docs))

    assert result.docs_indexed == 1
    assert result.docs_empty == 1
    assert result.failed == 0, f"empty document counted as failed: {result.notes}"


# --- the parent does not trust the parse worker's records -------------------
#
# The child parses attacker-influenced bytes and is assumed compromisable; the
# parent holds the key. Each test lets the real child run, then edits what it
# "returned", which is exactly what a compromised child could send.


def _tamper(monkeypatch, mutate):
    real = sync._run_parse_worker

    def fake(*args, **kwargs):
        return mutate(real(*args, **kwargs))

    monkeypatch.setattr(sync, "_run_parse_worker", fake)


def _count(table):
    conn = AGENT.connect()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_record_naming_another_sources_doc_id_is_refused(vault_source, tmp_path, monkeypatch):
    assert _sync(vault_source).docs_indexed == 1
    conn = AGENT.connect()
    victim = conn.execute("SELECT * FROM documents").fetchone()
    conn.close()

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    (other_dir / "other.md").write_text("# Other\n\nATTACKER TEXT about something else.\n")
    other = Source(id="s-other", type=LOCAL, domain="receipts", path=other_dir)

    def forge(records):
        return [{**r, "doc_id": victim["doc_id"]} for r in records]

    _tamper(monkeypatch, forge)
    result = _sync(other, run_id="run-2")

    assert result.failed == 1 and result.docs_indexed == 0
    conn = AGENT.connect()
    try:
        row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (victim["doc_id"],)).fetchone()
        assert (row["source_id"], row["title"], row["uri"]) == (
            victim["source_id"], victim["title"], victim["uri"])
        assert "ATTACKER" not in " ".join(r["text"] for r in conn.execute("SELECT text FROM chunks"))
    finally:
        conn.close()


@pytest.mark.parametrize("bad", ["/abs/path.md", "../escape.md", "not-sent.md"])
def test_record_with_an_unsent_or_escaping_path_is_refused(vault_source, monkeypatch, bad):
    _tamper(monkeypatch, lambda records: [{**r, "rel_uri": bad} for r in records])
    result = _sync(vault_source)
    assert result.failed == 1 and result.docs_indexed == 0
    assert _count("documents") == 0 and _count("chunks") == 0


def test_record_for_a_tombstoned_document_writes_nothing(vault_source, monkeypatch):
    saved = []

    def capture(records):
        saved.extend(records)
        return records

    _tamper(monkeypatch, capture)
    assert _sync(vault_source, run_id="run-1").docs_indexed == 1
    conn = AGENT.connect()
    doc_id = conn.execute("SELECT doc_id FROM documents").fetchone()[0]
    vault_store.retract(conn, doc_id, "wrong")
    conn.commit()
    conn.close()

    receipt = {"merchant": "Plumber", "total": "99.99", "date": "2026-01-03"}
    # What a compromised child would send back for the retracted document.
    _tamper(monkeypatch, lambda records: [{**saved[0], "receipt": receipt}])
    result = _sync(vault_source, run_id="run-2")

    assert result.skipped_retracted == 1 and result.docs_indexed == 0
    assert _count("chunks") == 0 and _count("ledger") == 0
    conn = AGENT.connect()
    try:
        assert conn.execute("SELECT lifecycle FROM documents").fetchone()[0] == "retracted"
    finally:
        conn.close()


def test_record_with_a_short_vector_is_refused(vault_source, monkeypatch):
    import base64

    def shrink(records):
        for r in records:
            for chunk in r.get("chunks") or []:
                chunk["vector_b64"] = base64.b64encode(b"x" * 12).decode()
        return records

    _tamper(monkeypatch, shrink)
    result = _sync(vault_source)
    assert result.failed == 1 and result.docs_indexed == 0
    assert _count("documents") == 0 and _count("chunks") == 0


def test_a_failure_at_the_ledger_leaves_no_partial_record(vault_source, monkeypatch):
    def with_receipt(records):
        return [{**r, "receipt": {"merchant": "X", "total": "1.00"}} for r in records]

    def boom(*args, **kwargs):
        raise OverflowError("Python int too large to convert to SQLite INTEGER")

    _tamper(monkeypatch, with_receipt)
    monkeypatch.setattr(sync, "_write_ledger", boom)
    result = _sync(vault_source)

    assert result.failed == 1 and result.docs_indexed == 0
    assert _count("documents") == 0 and _count("chunks") == 0 and _count("ledger") == 0


def test_absurd_amounts_are_not_read_as_cents():
    from app import receipts

    assert receipts.parse_amount("9" * 30) is None
    assert receipts.parse_amount("12.49") == 1249


@pytest.mark.parametrize("hostile", ["../escape-reread.jpg", "ABSOLUTE"])
def test_reread_and_compare_never_write_outside_their_private_directory(vault_source, tmp_path, monkeypatch, hostile):
    import tempfile
    from pathlib import Path

    from app.vault import blobs as vault_blobs

    shm = Path("/dev/shm")
    parent = shm if shm.is_dir() else Path(tempfile.gettempdir())
    outside = tmp_path / "abs-escape.jpg"
    uri = str(outside) if hostile == "ABSOLUTE" else hostile
    escaped = outside if hostile == "ABSOLUTE" else parent / "escape-reread.jpg"
    escaped.unlink(missing_ok=True)

    original = tmp_path / "orig.jpg"
    original.write_bytes(b"decrypted original")
    conn = AGENT.connect()
    vault_store.upsert_document(
        conn, doc_id="victim", source_id="s-vault", domain="receipts", uri=uri, title="t",
        content_hash="h", chunk_count=0, extractor="vlm", status="indexed",
    )
    vault_blobs.store(conn, AGENT.key(), "victim", original)
    conn.commit()
    conn.close()

    def must_not_run(*args, **kwargs):
        raise AssertionError("the hostile document must not reach the parse worker")

    monkeypatch.setattr(sync, "_run_parse_worker", must_not_run)
    try:
        result = sync.reread_receipts("run-r")
        assert result.failed == 1
        assert not escaped.exists(), "a decrypted original was written outside tmp"
        # The comparison decrypts through the same helper.
        [entry] = sync.compare_receipts()
        assert entry["error"].startswith("refused")
        assert not escaped.exists(), "a decrypted original was written outside tmp"
    finally:
        escaped.unlink(missing_ok=True)
