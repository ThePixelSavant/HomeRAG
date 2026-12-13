"""The vault key holder versus the code that parses untrusted files.

Two ways a document's contents could reach somewhere its tier never allowed:

- an open-tier source rooted above the stack's own data directory walking into
  the vault inboxes, or following a symlink out of its tree;
- a compromised parser reading the vault key out of the process that holds it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.config import settings
from app.sources import Source

REPO = Path(__file__).resolve().parents[1]


# --- enumeration -----------------------------------------------------------


@pytest.fixture
def docs_over_data(tmp_path, monkeypatch):
    """~/Dev as dev-notes sees it, with this checkout's data/ inside it."""
    docs = tmp_path / "Dev"
    data = docs / "RAG" / "data"
    (data / "inbox" / "financial").mkdir(parents=True)
    (data / "inbox" / "financial" / "statement.md").write_text("# Statement\n\nAccount 1234.\n")
    (data / "restore-20261206T000000Z").mkdir()
    (data / "restore-20261206T000000Z" / "notes.md").write_text("# Restored\n")
    (docs / "RAG" / "README.md").write_text("# RAG\n")
    (docs / "other" / "notes.md").parent.mkdir(parents=True)
    (docs / "other" / "notes.md").write_text("# Notes\n")
    monkeypatch.setattr(settings, "data_root", data)
    monkeypatch.setattr(settings, "inbox_path", data / "inbox")
    return docs


def test_a_source_above_the_data_root_does_not_walk_into_it(docs_over_data):
    from app.pipeline.sync import enumerate_files

    files, complete = enumerate_files(
        Source(id="dev-notes", type="local", domain="notes", path=docs_over_data,
               include=["**/*.md"])
    )
    assert complete
    rels = {str(f.relative_to(docs_over_data)) for f in files}
    assert rels == {"RAG/README.md", "other/notes.md"}


def test_the_data_root_is_recognised_under_another_name(docs_over_data, tmp_path, monkeypatch):
    """The worker knows the data root as /data and meets it again as
    /docs/RAG/data. Identity, not path, is what has to match."""
    from app.pipeline.sync import enumerate_files

    alias = tmp_path / "data-alias"
    alias.symlink_to(docs_over_data / "RAG" / "data")
    monkeypatch.setattr(settings, "data_root", alias)
    monkeypatch.setattr(settings, "inbox_path", alias / "inbox")

    files, _ = enumerate_files(
        Source(id="dev-notes", type="local", domain="notes", path=docs_over_data,
               include=["**/*.md"])
    )
    assert not any("data" in f.parts for f in files)


def test_an_inbox_source_inside_the_data_root_still_enumerates(docs_over_data):
    from app.pipeline.sync import enumerate_files

    inbox = docs_over_data / "RAG" / "data" / "inbox" / "financial"
    files, complete = enumerate_files(
        Source(id="inbox:financial", type="inbox", domain="financial", path=inbox)
    )
    assert complete
    assert [f.name for f in files] == ["statement.md"]


def test_symlinks_out_of_the_tree_are_not_enumerated(tmp_path, monkeypatch):
    """A repository cloned under ~/Dev can commit `notes.md -> ../RAG/.env`.
    The link's name passes every filter; its target is a secrets file."""
    from app.pipeline.sync import enumerate_files

    monkeypatch.setattr(settings, "data_root", tmp_path / "no-data")
    docs = tmp_path / "Dev"
    (docs / "RAG").mkdir(parents=True)
    (docs / "RAG" / ".env").write_text("QDRANT_API_KEY=dummy\n")
    (docs / "thirdparty" / "sub").mkdir(parents=True)
    (docs / "thirdparty" / "leak.md").symlink_to("../RAG/.env")
    (docs / "thirdparty" / "linked-dir").symlink_to(docs / "RAG")
    (docs / "thirdparty" / "real.md").write_text("# Real\n")

    files, complete = enumerate_files(
        Source(id="dev-notes", type="local", domain="notes", path=docs, include=["**/*.md"])
    )
    assert complete
    assert [str(f.relative_to(docs)) for f in files] == ["thirdparty/real.md"]


# --- the parse worker's environment ----------------------------------------


def test_the_parse_worker_gets_no_secrets(monkeypatch, tmp_path):
    from app.pipeline import sync

    for name, value in {
        "QDRANT_API_KEY": "dummy-main-key",
        "QDRANT_READ_ONLY_API_KEY": "dummy-ro-key",
        "MCP_CLIENT_TOKENS": "open-webui:dummy",
        "REPORT_TOKEN": "dummy-report-token",
        "VAULT_JWT_SECRET": "dummy-jwt",
        "SOMETHING_NEW_AND_SECRET": "dummy-new",
        "LLAMA_URL": "http://llama:8080",
        "LLAMA_API_KEY": "dummy-llama-key",
        "VISION_MODEL": "qwen4",
        "FASTEMBED_CACHE_PATH": "/models",
    }.items():
        monkeypatch.setenv(name, value)

    seen = {}

    def fake_run(argv, **kwargs):
        seen["env"] = kwargs["env"]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"records": []}), stderr="")

    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    source = Source(id="inbox:receipts", type="inbox", domain="receipts", path=tmp_path)
    sync._run_parse_worker(source, [], known={}, tombstoned=())

    env = seen["env"]
    for secret in ("QDRANT_API_KEY", "QDRANT_READ_ONLY_API_KEY", "MCP_CLIENT_TOKENS",
                   "REPORT_TOKEN", "VAULT_JWT_SECRET", "SOMETHING_NEW_AND_SECRET"):
        assert secret not in env
    assert env["LLAMA_URL"] == "http://llama:8080"
    # The child calls the model, so it needs this one (ADR-043).
    assert env["LLAMA_API_KEY"] == "dummy-llama-key"
    assert env["VISION_MODEL"] == "qwen4"
    assert env["FASTEMBED_CACHE_PATH"] == "/models"
    assert "PATH" in env


# --- the key holder's memory -------------------------------------------------

_HOLDER = textwrap.dedent(
    """
    import subprocess, sys
    from app.vault.keyagent import deny_same_uid_inspection

    secret = bytearray(b"DUMMY-KEY-MATERIAL-" * 4)
    if sys.argv[1] == "harden":
        deny_same_uid_inspection()
    probe = (
        "import os, sys\\n"
        "ppid = os.getppid()\\n"
        "try:\\n"
        "    open(f'/proc/{ppid}/mem', 'rb').close()\\n"
        "    print('mem-open')\\n"
        "except PermissionError:\\n"
        "    print('mem-denied')\\n"
        "try:\\n"
        "    open(f'/proc/{ppid}/environ', 'rb').read()\\n"
        "    print('environ-read')\\n"
        "except PermissionError:\\n"
        "    print('environ-denied')\\n"
    )
    print(subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True).stdout, end="")
    """
)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux-only")
def test_a_child_cannot_open_the_hardened_key_holders_memory():
    out = subprocess.run(
        [sys.executable, "-c", _HOLDER, "harden"],
        capture_output=True, text=True, cwd=REPO, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["mem-denied", "environ-denied"]


def test_unlock_hardens_before_deriving(monkeypatch):
    from app.vault import keyagent

    calls = []
    monkeypatch.setattr(keyagent, "deny_same_uid_inspection", lambda: calls.append("harden"))

    def derive(passphrase):
        calls.append("derive")
        return b"\0" * 32

    monkeypatch.setattr(keyagent.crypto, "derive_key", derive)
    monkeypatch.setattr(keyagent.crypto, "check_verifier", lambda key: True)
    agent = keyagent.KeyAgent()
    agent.unlock("dummy")
    agent.lock()
    assert calls == ["harden", "derive"]


# --- run ordering -------------------------------------------------------------


def test_open_tier_sources_run_before_the_vault_is_unlocked(monkeypatch, tmp_path):
    from app import ingest
    from app.vault.keyagent import AGENT

    events = []

    @contextmanager
    def no_lock():
        yield

    @contextmanager
    def no_writer():
        yield None

    monkeypatch.setattr(ingest.qdrant_store, "init_collection", lambda: None)
    monkeypatch.setattr(ingest.sync, "sync_lock", no_lock)
    monkeypatch.setattr(ingest.state, "writer", no_writer)
    monkeypatch.setattr(ingest.state, "start_run", lambda *a, **k: None)
    monkeypatch.setattr(ingest.state, "finish_run", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "_print_results", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "_unlock_for_vault_sources", lambda s: events.append("unlock"))

    def fake_sync(source, run_id, **kwargs):
        events.append(source.id)
        return ingest.sync.SourceResult(source_id=source.id)

    monkeypatch.setattr(ingest.sync, "sync_source", fake_sync)
    monkeypatch.setattr(AGENT, "lock", lambda: events.append("lock"))

    sources = [
        Source(id="receipts", type="inbox", domain="receipts", path=tmp_path),
        Source(id="notes", type="local", domain="notes", path=tmp_path),
        Source(id="transcripts", type="transcripts", domain="transcripts", path=tmp_path),
    ]
    ingest._run(sources, force=False, dry_run=False)

    assert events == ["notes", "unlock", "receipts", "transcripts", "lock"]
