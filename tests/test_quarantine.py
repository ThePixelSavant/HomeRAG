"""Where a flagged open-tier document ends up, and how its record is closed (ADR-041)."""

from __future__ import annotations

import errno
import shutil

import pytest

from app import documents
from app.config import settings
from app.pipeline import embedder, qdrant_store, state, sync
from app.sources import INBOX, LOCAL, Source

STATEMENT = "# Audit notes\n\nCheck each account, then its balance, then the statement.\n"
CLEAN = "# Audit notes\n\nPrime the pump before starting it.\n"


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """State on disk, Qdrant and the embedder stubbed, every embedded text kept."""
    monkeypatch.setattr(settings, "state_db_path", tmp_path / "rag.db")
    monkeypatch.setattr(settings, "quarantine_path", tmp_path / "quarantine")
    monkeypatch.setattr(settings, "inbox_path", tmp_path / "inbox")
    state.init()
    embedded = []
    monkeypatch.setattr(qdrant_store, "existing_chunks", lambda doc_id: {})
    monkeypatch.setattr(qdrant_store, "upsert_chunks", lambda points: None)
    monkeypatch.setattr(qdrant_store, "make_point", lambda **kw: kw)
    monkeypatch.setattr(qdrant_store, "delete_doc_tail", lambda doc_id, n: None)
    monkeypatch.setattr(qdrant_store, "touch_doc", lambda doc_id, run_id: None)
    monkeypatch.setattr(qdrant_store, "sweep_source", lambda *a, **kw: 0)
    monkeypatch.setattr(
        embedder, "embed_passages", lambda texts: embedded.extend(texts) or [[0.0]] * len(texts)
    )
    monkeypatch.setattr(embedder, "sparse_passages", lambda texts: [None] * len(texts))
    return embedded


@pytest.fixture
def repo(tmp_path, stack, monkeypatch):
    """A `local` source whose files cannot be deleted, as on the `/docs:ro` mount.

    Directory permissions alone would not show it: the suite may run as root.
    """
    root = tmp_path / "repo"
    (root / "skills").mkdir(parents=True)

    def read_only_move(src, dst, *args, **kwargs):
        shutil.copy2(src, dst)
        raise OSError(errno.EROFS, "Read-only file system", str(src))

    monkeypatch.setattr(sync.shutil, "move", read_only_move)
    return Source(id="dev-notes", type=LOCAL, domain="notes", path=root, include=["**/*.md"])


def _open():
    with state.reader() as conn:
        return [dict(r) for r in state.open_quarantine(conn)]


def _resolutions():
    with state.reader() as conn:
        return [r["resolution"] for r in conn.execute("SELECT * FROM quarantine ORDER BY id")]


def _document():
    with state.reader() as conn:
        rows = conn.execute("SELECT * FROM documents").fetchall()
    return dict(rows[0]) if rows else None


def test_a_flagged_file_in_a_read_only_source_is_recorded_not_moved(repo, stack):
    flagged = repo.path / "skills" / "SKILL.md"
    flagged.write_text(STATEMENT)

    result = sync.sync_source(repo, "run-1")

    assert (result.quarantined, result.failed) == (1, 0), result.notes
    assert flagged.read_text() == STATEMENT
    assert not settings.quarantine_path.exists(), "no copy is made"
    assert stack == [], "nothing reached the embedder"
    (record,) = _open()
    assert record["path"] == record["origin_path"] == str(flagged)
    assert record["rules"] == "bank_statement"
    assert (_document()["status"], _document()["uri"]) == (state.QUARANTINED, "skills/SKILL.md")


def test_the_same_file_every_run_is_one_record(repo, stack):
    (repo.path / "SKILL.md").write_text(STATEMENT)
    sync.sync_source(repo, "run-1")

    again = sync.sync_source(repo, "run-2")

    assert (again.quarantined, again.docs_skipped, again.failed) == (0, 1, 0)
    assert len(_open()) == 1
    assert _document()["status"] == state.QUARANTINED
    assert stack == []


def test_a_record_follows_what_the_file_now_trips(repo, stack):
    flagged = repo.path / "SKILL.md"
    flagged.write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    flagged.write_text("Card 4111 1111 1111 1111 exp 09/29\n")
    sync.sync_source(repo, "run-2")

    (record,) = _open()
    assert record["rules"] == "card_number"


def test_an_edited_file_is_released_and_indexed(repo, stack):
    flagged = repo.path / "SKILL.md"
    flagged.write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    flagged.write_text(CLEAN)

    result = sync.sync_source(repo, "run-2")

    assert result.docs_indexed == 1 and stack
    assert _open() == []
    assert _resolutions() == ["no longer flagged"]


@pytest.mark.parametrize("how", ["deleted", "excluded"])
def test_a_file_that_left_the_source_is_released(repo, stack, how):
    flagged = repo.path / "SKILL.md"
    flagged.write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    if how == "deleted":
        flagged.unlink()
    else:
        repo.exclude = ["SKILL.md"]
    sync.sync_source(repo, "run-2")

    assert _open() == []
    assert _resolutions() == ["no longer in the source"]
    assert _document() is None


def test_an_incomplete_walk_releases_nothing(repo, stack, monkeypatch):
    (repo.path / "SKILL.md").write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    monkeypatch.setattr(sync, "enumerate_files", lambda source: ([], False))
    sync.sync_source(repo, "run-2")

    assert len(_open()) == 1


def test_another_sources_hold_is_left_alone(repo, stack, tmp_path):
    (repo.path / "SKILL.md").write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    other = tmp_path / "repo-two"
    other.mkdir()
    sync.sync_source(Source(id="two", type=LOCAL, domain="notes", path=other), "run-2")

    assert len(_open()) == 1


def test_retracting_a_held_file_settles_it(repo, stack):
    (repo.path / "SKILL.md").write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    with state.writer() as conn:
        state.set_lifecycle(conn, _document()["doc_id"], documents.RETRACTED, reason="not mine")

    result = sync.sync_source(repo, "run-2")

    assert result.skipped_retracted == 1
    assert _open() == []
    assert _resolutions() == ["retracted"]


def test_an_inbox_file_is_still_moved(stack, tmp_path):
    inbox = tmp_path / "inbox" / "notes"
    inbox.mkdir(parents=True)
    (inbox / "march.md").write_text(STATEMENT)

    result = sync.sync_source(
        Source(id="inbox:notes", type=INBOX, domain="notes", path=inbox), "run-1"
    )

    assert result.quarantined == 1
    assert not (inbox / "march.md").exists()
    assert (settings.quarantine_path / "march.md").read_text() == STATEMENT
    (record,) = _open()
    assert record["path"] != record["origin_path"]
    sync.sync_source(Source(id="inbox:notes", type=INBOX, domain="notes", path=inbox), "run-2")
    assert len(_open()) == 1, "a moved file still waits for a person"


def test_review_quarantine_says_how_to_settle_each_kind(repo, stack, monkeypatch, capsys):
    from app import ingest

    (repo.path / "skills" / "a b.md").write_text(STATEMENT)
    sync.sync_source(repo, "run-1")
    with state.writer() as conn:
        state.add_quarantine(
            conn, path="/data/quarantine/march.md", origin_path="/data/inbox/notes/march.md",
            domain="notes", rules="iban", reason="iban: DE89...00",
        )
    monkeypatch.setattr(ingest, "all_sources", lambda: [repo])

    assert ingest.cmd_review_quarantine(None) == 0
    out = capsys.readouterr().out
    assert "rag retract 'skills/a b.md' \"<reason>\"" in out
    assert "rag add data/quarantine/march.md <vault-domain>" in out


def test_this_repositorys_own_docs_are_not_held_back():
    """`dev-notes` indexes them, and the scan cannot tell a doc that names a
    rule's trigger words from a document that rule is for. ADR-041 listed all
    three words of one rule, which took decisions.md out of the index.

    If this fails, reword the doc: do not loosen the rule.
    """
    from pathlib import Path

    from app.pipeline import classify

    root = Path(__file__).resolve().parent.parent
    docs = sorted((root / "docs").glob("**/*.md"))
    if not docs:
        pytest.skip("docs/ is not in the image")
    flagged = {
        str(path.relative_to(root)): classify.scan(path.read_text()).reason()
        for path in [*root.glob("*.md"), *docs]
    }
    assert {name: why for name, why in flagged.items() if why} == {}
