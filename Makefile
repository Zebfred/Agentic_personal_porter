# --- Makefile for Agentic Personal Porter ---
# Cross-platform SHELL detection: use bash on Unix, cmd on Windows
ifeq ($(OS),Windows_NT)
    SHELL := cmd.exe
else
    SHELL := /bin/bash
endif

# Variables
IMAGE_NAME = agentic-porter
DEV_PORT = 5090
PORT = 6010
PYTHON = uv run python

# Platform detection
ifeq ($(OS),Windows_NT)
    GCLOUD_CONFIG_DIR := $(subst \,/,$(APPDATA))/gcloud
else
    GCLOUD_CONFIG_DIR := ~/.config/gcloud
endif

# Phony targets to prevent conflicts with file names
.PHONY: help install install-uv update dev run test lint verify-done test-roster test-silas install-hooks pr-check pr-create pulse trace-lineage sync-brain ingest-private-brain sync-jira jules-dispatch build-css infra-up infra-down docker-build docker-run docker-stop deploy clean

help: ## Show this help message with available commands
ifeq ($(OS),Windows_NT)
	@echo Agentic Personal Porter Management Commands:
	@echo.
	@powershell -Command "Get-Content $(MAKEFILE_LIST) | Select-String '^[a-zA-Z_-]+:.*?## ' | ForEach-Object { $$_ -match '^([a-zA-Z_-]+):.*?## (.*)$$' | Out-Null; Write-Host ('{0,-20} {1}' -f $$Matches[1], $$Matches[2]) }"
else
	@echo "Agentic Personal Porter Management Commands:"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'
endif

# --- Environment Management ---
install: ## Install Python (uv) and frontend (npm) dependencies
	uv sync --dev
	npm install

install-uv: ## Install uv (if missing) and sync project dependencies
ifeq ($(OS),Windows_NT)
	@powershell -Command "if (!(Get-Command uv -ErrorAction SilentlyContinue)) { Write-Host 'uv is not installed. Installing uv...'; Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression }"
	uv sync --dev
	npm install
else
	@command -v uv >/dev/null 2>&1 || { echo "uv is not installed. Installing uv..."; curl -LsSf https://astral.sh/uv/install.sh | sh; source $$HOME/.local/bin/env; }
	uv sync --dev
	npm install
endif

update: ## Update Python and frontend dependencies
	uv sync --dev
	npm install

# --- Development & Execution ---
# Run unit and integration tests
dev: ## Start the backend in development mode (Flask server)
	@echo "Starting development server on port $(DEV_PORT)..."
	$(PYTHON) src/app.py

run: build-css ## Start the backend in production mode (Gunicorn)
	@echo "Starting production server on port $(PORT)..."
	$(PYTHON) -m gunicorn --bind 127.0.0.1:$(PORT) --workers 1 --threads 4 src.app:app

test: ## Run the test suite using pytest
ifeq ($(OS),Windows_NT)
	@powershell -Command "\
		$$proj_id = '$$env:PROJECT_ID'; \
		if (!$$proj_id -and (Test-Path .auth/.env)) { \
			$$line = Get-Content .auth/.env | Select-String '^PROJECT_ID='; \
			if ($$line) { $$proj_id = ($$line -split '=', 2)[1] } \
		} \
		if (!$$proj_id) { \
			Write-Error 'Error: PROJECT_ID is not set in environment or .auth/.env.'; \
			exit 1; \
		} \
		$$env:PROJECT_ID = $$proj_id; \
		$$env:DISABLE_CLOUD_LOGGING = 'true'; \
		uv run pytest tests/ \
	"
else
	@proj_id="$(PROJECT_ID)"; \
	if [ -z "$$proj_id" ] && [ -f .auth/.env ]; then \
		proj_id=$$(grep -E '^PROJECT_ID=' .auth/.env | cut -d'=' -f2-); \
	fi; \
	if [ -z "$$proj_id" ]; then \
		echo "Error: PROJECT_ID is not set in environment or .auth/.env. Setup environment before running tests"; \
		exit 1; \
	fi; \
	PROJECT_ID="$$proj_id" DISABLE_CLOUD_LOGGING=true uv run pytest tests/
endif
# Run code quality checks (codespell, ruff, mypy)
lint: ## Run code quality checks (codespell, ruff, mypy)
	@echo "Running code quality checks..."
	uv sync --dev
	uv run codespell -s
	uv run ruff check . --diff
	uv run mypy .

verify-done: ## Run the 3-Step Silas Constitutional Gate (Ruff + Mypy + Unit Pytest + DocDoc Hygiene)
	@echo "1. Checking DocDoc documentation hygiene..."
	uv run --no-sync python scripts/analyze_scripts/verify_doc_hygiene.py
	@echo "2. Checking Ruff lint & formatting..."
	uv run --no-sync ruff check src tests
	@echo "3. Checking static types (Mypy)..."
	uv run --no-sync mypy src
	@echo "4. Running fast unit test suite..."
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PROJECT_ID='test-project'; $$env:DISABLE_CLOUD_LOGGING='true'; uv run --no-sync pytest tests/unit -v --tb=short"
else
	@PROJECT_ID=test-project DISABLE_CLOUD_LOGGING=true uv run --no-sync pytest tests/unit -v --tb=short
endif
	@echo "=== ALL QUALITY GATES PASSED: TASK DONE ==="

test-roster: ## Run verification gates across all 8 Google Jules roster personas
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PROJECT_ID='test-project'; $$env:DISABLE_CLOUD_LOGGING='true'; $(PYTHON) scripts/porter_cli_agents.py verify roster"
else
	PROJECT_ID=test-project DISABLE_CLOUD_LOGGING=true $(PYTHON) scripts/porter_cli_agents.py verify roster
endif

test-silas: ## Run the full Silas verification gate via porter_cli_agents
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PROJECT_ID='test-project'; $$env:DISABLE_CLOUD_LOGGING='true'; $(PYTHON) scripts/porter_cli_agents.py verify silas"
else
	PROJECT_ID=test-project DISABLE_CLOUD_LOGGING=true $(PYTHON) scripts/porter_cli_agents.py verify silas
endif

install-hooks: ## Activate standardized Git hooks (.githooks/pre-commit & pre-push)
	uv run --no-project python scripts/git_hooks_runner.py install

pr-check: ## Verify 3-Tier branch protection and <= 35-file Stacked PR limit against BASE (default: main)
ifeq ($(OS),Windows_NT)
	@powershell -Command "\
		$$base = if ('$(BASE)' -ne '') { '$(BASE)' } elseif ($$env:BASE) { $$env:BASE } else { 'main' }; \
		$$branch = (git rev-parse --abbrev-ref HEAD).Trim(); \
		if ($$branch -eq 'main' -or $$branch -eq 'master') { \
			Write-Error \"Error: Cannot open a PR directly from '$$branch' (3-Tier Git Flow).\"; exit 1; \
		} \
		$$files = @(git diff --name-only \"origin/$$base...HEAD\"); \
		$$count = $$files.Count; \
		Write-Host \"Branch '$$branch' vs 'origin/$$base': $$count changed file(s) (limit: <= 35)\"; \
		if ($$count -gt 35) { \
			Write-Error \"Error: $$count files modified (> 35). Split into a Stacked PR chain.\"; exit 1; \
		} \
		Write-Host \"PR size check passed ($$count <= 35 files).\" \
	"
else
	@base="$${BASE:-main}"; \
	branch=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$branch" = "main" ] || [ "$$branch" = "master" ]; then \
		echo "❌ Error: Cannot open a PR directly from '$$branch' (3-Tier Git Flow)."; exit 1; \
	fi; \
	count=$$(git diff --name-only "origin/$$base...HEAD" | wc -l | tr -d ' '); \
	echo "📊 Branch '$$branch' vs 'origin/$$base': $$count changed file(s) (limit: <= 35)"; \
	if [ "$$count" -gt 35 ]; then \
		echo "❌ Error: $$count files modified (> 35). Split into a Stacked PR chain."; exit 1; \
	fi; \
	echo "✅ PR size check passed ($$count <= 35 files)."
endif

pr-create: pr-check ## Push current topic branch and create/view a GitHub PR targeting BASE (default: main)
ifeq ($(OS),Windows_NT)
	@powershell -Command "\
		$$base = if ('$(BASE)' -ne '') { '$(BASE)' } elseif ($$env:BASE) { $$env:BASE } else { 'main' }; \
		$$branch = (git rev-parse --abbrev-ref HEAD).Trim(); \
		git push -u origin $$branch; \
		gh pr view $$branch 2>$$null 1>$$null; \
		if ($$LASTEXITCODE -eq 0) { \
			Write-Host \"Open PR already exists for '$$branch':\"; \
			gh pr view $$branch --json url,title,number; \
		} else { \
			gh pr create --base $$base --head $$branch --fill; \
		} \
	"
else
	@base="$${BASE:-main}"; \
	branch=$$(git rev-parse --abbrev-ref HEAD); \
	git push -u origin "$$branch"; \
	if gh pr view "$$branch" >/dev/null 2>&1; then \
		echo "ℹ️  Open PR already exists for '$$branch':"; \
		gh pr view "$$branch" --json url,title,number; \
	else \
		gh pr create --base "$$base" --head "$$branch" --fill; \
	fi
endif

pulse: ## Execute the local system health diagnostic
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PYTHONPATH='.'; $(PYTHON) scripts/analyze_scripts/local_pulse_check.py"
else
	PYTHONPATH=. $(PYTHON) scripts/analyze_scripts/local_pulse_check.py
endif

trace-lineage: ## Trace a correlation ID across all data sources (Mongo, Neo4j, ChromaDB)
ifeq ($(OS),Windows_NT)
	@powershell -Command "\
		$$env:PYTHONPATH='.'; \
		if ('$(ID)' -eq '') { \
			$(PYTHON) scripts/analyze_scripts/trace_lineage.py --list \
		} else { \
			$(PYTHON) scripts/analyze_scripts/trace_lineage.py $(ID) \
		} \
	"
else
	@if [ -z "$(ID)" ]; then \
		PYTHONPATH=. $(PYTHON) scripts/analyze_scripts/trace_lineage.py --list; \
	else \
		PYTHONPATH=. $(PYTHON) scripts/analyze_scripts/trace_lineage.py $(ID); \
	fi
endif

sync-brain: ## Automate committing and pushing updates to the agentic-private-brain submodule
ifeq ($(OS),Windows_NT)
	@powershell -ExecutionPolicy Bypass -File agentic-private-brain/deployment_scripts/sync_brain.ps1
else
	@./agentic-private-brain/deployment_scripts/sync_brain.sh
endif

ingest-private-brain: ## Parse the agentic-private-brain and push vectors to Weaviate Cloud
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PYTHONPATH='.'; uv run python agentic-private-brain/deployment_scripts/ingest_private_brain.py"
else
	PYTHONPATH=. uv run python agentic-private-brain/deployment_scripts/ingest_private_brain.py
endif

sync-jira: ## Synchronize active Spec-Kit feature tasks with Atlassian Jira (use DRY_RUN=false for live push)
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PYTHONPATH='.'; $(PYTHON) -m src.orchestrators.speckit_jira_bridge $(if $(filter false,$(DRY_RUN)),--push,--dry-run)"
else
	PYTHONPATH=. $(PYTHON) -m src.orchestrators.speckit_jira_bridge $(if $(filter false,$(DRY_RUN)),--push,--dry-run)
endif

jules-dispatch: ## Format or dispatch a Spec-Kit/Jira task to Google Jules (e.g. make jules-dispatch TASK=T001)
ifeq ($(OS),Windows_NT)
	@powershell -Command "$$env:PYTHONPATH='.'; $(PYTHON) -m src.orchestrators.speckit_jira_bridge --dispatch-task $(or $(TASK),T001) $(if $(filter true,$(EXECUTE)),--execute-jules,--dry-run)"
else
	PYTHONPATH=. $(PYTHON) -m src.orchestrators.speckit_jira_bridge --dispatch-task $(or $(TASK),T001) $(if $(filter true,$(EXECUTE)),--execute-jules,--dry-run)
endif


# --- Frontend Assets ---
build-css: ## Build and minify Tailwind CSS assets
	@echo "Building CSS assets..."
	npm run build:css

# --- Docker Operations ---
infra-up: ## Start local stateful dependencies (Redis + MongoDB) via Docker Compose
	docker compose up -d redis mongo

infra-down: ## Stop local Docker Compose services
	docker compose down

docker-build: ## Build the production Docker image
	@echo "Building Docker image: $(IMAGE_NAME)..."
	docker build -t $(IMAGE_NAME) .

docker-run: ## Run the Docker container locally (requires .auth/.env)
	@echo "Launching container on port $(PORT)..."
	docker run -p $(PORT):$(PORT) --env-file .auth/.env -v $(CURDIR)/.auth:/app/.auth -v $(CURDIR)/data:/app/data -v $(GCLOUD_CONFIG_DIR):/root/.config/gcloud:ro $(IMAGE_NAME)


docker-stop: ## Stop any running containers for this project
	@echo "Stopping $(IMAGE_NAME) containers..."
ifeq ($(OS),Windows_NT)
	@powershell -Command "docker ps -q --filter ancestor=$(IMAGE_NAME) | ForEach-Object { docker stop $$_ } 2>$$null; exit 0"
else
	docker stop $$(docker ps -q --filter ancestor=$(IMAGE_NAME)) 2>/dev/null || true
endif

deploy:
ifeq ($(OS),Windows_NT)
	@powershell -Command '\
		if (!(Test-Path .auth/.env)) { Write-Error "Error: .env file not found."; exit 1 } \
		Get-Content .auth/.env | ForEach-Object { \
			if ($$PSItem -match "^([^=]+)=(.*)$$") { \
				[System.Environment]::SetEnvironmentVariable($$Matches[1], $$Matches[2]) \
			} \
		}; \
		$$env:SERVICE_ACCOUNT_NAME = "$$env:FUNCTION_NAME-sa"; \
		$$env:SERVICE_ACCOUNT_EMAIL = "$$env:SERVICE_ACCOUNT_NAME@$$env:PROJECT_ID.iam.gserviceaccount.com"; \
		gcloud run deploy $$env:FUNCTION_NAME \
		  --base-image=python312 \
		  --project=$$env:PROJECT_ID \
		  --region=$$env:GOOGLE_CLOUD_REGION \
		  --source=./src/infrastructure/billing_killswitch/ \
		  --function=disable_billing_for_projects \
		  --no-allow-unauthenticated \
		  --execution-environment=gen1 \
		  --cpu=0.2 \
		  --memory=256Mi \
		  --concurrency=1 \
		  --min-instances=0 \
		  --max-instances=1 \
		  --service-account="$$env:SERVICE_ACCOUNT_EMAIL" \
		  --set-env-vars LOG_LEVEL=$$env:LOG_LEVEL,SIMULATE_DEACTIVATION=$$env:SIMULATE_DEACTIVATION \
	'
else
	@if [ ! -f .auth/.env ]; then echo "Error: .env file not found."; exit 1; fi
	@source .auth/.env && \
	export SERVICE_ACCOUNT_NAME="$$FUNCTION_NAME-sa" && \
	export SERVICE_ACCOUNT_EMAIL="$$SERVICE_ACCOUNT_NAME@$$PROJECT_ID.iam.gserviceaccount.com" && \
	gcloud run deploy $$FUNCTION_NAME \
	  --base-image=python312 \
	  --project=$$PROJECT_ID \
	  --region=$$GOOGLE_CLOUD_REGION \
	  --source=./src/infrastructure/billing_killswitch/ \
	  --function=disable_billing_for_projects \
	  --no-allow-unauthenticated \
	  --execution-environment=gen1 \
	  --cpu=0.2 \
	  --memory=256Mi \
	  --concurrency=1 \
	  --min-instances=0 \
	  --max-instances=1 \
	  --service-account="$$SERVICE_ACCOUNT_EMAIL" \
	  --set-env-vars LOG_LEVEL=$$LOG_LEVEL,SIMULATE_DEACTIVATION=$$SIMULATE_DEACTIVATION
endif

# --- Maintenance & Cleanup ---
clean: ## Remove temporary files and archive backups to .legacy_hr
ifeq ($(OS),Windows_NT)
	@echo "Archiving .bk files to .legacy_hr..."
	@powershell -Command "if (!(Test-Path .legacy_hr)) { New-Item -ItemType Directory -Force .legacy_hr | Out-Null }"
	@powershell -Command 'Get-ChildItem -Path . -Filter "*.bk*" -Depth 2 | ForEach-Object { Move-Item -Path $$PSItem.FullName -Destination .legacy_hr\ -Force }'
	@echo "Cleaning Python cache files..."
	@powershell -Command "Get-ChildItem -Path . -Filter '*.pyc' -Recurse | Remove-Item -Force"
	@powershell -Command "Get-ChildItem -Path . -Filter '__pycache__' -Recurse | Remove-Item -Recurse -Force"
else
	@echo "Archiving .bk files to .legacy_hr..."
	@mkdir -p .legacy_hr
	@find . -maxdepth 2 -name "*.bk" -exec mv {} .legacy_hr/ \;
	@echo "Cleaning Python cache files..."
	@find . -name "*.pyc" -delete
	@find . -name "__pycache__" -delete
endif
	@echo "Cleanup complete."
