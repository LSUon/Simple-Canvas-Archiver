# Developer shortcuts. Run `make help` to list targets.
PYTHON ?= python3

.PHONY: help install test lint format build clean

help:
	@echo "install  Install the package in editable mode with dev dependencies"
	@echo "test     Run the test suite with pytest"
	@echo "lint     Check the code with ruff"
	@echo "format   Format the code with ruff"
	@echo "build    Build sdist and wheel into dist/"
	@echo "clean    Remove build and cache artifacts"

install:
	$(PYTHON) -m pip install -e ".[dev]"

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m ruff check .

format:
	$(PYTHON) -m ruff format .

build:
	$(PYTHON) -m build

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
