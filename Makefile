.DEFAULT_GOAL := run

PYTHON ?= python3
VENV ?= .venv
ARGS ?=

.PHONY: run install

# Keep stdin/stdout attached to the terminal for the enhanced interface.
run: $(VENV)/.installed
	@$(VENV)/bin/python -m miniagent $(ARGS)

install:
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/python scripts/install_terminal.py
	@touch $(VENV)/.installed

$(VENV)/.installed: pyproject.toml Makefile scripts/install_terminal.py scripts/build_release.py
	$(MAKE) install

.PHONY: dev check complexity coverage
DEV_PYTHON = $(VENV)/bin/python
dev: $(VENV)/.installed
	$(DEV_PYTHON) -m pip install -e '.[dev]'

check: complexity
	$(DEV_PYTHON) -m ruff check miniagent scripts tests agent.py
	$(DEV_PYTHON) -m unittest discover -s tests -q

complexity:
	$(DEV_PYTHON) scripts/check_complexity.py

coverage:
	$(DEV_PYTHON) -m coverage run -m unittest discover -s tests -q
	$(DEV_PYTHON) -m coverage report

.PHONY: release rollback
export VERSION
release rollback:
	$(PYTHON) -m scripts.release $@
