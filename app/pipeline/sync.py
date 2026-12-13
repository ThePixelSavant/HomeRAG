"""Ingestion orchestration.

Enforces the ordering that the whole tiering scheme rests on:

    extract -> scan -> route -> embed

Embedding an open-tier document writes a plaintext vector, and a vector is
recoverable back to its source text, so classification must be settled before
anything reaches the embedder. There is deliberately no code path from
extraction straight to `embed_passages`.
"""

from __future__ import annotations

import datetime as dt
import difflib
import fcntl
import fnmatch
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from app import documents, receipts
from app.config import settings
from app.domains import Tier
from app.pipeline import chunker, classify, embedder, extract, parse_worker, qdrant_store, state
from app.pipeline.extract import transcribe
from app.pipeline.extract.base import EMPTY, OCR_REQUIRED, OK, doc_id_for
from app.sources import INBOX, LOCAL, TRANSCRIPTS, Source
from app.vault import blobs as vault_blobs
from app.vault import store as vault_store
from app.vault.crypto import VaultSealed
from app.vault.keyagent import AGENT

logger = logging.getLogger(__name__)

LOCK_NAME = ".sync.lock"


class ParseWorkerFailed(RuntimeError):
    """The keyless extraction child did not return a usable result."""

# Noise that is never worth indexing, whatever the source. This does NOT cover
# large scanned PDFs -- those are kept out by not pointing a source at them,
# since no pattern here would distinguish a scanned manual worth OCRing from a
# scanned book that would cost days of vision inference for nothing.
DEFAULT_EXCLUDES = ["**/.*", "**/node_modules/**", "**/.git/**", "**/.venv/**"]


@dataclass
class SourceResult:
    source_id: str
    docs_seen: int = 0
    docs_indexed: int = 0
    docs_skipped: int = 0
    chunks_upserted: int = 0
    chunks_deleted: int = 0
    quarantined: int = 0
    ocr_required: int = 0
    queued_sealed: int = 0
    skipped_retracted: int = 0
    # Extracted fine, contained nothing worth indexing. NOT a failure: a
    # subagent transcript that is all tool bookkeeping is empty every run, and
    # counting it as failed makes `failed` mean nothing.
    docs_empty: int = 0
    flagged_pages: int = 0
    # Receipts written to the ledger this run, and how many of those a human
    # must check before their amounts can be trusted.
    receipts_read: int = 0
    receipts_flagged: int = 0
    # PDF pages the vision model read this run (cached readings not counted),
    # and how many of those failed the number check against the text layer.
    pages_transcribed: int = 0
    pages_rejected: int = 0
    failed: int = 0
    enumeration_complete: bool = False
    error: str | None = None
    notes: list[str] = field(default_factory=list)


@contextmanager
def sync_lock(data_root: Path | None = None, *, wait: float | None = None):
    """Serialise runs.

    The systemd timer and the inbox path unit can fire at once, and two
    concurrent sweeps with different run ids would delete each other's work.

    `wait` polls for up to that many seconds instead of failing at once. The
    daily backup uses it: an ingest that happens to be running (a vision
    transcription can take half an hour) should delay the backup, not fail it.
    """
    root = data_root or settings.data_root
    root.mkdir(parents=True, exist_ok=True)
    handle = (root / LOCK_NAME).open("w")
    deadline = time.monotonic() + (wait or 0)
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                raise RuntimeError(
                    "Another sync is already running (holding data/.sync.lock)."
                ) from None
            time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _matches(rel: str, patterns: list[str]) -> bool:
    """Glob match that treats a leading `**/` as "at any depth, including zero".

    fnmatch alone does not: `**/*.md` expands to a regex needing a literal
    slash, so it silently fails to match a file sitting directly in the source
    root. That is exactly where inbox drops land.
    """
    name = rel.rsplit("/", 1)[-1]
    for pattern in patterns:
        if fnmatch.fnmatch(rel, pattern):
            return True
        if pattern.startswith("**/") and fnmatch.fnmatch(rel, pattern[3:]):
            return True
        if "/" not in pattern and fnmatch.fnmatch(name, pattern):
            return True
    return False


def _protected_dirs() -> set[tuple[int, int]]:
    """(st_dev, st_ino) of every directory this stack keeps its own data in.

    Compared by identity, not by path, because the same directory is reachable
    under more than one name: `dev-notes` mounts all of ~/Dev at /docs, so the
    data root the worker knows as /data is also /docs/RAG/data. A bind mount
    shows the same inode under both, so the identity catches it wherever the
    walk meets it and whatever the checkout is called.
    """
    paths = [
        settings.data_root,
        settings.inbox_path,
        settings.archive_path,
        settings.quarantine_path,
        settings.state_db_path.parent,
        settings.vault_db_path.parent,
        settings.vault_blobs_path,
        settings.backups_path,
        settings.qdrant_snapshots_path,
    ]
    ids = set()
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        ids.add((st.st_dev, st.st_ino))
    return ids


def enumerate_files(source: Source) -> tuple[list[Path], bool]:
    """Walk a source. Returns (files, enumeration_complete).

    The flag is load-bearing: the sweep refuses to delete anything unless the
    walk finished cleanly, because an empty result from a broken mount is
    indistinguishable from a source that genuinely lost all its files.

    Two things are never enumerated, because both let a source reach files
    whose tier was never decided by it:

    - The stack's own data directories, met from outside. A source rooted
      above them (dev-notes over ~/Dev) would otherwise walk into the vault
      inboxes and restored backups and embed whatever markdown it found there
      as open-tier. Inbox sources are rooted *inside* data/inbox and never
      meet these from below.
    - Symlinks. Their own name passes the include and dotfile rules while the
      target can be anything the worker can read: `notes.md -> ../RAG/.env`
      committed in a cloned repository, or a link into a vault inbox.
      Directory links are not descended either.
    """
    root = source.path
    if root is None or not root.exists() or not root.is_dir():
        return [], False

    include = source.include or (["*.jsonl"] if source.type == TRANSCRIPTS else [])
    exclude = [*DEFAULT_EXCLUDES, *source.exclude]
    protected = _protected_dirs()

    def _raise(exc: OSError) -> None:
        raise exc

    files = []
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_raise, followlinks=False):
            current = Path(dirpath)
            kept = []
            for name in dirnames:
                child = current / name
                st = child.lstat()
                if (st.st_dev, st.st_ino) in protected:
                    logger.info("Not descending into %s: it holds this stack's own data", child)
                    continue
                kept.append(name)
            dirnames[:] = kept

            for name in filenames:
                path = current / name
                if name.startswith(".") or path.is_symlink() or not path.is_file():
                    continue
                rel = str(path.relative_to(root))
                if _matches(rel, exclude):
                    continue
                # An empty include list means "everything not excluded".
                if include and not _matches(rel, include):
                    continue
                files.append(path)
    except OSError as exc:
        logger.warning("Enumeration of %s failed: %s", root, exc)
        return sorted(files), False
    return sorted(files), True


def _chunks_for(doc: extract.RawDoc, prefix: str = "") -> list[chunker.Chunk]:
    # Shared with app.pipeline.parse_worker, which cannot import this module --
    # see extract.base.chunks_for.
    return extract.chunks_for(doc, prefix=prefix)


# Version-ish decoration in a filename: v2, rev3, -2, (1), _final.
_VERSIONISH_RE = re.compile(r"(?:[._\-\s(]|^)(?:v|ver|rev|r|draft|final|copy)?\s*\d{0,3}\)?$", re.I)
_DATEISH_RE = re.compile(r"\d{4}[-_]?\d{2}(?:[-_]?\d{2})?")

# How alike two normalised stems must be before the pair is worth mentioning.
SIMILAR_RATIO = 0.85


def _normalised_stem(uri: str) -> str:
    stem = _VERSIONISH_RE.sub("", Path(uri).stem.lower())
    return re.sub(r"[^a-z0-9]+", " ", stem).strip()


def similar_documents(rows) -> list[tuple[str, str]]:
    """Pairs of documents that look like versions of each other.

    Surfaces a candidate for `make supersede` and stops there. Acting on this
    automatically would retire live records: a March statement is not a newer
    version of February's, and both must stay queryable. Anything carrying a
    date is therefore excluded outright -- periodic documents are the case this
    heuristic gets wrong, and they are exactly the ones in `financial`.

    Candidates must share a DIRECTORY. Comparing bare filenames matches every
    CLAUDE.md and README.md in a source tree against every other, which is a
    warning on every run about files that have nothing to do with each other --
    and a warning nobody reads is worse than no warning. A document and its
    replacement live in the same folder.
    """
    candidates = [
        (row["uri"], str(Path(row["uri"]).parent), _normalised_stem(row["uri"]))
        for row in rows
        if row["lifecycle"] == documents.ACTIVE and not _DATEISH_RE.search(row["uri"])
    ]
    pairs = []
    for i, (uri_a, dir_a, stem_a) in enumerate(candidates):
        if not stem_a:
            continue
        for uri_b, dir_b, stem_b in candidates[i + 1 :]:
            if dir_a != dir_b:
                continue
            if difflib.SequenceMatcher(None, stem_a, stem_b).ratio() >= SIMILAR_RATIO:
                pairs.append((uri_a, uri_b))
    return pairs


def _apply_review_dates(conn, result: SourceResult) -> None:
    """Flip documents whose review date has passed to `stale`.

    An explicit, recorded transition rather than date arithmetic at query time:
    the flag is visible in `make status` and in the payload, so a document
    going quiet is something you can see rather than infer from a bad answer.
    """
    today = dt.date.today().isoformat()
    for row in state.due_for_review(conn, today):
        reason = f"review date {row['review_after']} passed"
        state.set_lifecycle(conn, row["doc_id"], documents.STALE, reason=reason)
        state.clear_review(conn, row["doc_id"])
        if row["tier"] == Tier.OPEN.value:
            qdrant_store.set_lifecycle(
                row["doc_id"],
                {
                    "lifecycle": documents.STALE,
                    "lifecycle_reason": reason,
                    "lifecycle_set_at": state.utcnow(),
                },
            )
        result.notes.append(f"{row['uri']}: marked stale ({reason})")


def _quarantine(conn, source: Source, path: Path, result: SourceResult, scan) -> None:
    """Hold a flagged file back. Only an inbox file is moved (ADR-041).

    The inbox is this stack's own drop folder. Any other source is somebody's
    working tree, indexed where it lies and mounted read-only: moving a file
    out of it would break a repository, and on the read-only mount the move
    copied the file, failed to delete it, and raised before anything was
    recorded.
    """
    rules = ",".join(f.rule for f in scan.findings)
    if source.type != INBOX:
        if state.hold_in_place(
            conn, path=str(path), domain=source.domain, rules=rules, reason=scan.reason()
        ):
            result.quarantined += 1
            logger.warning("Holding back %s from %s: %s", path, source.id, scan.reason())
        else:
            # Already waiting for review: the same file every run is not news.
            result.docs_skipped += 1
        return

    settings.quarantine_path.mkdir(parents=True, exist_ok=True)
    target = settings.quarantine_path / path.name
    if target.exists():
        target = settings.quarantine_path / f"{path.stem}.{hashlib.md5(str(path).encode()).hexdigest()[:6]}{path.suffix}"
    shutil.move(str(path), target)
    state.add_quarantine(
        conn,
        path=str(target),
        origin_path=str(path),
        domain=source.domain,
        rules=rules,
        reason=scan.reason(),
    )
    result.quarantined += 1
    logger.warning("Quarantined %s from %s: %s", path.name, source.id, scan.reason())


# --------------------------------------------------------------------------
# Page transcription (ADR-030)
# --------------------------------------------------------------------------


def _page_plan(conn, doc_id: str, path: Path) -> transcribe.PagePlan:
    """What the vision model may read in this PDF, and what it already has."""
    file_hash = transcribe.file_hash(path)
    request = state.transcription_request(conn, doc_id)
    requested, requested_all = transcribe.parse_pages(request) if request else (set(), False)
    cached = {
        row["page"]: transcribe.Transcription(row["status"], row["text"], row["detail"])
        for row in state.transcriptions(conn, doc_id, file_hash)
    }
    return transcribe.PagePlan(
        file_hash=file_hash, requested=requested, requested_all=requested_all, cached=cached
    )


def _store_transcriptions(conn, doc_id: str, plan: transcribe.PagePlan) -> None:
    """Cache this run's readings, unless they hold something the scan flags.

    Runs before the document's own scan, so it scans what it stores: the
    readings that will be indexed AND the details of rejected ones, which name
    the numbers the model read. A document that trips the scan is quarantined
    a moment later, and its pages are simply read again if it ever returns.
    """
    if not plan.produced:
        return
    stored = "\n".join(f"{t.text}\n{t.detail or ''}" for t in plan.produced.values())
    if classify.scan(stored).sensitive:
        return
    state.save_transcriptions(
        conn, doc_id, plan.file_hash,
        {page: (t.status, t.text, t.detail) for page, t in plan.produced.items()},
        model=settings.vision_model, prompt_version=transcribe.PROMPT_VERSION,
    )


def _count_transcription(uri: str, info: dict | None, produced: dict[int, str], result: SourceResult) -> None:
    """Fold one document's transcription outcome into the run summary.

    `produced` is {page: status} for readings made this run, from either tier.
    """
    result.pages_transcribed += sum(s in (transcribe.USED, transcribe.REJECTED) for s in produced.values())
    result.pages_rejected += sum(s == transcribe.REJECTED for s in produced.values())
    info = info or {}
    failed = sum(s == transcribe.FAILED for s in (info.get("pages") or {}).values())
    if failed:
        result.notes.append(
            f"{uri}: {failed} page(s) not transcribed (is llama-server serving "
            f"{settings.vision_model}?); the next run retries"
        )
    if info.get("deferred"):
        result.notes.append(
            f"{uri}: {info['deferred']} page(s) without a text layer, over the automatic limit "
            f"of {settings.transcribe_max_auto_pages}. To read them: rag transcribe URI={uri} PAGES=all"
        )


# --------------------------------------------------------------------------
# Open tier
# --------------------------------------------------------------------------


def _sync_open_doc(conn, source: Source, path: Path, doc, run_id: str, result: SourceResult) -> None:
    doc_id = doc_id_for(source.id, doc.rel_uri)
    content_hash = doc.content_hash()

    # Gate: scan before anything is embedded.
    scan = classify.scan(doc.full_text())
    if scan.sensitive:
        _quarantine(conn, source, path, result, scan)
        state.upsert_document(
            conn, doc_id=doc_id, source_id=source.id, domain=source.domain,
            tier=Tier.OPEN.value, uri=doc.rel_uri, title=doc.title or path.stem,
            content_hash=content_hash, chunk_count=0, extractor=doc.extractor,
            status=state.QUARANTINED, status_detail=scan.reason(), mtime=doc.mtime,
            size_bytes=doc.size_bytes, last_seen_run=run_id,
        )
        return
    state.release_in_place(conn, str(path), "no longer flagged")

    previous = state.get_document(conn, doc_id)
    if previous and previous["content_hash"] == content_hash and previous["status"] == state.INDEXED:
        # Unchanged: refresh the run marker so the sweep does not treat it as
        # disappeared, but do not re-embed.
        qdrant_store.touch_doc(doc_id, run_id)
        state.touch_document(conn, doc_id, run_id)
        result.docs_skipped += 1
        return

    chunks = _chunks_for(doc)
    if not chunks:
        state.upsert_document(
            conn, doc_id=doc_id, source_id=source.id, domain=source.domain,
            tier=Tier.OPEN.value, uri=doc.rel_uri, title=doc.title or path.stem,
            content_hash=content_hash, chunk_count=0, extractor=doc.extractor,
            status=state.EMPTY, status_detail="no chunks produced", mtime=doc.mtime,
            size_bytes=doc.size_bytes, last_seen_run=run_id,
        )
        return

    # A re-indexed document keeps whatever lifecycle it already carried: an
    # edit to a superseded file does not quietly make it current again.
    lifecycle = previous["lifecycle"] if previous else documents.ACTIVE
    lifecycle_fields = {
        "lifecycle": lifecycle,
        "lifecycle_reason": previous["lifecycle_reason"] if previous else None,
        "lifecycle_set_at": previous["lifecycle_set_at"] if previous else None,
        "superseded_by": previous["superseded_by"] if previous else None,
        "effective_date": previous["effective_date"] if previous else None,
    }

    existing = qdrant_store.existing_chunks(doc_id)
    texts = [c.text for c in chunks]
    hashes = [hashlib.sha256(t.encode()).hexdigest() for t in texts]
    changed = [i for i, h in enumerate(hashes) if existing.get(chunks[i].index) != h]

    if changed:
        dense = embedder.embed_passages([texts[i] for i in changed])
        sparse = embedder.sparse_passages([texts[i] for i in changed])
        points = []
        for n, i in enumerate(changed):
            chunk = chunks[i]
            points.append(
                qdrant_store.make_point(
                    source_id=source.id, doc_id=doc_id, chunk_index=chunk.index,
                    dense=dense[n], sparse=sparse[n],
                    payload={
                        "domain": source.domain, "source_id": source.id, "doc_id": doc_id,
                        "chunk_index": chunk.index, "content": chunk.text,
                        "content_hash": hashes[i], "doc_hash": content_hash,
                        "chunk_count": len(chunks), "source_type": source.type,
                        "uri": doc.rel_uri, "title": doc.title or path.stem,
                        "heading_path": chunk.heading_path, "token_count": chunk.token_count,
                        "indexed_at": state.utcnow(), "doc_mtime": doc.mtime,
                        "extractor": doc.extractor, "last_seen_run": run_id,
                        # Lifted out of `extra` to a top-level key: a citation
                        # is read on every hit, and search() should not have to
                        # go digging through a free-form bag for it.
                        "locator": chunk.extra.get("locator", {}),
                        **lifecycle_fields,
                        "extra": json.loads(json.dumps(chunk.extra, default=str)),
                    },
                )
            )
        qdrant_store.upsert_chunks(points)
        result.chunks_upserted += len(points)

    # Unconditional: a no-op when nothing shrank, and it repairs a prior
    # partial failure.
    qdrant_store.delete_doc_tail(doc_id, len(chunks))
    # Also unconditional. Only the CHANGED chunks were upserted with this run's
    # marker; the rest of the document still carries the last one, and the
    # sweep deletes whatever this run did not mark. Touching only when nothing
    # changed let a one-paragraph edit cost a document its other chunks.
    qdrant_store.touch_doc(doc_id, run_id)

    state.upsert_document(
        conn, doc_id=doc_id, source_id=source.id, domain=source.domain, tier=Tier.OPEN.value,
        uri=doc.rel_uri, title=doc.title or path.stem, content_hash=content_hash,
        chunk_count=len(chunks), extractor=doc.extractor, status=state.INDEXED,
        status_detail=None, mtime=doc.mtime, size_bytes=doc.size_bytes, last_seen_run=run_id,
        flagged_pages=len(doc.extra.get("flagged_pages") or ()),
    )
    # Counted here rather than at extraction, so the run summary reports pages
    # flagged in what this run actually INDEXED. Counting every document that
    # was merely re-extracted makes an unchanged corpus report the same figure
    # forever, which reads as new work and is not.
    result.flagged_pages += len(doc.extra.get("flagged_pages") or ())
    result.docs_indexed += 1


# --------------------------------------------------------------------------
# Vault tier
# --------------------------------------------------------------------------


# Settings the parse worker must never see. The worker gets env_file .env, so
# its environment holds the Qdrant main key -- which also signs every tenant's
# token -- plus the MCP client tokens and the dashboard token. None of them is
# needed to parse, chunk or embed, and the child is the half assumed hostile.
# LLAMA_API_KEY is deliberately absent: the child is what calls llama-server
# (app/pipeline/vlm.py), and the key buys model time, not data (ADR-043).
_CHILD_SECRET_SETTINGS = frozenset(
    {"QDRANT_API_KEY", "MCP_CLIENT_TOKENS", "REPORT_TOKEN", "VAULT_JWT_SECRET"}
)
_CHILD_SYSTEM_ENV = frozenset({"PATH", "HOME", "LANG", "TZ", "TMPDIR", "USER", "HOSTNAME"})
_CHILD_SYSTEM_PREFIXES = ("LC_", "PYTHON", "HF_", "OMP_")


def _parse_worker_env() -> dict[str, str]:
    """An allowlist, not a denylist: a secret added to .env later must not
    reach the child just because nobody remembered to list it here. Every
    non-secret Settings field passes, so configuration overrides still apply
    in the child."""
    from app.config import Settings

    allowed = {name.upper() for name in Settings.model_fields} - _CHILD_SECRET_SETTINGS
    return {
        k: v
        for k, v in os.environ.items()
        if k in allowed or k in _CHILD_SYSTEM_ENV or k.startswith(_CHILD_SYSTEM_PREFIXES)
    }


def _run_parse_worker(source: Source, files: list[Path], known: dict, tombstoned) -> list[dict]:
    """Extract, chunk and embed in a child process that holds no vault key.

    Every parser here reads attacker-influenced bytes, and this process holds
    the key to every document ever stored. Keeping the two apart means a
    parser exploit costs one document rather than the whole vault.

    A separate address space is not enough on its own: the child runs as the
    same uid, and a same-uid process can read this one's memory through
    /proc/<pid>/mem. KeyAgent.unlock marks the key holder non-dumpable for
    that reason, and the child gets an environment without the secrets.

    `subprocess` rather than `multiprocessing`: fork would inherit this
    address space, key included. JSON rather than pickle: the child is the
    half assumed to be compromised, and pickle would let it execute code here
    on the way back.
    """
    job = {
        "source": {
            "id": source.id,
            "type": source.type,
            "domain": source.domain,
            "path": str(source.path),
        },
        "files": [str(p.relative_to(source.path)) for p in files],
        "known_hashes": known,
        "tombstoned": sorted(tombstoned),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "app.pipeline.parse_worker"],
        input=json.dumps(job),
        capture_output=True,
        text=True,
        env=_parse_worker_env(),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ParseWorkerFailed(
            f"parse worker exited {proc.returncode}: {(proc.stderr or '').strip()[-500:]}"
        )
    payload = json.loads(proc.stdout)
    if "error" in payload:
        raise ParseWorkerFailed(payload["error"])
    if proc.stderr.strip():
        logger.debug("parse worker stderr: %s", proc.stderr.strip()[-2000:])
    return payload.get("records") or []


def _check_vault_record(source: Source, record, expected: set[str]) -> None:
    """Refuse a record the parse worker had no business returning.

    The worker is the half assumed compromisable, so nothing it says about
    identity or location is taken as given: the parent recomputes `doc_id`
    from the path, insists the path is one it handed over, and checks the
    shape of every vector before a byte is written.
    """
    if not isinstance(record, dict):
        raise ValueError("parse worker record is not an object")
    rel_uri = record.get("rel_uri")
    if not isinstance(rel_uri, str) or not rel_uri:
        raise ValueError("record has no rel_uri")
    parts = Path(rel_uri).parts
    if Path(rel_uri).is_absolute() or ".." in parts:
        raise ValueError(f"record rel_uri {rel_uri!r} is absolute or escapes the source")
    if rel_uri not in expected:
        raise ValueError(f"record rel_uri {rel_uri!r} was not one of the files sent to the worker")
    if record.get("doc_id") != doc_id_for(source.id, rel_uri):
        raise ValueError(f"record doc_id does not belong to {source.id}:{rel_uri}")
    want = settings.embed_dim * 4  # float32
    for chunk in record.get("chunks") or []:
        try:
            raw = base64.b64decode(chunk["vector_b64"], validate=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"record {rel_uri!r} has an unreadable vector") from exc
        if len(raw) != want:
            raise ValueError(
                f"record {rel_uri!r} has a {len(raw)}-byte vector; expected {want}"
            )


def _write_vault_record(
    vconn, source: Source, record: dict, run_id: str, result: SourceResult,
    expected: set[str], tombstoned=(),
) -> None:
    """Validate one record from the parse worker, then write it atomically.

    Validation comes first and writes nothing. The writes then run inside a
    savepoint, so a failure at the ledger or when the original is consumed
    leaves no half-written document behind.
    """
    _check_vault_record(source, record, expected)
    if record["doc_id"] in tombstoned:
        # Tombstones are enforced here as well as in the child: the child is
        # not trusted to have honoured them.
        result.skipped_retracted += 1
        return
    vconn.execute("SAVEPOINT rec")
    try:
        _store_vault_record(vconn, source, record, run_id, result)
    except BaseException:
        vconn.execute("ROLLBACK TO rec")
        vconn.execute("RELEASE rec")
        raise
    vconn.execute("RELEASE rec")


def _write_vault_records(
    vconn, source: Source, records: list, run_id: str, result: SourceResult,
    files: list[Path], tombstoned=(),
) -> None:
    expected = {str(p.relative_to(source.path)) for p in files}
    for record in records:
        try:
            _write_vault_record(vconn, source, record, run_id, result, expected, tombstoned)
        except Exception as exc:  # noqa: BLE001 - one bad record must not kill the run
            name = record.get("rel_uri") if isinstance(record, dict) else None
            logger.exception("Failed to store %s", name)
            result.failed += 1
            result.notes.append(f"{name}: {type(exc).__name__}: {exc}")


def _store_vault_record(vconn, source: Source, record: dict, run_id: str, result: SourceResult) -> None:
    """Write one validated record into the encrypted store.

    This half never calls an extractor. Everything it touches arrived as JSON
    from `parse_worker`, so the only parsing here is `json.loads`.
    """
    doc_id = record["doc_id"]
    outcome = record.get("outcome")
    _count_transcription(
        record["rel_uri"], record.get("transcription"), record.get("transcribed") or {}, result
    )

    if outcome == parse_worker.SKIPPED_RETRACTED:
        result.skipped_retracted += 1
        return
    if outcome == parse_worker.SKIPPED_UNCHANGED:
        vault_store.touch_document(vconn, doc_id, run_id)
        result.docs_skipped += 1
        return
    if outcome == parse_worker.SKIPPED_EMPTY:
        result.docs_empty += 1
        return
    if outcome == parse_worker.OCR:
        # Vault-tier OCR candidates are counted but not recorded: an unindexed
        # row in the vault would be a document we cannot search and cannot
        # explain. Open-tier keeps a row because Qdrant is not the record.
        result.ocr_required += 1
        return
    if outcome == parse_worker.FAILED:
        result.failed += 1
        result.notes.append(f"{record['rel_uri']}: {record.get('error', 'extraction failed')}")
        return
    if outcome != parse_worker.INDEXED:
        result.failed += 1
        result.notes.append(f"{record['rel_uri']}: unknown parse outcome {outcome!r}")
        return

    # Past every skip: this document really is being written, so its flagged
    # pages are this run's work. See the matching note in _sync_open_doc.
    result.flagged_pages += record.get("flagged_pages", 0)

    chunks = record.get("chunks") or []
    vault_store.upsert_document(
        vconn, doc_id=doc_id, source_id=source.id, domain=source.domain,
        uri=record["rel_uri"], title=record["title"], content_hash=record["content_hash"],
        chunk_count=len(chunks), extractor=record["extractor"], status="indexed",
        status_detail=record.get("status_detail"), raw_extraction=record.get("raw_extraction"),
        mtime=record.get("mtime", 0.0), size_bytes=record.get("size_bytes", 0),
        last_seen_run=run_id,
    )
    vault_store.replace_chunks(
        vconn, doc_id,
        [
            {
                "chunk_id": f"{doc_id}-{chunk['index']}", "doc_id": doc_id, "domain": source.domain,
                "chunk_index": chunk["index"], "text": chunk["text"],
                "content_hash": hashlib.sha256(chunk["text"].encode()).hexdigest(),
                "vector": base64.b64decode(chunk["vector_b64"]),
                "token_count": chunk["token_count"],
                "heading_path": json.dumps(chunk["heading_path"]),
                "locator": json.dumps(chunk["locator"], default=str),
                "indexed_at": vault_store.utcnow(),
            }
            for chunk in chunks
        ],
    )

    if record.get("receipt") is not None:
        _write_ledger(vconn, source, record, result)

    # The original is sensitive too. Inbox drops are consumed; sources indexed
    # in place (transcripts, mounted dirs) are left alone -- we do not own them.
    if source.type == INBOX:
        vault_blobs.consume(vconn, AGENT.key(), doc_id, source.path / record["rel_uri"])

    result.chunks_upserted += len(chunks)
    result.docs_indexed += 1


def _write_ledger(vconn, source: Source, record: dict, result: SourceResult) -> None:
    """Validate a receipt reading and write its ledger row.

    Validation happens HERE, in the process holding the key, on the raw
    reading -- never on a verdict computed by the parse worker, which read the
    attacker-influenced file. A possible duplicate (same date, same amount,
    same-looking merchant, different document) is flagged, never merged: the
    same receipt photographed twice and two identical coffees on one day look
    alike, and only a human can tell them apart.
    """
    doc_id = record["doc_id"]
    row = receipts.validate(
        record["receipt"],
        fallback_date=dt.datetime.fromtimestamp(record.get("mtime") or 0, dt.timezone.utc).date().isoformat(),
        extracted_by=record.get("extractor") or "vlm",
        source_id=source.id,
        domain=source.domain,
    )
    duplicates = sorted({
        match["uri"]
        for match in vault_store.ledger_matches(
            vconn, row["txn_date"], row["amount_cents"], exclude_doc_id=doc_id
        )
        if receipts.same_merchant(match["merchant"], row["merchant"])
    })
    if duplicates and row["amount_cents"]:
        note = f"possible duplicate of {', '.join(duplicates)}"
        row["needs_review"] = 1
        row["review_notes"] = f"{row['review_notes']}; {note}" if row["review_notes"] else note
    vault_store.replace_ledger(vconn, doc_id, [row])
    result.receipts_read += 1
    result.receipts_flagged += row["needs_review"]


def _filed_receipts(vconn, uri: str | None) -> dict[tuple[str, str], list]:
    """Active receipts with a stored original, grouped by (source_id, domain)."""
    placeholders = ",".join("?" for _ in receipts.RECEIPT_DOMAINS)
    sql = (
        "SELECT d.doc_id, d.source_id, d.domain, d.uri, d.mtime FROM documents d "
        f"JOIN blobs b ON b.doc_id = d.doc_id WHERE d.domain IN ({placeholders}) "
        "AND d.lifecycle = ?"
    )
    params: list = [*sorted(receipts.RECEIPT_DOMAINS), documents.ACTIVE]
    if uri:
        sql += " AND d.uri = ?"
        params.append(uri)
    batches: dict[tuple[str, str], list] = {}
    for row in vconn.execute(sql, params).fetchall():
        if Path(row["uri"]).suffix.lower() in receipts.RECEIPT_SUFFIXES:
            batches.setdefault((row["source_id"], row["domain"]), []).append(row)
    return batches


@contextmanager
def _decrypted_originals(vconn, docs):
    """Decrypt originals into a private in-memory directory for the keyless
    parse worker; yields (directory, [(doc, file)], [refused doc]). The
    plaintext is gone on exit."""
    shm = Path("/dev/shm")
    with tempfile.TemporaryDirectory(dir=shm if shm.is_dir() else None, prefix="reread-") as tmp:
        os.chmod(tmp, 0o700)
        root = Path(tmp).resolve()
        pairs, refused = [], []
        for doc in docs:
            stored = Path(doc["uri"])
            target = root / stored
            # The stored uri is data a forged record could once set.
            # Decrypted originals exist only inside tmp.
            if stored.is_absolute() or ".." in stored.parts or root not in target.resolve().parents:
                refused.append(doc)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(vault_blobs.load(vconn, AGENT.key(), doc["doc_id"]))
            # The file's date is the fallback when no date is read;
            # keep the original's, not the moment it was decrypted.
            if doc["mtime"]:
                os.utime(target, (doc["mtime"], doc["mtime"]))
            pairs.append((doc, Path(tmp) / stored))
        yield Path(tmp), pairs, refused


RECEIPT_SUM_FIELDS = ("subtotal", "tax", "tip", "discounts", "total")


def _receipt_sums(raw_extraction: str | None) -> dict[str, str | None]:
    """The summary amounts a reading returned, as the model printed them.

    Validation keeps only the total, so a missing tax shows up as a sum that
    does not add up with nothing saying why. These are the unvalidated
    strings: for display, never for arithmetic. Control characters are
    dropped, since they came from the process that read the file.
    """
    try:
        extra = json.loads(raw_extraction or "{}")
    except ValueError:
        return {}
    reading = extra.get("receipt") if isinstance(extra, dict) else None
    if not isinstance(reading, dict):
        return {}
    return {
        f: None if reading.get(f) is None
        else "".join(c for c in str(reading[f]) if c.isprintable())[:40]
        for f in RECEIPT_SUM_FIELDS
    }


def compare_receipts(*, uri: str | None = None) -> list[dict]:
    """Read filed receipts again and set each reading beside its ledger row.

    For judging a new vision model or prompt before `reread_receipts` commits
    to it: the worker container is started with VISION_MODEL set to the
    candidate, which the parse worker's environment allowlist passes through.
    Same path as a re-read -- decrypted into /dev/shm, read by the keyless
    parse worker, validated here -- but NOTHING is written: no chunks, no
    ledger row, no commit. The duplicate check is skipped, since it compares
    against other documents and changes no field being compared.

    One worker per receipt, so `seconds` is that receipt's own wall time. It
    includes the worker's start and embedder load, a few seconds against a
    reading's tens.
    """
    out: list[dict] = []
    vconn = AGENT.connect()
    try:
        for (source_id, domain), docs in _filed_receipts(vconn, uri).items():
            with _decrypted_originals(vconn, docs) as (tmp, pairs, refused):
                out.extend(
                    {"uri": doc["uri"], "filed": [], "filed_sums": {}, "read": None,
                     "read_sums": {}, "input": None, "seconds": 0.0,
                     "error": "refused: not a path inside the source"}
                    for doc in refused
                )
                source = Source(id=source_id, type=LOCAL, domain=domain, path=tmp)
                for doc, path in pairs:
                    stored = vconn.execute(
                        "SELECT raw_extraction FROM documents WHERE doc_id=?", (doc["doc_id"],)
                    ).fetchone()
                    entry = {
                        "uri": doc["uri"],
                        "filed": [dict(r) for r in vconn.execute(
                            "SELECT * FROM ledger WHERE doc_id=? ORDER BY id", (doc["doc_id"],)
                        )],
                        "filed_sums": _receipt_sums(stored["raw_extraction"] if stored else None),
                        "read": None, "read_sums": {}, "input": None, "error": None,
                    }
                    started = time.monotonic()
                    try:
                        records = _run_parse_worker(source, [path], known={}, tombstoned=())
                    except ParseWorkerFailed as exc:
                        records, entry["error"] = [], str(exc)
                    entry["seconds"] = round(time.monotonic() - started, 1)
                    record = records[0] if records else {}
                    if not isinstance(record, dict):
                        # It crossed from the process that parsed the file.
                        record, entry["error"] = {}, "the parse worker returned a malformed record"
                    mtime = record.get("mtime")
                    if not isinstance(mtime, (int, float)) or isinstance(mtime, bool):
                        mtime = doc["mtime"] or 0
                    if record.get("outcome") == parse_worker.INDEXED and record.get("receipt") is not None:
                        entry["read"] = receipts.validate(
                            record["receipt"],
                            fallback_date=dt.datetime.fromtimestamp(
                                mtime, dt.timezone.utc
                            ).date().isoformat(),
                            extracted_by=record.get("extractor") or "vlm",
                            source_id=source_id,
                            domain=domain,
                        )
                        entry["read_sums"] = _receipt_sums(record.get("raw_extraction"))
                        try:
                            extra = json.loads(record.get("raw_extraction") or "{}")
                            entry["input"] = extra.get("receipt_input") if isinstance(extra, dict) else None
                        except ValueError:
                            pass
                    elif not entry["error"]:
                        entry["error"] = record.get("error") or f"outcome {record.get('outcome')!r}"
                    out.append(entry)
    finally:
        vconn.close()
    return out


def reread_receipts(run_id: str, *, uri: str | None = None) -> SourceResult:
    """Read filed receipts again, from their encrypted originals.

    For when the reading improved -- a better prompt, a better model. The
    inbox copies were consumed when the receipts were filed, so the only
    originals are the encrypted blobs, and decrypting one needs the key this
    process holds. Parsing must still never happen here, so each original is
    decrypted into a private in-memory directory (/dev/shm, mode 0700) and
    handed to the keyless parse worker exactly like an inbox drop; the reading
    comes back through the same validation and write path, replacing the
    document's chunks and its ledger row by doc_id. The plaintext is deleted
    when the batch is done.

    The source passed on is LOCAL, not INBOX, so the existing encrypted
    original is kept rather than stored a second time.
    """
    result = SourceResult(source_id="receipts (re-read)")
    vconn = AGENT.connect()
    vault_store.init(vconn)
    try:
        for (source_id, domain), docs in _filed_receipts(vconn, uri).items():
            with _decrypted_originals(vconn, docs) as (tmp, pairs, refused):
                for doc in refused:
                    result.failed += 1
                    result.notes.append(f"{doc['uri']}: refused: not a path inside the source")
                files = [path for _, path in pairs]
                result.docs_seen += len(files)
                if not files:
                    continue

                source = Source(id=source_id, type=LOCAL, domain=domain, path=tmp)
                records = _run_parse_worker(source, files, known={}, tombstoned=())
                _write_vault_records(
                    vconn, source, records, run_id, result, files,
                    vault_store.tombstones(vconn, source_id),
                )
                vconn.commit()
    finally:
        vconn.close()
    return result


def _ingest_vault_source(
    vconn, source: Source, files: list[Path], tombstoned, run_id: str, result: SourceResult
) -> None:
    known = {
        row["doc_id"]: row["content_hash"]
        for row in vconn.execute(
            "SELECT doc_id, content_hash FROM documents WHERE source_id=?", (source.id,)
        )
    }
    records = _run_parse_worker(source, files, known, tombstoned)
    _write_vault_records(vconn, source, records, run_id, result, files, tombstoned)


# --------------------------------------------------------------------------
# Per-source driver
# --------------------------------------------------------------------------


def sync_source(source: Source, run_id: str, *, force: bool = False, dry_run: bool = False) -> SourceResult:
    result = SourceResult(source_id=source.id)
    files, complete = enumerate_files(source)
    result.enumeration_complete = complete
    result.docs_seen = len(files)

    if not complete:
        result.error = (
            f"enumeration of {source.path} did not complete (missing, unreadable, or not a "
            "directory). Nothing was deleted."
        )
        return result

    if dry_run:
        result.notes.append(f"dry run: {len(files)} file(s) would be processed")
        return result

    vault_sealed = source.is_vault and not AGENT.is_unlocked()
    if vault_sealed:
        # Nothing is read, extracted or written. Sealed means sealed.
        result.queued_sealed = len(files)
        result.notes.append(
            f"{len(files)} file(s) queued: vault sealed. Run `make unlock` to ingest them."
        )
        return result

    vconn = AGENT.connect() if source.is_vault else None
    if vconn is not None:
        vault_store.init(vconn)

    try:
        with state.writer() as conn:
            state.record_source_start(conn, source.id, source.domain, source.type, run_id)

            # Read once per source, not per file. A retracted document is
            # skipped BEFORE extraction: it costs no parsing, and more
            # importantly there is then no path from it to the embedder at all.
            # Vault documents are only ever recorded in the vault's own
            # database, so that is where their tombstones live too.
            if source.is_vault:
                # Vault-tier extraction happens in a child process that holds
                # no key -- see app.pipeline.parse_worker. Nothing below this
                # branch runs an extractor in a process that can decrypt.
                _ingest_vault_source(
                    vconn, source, files,
                    vault_store.tombstones(vconn, source.id), run_id, result,
                )
                files = []

            tombstoned = state.tombstones(conn, source.id) if not source.is_vault else {}
            if not source.is_vault:
                _apply_review_dates(conn, result)

            for path in files:
                rel_uri = str(path.relative_to(source.path))
                if doc_id_for(source.id, rel_uri) in tombstoned:
                    result.skipped_retracted += 1
                    state.release_in_place(conn, str(path), "retracted")
                    continue

                doc_id = doc_id_for(source.id, rel_uri)
                plan = _page_plan(conn, doc_id, path) if path.suffix.lower() == ".pdf" else None
                doc = extract.extract(path, plan=plan)
                if doc is None:
                    continue
                # Extractors only see one file, so they default rel_uri to the
                # basename. Only this loop knows the source root, and doc_id is
                # derived from rel_uri -- leaving it a basename makes every
                # CLAUDE.md under a tree collide into one document, each
                # silently overwriting the last.
                doc.rel_uri = rel_uri
                if plan is not None:
                    _store_transcriptions(conn, doc_id, plan)
                    _count_transcription(
                        rel_uri, doc.extra.get("transcription"),
                        {p: t.status for p, t in plan.produced.items()}, result,
                    )
                if doc.status == OCR_REQUIRED:
                    result.ocr_required += 1
                    state.upsert_document(
                        conn, doc_id=doc_id_for(source.id, doc.rel_uri), source_id=source.id,
                        domain=source.domain, tier=Tier.OPEN.value, uri=doc.rel_uri,
                        title=doc.title or path.stem, content_hash=doc.content_hash(),
                        chunk_count=0, extractor=doc.extractor, status=state.OCR_REQUIRED,
                        status_detail=doc.status_detail, mtime=doc.mtime,
                        size_bytes=doc.size_bytes, last_seen_run=run_id,
                    )
                    continue
                if doc.status == EMPTY or not doc.usable:
                    result.docs_empty += 1
                    state.release_in_place(conn, str(path), "nothing left to index")
                    continue
                if doc.status != OK:
                    result.failed += 1
                    result.notes.append(
                        f"{doc.rel_uri}: {doc.status_detail or doc.status}"
                    )
                    continue

                try:
                    _sync_open_doc(conn, source, path, doc, run_id, result)
                except Exception as exc:  # noqa: BLE001 - one bad file must not kill the run
                    logger.exception("Failed on %s", path)
                    result.failed += 1
                    result.notes.append(f"{path.name}: {type(exc).__name__}: {exc}")

            if vconn is not None:
                vconn.commit()

            # Disappearance sweep, guarded.
            if not source.is_vault:
                # Files held where they lay, and since deleted or excluded.
                # Safe to conclude: an incomplete walk returned above.
                present = {str(p) for p in files}
                for row in state.held_in_place(conn):
                    held = Path(row["path"])
                    if held.is_relative_to(source.path) and row["path"] not in present:
                        state.release_in_place(conn, row["path"], "no longer in the source")
                try:
                    result.chunks_deleted = qdrant_store.sweep_source(
                        source.id, run_id, enumeration_complete=complete, force=force
                    )
                    for row in state.documents_missing_run(conn, source.id, run_id):
                        state.delete_document(conn, row["doc_id"])
                except qdrant_store.SweepRefused as exc:
                    result.notes.append(str(exc))
                    logger.warning("Sweep refused for %s: %s", source.id, exc)
            elif source.type != INBOX:
                # Not for a vault INBOX: its files are consumed into encrypted
                # blobs as they are ingested, so an empty drop folder is the
                # normal state, not a disappearance. Sweeping it deleted every
                # receipt, blob included, on the run after it was filed. A
                # vault inbox document leaves only by retraction.
                for row in vault_store.documents_missing_run(vconn, source.id, run_id):
                    vault_store.delete_document(vconn, row["doc_id"])
                    vault_blobs.delete(vconn, row["doc_id"])
                    result.chunks_deleted += 1
                vconn.commit()

            sibling_conn = vconn if source.is_vault and vconn is not None else conn
            rows = sibling_conn.execute(
                "SELECT uri, lifecycle FROM documents WHERE source_id=? AND domain=?",
                (source.id, source.domain),
            ).fetchall()
            for uri_a, uri_b in similar_documents(rows):
                result.notes.append(
                    f"{uri_a!r} and {uri_b!r} look like versions of each other. "
                    f"If one replaces the other: make supersede OLD=<old> NEW=<new>"
                )

            state.record_source_finish(
                conn, source.id, "ok" if not result.error else "error",
                error=result.error, docs_seen=result.docs_seen,
                chunks_upserted=result.chunks_upserted, chunks_deleted=result.chunks_deleted,
            )
    finally:
        if vconn is not None:
            vconn.close()

    return result
