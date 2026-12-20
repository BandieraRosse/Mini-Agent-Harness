.DEFAULT_GOAL := run

ifeq ($(OS),Windows_NT)
PYTHON ?= python
else
PYTHON ?= python3
endif
VENV ?= .venv
ARGS ?=

.PHONY: run install dev check complexity test coverage
run:
	@$(PYTHON) scripts/dev.py --venv "$(VENV)" run $(ARGS)

install dev check complexity test coverage:
	@$(PYTHON) scripts/dev.py --venv "$(VENV)" $@

.PHONY: deploy release rollback
export VERSION
deploy release rollback:
	$(PYTHON) -m scripts.release $@
