-include .env
export

# Values the user types (a file name, a URI, a merchant read off a receipt) are
# DATA. Left as command-line variables they are recursively expanded, so a
# $(shell ...) inside one runs when make builds a recipe or its environment,
# and pasted into recipe text a backtick or a closing quote runs in the shell.
# Freeze each as a simple variable holding the literal text ($(value) is not
# expanded again), and let recipes read it only as a quoted shell variable
# ("$$URI"). $(if $(VAR),...) stays fine as a presence test whose output is
# "$$VAR". Never write "$(VAR)" in a recipe.
USER_VARS := FILE URI DOMAIN DOMAINS MOVE SOURCE PAGES CLEAR Q LIMIT SUPERSEDED STALE ARGS \
             JSON NORECORD YES FORCE MATCH ALL OLD NEW AFTER REASON STATE TTL MERCHANT \
             CATEGORY START END GROUP ID TOTAL DATE CODE N KEEP REPO BUNDLE VAULT FROM \
             NAME READ DAYS REVOKE ADMIN_PORT MODEL
$(foreach v,$(USER_VARS),$(if $(filter undefined,$(origin $(v))),,$(eval override $(v) := $$(value $(v)))))

COMPOSE    = docker compose
WORKER     = $(COMPOSE) run --rm ingestion-worker
# The only container that holds Qdrant's main key (ADR-037). It parses nothing.
# The worker holds a token scoped to this install's own collections, because it
# opens untrusted PDFs. Anything that creates or drops a collection, or mints a
# token, goes through here.
ADMIN      = $(COMPOSE) run --rm qdrant-admin
# Vault control commands must reach the RUNNING vault server, because that is
# the process holding the key in memory. A one-shot container would derive a
# key into its own memory and then exit.
VAULTEXEC  = docker exec -it mcp-vault python -m app.vaultctl
VAULTRUN   = docker exec mcp-vault python -m app.vaultctl
# Owned by ~/Dev/LLM, which owns vault-net. Fails if anything but open-webui
# and mcp-vault can reach the vault.
VAULTNET_CHECK = $(HOME)/Dev/LLM/scripts/check-vault-net.sh
# Off-machine backups run on the host: restic, the NAS/USB mounts and the
# restic password never enter a container (ADR-032).
BACKUP     = scripts/rag-backup

.PHONY: up check-vault-net down logs build doctor warm-cache ingest reindex transcribe add query eval status \
        rebuild-index review-quarantine supersede stale retract restore lifecycle list \
        unlock lock vault-status vault-query vault-list vault-lifecycle \
        approve vault-audit ledger ledger-review ledger-resolve receipts-reread receipts-compare admin test \
        backup backup-local backup-offsite backup-offsite-init backup-list backup-verify \
        backup-restore backup-ack tenant-create tenant-token tenant-list tenant-revoke \
        tenant-delete worker-token init-collection reset-collection

## --- stack ---------------------------------------------------------------

up:                     ## Start qdrant, mcp-server, mcp-vault and rag-admin, then verify vault-net
	$(COMPOSE) up -d
	@$(VAULTNET_CHECK) || { echo "vault-net isolation FAILED -- see above; stop with 'make down' and fix before use"; exit 1; }

check-vault-net:        ## Verify only open-webui and mcp-vault can reach the vault
	@$(VAULTNET_CHECK)

down:
	$(COMPOSE) down

build:
	$(COMPOSE) --profile tools build

logs:
	$(COMPOSE) logs -f

## --- open tier -----------------------------------------------------------

doctor:                 ## Preflight: reachability, paths, fingerprint, backlogs
	@rc=0; $(WORKER) doctor || rc=1; \
	$(COMPOSE) exec -T mcp-server python -m app.mcp_auth 2>/dev/null \
		|| echo "[ warn ] mcp clients                not checked: mcp-server is not running. 'make up' starts it; if it keeps restarting, 'docker compose logs mcp-server' says why"; \
	exit $$rc

warm-cache:             ## Download and load the embedding models
	$(WORKER) warm-cache

ingest:                 ## Sync all sources (SOURCE=id DOMAIN=d FORCE=1 to narrow)
	$(WORKER) ingest $(if $(SOURCE),--source "$$SOURCE") $(if $(DOMAIN),--domain "$$DOMAIN") $(if $(FORCE),--force)

reindex:                ## Force a full re-embed of one source: make reindex SOURCE=id
	@[ -n "$$SOURCE" ] || { echo "usage: make reindex SOURCE=<source-id>"; exit 2; }
	$(WORKER) reindex "$$SOURCE"

transcribe:             ## Vision-read PDF pages: make transcribe URI=<uri> PAGES=3,5-7|all  (or CLEAR=1)
	@[ -n "$$URI" ] && [ -n "$$PAGES$$CLEAR" ] || { echo "usage: make transcribe URI=<uri> PAGES=3,5-7|all  (or CLEAR=1)"; exit 2; }
	$(WORKER) transcribe "$$URI" $(if $(CLEAR),--clear,--pages "$$PAGES") $(if $(DOMAIN),--domain "$$DOMAIN")

# The worker mounts ./data, LOCAL_DOCS_PATH and CLAUDE_PROJECTS_PATH and
# nothing else, so a file anywhere else on the host -- ~/Documents, ~/Downloads,
# a USB stick -- is simply not visible inside the container, and `add` failed
# with a bare "is not a file" that pointed at the path rather than the mount.
# So bind the file's own directory in for the life of the one command.
# Read-only unless MOVE=1, which has to delete the original and therefore needs
# write on the directory holding it.
#
# dirname/basename run in the shell, not via make's $(dir)/$(notdir), because
# make's functions split on whitespace and would mangle any path with a space.
add:                    ## File a document and ingest it: make add FILE=x.pdf DOMAIN=manuals
	@[ -n "$$FILE" ] && [ -n "$$DOMAIN" ] || { echo "usage: make add FILE=<path> DOMAIN=<domain> [MOVE=1]"; exit 2; }
	@[ -f "$$FILE" ] || { printf 'make add: %s: no such file on the host\n' "$$FILE"; exit 2; }
	@dir="$$(cd "$$(dirname -- "$$FILE")" && pwd)"; base="$$(basename -- "$$FILE")"; \
	 $(COMPOSE) run --rm -v "$$dir:/import$(if $(MOVE),,:ro)" ingestion-worker \
	   add "/import/$$base" --domain "$$DOMAIN" $(if $(MOVE),--move)

query:                  ## Search the open tier: make query Q="priming the pump"
	@[ -n "$$Q" ] || { echo 'usage: make query Q="..."'; exit 2; }
	$(WORKER) query "$$Q" $(if $(DOMAINS),--domains "$$DOMAINS") $(if $(LIMIT),--limit "$$LIMIT") \
	  $(if $(SUPERSEDED),--include-superseded) $(if $(STALE),--include-stale) $$ARGS

eval:                   ## Rank known answers in search, and record the run: make eval [FILE=tests/retrieval/q.yaml] [JSON=1] [NORECORD=1]
	$(WORKER) eval $(if $(FILE),--file "$$FILE") $(if $(JSON),--json) $(if $(NORECORD),--no-record) $$ARGS

status:                 ## Index health, per-domain counts, vault state, backlogs
	$(WORKER) status $(if $(JSON),--json)

review-quarantine:      ## Documents the sensitivity scan held back from indexing
	$(WORKER) review-quarantine

# The read-only dashboard served by rag-admin (ADR-031). Log in with
# REPORT_TOKEN from .env.
admin:                  ## Open the read-only dashboard in a browser
	@echo "http://127.0.0.1:$${ADMIN_PORT:-8090}/  (log in with REPORT_TOKEN from .env)"
	@[ -n "$$REPORT_TOKEN" ] || echo "REPORT_TOKEN is not set in .env: every page will answer 404"
	@command -v xdg-open >/dev/null && xdg-open "http://127.0.0.1:$${ADMIN_PORT:-8090}/" >/dev/null 2>&1 || true

# Clears the collection and re-embeds every open-tier document, keeping every
# tombstone and lifecycle flag. The vault is NOT touched. The worker's token
# cannot change the embedding model: after changing EMBED_MODEL or EMBED_DIM
# run `make reset-collection` (admin profile), then `make ingest`.
rebuild-index:
	$(WORKER) rebuild-index $(if $(YES),--yes)

## --- Qdrant admin (ADR-037) ----------------------------------------------
##
## These run in qdrant-admin, the one container with Qdrant's main key. Nothing
## there opens a document; the worker, which does, holds a scoped token.

worker-token:           ## Mint the worker's Qdrant token -> QDRANT_WORKER_TOKEN in .env  [DAYS=365] [REVOKE=1]
	@$(ADMIN) worker-token $(if $(DAYS),--days "$$DAYS") $(if $(REVOKE),--revoke)

init-collection:        ## Create the collection if it does not exist (first run)
	@$(ADMIN) init-collection

reset-collection:       ## Drop and re-create the collection after an EMBED_MODEL/EMBED_DIM change, then: make ingest
	$(ADMIN) reset-collection $(if $(YES),--yes)

## --- document lifecycle --------------------------------------------------
##
## Four states: active, superseded (replaced by a named document), stale (out
## of date, no replacement) and retracted (wrong, or unwanted here).
##
## Supersession is never inferred. Ingest names likely pairs and stops there,
## because periodic documents are not versions of each other -- a March
## statement does not retire February's, and auto-detecting would silently
## retire live financial records.

list:                   ## Every open-tier document: make list [DOMAIN=d] [MATCH=x] [ALL=1]
	$(WORKER) list $(if $(DOMAIN),--domain "$$DOMAIN") $(if $(MATCH),--match "$$MATCH") \
	  $(if $(ALL),--all) $(if $(JSON),--json)

lifecycle:              ## Documents that are not plainly active
	$(WORKER) lifecycle $(if $(JSON),--json)

supersede:              ## make supersede OLD=<uri> NEW=<uri> [DOMAIN=d]
	@[ -n "$$OLD" ] && [ -n "$$NEW" ] || { echo "usage: make supersede OLD=<uri> NEW=<uri>"; exit 2; }
	$(WORKER) supersede "$$OLD" "$$NEW" $(if $(DOMAIN),--domain "$$DOMAIN")

stale:                  ## make stale URI=<uri> [AFTER=YYYY-MM-DD] [REASON="..."]
	@[ -n "$$URI" ] || { echo 'usage: make stale URI=<uri> [AFTER=<date>] [REASON="..."]'; exit 2; }
	$(WORKER) stale "$$URI" $(if $(AFTER),--after "$$AFTER") $(if $(REASON),--reason "$$REASON") \
	  $(if $(DOMAIN),--domain "$$DOMAIN")

# Deletes the vectors and leaves a tombstone. Deleting the file alone is not a
# removal: a copy elsewhere in the tree, or a restored backup, is re-indexed on
# the next run. The tombstone is what makes it stick.
retract:                ## make retract URI=<uri> REASON="..."
	@[ -n "$$URI" ] && [ -n "$$REASON" ] || { echo 'usage: make retract URI=<uri> REASON="..."'; exit 2; }
	$(WORKER) retract "$$URI" --reason "$$REASON" $(if $(DOMAIN),--domain "$$DOMAIN")

restore:                ## Clear a flag: make restore URI=<uri>  (then make ingest)
	@[ -n "$$URI" ] || { echo "usage: make restore URI=<uri>"; exit 2; }
	$(WORKER) restore "$$URI" $(if $(DOMAIN),--domain "$$DOMAIN")

## --- vault ---------------------------------------------------------------
##
## The passphrase is only ever read from a terminal. It is deliberately not
## accepted from a flag, a file or an environment variable -- that is the
## mechanism that stops a model from unlocking the vault on its own.

unlock:                 ## Unlock the vault (prompts; key lives in memory with a TTL)
	@$(VAULTEXEC) unlock $(if $(TTL),--ttl "$$TTL")

lock:                   ## Seal the vault now and wipe the key
	@$(VAULTRUN) lock

vault-status:
	@$(VAULTRUN) status

vault-list:             ## Every vault document: make vault-list [DOMAIN=d] [ALL=1]
	@$(VAULTRUN) list $(if $(DOMAIN),--domain "$$DOMAIN") $(if $(ALL),--all) $(if $(JSON),--json)

vault-query:            ## Search the vault as a human: make vault-query Q="..."
	@[ -n "$$Q" ] || { echo 'usage: make vault-query Q="..."'; exit 2; }
	@$(VAULTRUN) query "$$Q" $(if $(LIMIT),--limit "$$LIMIT")

# Same four states as the open tier. Retraction here also destroys the
# encrypted original, which `make retract` has no equivalent of.
vault-lifecycle:        ## make vault-lifecycle URI=<uri> STATE=retracted REASON="..."
	@[ -n "$$URI" ] && [ -n "$$STATE" ] || { echo 'usage: make vault-lifecycle URI=<uri> STATE=<state> [REASON="..."]'; exit 2; }
	@$(VAULTRUN) lifecycle "$$URI" "$$STATE" $(if $(REASON),--reason "$$REASON") \
	  $(if $(NEW),--superseded-by "$$NEW") $(if $(DOMAIN),--domain "$$DOMAIN")

ledger:                 ## Receipt totals in exact cents: make ledger [START=] [END=] [MERCHANT=] [GROUP=month]
	@$(VAULTRUN) ledger $(if $(START),--start "$$START") $(if $(END),--end "$$END") \
	  $(if $(MERCHANT),--merchant "$$MERCHANT") $(if $(CATEGORY),--category "$$CATEGORY") \
	  $(if $(GROUP),--group-by "$$GROUP") $(if $(LIMIT),--limit "$$LIMIT")

receipts-reread:        ## Re-read filed receipts from their encrypted originals: make receipts-reread [URI=IMG_1.jpg]
	$(WORKER) receipts-reread $(if $(URI),--uri "$$URI")

receipts-compare:       ## Read filed receipts again and diff against the ledger; writes nothing: make receipts-compare [MODEL=<id>] [URI=IMG_1.jpg]
	$(COMPOSE) run --rm $(if $(MODEL),-e VISION_MODEL="$$MODEL") ingestion-worker receipts-compare $(if $(URI),--uri "$$URI")

ledger-review:          ## Ledger rows flagged for a human, with why
	@$(VAULTRUN) ledger-review $(if $(JSON),--json)

ledger-resolve:         ## Correct/confirm a flagged row: make ledger-resolve ID=n [TOTAL=] [DATE=] [MERCHANT=] [CATEGORY=]
	@[ -n "$$ID" ] || { echo 'usage: make ledger-resolve ID=<n> [TOTAL=12.49] [DATE=2026-09-24] [MERCHANT=..] [CATEGORY=..]'; exit 2; }
	@$(VAULTRUN) ledger-resolve "$$ID" $(if $(TOTAL),--total "$$TOTAL") $(if $(DATE),--date "$$DATE") \
	  $(if $(MERCHANT),--merchant "$$MERCHANT") $(if $(CATEGORY),--category "$$CATEGORY")

approve:                ## Release one pending request: make approve CODE=123456
	@$(VAULTEXEC) approve $(if $(CODE),--code "$$CODE")

vault-audit:            ## Every access attempt, allowed or denied
	@$(VAULTRUN) audit $(if $(N),--limit "$$N")

## --- backups (ADR-032) ----------------------------------------------------
##
## A local bundle (rag.db, the vault as ciphertext + its salt, Qdrant
## snapshots) in data/backups/, then restic to every repo in
## ~/.config/rag-backup/repos.d/. Each destination is treated as hostile.

# The off-machine step runs even if the local one failed: yesterday's bundle
# and the inbox are still worth sending. Fails if either did.
backup:                 ## Local bundle, then every off-machine repo
	@rc=0; $(WORKER) backup || rc=$$?; $(BACKUP) offsite || rc=$$?; exit $$rc

backup-local:           ## Just the local bundle in data/backups/
	$(WORKER) backup $(if $(KEEP),--keep "$$KEEP")

backup-offsite:         ## Just the restic push of the newest bundle + inbox
	@$(BACKUP) offsite

backup-offsite-init:    ## Create a restic repo: make backup-offsite-init REPO=nas
	@[ -n "$$REPO" ] || { echo "usage: make backup-offsite-init REPO=<name in repos.d>"; exit 2; }
	@$(BACKUP) init "$$REPO"

backup-list:            ## Local bundles, latest outcome per destination, repo snapshots
	$(WORKER) backup-list $(if $(JSON),--json)
	@$(BACKUP) snapshots

backup-verify:          ## Check a bundle: make backup-verify [BUNDLE=rag-...] [VAULT=1]
	$(WORKER) backup-verify $(if $(BUNDLE),--bundle "$$BUNDLE") $(if $(VAULT),--vault)

# Servers but qdrant stopped first. Moves the current data aside, never deletes.
backup-restore:         ## make backup-restore FROM=<bundle> | FROM=<repo>:<snapshot-id|latest>
	@[ -n "$$FROM" ] || { echo "usage: make backup-restore FROM=<bundle name> | FROM=<repo>:<snapshot>"; exit 2; }
	@$(BACKUP) restore "$$FROM"

backup-ack:             ## Accept a reported rollback and re-baseline: make backup-ack REPO=nas
	@[ -n "$$REPO" ] || { echo "usage: make backup-ack REPO=<name>"; exit 2; }
	@$(BACKUP) ack "$$REPO"

## --- tenants of a shared Qdrant (ADR-035) ---------------------------------
##
## Admin only: run on the machine that hosts Qdrant, whose worker holds the
## main key. Each tenant gets its own collections and tokens Qdrant confines
## to them. Their documents, rag.db and vault stay on their own machine.

tenant-create:          ## Create a tenant's collections: make tenant-create NAME=alice
	@[ -n "$$NAME" ] || { echo "usage: make tenant-create NAME=<tenant>"; exit 2; }
	@$(ADMIN) tenant-create "$$NAME"

tenant-token:           ## Issue a token: make tenant-token NAME=alice [READ=1] [DAYS=365]
	@[ -n "$$NAME" ] || { echo "usage: make tenant-token NAME=<tenant> [READ=1] [DAYS=n]"; exit 2; }
	@$(ADMIN) tenant-token "$$NAME" $(if $(READ),--read) $(if $(DAYS),--days "$$DAYS")

tenant-list:            ## Tenants, their size, and when their tokens were last revoked
	@$(ADMIN) tenant-list $(if $(JSON),--json)

tenant-revoke:          ## Kill every token issued to a tenant: make tenant-revoke NAME=alice
	@[ -n "$$NAME" ] || { echo "usage: make tenant-revoke NAME=<tenant>"; exit 2; }
	@$(ADMIN) tenant-revoke "$$NAME"

tenant-delete:          ## Drop a tenant's index and tokens: make tenant-delete NAME=alice [YES=1]
	@[ -n "$$NAME" ] || { echo "usage: make tenant-delete NAME=<tenant> [YES=1]"; exit 2; }
	@$(ADMIN) tenant-delete "$$NAME" $(if $(YES),--yes)

## --- development ---------------------------------------------------------

test:                   ## Run the test suite inside the worker image
	$(COMPOSE) run --rm --entrypoint pytest ingestion-worker -q -p no:cacheprovider
