HOST ?= 0.0.0.0
PORT ?= 8000
APP := tv_relay.app:create_app --factory

.DEFAULT_GOAL := help
.PHONY: help sync dev run test lint format check clean

help: ## List targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-8s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync: ## Install dependencies, including dev tools
	uv sync

channels.toml:
	cp channels.example.toml channels.toml

# Single process only: sessions and channel state live in memory, so never add --workers.
dev: channels.toml ## Run with auto-reload on localhost
	uv run uvicorn $(APP) --reload --port $(PORT)

run: channels.toml ## Run on HOST:PORT (set TV_RELAY_BASE_URL for LAN clients)
	uv run uvicorn $(APP) --host $(HOST) --port $(PORT)

test: ## Run tests
	uv run pytest

lint: ## Check lint and formatting
	uv run ruff check .
	uv run ruff format --check .

format: ## Fix lint and apply formatting
	uv run ruff check --fix .
	uv run ruff format .

check: lint test ## Run lint and tests

clean: ## Remove caches and generated segments
	rm -rf .pytest_cache .ruff_cache segments
	find . -name __pycache__ -type d -not -path './.venv/*' -prune -exec rm -rf {} +
