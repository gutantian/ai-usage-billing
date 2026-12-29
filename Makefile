.PHONY: install lock requirements migrate seed run dev demo test cov lint docker-build docker-up docker-down helm-lint

PYTHON ?= uv run python

install:
	uv sync --dev --extra postgres

lock:
	uv lock
	uv export --no-dev --no-hashes --no-emit-project --extra postgres --extra kafka --output-file requirements.txt

migrate:
	$(PYTHON) -m app.cli init-db

seed:
	$(PYTHON) -m app.cli seed

run:
	$(PYTHON) -m app.cli serve --host 127.0.0.1 --port 8000

dev:
	$(PYTHON) -m app.cli serve --host 127.0.0.1 --port 8000 --reload

demo:
	uv run python scripts/demo_flow.py

gateway:
	uv run python scripts/mock_gateway.py --port 8001

test:
	uv run pytest -q

cov:
	uv run pytest --cov=app --cov-report=term-missing

docker-build:
	docker compose build

docker-up:
	docker compose up -d --build

docker-down:
	docker compose down

helm-lint:
	helm lint deploy/helm/billing
