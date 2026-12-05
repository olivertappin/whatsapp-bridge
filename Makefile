SHELL   := /bin/bash
COMPOSE ?= docker compose
VENV    ?= .venv

.DEFAULT_GOAL := help
.PHONY: help init up down restart build ps logs logs-waha logs-orch qr status test-notify test

help: ## Show available targets
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z_-]+:.*##/ {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.env:
	@echo ".env not found - run 'make init' first." >&2; exit 1

init: ## Create .env from .env.example with freshly generated secrets
	@if [ -f .env ]; then echo ".env already exists - not overwriting."; exit 0; fi
	@cp .env.example .env
	@for k in WAHA_API_KEY WEBHOOK_API_KEY INTERNAL_NOTIFY_TOKEN WAHA_DASHBOARD_PASSWORD; do \
		v=$$(openssl rand -hex 32); sed -i '' "s|^$$k=.*|$$k=$$v|" .env; \
	done
	@chmod 600 .env
	@mkdir -p data/waha/sessions data/waha/media
	@echo "Created .env with random secrets. Now set ALLOWED_SENDER_JID and LLM_MODEL in .env."

up: .env ## Build and start the stack in the background
	@mkdir -p data/waha/sessions data/waha/media
	$(COMPOSE) up -d --build
	@$(COMPOSE) ps

down: ## Stop and remove containers (session data is kept in ./data)
	$(COMPOSE) down

restart: .env ## Restart all services
	$(COMPOSE) restart

build: ## Rebuild the orchestrator image
	$(COMPOSE) build orchestrator

ps: ## Show container status and health
	$(COMPOSE) ps

logs: ## Tail logs from all services
	$(COMPOSE) logs -f --tail=200

logs-waha: ## Tail WAHA logs only
	$(COMPOSE) logs -f --tail=200 waha

logs-orch: ## Tail orchestrator logs only
	$(COMPOSE) logs -f --tail=200 orchestrator

qr: .env ## Fetch the pairing QR code and open it in Preview
	@./scripts/qr.sh

status: .env ## Show the WAHA session status (JSON)
	@set -a; source .env; set +a; \
	curl -fsS -H "X-Api-Key: $$WAHA_API_KEY" \
		"http://127.0.0.1:$${WAHA_HOST_PORT:-3000}/api/sessions/$${WAHA_SESSION:-default}"; echo

test-notify: .env ## Send a test WhatsApp alert via /internal/notify
	@./scripts/notify.sh -t "whatsapp-bridge" "✅ Test alert from $$(hostname -s) at $$(date '+%Y-%m-%d %H:%M:%S')"

test: ## Run orchestrator unit tests in a local venv
	@test -d $(VENV) || python3 -m venv $(VENV)
	@$(VENV)/bin/pip install -q -r orchestrator/requirements-dev.txt
	@cd orchestrator && ../$(VENV)/bin/python -m pytest -q tests
