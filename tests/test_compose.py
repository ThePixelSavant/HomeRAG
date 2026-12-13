"""What each container is given, read from docker-compose.yml (ADR-033).

Compose files are not otherwise tested, and every rule here is one line of
YAML away from being undone: an `env_file: .env` pasted back onto mcp-server
hands the model-facing server every secret in it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "docker-compose.yml"

pytestmark = pytest.mark.skipif(not COMPOSE.exists(), reason="docker-compose.yml not present")

# Only these services may hold the identity secret.
VAULT_SERVICES = {"mcp-vault"}
VAULT_ONLY = {
    "VAULT_JWT_SECRET",
    "VAULT_ALLOWED_EMAILS",
    "VAULT_ALLOWED_ROLES",
    "VAULT_KEY_TTL_SECONDS",
    "VAULT_GRANT_TTL_SECONDS",
    "VAULT_REDEEM_TTL_SECONDS",
}
# Services that get an explicit list, never a whole env file.
ALLOWLISTED = {"mcp-server", "rag-admin", "ingestion-worker", "qdrant-admin"}
# Of those, the ones that hold a read-only key (the others write).
READERS = {"mcp-server", "rag-admin"}


@pytest.fixture(scope="module")
def services() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def _env_files(service: dict) -> list[str]:
    files = service.get("env_file") or []
    if isinstance(files, (str, dict)):
        files = [files]
    return [f["path"] if isinstance(f, dict) else f for f in files]


def _env_keys(service: dict) -> set[str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return {item.split("=", 1)[0] for item in env}
    return set(env)


def _env_file_keys(path: Path) -> set[str]:
    return {m.group(1) for m in re.finditer(r"^([A-Z][A-Z0-9_]*)=", path.read_text(), re.M)}


@pytest.mark.parametrize("name", sorted(ALLOWLISTED))
def test_allowlisted_services_get_no_env_file(services, name):
    assert not _env_files(services[name]), f"{name} must list its variables, not read an env file"


@pytest.mark.parametrize("name", sorted(ALLOWLISTED))
def test_allowlisted_variables_are_real_settings(services, name):
    # A typo here would silently fall back to a default.
    fields = {f.upper() for f in Settings.model_fields}
    unknown = _env_keys(services[name]) - fields
    assert not unknown, f"{name} sets variables no setting reads: {sorted(unknown)}"


def test_only_the_vault_reads_env_vault(services):
    for name, service in services.items():
        if name in VAULT_SERVICES:
            assert ".env.vault" in _env_files(service)
        else:
            assert ".env.vault" not in _env_files(service), name


def test_no_other_service_is_handed_a_vault_secret(services):
    for name, service in services.items():
        if name not in VAULT_SERVICES:
            assert not (_env_keys(service) & VAULT_ONLY), name


def test_vault_settings_live_in_env_vault_not_env():
    # .env reaches the worker and is read by make; the vault's settings must
    # not drift back into it.
    env_example = ROOT / ".env.example"
    vault_example = ROOT / ".env.vault.example"
    assert not (_env_file_keys(env_example) & VAULT_ONLY)
    assert VAULT_ONLY <= _env_file_keys(vault_example)


def test_qdrant_keys_are_required(services):
    # `:?` makes compose refuse to start without them; `:-` let an empty key
    # through, which is an unauthenticated Qdrant on a shared bridge.
    qdrant = services["qdrant"]["environment"]
    for var in ("QDRANT__SERVICE__API_KEY", "QDRANT__SERVICE__READ_ONLY_API_KEY"):
        assert ":?" in qdrant[var], var


@pytest.mark.parametrize("name", sorted(READERS))
def test_readers_get_the_read_only_qdrant_key(services, name):
    assert services[name]["environment"]["QDRANT_API_KEY"].startswith(
        "${QDRANT_READ_ONLY_API_KEY:?"
    )


def test_the_worker_that_parses_untrusted_files_never_holds_the_main_key(services):
    """ADR-037. QDRANT_API_KEY is Qdrant's global admin key and the HS256 key
    that signs every tenant token; the worker opens third-party PDFs."""
    worker = services["ingestion-worker"]
    assert not _env_files(worker)
    key = worker["environment"]["QDRANT_API_KEY"]
    # Optional at the compose level so `make worker-token` can mint it;
    # get_client refuses to run without it (test_qdrant_key_missing...).
    assert key == "${QDRANT_WORKER_TOKEN:-}", key
    assert "${QDRANT_API_KEY" not in key
    # Nor any other secret it has no use for.
    secrets = {"QDRANT_READ_ONLY_API_KEY", "MCP_CLIENT_TOKENS", "REPORT_TOKEN"} | VAULT_ONLY
    assert not _env_keys(worker) & secrets


def test_only_the_worker_gets_the_llama_server_key(services):
    """ADR-043. `:-`, so `make worker-token` still runs before it is set."""
    holders = [n for n, svc in services.items() if "LLAMA_API_KEY" in _env_keys(svc)]
    assert holders == ["ingestion-worker"]
    assert services["ingestion-worker"]["environment"]["LLAMA_API_KEY"] == "${LLAMA_API_KEY:-}"


def test_the_main_key_lives_in_an_admin_profile_that_parses_nothing(services):
    admin = services["qdrant-admin"]
    assert admin["profiles"] == ["admin"]
    assert admin["environment"]["QDRANT_API_KEY"].startswith("${QDRANT_API_KEY:?")
    assert not _env_files(admin)
    # Documents are not mounted: nothing here can open one.
    mounts = " ".join(admin.get("volumes", []))
    assert "/docs" not in mounts and "/transcripts" not in mounts
    # And nothing else may take the main key.
    holders = [n for n, svc in services.items()
               if "${QDRANT_API_KEY" in str((svc.get("environment") or {}).get("QDRANT_API_KEY", ""))]
    assert holders == ["qdrant-admin"]


def test_mcp_server_gets_its_client_tokens(services):
    assert "MCP_CLIENT_TOKENS" in _env_keys(services["mcp-server"])


def test_env_vault_is_gitignored():
    gitignore = ROOT / ".gitignore"
    if not gitignore.exists():
        pytest.skip(".gitignore is not in the image")
    assert ".env.vault" in gitignore.read_text().split()


# --------------------------------------------------------------------------
# Qdrant's container (ADR-034)
# --------------------------------------------------------------------------


def test_qdrant_is_the_hardened_image_pinned_by_digest(services):
    image = services["qdrant"]["image"]
    assert image.startswith("dhi.io/qdrant@sha256:"), image


def test_qdrant_runs_with_nothing_it_does_not_need(services):
    q = services["qdrant"]
    assert q["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in q["security_opt"]
    assert q["read_only"] is True
    assert q["user"].startswith("${RAG_UID:-1000}")
    assert q["environment"]["QDRANT__TELEMETRY_DISABLED"] == "true"


def test_nothing_waits_on_a_qdrant_healthcheck_that_cannot_exist(services):
    # The image has no shell to run one; service_healthy would never start.
    assert "healthcheck" not in services["qdrant"]
    for name, service in services.items():
        dep = (service.get("depends_on") or {})
        if isinstance(dep, dict) and "qdrant" in dep:
            assert dep["qdrant"]["condition"] == "service_started", name


# --------------------------------------------------------------------------
# Tenants of a shared Qdrant (ADR-035)
# --------------------------------------------------------------------------

TENANT_COMPOSE = ROOT / "docker-compose.tenant.yml"


class _ComposeLoader(yaml.SafeLoader):
    """safe_load plus compose's `!reset`, which plain YAML does not know."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: {"__reset__": True})


def test_qdrant_accepts_scoped_tokens(services):
    assert services["qdrant"]["environment"]["QDRANT__SERVICE__JWT_RBAC"] == "true"


@pytest.mark.skipif(not TENANT_COMPOSE.exists(), reason="docker-compose.tenant.yml not present")
def test_the_tenant_override_runs_no_qdrant_and_points_everything_at_the_shared_one(services):
    override = yaml.load(TENANT_COMPOSE.read_text(), Loader=_ComposeLoader)["services"]
    # Never started: a profile nothing enables.
    assert override["qdrant"]["profiles"]
    for name, service in services.items():
        if "qdrant_url" not in {k.lower() for k in _env_keys(service)}:
            continue
        # Every service that talks to Qdrant is redirected, and must be told where.
        assert override[name]["environment"]["QDRANT_URL"].startswith("${QDRANT_URL:?"), name
        deps = service.get("depends_on") or {}
        if "qdrant" in deps:
            assert override[name]["depends_on"] == {"__reset__": True}, name
    # The override adds no secrets of its own and no env file.
    for name, service in override.items():
        assert not _env_files(service), name
        assert not (_env_keys(service) & VAULT_ONLY), name


def test_qdrant_key_missing_fails_closed(monkeypatch):
    """The worker's token is optional at the compose level so `make
    worker-token` can run before one exists. The client must then refuse to
    connect unkeyed rather than quietly try."""
    from app.config import settings
    from app.pipeline import qdrant_store

    qdrant_store.reset_client()
    monkeypatch.setattr(settings, "qdrant_api_key", None)
    try:
        with pytest.raises(qdrant_store.QdrantKeyMissing, match="make worker-token"):
            qdrant_store.get_client()
    finally:
        qdrant_store.reset_client()


def test_worker_token_can_be_minted_before_it_exists():
    """Regression: `${QDRANT_WORKER_TOKEN:?}` on ingestion-worker made every
    compose command -- including `make worker-token` -- fail while unset."""
    text = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text()
    assert "${QDRANT_WORKER_TOKEN:?" not in text


def test_compose_vision_model_default_matches_settings(services):
    """A `${VAR:-x}` default in compose always reaches the container, so it
    overrides the Settings default whenever .env leaves the variable unset.

    After ADR-039 moved `vision_model` to qwen4, compose still defaulted to
    qwen3-vl. Ingestion would have asked the router for a model it no longer
    serves.
    """
    expected = Settings.model_fields["vision_model"].default
    for name, service in services.items():
        value = (service.get("environment") or {}).get("VISION_MODEL")
        if value is None:
            continue
        m = re.fullmatch(r"\$\{VISION_MODEL:-([^}]*)\}", str(value))
        assert m, f"{name}: VISION_MODEL should be ${{VISION_MODEL:-...}}, got {value!r}"
        assert m.group(1) == expected, name
    example = dict(
        line.split("=", 1) for line in (ROOT / ".env.example").read_text().splitlines()
        if line.startswith("VISION_MODEL=")
    )
    assert example.get("VISION_MODEL") == expected
