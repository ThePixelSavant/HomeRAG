"""Values given to make are data, never shell or make syntax.

Audit finding make-recipe-interpolates-values-into-shell: recipes pasted
"$(URI)" into shell text, so a backtick, a closing quote or a make $(shell ...)
inside a file name, a URI or a merchant string the vision model read off a
receipt ran on the host. These tests run the real recipes with every docker
entry point replaced by a program that prints its argv as JSON, and assert that
(a) nothing the payload tried to run ran, and (b) the program received exactly
the value that was typed, as one argument.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")

PAYLOADS = [
    "`touch {m}`",
    'x" ; touch {m} ; echo "',
    "$(shell touch {m})",
    "$$(touch {m})",
    "${{shell touch {m}}}",
    "a b'c;touch {m}",
]

# target, variables to inject, extra fixed variables
CASES = [
    ("retract", ["URI", "REASON"], {}),
    ("restore", ["URI"], {}),
    ("stale", ["URI", "REASON"], {}),
    ("supersede", ["OLD", "NEW"], {}),
    ("transcribe", ["URI", "PAGES"], {}),
    ("query", ["Q"], {}),
    ("list", ["MATCH"], {}),
    ("vault-query", ["Q"], {}),
    ("vault-lifecycle", ["URI", "STATE", "REASON"], {}),
    ("ledger", ["MERCHANT"], {}),
    ("ledger-resolve", ["MERCHANT"], {"ID": "1"}),
    ("receipts-reread", ["URI"], {}),
    ("receipts-compare", ["URI", "MODEL"], {}),
    ("backup-verify", ["BUNDLE"], {}),
    ("backup-restore", ["FROM"], {}),
    ("tenant-create", ["NAME"], {}),
    ("tenant-revoke", ["NAME"], {}),
]


@pytest.fixture
def argdump(tmp_path):
    prog = tmp_path / "argdump"
    prog.write_text("#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    prog.chmod(0o755)
    return prog


def _make(argdump, target, variables):
    cmd = [
        "make", "-s", "--no-print-directory", target,
        f"COMPOSE={argdump}", f"VAULTRUN={argdump}", f"VAULTEXEC={argdump}", f"BACKUP={argdump}",
        *[f"{k}={v}" for k, v in variables.items()],
    ]
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)


def _argv(stdout):
    lines = [json.loads(line) for line in stdout.splitlines() if line.startswith("[")]
    return [a for line in lines for a in line]


def _planted(tmp_path):
    return [p for p in tmp_path.iterdir() if p.name.startswith("pwn")]


@pytest.mark.parametrize("target,names,fixed", CASES, ids=[c[0] for c in CASES])
@pytest.mark.parametrize("n", range(len(PAYLOADS)))
def test_values_reach_the_program_as_literal_arguments(tmp_path, argdump, target, names, fixed, n):
    marker = tmp_path / f"pwn-{n}"
    payload = PAYLOADS[n].format(m=marker)
    proc = _make(argdump, target, {**fixed, **{name: payload for name in names}})

    assert not _planted(tmp_path), f"{target}: a payload ran: {proc.stderr}"
    assert proc.returncode == 0, f"{target}: {proc.stderr}"
    argv = _argv(proc.stdout)
    assert argv, f"{target}: the program was never called: {proc.stdout!r}"
    assert argv.count(payload) >= 1, f"{target}: {payload!r} did not arrive intact in {argv}"


@pytest.mark.parametrize("n", range(len(PAYLOADS)))
def test_add_takes_a_hostile_file_name_literally(tmp_path, argdump, n):
    """The file name is chosen by whoever named the file."""
    # A file name cannot contain "/", so the payload's marker is relative to
    # make's working directory: the repo root.
    marker = f"pwn-add-{n}"
    name = PAYLOADS[n].format(m=marker)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / name).write_text("x")
    try:
        proc = _make(argdump, "add", {"FILE": str(docs / name), "DOMAIN": "manuals"})
        assert not (ROOT / marker).exists(), "a file name ran as shell"
    finally:
        (ROOT / marker).unlink(missing_ok=True)

    assert not _planted(tmp_path), proc.stderr
    assert proc.returncode == 0, proc.stderr
    assert f"/import/{name}" in _argv(proc.stdout)


@pytest.mark.parametrize("n", range(len(PAYLOADS)))
def test_a_value_is_not_expanded_by_make_even_when_the_target_ignores_it(tmp_path, argdump, n):
    """`export` re-expands every variable when make builds a recipe's
    environment, so quoting in the recipes alone would not be enough."""
    marker = tmp_path / f"pwn-{n}"
    proc = _make(argdump, "status", {"URI": PAYLOADS[n].format(m=marker), "NAME": PAYLOADS[n].format(m=marker)})
    assert not _planted(tmp_path), proc.stderr


def test_no_recipe_pastes_a_user_variable_into_shell_text():
    """The rule, stated once, so a new target cannot quietly break it: user
    variables appear in recipes only as presence tests or "$$VAR"."""
    import re

    makefile = (ROOT / "Makefile").read_text()
    names = re.search(r"USER_VARS := (.*?)\n\$\(foreach", makefile, re.S).group(1)
    names = {n for n in re.sub(r"\\\n", " ", names).split()}
    assert {"URI", "FILE", "MERCHANT", "REASON", "NAME", "FROM"} <= names
    offenders = []
    for line in makefile.splitlines():
        if not line.startswith("\t"):
            continue
        # A presence test: $(if $(VAR),...) -- its value is dropped, never emitted.
        stripped = re.sub(r"\$\(if \$\([A-Z_]+\),", "$(if X,", line)
        for var in names:
            if re.search(rf"\$\({var}\)", stripped):
                offenders.append(f"{var}: {line.strip()}")
    assert not offenders, offenders
