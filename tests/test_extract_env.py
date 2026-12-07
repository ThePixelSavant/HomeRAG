"""Poppler runs with no credentials (ADR-037).

pdftotext, pdfinfo, pdftohtml and pdftoppm parse files anyone can send. A
compromised one would start with this process's whole environment, so every
call hands it PATH and locale only.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.pipeline.extract import base, pdf, receipt, transcribe

SECRETS = {
    "QDRANT_API_KEY": "main-key-that-signs-every-tenant-token",
    "QDRANT_READ_ONLY_API_KEY": "ro",
    "MCP_CLIENT_TOKENS": "a:b",
    "REPORT_TOKEN": "r",
    "VAULT_JWT_SECRET": "v",
}


@pytest.fixture
def seen(monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    calls: list[dict] = []

    def fake_run(argv, **kwargs):
        calls.append({"argv": argv, "env": kwargs.get("env", "INHERITED")})
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _assert_clean(calls):
    assert calls, "no subprocess was started"
    for call in calls:
        env = call["env"]
        assert env != "INHERITED", f"{call['argv'][0]} inherited the environment"
        assert not set(env) & set(SECRETS), f"{call['argv'][0]} was handed a secret"
        assert "PATH" in env


def test_tool_env_is_path_and_locale_only(monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LANG", "C.UTF-8")
    env = base.tool_env()
    assert set(env) <= {"PATH", "LANG", "LC_ALL", "LC_CTYPE"}
    assert env["LANG"] == "C.UTF-8"


def test_pdf_extraction_subprocesses_get_no_qdrant_key(seen, tmp_path):
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF-1.4")
    pdf._pdfinfo(path)
    pdf._page_text(path, 1)
    pdf._page_text(path, 1, mode=pdf.MODE_READING)
    pdf._pdftohtml_xml(path)
    _assert_clean(seen)
    assert {c["argv"][0] for c in seen} == {"pdfinfo", "pdftotext", "pdftohtml"}


def test_page_rendering_subprocesses_get_no_qdrant_key(seen, tmp_path):
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF-1.4")
    with pytest.raises(FileNotFoundError):  # the fake renders nothing
        transcribe.render_page(path, 1)
    receipt._text_layer(path)
    receipt._render_pages(path)
    _assert_clean(seen)
    assert {c["argv"][0] for c in seen} == {"pdftoppm", "pdftotext"}
