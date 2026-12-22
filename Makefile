.PHONY: check lint test validate build up down logs
PYTHON ?= python3

check:
	$(PYTHON) scripts/check_quality.py
	$(PYTHON) -m compileall -q app scripts tests
	bash -n deploy-update.sh
	sh -n docker-entrypoint.sh

lint:
	ruff check app scripts tests
	ruff format --check app scripts tests

test:
	$(PYTHON) -m unittest discover -s tests -v

validate:
	$(PYTHON) scripts/validate_config.py

build:
	docker compose build lane-equipment-control

up:
	./deploy-update.sh

down:
	docker compose down

logs:
	docker compose logs -f --tail=100
