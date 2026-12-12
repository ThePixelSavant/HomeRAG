"""Pipeline invariants: chunking, identity, classification, tiering."""

from __future__ import annotations

import pytest

from app.config import settings
from app.domains import Tier, UnknownDomainError, tier_of
from app.pipeline import chunker, classify
from app.pipeline.chunker import TextBlock
from app.pipeline.extract.base import doc_id_for
from app.pipeline.qdrant_store import point_id

# Long enough to exceed the model ceiling, so the chunking tests exercise more
# than a single chunk and the tokenizer test proves truncation is disabled.
LOREM = "The pump must be primed before first use. " * 200


# --- chunking --------------------------------------------------------------


def test_every_chunk_fits_the_model_ceiling():
    """Over-budget text is truncated by the model with no error, so the
    chunker must never emit any."""
    for chunk in chunker.chunk_text(LOREM):
        assert chunk.token_count <= settings.chunk_max_tokens


def test_chunk_indices_are_contiguous():
    chunks = chunker.chunk_text(LOREM)
    assert [c.index for c in chunks] == list(range(len(chunks)))


def test_empty_text_yields_nothing():
    assert chunker.chunk_text("") == []
    assert chunker.chunk_text("   \n  ") == []


def test_markdown_carries_the_heading_breadcrumb():
    md = "# Pump\n\n## Wiring\n\nTighten to 18 ft-lb in a star pattern.\n"
    chunk = chunker.chunk_markdown(md)[0]
    assert chunk.heading_path == ["Pump", "Wiring"]
    # The breadcrumb must be in the embedded text, not only in metadata:
    # a torque spec is meaningless without knowing the assembly.
    assert chunk.text.startswith("Pump > Wiring")


def test_blocks_are_not_split_when_they_fit():
    blocks = [TextBlock(text=f"Turn {i}. " + "word " * 20, kind="user") for i in range(4)]
    chunks = chunker.chunk_blocks(blocks)
    assert len(chunks) == 1
    for i in range(4):
        assert f"Turn {i}." in chunks[0].text


def test_oversized_block_is_split_and_still_fits():
    chunks = chunker.chunk_blocks([TextBlock(text="alpha beta gamma " * 500, kind="tool")])
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.token_count <= settings.chunk_max_tokens


def test_long_text_is_not_measured_through_a_truncating_tokenizer():
    """fastembed's own tokenizer truncates at the model max; counting with it
    would cap every measurement at 512 and hide the rest of the document."""
    from app.pipeline.embedder import MODEL_MAX_TOKENS, count_tokens

    assert count_tokens(LOREM) > MODEL_MAX_TOKENS


# --- identity --------------------------------------------------------------


def test_point_ids_are_deterministic():
    assert point_id("s", "d", 3) == point_id("s", "d", 3)


def test_point_ids_differ_by_position_and_document():
    assert point_id("s", "d", 3) != point_id("s", "d", 4)
    assert point_id("s", "d", 3) != point_id("s", "e", 3)


def test_doc_id_uses_a_source_relative_uri():
    """Hashing an absolute container path would orphan the whole index the
    first time a bind mount changed."""
    assert doc_id_for("src", "a/b.md") == doc_id_for("src", "a/b.md")
    assert doc_id_for("src", "a/b.md") != doc_id_for("other", "a/b.md")


# --- classification --------------------------------------------------------


def test_luhn_valid_card_is_flagged():
    assert classify.scan("paid with 4539 1488 0343 6467 today").sensitive


def test_non_luhn_long_number_is_not_flagged():
    """Order numbers must not flood the review queue, or it becomes noise
    people learn to wave through."""
    assert not classify.scan("order number 1234 5678 9012 3456").sensitive


@pytest.mark.parametrize(
    "text",
    [
        "SSN: 123-45-6789",
        "ANTHROPIC_API_KEY=sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx",
        "token ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
        "Statement. Opening balance $1,204. Account ending 4432.",
    ],
)
def test_sensitive_shapes_are_flagged(text):
    assert classify.scan(text).sensitive


def test_ordinary_prose_is_not_flagged():
    assert not classify.scan("I should budget better for tools this year.").sensitive


def test_findings_never_echo_the_live_secret():
    reason = classify.scan("key sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx").reason()
    assert "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx" not in reason


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx",
        "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123",
        "AKIAIOSFODNN7EXAMPLE",
    ],
)
def test_redaction_removes_secrets_before_embedding(secret):
    assert secret not in classify.redact(f"here it is: {secret} end")


# --- tiering ---------------------------------------------------------------


def test_known_domains_map_to_expected_tiers():
    assert tier_of("manuals") is Tier.OPEN
    assert tier_of("receipts") is Tier.VAULT
    assert tier_of("transcripts") is Tier.VAULT


def test_unknown_domain_raises_rather_than_defaulting():
    """Defaulting a typo would route sensitive data into the open tier, and a
    plaintext vector cannot be un-published."""
    with pytest.raises(UnknownDomainError):
        tier_of("reciepts")


# --- source manifest -------------------------------------------------------


def test_source_without_domain_is_rejected(tmp_path):
    import yaml

    from app.sources import SourceConfigError, load_sources

    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"sources": [{"id": "x", "type": "local", "path": "/docs"}]}))
    with pytest.raises(SourceConfigError, match="domain"):
        load_sources(path)


def test_inbox_directory_must_name_a_known_domain(tmp_path):
    from app.sources import SourceConfigError, inbox_sources

    (tmp_path / "reciepts").mkdir()
    with pytest.raises(SourceConfigError):
        inbox_sources(tmp_path)


def test_inbox_directory_name_sets_the_domain(tmp_path):
    from app.sources import inbox_sources

    (tmp_path / "receipts").mkdir()
    (tmp_path / "manuals").mkdir()
    found = {s.domain: s for s in inbox_sources(tmp_path)}
    assert found["receipts"].is_vault
    assert not found["manuals"].is_vault


# --- enumeration -----------------------------------------------------------


def test_files_directly_in_a_source_root_are_found(tmp_path):
    """Regression: fnmatch("a.md", "**/*") is False because "**/" needs a
    literal slash, which made every inbox drop invisible."""
    from app.pipeline.sync import enumerate_files
    from app.sources import Source

    (tmp_path / "pump.md").write_text("# Pump\n")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "other.md").write_text("# Other\n")

    files, complete = enumerate_files(
        Source(id="s", type="inbox", domain="manuals", path=tmp_path)
    )
    assert complete
    assert {f.name for f in files} == {"pump.md", "other.md"}


def test_missing_source_path_reports_incomplete_enumeration(tmp_path):
    """The sweep keys off this flag; an empty result from a broken mount is
    indistinguishable from a source that genuinely lost every file."""
    from app.pipeline.sync import enumerate_files
    from app.sources import Source

    files, complete = enumerate_files(
        Source(id="s", type="local", domain="notes", path=tmp_path / "nope")
    )
    assert files == []
    assert complete is False


def test_same_basename_in_different_directories_does_not_collide(tmp_path):
    """Regression: doc_id derives from rel_uri, and extractors default it to
    the basename because they only ever see one file. Without the source-root
    relative path, every CLAUDE.md in a tree collapses into one document, each
    silently overwriting the last."""
    from app.pipeline.extract.base import doc_id_for

    assert doc_id_for("dev-notes", "RAG/CLAUDE.md") != doc_id_for("dev-notes", "LLM/CLAUDE.md")


def test_sync_sets_the_source_relative_uri(tmp_path):
    from app.pipeline import extract
    from app.sources import Source

    (tmp_path / "RAG").mkdir()
    (tmp_path / "LLM").mkdir()
    (tmp_path / "RAG" / "CLAUDE.md").write_text("# RAG\n\nOne.\n")
    (tmp_path / "LLM" / "CLAUDE.md").write_text("# LLM\n\nTwo.\n")

    source = Source(id="s", type="local", domain="notes", path=tmp_path)
    from app.pipeline.sync import enumerate_files

    files, _ = enumerate_files(source)
    uris = set()
    for path in files:
        doc = extract.extract(path)
        doc.rel_uri = str(path.relative_to(source.path))
        uris.add(doc.rel_uri)
    assert uris == {"RAG/CLAUDE.md", "LLM/CLAUDE.md"}


# --- table-aware chunking --------------------------------------------------

TORQUE_TABLE = (
    "# Specs\n\n## Torque\n\nUse a calibrated wrench.\n\n"
    "| Fastener | Torque | Notes |\n|---|---|---|\n"
    + "\n".join(
        f"| Bolt M{n} | {n * 2} ft-lb | tighten in a cross pattern, re-check after warm-up |"
        for n in range(8, 60)
    )
    + "\n\nDone.\n"
)


def test_split_table_repeats_its_header_on_every_chunk():
    """A continuation chunk of `| Bolt M27 | 54 ft-lb |` with no column labels
    cannot tell the reader which number is the torque."""
    chunks = chunker.chunk_markdown(TORQUE_TABLE)
    assert len(chunks) > 1
    for chunk in chunks:
        assert "| Fastener | Torque | Notes |" in chunk.text


def test_repeated_header_is_charged_to_the_budget():
    for chunk in chunker.chunk_markdown(TORQUE_TABLE):
        assert chunk.token_count <= settings.chunk_max_tokens


def test_small_table_is_not_given_a_duplicate_header():
    chunks = chunker.chunk_markdown("| A | B |\n|---|---|\n| 1 | 2 |\n")
    assert len(chunks) == 1
    assert chunks[0].text.count("| A | B |") == 1


def test_prose_containing_a_dash_is_not_treated_as_a_table():
    """A strict separator test matters: mistaking prose for a table would
    prepend a nonsense 'header' to every following chunk."""
    assert chunker.find_tables("Some text | with a pipe\n--- and a dash\nmore\n") == []


# --- locators --------------------------------------------------------------


def test_text_chunks_report_their_line_range():
    chunks = chunker.chunk_text(LOREM)
    lines = chunks[0].extra["locator"]["lines"]
    assert lines[0] == 1 and lines[1] >= lines[0]


def test_markdown_locator_lines_are_relative_to_the_whole_file():
    md = "# One\n\nAlpha.\n\n# Two\n\nBravo.\n"
    second = chunker.chunk_markdown(md)[1]
    assert second.heading_path == ["Two"]
    # "Bravo." is on line 7 of the document, not line 1 of its section.
    assert second.extra["locator"]["lines"] == [7, 7]


def test_chunk_spanning_two_pages_keeps_both():
    """dict.update keeps only the last block's page, so a chunk built from
    pages 11 and 12 would cite 12 -- and send the reader past the answer."""
    blocks = [
        TextBlock(text="First page text.", kind="page", extra={"page": 11}),
        TextBlock(text="Second page text.", kind="page", extra={"page": 12}),
    ]
    chunk = chunker.chunk_blocks(blocks)[0]
    assert chunk.extra["locator"] == {"page": 11, "pages": [11, 12]}


def test_tied_search_results_come_back_in_a_fixed_order():
    """RRF ties are common; which tied hit makes the cut must not vary."""
    from types import SimpleNamespace

    from app.pipeline.qdrant_store import _stable_top

    def point(score, uri, idx):
        return SimpleNamespace(score=score, payload={"uri": uri, "chunk_index": idx})

    shuffled = [point(0.5, "b.pdf", 3), point(0.6429, "tb03.pdf", 9), point(0.5, "a.pdf", 7),
                point(0.6429, "tb03.pdf", 2), point(1.0, "sh01a.pdf", 14)]
    top = _stable_top(shuffled, 4)
    assert [(p.payload["uri"], p.payload["chunk_index"]) for p in top] == [
        ("sh01a.pdf", 14), ("tb03.pdf", 2), ("tb03.pdf", 9), ("a.pdf", 7),
    ]
    assert _stable_top(list(reversed(shuffled)), 4) == top


def test_citations_name_the_first_page_of_a_range():
    from app.documents import format_citation

    assert format_citation("pump.pdf", {"page": 12, "pages": [12]}) == "pump.pdf, page 12"
    assert format_citation("pump.pdf", {"page": 11, "pages": [11, 12]}) == "pump.pdf, pages 11-12"
    assert format_citation("net.md", {"lines": [40, 58]}) == "net.md, lines 40-58"
    assert format_citation("net.md", {"lines": [7, 7]}) == "net.md, line 7"
    assert format_citation("docs", {"anchor": "install"}) == "docs#install"
    assert format_citation("receipt.jpg", {}) == "receipt.jpg"


def _full_hit(**overrides):
    hit = {
        "score": 0.571428, "content": "MIDI channel: 1 (default)", "title": "TB-03",
        "uri": "tb03.pdf", "domain": "manuals", "source_id": "inbox:manuals",
        "doc_id": "d1", "chunk_index": 4, "heading_path": [], "indexed_at": "2026-09-24",
        "locator": {"page": 3, "pages": [3]}, "citation": "tb03.pdf, page 3",
        "lifecycle": "active", "superseded_by": None,
    }
    return {**hit, **overrides}


def test_model_view_keeps_what_the_model_uses():
    from app.documents import for_model

    assert for_model(_full_hit()) == {
        "content": "MIDI channel: 1 (default)",
        "citation": "tb03.pdf, page 3",
        "doc_id": "d1",
        "chunk_index": 4,
        "score": 0.571,
    }


def test_model_view_reports_lifecycle_only_when_it_is_news():
    from app.documents import for_model

    old = for_model(_full_hit(lifecycle="superseded", superseded_by="tb03-v2.pdf"))
    assert old["lifecycle"] == "superseded" and old["superseded_by"] == "tb03-v2.pdf"
    # The stale banner rides in the content, which is passed through untouched.
    stale = for_model(_full_hit(lifecycle="stale", content="[STALE: old]\nbody"))
    assert stale["lifecycle"] == "stale" and stale["content"].startswith("[STALE")


def test_fetch_context_caps_the_window(tmp_path, monkeypatch):
    from app import main
    from app.pipeline import qdrant_store

    monkeypatch.setattr(settings, "state_db_path", tmp_path / "absent.db")
    asked = {}
    monkeypatch.setattr(
        qdrant_store, "fetch_context", lambda doc_id, idx, **kw: asked.update(kw) or []
    )

    main.fetch_context("d1", 11, before=5, after=5)
    assert asked == {"before": 2, "after": 2}
    main.fetch_context("d1", 11)
    assert asked == {"before": 1, "after": 1}


def test_model_view_passes_errors_and_context_rows_through():
    from app.documents import for_model

    error = {"error": "Unknown domain 'manual'.", "valid_domains": ["manuals"]}
    assert for_model(error) is error
    # fetch_context rows have no score.
    assert "score" not in for_model(_full_hit(score=None))


# --- PDF extraction ----------------------------------------------------------


def test_respace_splits_runs_raw_glued_together():
    """`-raw` drops spaces in letter-spaced text; reading order has them."""
    from app.pipeline.extract.pdf import _respace

    reading = "INJURY OR DEATH. THIS PUMP SHOULD BE\nINSTALLED BY A PROFESSIONAL."
    raw = "INJURYORDEATH.THISPUMP SHOULD BE\nINSTALLED BY A PROFESSIONAL."
    assert _respace(raw, reading) == (
        "INJURY OR DEATH. THIS PUMP SHOULD BE\nINSTALLED BY A PROFESSIONAL."
    )


def test_respace_leaves_words_reading_order_also_produced():
    from app.pipeline.extract.pdf import _respace

    # "therapist" could be spelled "the rapist" from this vocabulary. It is
    # a word reading order produced, so it is never split.
    assert _respace("the therapist", "the rapist the therapist") == "the therapist"
    # Nothing in reading order spells it: left alone rather than guessed at.
    assert _respace("KEYTRANSPOSE", "unrelated words") == "KEYTRANSPOSE"


def test_respace_uses_the_fewest_pieces():
    from app.pipeline.extract.pdf import _respace

    assert _respace("1.Press MasterTune", "1. Press Master Tune MasterTune") == (
        "1. Press MasterTune"
    )


def test_contents_pages_are_recognised_in_both_leader_styles():
    from app.pipeline.extract.pdf import _is_contents_page

    arturia = "Table Of Contents\n" + "\n".join(
        f"1.{i}. Section {i} " + "." * 60 + f" {5 + i}" for i in range(8)
    )
    dell = "Contents | 3\nContents\n" + "\n".join(
        f"Replacing Part {i}" + " ." * 20 + f" {9 + 2 * i}" for i in range(8)
    )
    assert _is_contents_page(arturia, page_count=120)
    assert _is_contents_page(dell, page_count=120)


def test_contents_page_tolerates_a_two_column_order():
    """`-raw` reads Analog Lab's two columns in stored order: mostly ascending."""
    from app.pipeline.extract.pdf import _is_contents_page

    pages = [12, 12, 16, 6, 7, 19, 26, 50, 64, 67, 68, 8, 70, 71, 78, 80]
    text = "\n".join(f"Entry {i} ..........{p}" for i, p in enumerate(pages))
    assert _is_contents_page(text, page_count=120)


def test_leaders_that_are_not_contents_are_kept():
    from app.pipeline.extract.pdf import _is_contents_page

    # A spec table: leaders, bare integers, in no order.
    specs = "\n".join(
        f"{name} ........ {n}" for name, n in
        [("Keys", 25), ("Pads", 16), ("Knobs", 16), ("Steps", 64), ("Weight", 2),
         ("Patterns", 16), ("Voices", 4), ("Outputs", 8)]
    )
    assert not _is_contents_page(specs, page_count=120)
    # A body page with a stray leader line or two.
    body = "Press SHIFT and turn the knob.\n" * 20 + "See Tempo ........ 11\n" * 2
    assert not _is_contents_page(body, page_count=120)
    # Page numbers the document does not have.
    assert not _is_contents_page(
        "\n".join(f"Part {i} ........ {900 + i}" for i in range(8)), page_count=120
    )


def test_pages_are_extracted_in_stored_order(tmp_path, monkeypatch):
    """Every page takes `-raw`, re-spaced from reading order, and says so."""
    from app.pipeline.extract import pdf

    calls = []

    def fake(path, page, mode=pdf.MODE_RAW):
        calls.append((page, mode))
        text = "Selecting Assign Mode\n1.Press [MENU]. " * 10
        return text if mode == pdf.MODE_RAW else text.replace("1.Press", "1. Press")

    monkeypatch.setattr(pdf, "_pdfinfo", lambda path: (2, "SH-01A"))
    monkeypatch.setattr(pdf, "_page_text", fake)
    monkeypatch.setattr(pdf, "_headings", lambda path: {})
    manual = tmp_path / "sh01a.pdf"
    manual.write_bytes(b"%PDF-1.4")

    doc = pdf.PdfExtractor().extract(manual)
    assert sorted(calls) == [(1, "raw"), (1, "reading"), (2, "raw"), (2, "reading")]
    assert [b.extra for b in doc.blocks] == [
        {"page": 1, "extract_mode": "raw"},
        {"page": 2, "extract_mode": "raw"},
    ]
    assert "1. Press [MENU]" in doc.blocks[0].text
    assert "flagged_pages" not in doc.extra


# --- PDF sections ------------------------------------------------------------

_SH01A_XML = """<?xml version="1.0" encoding="UTF-8"?>
<pdf2xml>
<page number="1" position="absolute" top="0" left="0" height="842" width="1191">
<fontspec id="0" size="24" family="MyriadPro" color="#000000"/>
<fontspec id="1" size="10" family="MyriadPro" color="#000000"/>
<fontspec id="2" size="14" family="MyriadPro" color="#ffffff"/>
<fontspec id="3" size="12" family="MyriadPro" color="#000000"/>
<text top="20" left="40" width="80" height="30" font="0"><b>SH-01A</b></text>
<text top="30" left="40" width="80" height="17" font="2"><b>Introduction</b></text>
<text top="60" left="40" width="300" height="13" font="1">Body text that is long enough to set the body size of the page.</text>
<text top="80" left="40" width="300" height="13" font="1">More body text, so that ten point is by far the most common size.</text>
<text top="100" left="40" width="30" height="15" font="3"><b>1.1.</b></text>
<text top="100" left="75" width="120" height="15" font="3"><b>Making the connections</b></text>
<text top="120" left="40" width="30" height="17" font="2">9:00</text>
<text top="140" left="40" width="30" height="17" font="2">A sentence set at display size that runs well past eighty characters and so is not a heading.</text>
</page>
<page number="2" position="absolute" top="0" left="0" height="842" width="1191">
<text top="30" left="40" width="80" height="17" font="2"><b>Key Transpose</b></text>
<text top="60" left="40" width="300" height="13" font="1">Hold down the [KEY TRANSPOSE] button and press any key except the centre C key.</text>
<text top="90" left="40" width="80" height="17" font="2"><b>Selecting Assign Mode</b></text>
<text top="110" left="40" width="60" height="15" font="3"><b>Poly play</b></text>
<text top="130" left="40" width="60" height="15" font="3"><b>Chord play</b></text>
</page>
</pdf2xml>"""


def test_headings_are_found_by_font_size():
    from app.pipeline.extract.pdf import _parse_headings

    assert _parse_headings(_SH01A_XML) == {
        # The 24pt cover title is used once, so it is not a level. `9:00` has
        # no words; the display-size sentence is too long. `1.1.` and its
        # title share a line and are joined.
        1: [("Introduction", 1), ("1.1. Making the connections", 2)],
        2: [("Key Transpose", 1), ("Selecting Assign Mode", 1), ("Poly play", 2), ("Chord play", 2)],
    }


def test_no_headings_without_pdftohtml_output():
    from app.pipeline.extract.pdf import _parse_headings

    assert _parse_headings("") == {}


def test_page_is_cut_at_its_headings():
    from app.pipeline.extract.pdf import _split_sections

    text = (
        "the end of the previous section.\n"
        "Key Transpose\n"
        "Hold down [KEY TRANSPOSE] and press a key.\n"
        "Selecting Assign Mode\n"
        "1. Press the [MENU] button.\n"
        "Poly play\n"
        "Plays polyphonically.\n"
        "Selecting Assign Mode again, in body text.\n"
    )
    headings = [("Key Transpose", 1), ("Selecting Assign Mode", 1), ("Poly play", 2)]
    sections, path = _split_sections(text, headings, [(1, "Sequencer")])

    assert sections == [
        ("the end of the previous section.", ["Sequencer"], False),
        ("Key Transpose\nHold down [KEY TRANSPOSE] and press a key.", ["Key Transpose"], True),
        ("Selecting Assign Mode\n1. Press the [MENU] button.", ["Selecting Assign Mode"], True),
        (
            "Poly play\nPlays polyphonically.\nSelecting Assign Mode again, in body text.",
            ["Selecting Assign Mode", "Poly play"],
            True,
        ),
    ]
    assert path == [(1, "Selecting Assign Mode"), (2, "Poly play")]


def test_a_heading_line_cuts_only_as_often_as_the_font_data_found_it():
    from app.pipeline.extract.pdf import _split_sections

    text = "Sequencer\nThe Sequencer section.\nSequencer\nstill the same section."
    sections, _ = _split_sections(text, [("Sequencer", 1)], [])
    assert len(sections) == 1


def test_a_wrapped_heading_is_one_heading():
    from app.pipeline.extract.pdf import _split_sections

    text = "Thank you for your interest in Arturia Analog\nLab!\nWelcome."
    headings = [("Thank you for your interest in Arturia Analog", 1), ("Lab!", 1)]
    sections, path = _split_sections(text, headings, [])
    assert sections == [(text, ["Thank you for your interest in Arturia Analog Lab!"], True)]


def test_extractor_emits_sections_with_their_path(tmp_path, monkeypatch):
    from app.pipeline.extract import pdf

    pages = {1: "Sequencer\nThe sequencer plays.", 2: "continues here.\nHold\nHold notes."}
    monkeypatch.setattr(pdf, "_pdfinfo", lambda path: (2, "SH-01A"))
    monkeypatch.setattr(pdf, "_page_text", lambda path, page, mode=pdf.MODE_RAW: pages[page] * 1)
    monkeypatch.setattr(pdf, "_headings", lambda path: {1: [("Sequencer", 1)], 2: [("Hold", 1)]})
    manual = tmp_path / "sh01a.pdf"
    manual.write_bytes(b"%PDF-1.4")

    doc = pdf.PdfExtractor().extract(manual)
    assert [(b.extra["page"], b.extra["heading_path"], b.extra["section_start"]) for b in doc.blocks] == [
        (1, ["Sequencer"], True),
        (2, ["Sequencer"], False),
        (2, ["Hold"], True),
    ]
    assert {b.kind for b in doc.blocks} == {"section"}


def _section(text, path, *, start=True, page=1):
    return TextBlock(
        text=text,
        kind="section",
        extra={"page": page, "heading_path": path, "section_start": start},
    )


def test_each_section_gets_its_own_chunk():
    """Two sections that would fit together are still kept apart: packed,
    each one's embedding is the average of both topics."""
    key = _section("Key Transpose\n" + "Hold the button and press a key. " * 8, ["Key Transpose"])
    assign = _section("Assign Mode\n" + "Press MENU then a number button. " * 8, ["Assign Mode"])
    chunks = chunker.chunk_blocks([key, assign])

    assert [c.heading_path for c in chunks] == [["Key Transpose"], ["Assign Mode"]]
    # Each opens on its own heading, so no breadcrumb is repeated above it.
    assert chunks[1].text.startswith("Assign Mode\n")


def test_a_bare_title_is_packed_with_the_section_after_it():
    chapter = _section("3. THE STEP SEQUENCERS", ["3. THE STEP SEQUENCERS"])
    first = _section(
        "3.1. Overview\n" + "The step sequencers play monophonic lines. " * 8,
        ["3. THE STEP SEQUENCERS", "3.1. Overview"],
    )
    chunks = chunker.chunk_blocks([chapter, first])

    assert len(chunks) == 1
    assert chunks[0].text.startswith("3. THE STEP SEQUENCERS\n\n3.1. Overview")


def test_a_continuation_packs_with_its_section_and_keeps_both_pages():
    head = _section("Sequencer\n" + "The sequencer plays. " * 10, ["Sequencer"], page=11)
    tail = _section("It continues on the next page.", ["Sequencer"], start=False, page=12)
    (chunk,) = chunker.chunk_blocks([head, tail])
    assert chunk.extra["locator"] == {"page": 11, "pages": [11, 12]}


def test_every_piece_of_a_long_section_carries_its_breadcrumb():
    long = _section(
        "Pattern Write\n" + "Press a step button to enter a note. " * 200,
        ["Sequencer", "Pattern Write"],
    )
    chunks = chunker.chunk_blocks([long])

    assert len(chunks) > 1
    # The first piece opens on its heading, so only the parent is added.
    assert chunks[0].text.startswith("Sequencer\n\nPattern Write\n")
    for chunk in chunks[1:]:
        assert chunk.text.startswith("Sequencer > Pattern Write\n\n")
    assert all(c.token_count <= settings.chunk_max_tokens for c in chunks)
    assert all(c.heading_path == ["Sequencer", "Pattern Write"] for c in chunks)


def test_a_bare_title_goes_into_the_first_piece_of_a_long_section():
    chapter = _section("5. PROJECTS", ["5. PROJECTS"])
    long = _section(
        "5.1. Saving\n" + "Hold SAVE and press PROJECT. " * 200, ["5. PROJECTS", "5.1. Saving"]
    )
    chunks = chunker.chunk_blocks([chapter, long])

    assert chunks[0].text.startswith("5. PROJECTS\n\n5.1. Saving")
    assert chunks[0].heading_path == ["5. PROJECTS"]
    assert chunks[1].text.startswith("5. PROJECTS > 5.1. Saving\n\n")


def test_blocks_without_a_heading_path_still_pack_together():
    """Transcript turns have no sections; they pack as they always did."""
    turns = [TextBlock(text=f"turn {n}: " + "words " * 20, kind="user") for n in range(3)]
    (chunk,) = chunker.chunk_blocks(turns)
    assert chunk.heading_path == []
    assert chunk.text.startswith("turn 0")


# --- state database --------------------------------------------------------


@pytest.fixture
def read_only_state_dir(tmp_path):
    """data/state as the MCP servers see it: a directory they cannot write."""
    directory = tmp_path / "state"
    directory.mkdir()
    yield directory
    directory.chmod(0o755)


def test_reader_works_on_a_read_only_mount(read_only_state_dir):
    """The writer's file must stay readable after it exits.

    A WAL-mode file cannot be opened read-only once its -wal/-shm files are
    gone and the directory refuses to recreate them, which is exactly the
    MCP servers' `:ro` mount after the one-shot worker exits.
    """
    from app.pipeline import state

    path = read_only_state_dir / "rag.db"
    with state.writer(path) as conn:
        conn.execute(
            "INSERT INTO sources (source_id, domain, source_type) VALUES ('inbox:notes', 'notes', 'inbox')"
        )
    read_only_state_dir.chmod(0o555)

    with state.reader(path) as conn:
        assert [r["source_id"] for r in state.all_sources(conn)] == ["inbox:notes"]


def test_writer_converts_an_existing_wal_database(tmp_path):
    import sqlite3

    from app.pipeline import state

    path = tmp_path / "rag.db"
    legacy = sqlite3.connect(path)
    legacy.execute("PRAGMA journal_mode=WAL")
    legacy.close()

    with state.writer(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_reader_degrades_when_the_file_cannot_be_read(read_only_state_dir):
    from app.pipeline import state

    path = read_only_state_dir / "rag.db"
    path.write_bytes(b"not a database")
    read_only_state_dir.chmod(0o555)

    with state.reader(path) as conn:
        assert state.all_sources(conn) == []


def test_list_sources_includes_inbox_sources_it_cannot_see(tmp_path, monkeypatch):
    """mcp-server has no inbox mount, so inbox sources come from the state db."""
    from app import main
    from app.pipeline import qdrant_store, state

    monkeypatch.setattr(settings, "state_db_path", tmp_path / "rag.db")
    monkeypatch.setattr(settings, "inbox_path", tmp_path / "not-mounted")
    monkeypatch.setattr(settings, "sources_file", tmp_path / "sources.yaml")
    monkeypatch.setattr(qdrant_store, "count_points", lambda *a, **kw: 7)
    (tmp_path / "sources.yaml").write_text(
        "sources:\n"
        "  - {id: dev-notes, type: local, domain: notes, path: /tmp}\n"
        "  - {id: old-notes, type: local, domain: notes, path: /tmp, enabled: false}\n"
    )
    with state.writer() as conn:
        for source_id, domain, kind in [
            ("inbox:manuals", "manuals", "inbox"),
            ("dev-notes", "notes", "local"),
            ("old-notes", "notes", "local"),
        ]:
            state.record_source_start(conn, source_id, domain, kind, "run-1")

    listed = {s["source_id"]: s for s in main.list_sources()}
    assert sorted(listed) == ["dev-notes", "inbox:manuals"]
    assert listed["inbox:manuals"]["domain"] == "manuals"
    assert listed["inbox:manuals"]["tier"] == "open"
    assert listed["inbox:manuals"]["chunks"] == 7


# --- document lifecycle ----------------------------------------------------


@pytest.fixture
def state_db(tmp_path, monkeypatch):
    from app.pipeline import state

    monkeypatch.setattr(settings, "state_db_path", tmp_path / "rag.db")
    state.init()
    return tmp_path / "rag.db"


def _doc(conn, doc_id="d1", uri="topology.md", **kw):
    from app.pipeline import state

    fields = dict(
        doc_id=doc_id, source_id="s", domain="notes", tier=Tier.OPEN.value, uri=uri,
        title=uri, content_hash="h", chunk_count=3, extractor="text",
        status=state.INDEXED, last_seen_run="r1",
    )
    fields.update(kw)
    state.upsert_document(conn, **fields)


def test_lifecycle_defaults_to_active(state_db):
    from app.documents import ACTIVE
    from app.pipeline import state

    with state.writer() as conn:
        _doc(conn)
        assert state.get_document(conn, "d1")["lifecycle"] == ACTIVE


def test_lifecycle_is_separate_from_pipeline_status(state_db):
    """`status` says whether the file could be read; `lifecycle` says whether
    its contents should be believed. One column cannot answer both."""
    from app.documents import STALE
    from app.pipeline import state

    with state.writer() as conn:
        _doc(conn)
        state.set_lifecycle(conn, "d1", STALE, reason="hardware retired")
        row = state.get_document(conn, "d1")
        assert row["status"] == state.INDEXED
        assert row["lifecycle"] == STALE


def test_reindexing_does_not_reset_lifecycle(state_db):
    """Editing a superseded file must not quietly make it current again."""
    from app.documents import SUPERSEDED
    from app.pipeline import state

    with state.writer() as conn:
        _doc(conn)
        state.set_lifecycle(conn, "d1", SUPERSEDED, superseded_by="topology-v2.md")
        _doc(conn, content_hash="changed")  # a re-ingest of the same doc_id
        row = state.get_document(conn, "d1")
        assert row["content_hash"] == "changed"
        assert row["lifecycle"] == SUPERSEDED


def test_tombstones_survive_the_disappearance_sweep(state_db):
    """A retracted document is skipped before extraction, so it never gets the
    run marker. If the sweep collected it, the row that keeps it out would go
    and the next run would index it again."""
    from app.documents import RETRACTED
    from app.pipeline import state

    with state.writer() as conn:
        _doc(conn, doc_id="keep", uri="retracted.md")
        _doc(conn, doc_id="drop", uri="deleted.md")
        state.set_lifecycle(conn, "keep", RETRACTED, reason="wrong")

        missing = {r["doc_id"] for r in state.documents_missing_run(conn, "s", "r2")}
        assert missing == {"drop"}
        assert "keep" in state.tombstones(conn, "s")


def test_reindex_keeps_tombstones_and_lifecycle(state_db, monkeypatch):
    """Reindex used to delete every row for the source -- including the
    tombstone that keeps a retracted file out, so it came straight back."""
    import argparse

    from app import documents, ingest
    from app.pipeline import state
    from app.sources import Source

    with state.writer() as conn:
        _doc(conn, "gone", "bad-spec.md")
        _doc(conn, "old", "rack-plan.md")
        _doc(conn, "live", "topology.md")
        state.set_lifecycle(conn, "gone", documents.RETRACTED, reason="wrong")
        state.set_lifecycle(conn, "old", documents.STALE, reason="decommissioned")
    monkeypatch.setattr(ingest, "all_sources", lambda: [Source(id="s", type="local", domain="notes")])
    monkeypatch.setattr(ingest, "_run", lambda sources, force, dry_run: 0)

    ingest.cmd_reindex(argparse.Namespace(source_id="s"))

    with state.reader() as conn:
        rows = {r["doc_id"]: r for r in conn.execute("SELECT * FROM documents")}
    assert rows["gone"]["lifecycle"] == documents.RETRACTED
    assert rows["gone"]["content_hash"] == "h"
    assert rows["old"]["lifecycle"] == documents.STALE
    assert rows["old"]["lifecycle_reason"] == "decommissioned"
    # Everything not tombstoned reads as changed, so the run re-embeds it.
    assert rows["old"]["content_hash"] == rows["live"]["content_hash"] == ""


def test_rebuild_index_keeps_tombstones_and_lifecycle(state_db, monkeypatch):
    """rebuild-index used to DELETE every open-tier row, so a retracted file
    still on disk was embedded again as active."""
    import argparse

    from app import documents, ingest
    from app.pipeline import qdrant_store, state
    from app.sources import Source

    with state.writer() as conn:
        _doc(conn, "gone", "bad-spec.md")
        _doc(conn, "old", "rack-plan.md")
        _doc(conn, "live", "topology.md")
        state.set_lifecycle(conn, "gone", documents.RETRACTED, reason="wrong")
        state.set_lifecycle(conn, "old", documents.SUPERSEDED, reason="replaced")
    monkeypatch.setattr(ingest, "all_sources", lambda: [Source(id="s", type="local", domain="notes")])
    monkeypatch.setattr(ingest, "_run", lambda sources, force, dry_run: 0)
    monkeypatch.setattr(qdrant_store, "is_tenant", lambda: False)
    monkeypatch.setattr(qdrant_store, "drop_collection", lambda: None)
    monkeypatch.setattr(qdrant_store, "init_collection", lambda: None)

    assert ingest.cmd_rebuild_index(argparse.Namespace(yes=True)) == 0

    with state.reader() as conn:
        rows = {r["doc_id"]: r for r in conn.execute("SELECT * FROM documents")}
        assert "gone" in state.tombstones(conn, "s")
    assert set(rows) == {"gone", "old", "live"}
    assert rows["gone"]["lifecycle"] == documents.RETRACTED
    assert rows["old"]["lifecycle"] == documents.SUPERSEDED
    assert rows["old"]["lifecycle_reason"] == "replaced"
    assert rows["old"]["content_hash"] == rows["live"]["content_hash"] == ""


def test_flagged_pages_leave_out_retracted_documents(state_db):
    from app import documents
    from app.pipeline import state

    with state.writer() as conn:
        _doc(conn, "gone", "intelliflo.pdf", flagged_pages=4)
        _doc(conn, "live", "tb03.pdf", flagged_pages=1)
        state.set_lifecycle(conn, "gone", documents.RETRACTED, reason="wrong")
    with state.reader() as conn:
        assert [r["uri"] for r in state.flagged_pages(conn)] == ["tb03.pdf"]


def test_retracted_documents_have_no_opt_in():
    from app import documents

    every = documents.visible_lifecycles(include_superseded=True, include_stale=True)
    assert documents.RETRACTED not in every
    assert set(every) == {documents.ACTIVE, documents.STALE, documents.SUPERSEDED}


def test_default_search_shows_only_active():
    from app import documents

    assert documents.visible_lifecycles() == [documents.ACTIVE]


def test_review_date_flips_only_when_past(state_db):
    import datetime as dt

    from app.documents import ACTIVE
    from app.pipeline import state

    today = dt.date.today()
    with state.writer() as conn:
        _doc(conn, doc_id="past", uri="old.md")
        _doc(conn, doc_id="future", uri="new.md")
        state.set_lifecycle(
            conn, "past", ACTIVE, review_after=str(today - dt.timedelta(days=1))
        )
        state.set_lifecycle(
            conn, "future", ACTIVE, review_after=str(today + dt.timedelta(days=1))
        )
        due = {r["doc_id"] for r in state.due_for_review(conn, today.isoformat())}
    assert due == {"past"}


def test_stale_banner_is_not_stored_in_the_content(state_db):
    """It is applied at read time, so flipping a flag stays a payload update
    and never becomes a re-embed."""
    from app import documents
    from app.pipeline import qdrant_store

    payload = {
        "content": "Torque to 18 ft-lb.", "uri": "pump.md", "lifecycle": documents.STALE,
        "lifecycle_reason": "superseded hardware", "lifecycle_set_at": "2026-01-01",
        "locator": {"lines": [3, 3]},
    }
    hit = qdrant_store._hit(dict(payload), 0.9)
    assert hit["content"].startswith("[STALE since 2026-01-01: superseded hardware]")
    assert "Torque to 18 ft-lb." in hit["content"]
    assert payload["content"] == "Torque to 18 ft-lb."
    assert hit["citation"] == "pump.md, line 3"


def test_periodic_documents_are_not_flagged_as_versions():
    """A March statement does not retire February's. Auto-detecting would
    silently retire live financial records."""
    from app.pipeline.sync import similar_documents

    rows = [
        {"uri": "statement-2026-02.pdf", "lifecycle": "active"},
        {"uri": "statement-2026-03.pdf", "lifecycle": "active"},
    ]
    assert similar_documents(rows) == []


def test_versioned_filenames_are_offered_as_a_candidate_pair():
    from app.pipeline.sync import similar_documents

    rows = [
        {"uri": "network-topology-v1.md", "lifecycle": "active"},
        {"uri": "network-topology-v2.md", "lifecycle": "active"},
    ]
    assert similar_documents(rows) == [("network-topology-v1.md", "network-topology-v2.md")]


def test_same_named_files_in_different_directories_are_not_versions():
    """Every source tree has many CLAUDE.md and README.md files. Matching on
    the bare filename warns about all of them on every run, and a warning
    nobody reads is worse than none."""
    from app.pipeline.sync import similar_documents

    rows = [
        {"uri": "RAG/CLAUDE.md", "lifecycle": "active"},
        {"uri": "LLM/CLAUDE.md", "lifecycle": "active"},
        {"uri": "RAG/README.md", "lifecycle": "active"},
        {"uri": "SupercellWx/scwx-qt/res/README.md", "lifecycle": "active"},
    ]
    assert similar_documents(rows) == []


def test_versions_in_the_same_directory_are_still_found():
    from app.pipeline.sync import similar_documents

    rows = [
        {"uri": "infra/topology-v1.md", "lifecycle": "active"},
        {"uri": "infra/topology-v2.md", "lifecycle": "active"},
    ]
    assert similar_documents(rows) == [("infra/topology-v1.md", "infra/topology-v2.md")]


def test_superseded_documents_are_not_re_suggested():
    from app.pipeline.sync import similar_documents

    rows = [
        {"uri": "infra/topology-v1.md", "lifecycle": "superseded"},
        {"uri": "infra/topology-v2.md", "lifecycle": "active"},
    ]
    assert similar_documents(rows) == []


def test_scheduling_a_review_does_not_erase_the_existing_reason(state_db):
    """set_lifecycle overwrites lifecycle_reason unconditionally, so reusing it
    to set only a date wiped the note saying why a document was flagged."""
    from app.documents import STALE
    from app.pipeline import state

    with state.writer() as conn:
        _doc(conn)
        state.set_lifecycle(conn, "d1", STALE, reason="hardware decommissioned")
        state.schedule_review(conn, "d1", "2027-01-01")
        row = state.get_document(conn, "d1")
    assert row["lifecycle_reason"] == "hardware decommissioned"
    assert row["review_after"] == "2027-01-01"
    assert row["lifecycle"] == STALE


# --- the sweep after a partial change -----------------------------------------


def test_a_partly_changed_document_keeps_its_unchanged_chunks(tmp_path, monkeypatch):
    """Editing one paragraph re-embeds one chunk. The others must still be
    marked as seen this run, or the sweep deletes them.

    Found by the first ingest with page transcription: a cover page added to
    two manuals left 367 unchanged chunks on the old run marker. The 50% floor
    refused that sweep; smaller edits had not been so lucky, and RAG/CLAUDE.md,
    RAG/README.md and the XPS manual had lost chunks.
    """
    from app.pipeline import embedder, qdrant_store, state, sync
    from app.sources import LOCAL, Source

    monkeypatch.setattr(settings, "state_db_path", tmp_path / "rag.db")
    state.init()
    points: dict[tuple[str, int], dict] = {}

    def upsert(new):
        for p in new:
            points[(p["doc_id"], p["chunk_index"])] = dict(p["payload"])

    def touch(doc_id, run_id):
        for (d, _), payload in points.items():
            if d == doc_id:
                payload["last_seen_run"] = run_id

    def tail(doc_id, n):
        for key in [k for k in points if k[0] == doc_id and k[1] >= n]:
            del points[key]

    def sweep(source_id, run_id, **kw):
        stale = [k for k, p in points.items() if p["last_seen_run"] != run_id]
        for key in stale:
            del points[key]
        return len(stale)

    monkeypatch.setattr(qdrant_store, "existing_chunks", lambda doc_id: {
        i: p["content_hash"] for (d, i), p in points.items() if d == doc_id
    })
    monkeypatch.setattr(qdrant_store, "make_point", lambda **kw: kw)
    monkeypatch.setattr(qdrant_store, "upsert_chunks", upsert)
    monkeypatch.setattr(qdrant_store, "touch_doc", touch)
    monkeypatch.setattr(qdrant_store, "delete_doc_tail", tail)
    monkeypatch.setattr(qdrant_store, "sweep_source", sweep)
    monkeypatch.setattr(embedder, "embed_passages", lambda texts: [[0.0]] * len(texts))
    monkeypatch.setattr(embedder, "sparse_passages", lambda texts: [None] * len(texts))
    monkeypatch.setattr(settings, "chunk_target_tokens", 60)
    monkeypatch.setattr(settings, "chunk_max_tokens", 80)

    docs = tmp_path / "notes"
    docs.mkdir()
    sections = [f"## Section {n}\n\n" + f"Paragraph {n} says something specific. " * 8 for n in range(4)]
    note = docs / "note.md"
    note.write_text("# Note\n\n" + "\n\n".join(sections))
    source = Source(id="notes-dir", type=LOCAL, domain="notes", path=docs)

    sync.sync_source(source, "run-1")
    before = len(points)
    assert before >= 4

    sections[2] = sections[2].replace("specific", "different")
    note.write_text("# Note\n\n" + "\n\n".join(sections))
    result = sync.sync_source(source, "run-2")

    assert 0 < result.chunks_upserted < before, "only the edited section is re-embedded"
    assert result.chunks_deleted == 0
    assert len(points) == before


# --------------------------------------------------------------------------
# Readers wait for Qdrant at startup (ADR-034)
# --------------------------------------------------------------------------


class _FlakyClient:
    def __init__(self, failures, exc):
        self.failures, self.exc, self.calls = failures, exc, 0

    def collection_exists(self, name):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return False


def test_check_collection_waits_while_qdrant_is_unreachable(monkeypatch):
    from qdrant_client.http.exceptions import ResponseHandlingException

    from app.pipeline import qdrant_store

    client = _FlakyClient(2, ResponseHandlingException(ConnectionError("refused")))
    monkeypatch.setattr(qdrant_store, "get_client", lambda: client)
    monkeypatch.setattr(qdrant_store.time, "sleep", lambda s: None)
    assert qdrant_store.check_collection(wait_seconds=60) is False
    assert client.calls == 3


def test_check_collection_gives_up_after_its_deadline(monkeypatch):
    from qdrant_client.http.exceptions import ResponseHandlingException

    from app.pipeline import qdrant_store

    client = _FlakyClient(10**6, ResponseHandlingException(ConnectionError("refused")))
    monkeypatch.setattr(qdrant_store, "get_client", lambda: client)
    with pytest.raises(ResponseHandlingException):
        qdrant_store.check_collection(wait_seconds=0)
    assert client.calls == 1


def test_check_collection_does_not_retry_a_rejected_key(monkeypatch):
    from qdrant_client.http.exceptions import UnexpectedResponse

    from app.pipeline import qdrant_store

    client = _FlakyClient(1, UnexpectedResponse(403, "Forbidden", b"", None))
    monkeypatch.setattr(qdrant_store, "get_client", lambda: client)
    monkeypatch.setattr(qdrant_store.time, "sleep", lambda s: None)
    with pytest.raises(UnexpectedResponse):
        qdrant_store.check_collection(wait_seconds=60)
    assert client.calls == 1


def test_the_chat_evals_answer_key_is_not_indexed():
    """It ranked in the top 3 for five of its own questions."""
    from pathlib import Path

    from app.pipeline import sync
    from app.sources import load_sources

    manifest = Path(__file__).resolve().parent.parent / "sources.yaml"
    if not manifest.exists():
        pytest.skip("sources.yaml is not in the image")
    notes = next(s for s in load_sources(manifest) if s.id == "dev-notes")
    assert sync._matches("LLM/docs/rag-chat-eval.md", notes.exclude)
    assert not sync._matches("LLM/docs/open-webui.md", notes.exclude)
