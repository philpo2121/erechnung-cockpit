PY ?= python3
VENV ?= venv
BIN := $(VENV)/bin
PIP := $(BIN)/pip
PYTEST := $(BIN)/pytest
RUFF := $(BIN)/ruff
MYPY := $(BIN)/mypy
PYTHON := $(BIN)/python

.PHONY: help venv install test lint format detect clean

help:
	@echo "Targets:"
	@echo "  make venv        - create local virtualenv ($(VENV)/)"
	@echo "  make install     - install package + dev deps editable"
	@echo "  make test        - run pytest with coverage"
	@echo "  make lint        - ruff check + format check + mypy"
	@echo "  make format      - ruff format + ruff --fix"
	@echo "  make detect FILE=path/to/file.pdf"
	@echo "  make clean       - remove caches and log files"

venv:
	$(PY) -m venv $(VENV)
	$(PIP) install --upgrade pip

install: venv
	$(PIP) install -e ".[dev]"

test:
	$(PYTEST) -v --cov=src --cov-report=term-missing

lint:
	$(RUFF) check .
	$(RUFF) format --check .
	$(MYPY) src/

format:
	$(RUFF) format .
	$(RUFF) check --fix .

detect:
	@if [ -z "$(FILE)" ]; then echo "usage: make detect FILE=path/to/file"; exit 2; fi
	$(PYTHON) scripts/detect.py "$(FILE)" --pretty

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage
	find logs -type f \( -name '*.log' -o -name '*.json' \) -delete 2>/dev/null || true
	find . -type d -name '__pycache__' -prune -exec rm -rf {} +
