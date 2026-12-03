PYTHON ?= .venv/bin/python

.PHONY: help install install-local build-frontend start dev-backend dev-frontend build-data cli mcp-http test eval docker-up docker-mcp

help:
	@echo "Targets: install | install-local | build-frontend | start | dev-backend | dev-frontend | build-data | cli | mcp-http | test | eval | docker-up"

install:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt

install-local: install
	.venv/bin/pip install "sentence-transformers>=3.0"

build-frontend:
	cd frontend && npm install && npm run build

start: build-frontend
	$(PYTHON) -m backend.app

dev-backend:
	$(PYTHON) -m uvicorn backend.app:app --reload --port 8000

dev-frontend:
	cd frontend && npm run dev

build-data:
	$(PYTHON) -m data_pipeline.ingest_daad
	$(PYTHON) -m data_pipeline.programs_db
	$(PYTHON) -m data_pipeline.seed_knowledge

cli:
	$(PYTHON) -m agent.cli

mcp-http:
	$(PYTHON) -m mcp_server.server --http

test:
	$(PYTHON) -m pytest -v

eval:
	$(PYTHON) -m evaluation.eval_retrieval --k 5
	$(PYTHON) -m evaluation.eval_e2e --limit 10
	$(PYTHON) -m evaluation.eval_agent --engine react
	$(PYTHON) -m evaluation.eval_agent --engine langgraph

docker-up:
	docker compose up --build -d

docker-mcp:
	docker compose --profile mcp up --build -d
